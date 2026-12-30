"""Run the real poller and console with synthetic events, model and delivery."""
import argparse
import json
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

import meeting_agent as agent


def demo_events(meeting_id):
    stage = agent.get_current_stage(agent.require_state(meeting_id))
    index = stage["stage_index"]
    rows = []
    if index == 1:
        rows = [("甲", "先试用一周，周五收集反馈。"), ("乙", "好，我来整理试用结果。")]
    else:
        rows = [("甲", "请在下一次讨论前整理意见。")]
    if stage["status"] != "ACTIVE":
        rows.append(("乙", "接下来讨论反馈表。" if index == 1 else "请一并考虑反馈渠道。"))
    events = [{"event_id": f"{index}-{i}", "event_type": "speech",
               "payload": {"speaker": who, "transcript": text}}
              for i, (who, text) in enumerate(rows)]
    return events, None, None


def demo_review(system, prompt):
    time.sleep(3)
    first = "先试用一周" in prompt.split("本阶段材料：")[-1]
    return json.dumps({
        "overview": "先试用一周，周五收集反馈。" if first else "讨论如何整理反馈意见。",
        "questions": ["周五几点汇总？" if first else "反馈表由谁维护？"],
        "action_items": [{"task": "整理试用结果", "owner": "乙"}] if first else [],
    }, ensure_ascii=False)


def demo_send(meeting_id, text):
    print("模拟发送", text, flush=True)
    return {"data": {"message_id": "demo-" + str(time.time_ns())}}


def main():
    parser = argparse.ArgumentParser(description="离线演示，退出后删除模拟数据")
    parser.add_argument("--port", default=8765, type=int)
    args = parser.parse_args()
    poll = agent.build_parser().parse_args(["poll", "--meeting-id", "demo", "--mode", "llm",
                                             "--interval", "1"])
    with tempfile.TemporaryDirectory(prefix="feishu-demo-") as directory, patch.multiple(
        agent, STATE_FILE=Path(directory) / "state.json", EVENT_LOG_FILE=Path(directory) / "events.ndjson",
        poll_events=demo_events, call_chat_model=demo_review, send_meeting_message=demo_send,
        run_lark_cli=None,
    ):
        print("离线演示 · 所有转写、复盘和发送均为模拟数据", flush=True)
        server = agent.stage_control
        # Bind synchronously, so a port conflict cannot leave a hidden poller behind.
        with server.ThreadingHTTPServer(("127.0.0.1", args.port), server.ControlRequestHandler) as http:
            http.read_status = lambda: dict(agent.control_state("demo"), demo=True)
            http.submit = lambda action, payload: agent.submit_command("demo", action, payload)
            print(f"http://127.0.0.1:{http.server_port}/", flush=True)
            thread = threading.Thread(target=http.serve_forever, daemon=True)
            thread.start()
            try:
                agent.command_poll(poll)
            finally:
                http.shutdown()
                thread.join()


if __name__ == "__main__":
    main()
