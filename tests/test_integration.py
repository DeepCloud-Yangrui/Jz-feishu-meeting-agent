"""Poller, command line and control callbacks share the same temporary runtime."""
from concurrent.futures import ThreadPoolExecutor
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import meeting_agent as agent
import stage_control
import stages


def speech(event_id, text, when=None):
    return {"event_id": event_id, "event_type": "speech", "event_time": when,
            "payload": {"speaker": {"name": "甲"}, "transcript": text}}


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(redirect_stdout(StringIO()))
        for key, name in (("STATE_FILE", "state.json"), ("EVENT_LOG_FILE", "events.ndjson")):
            stack.enter_context(patch.object(agent, key, self.root / name))
        self.poll = stack.enter_context(patch.object(agent, "poll_events"))
        self.model = stack.enter_context(patch.object(agent, "call_chat_model"))
        self.model.return_value = '{"overview":"已确认","questions":["谁负责？"]}'
        self.send = stack.enter_context(patch.object(agent, "send_meeting_message"))
        self.send.return_value = {"data": {"action_id": "a1"}}
        self.run_cli = stack.enter_context(patch.object(agent, "run_lark_cli", side_effect=AssertionError))
        self.owner = stack.enter_context(ExitStack())
        self.owner.enter_context(agent.poller_lock(agent.STATE_FILE))
        agent.start_session("m", "llm")
        self.tick(speech("e1", "讨论初稿"))
        with patch.object(stage_control, "serve") as serve:
            self.cli("control", "--meeting-id", "m")
            _, self.read, self.submit = serve.call_args.args

    def cli(self, *args):
        opts = agent.build_parser().parse_args(args)
        opts.function(opts)

    def tick(self, *events, mode="llm", auto=False):
        self.poll.return_value = (list(events), "bot", None)
        return agent.process_once("m", mode, 0, 600, ["助手"], auto)

    def target(self):
        s = self.read()
        return dict(meeting_id="m", stage_id=s["current_stage_id"], revision=s["revision"])

    def act(self, action, **extra):
        return self.submit(action, dict(self.target(), **extra))

    def review(self):
        self.act("close")
        self.act("review")
        agent.run_job(self.read())

    def test_status_read_only_and_wrong_meeting_does_not_reset_state(self):
        before = agent.STATE_FILE.read_bytes()
        with patch.object(agent, "save_state", side_effect=AssertionError):
            status = stage_control.status_payload(self.read())
            self.assertEqual(status["stages"][0]["transcript"][0]["speaker"], "甲")
            self.assertEqual(status["mode"], "llm")
            with self.assertRaises(ValueError):
                self.cli("stage", "status", "--meeting-id", "other")
        self.assertEqual(agent.STATE_FILE.read_bytes(), before)

    def test_cli_web_lifecycle_and_events_during_model(self):
        self.cli("stage", "close", "--meeting-id", "m")
        self.cli("stage", "review", "--meeting-id", "m")
        def model(system, text):
            self.assertEqual(self.read()["stages"][0]["status"], "REVIEWING")
            self.tick(speech("e2", "下一阶段"), speech("e3", "迟到", 1600000000000))
            self.assertNotIn("下一阶段", text)
            return '{"overview":"已确认","questions":[]}'
        self.model.side_effect = model
        agent.run_job(self.read())
        self.send.assert_not_called()
        self.act("next", title="新主题")
        s = self.read()
        self.assertEqual(s["stages"][0]["status"], "NEXT_STARTED")
        self.assertEqual(s["meeting_context"], ["下一阶段"])
        self.assertIn("已确认", agent.render_context(s))
        self.assertNotIn("讨论初稿", agent.render_context(s))
        self.assertEqual(s["late_segments"][0]["text"], "迟到")
        self.assertEqual(self.tick(speech("e2", "下一阶段")), 0)
        self.assertEqual(len(agent.EVENT_LOG_FILE.read_text().splitlines()), 3)

    def test_stale_or_cross_meeting_and_duplicate(self):
        target = self.target()
        for extra in ({"meeting_id": "other"}, {"stage_id": "old"}, {"revision": 999}):
            with self.assertRaises(ValueError):
                self.submit("close", dict(target, **extra))
        self.submit("close", target)
        with self.assertRaises(ValueError):
            self.submit("close", target)
        self.act("review")
        with self.assertRaises(ValueError):
            self.act("review")
        agent.run_job(self.read())
        self.model.assert_called_once()

    def test_observe_and_recovery(self):
        self.tick(mode="observe")
        self.act("close")
        with self.assertRaises(ValueError):
            self.act("review")
        self.tick(mode="llm")
        self.act("review")
        agent.start_session("m", "llm")
        self.assertEqual(self.read()["stages"][0]["status"], "CLOSED")
        self.model.assert_not_called()
        self.act("review")
        self.model.side_effect = RuntimeError("模型暂不可用")
        agent.run_job(self.read())
        s = self.read()
        self.assertEqual(s["meeting_context"], ["讨论初稿"])
        self.assertFalse(s["last_control_result"]["ok"])
        self.act("reopen")
        self.assertEqual(self.read()["stages"][0]["status"], "ACTIVE")

    def test_explicit_send_retry_and_no_replay(self):
        self.review()
        preview = stage_control.status_payload(self.read())["stages"][0]["send_preview"]
        self.send.assert_not_called()
        with self.assertRaises(ValueError):
            self.act("send", text=preview+"!")
        self.act("send", text=preview)
        self.send.side_effect = RuntimeError("明确失败")
        agent.run_job(self.read())
        self.assertEqual(self.read()["stages"][0]["review"]["overview"], "已确认")
        self.send.side_effect = None
        self.act("send", text=preview)
        agent.run_job(self.read())
        self.send.assert_called_with("m", preview)
        self.assertEqual(self.send.call_count, 2)
        agent.start_session("m", "llm")
        with self.assertRaises(ValueError):
            self.act("send", text=preview)

    def test_interrupted_send_is_never_replayed(self):
        self.review()
        preview = stages.send_preview(self.read()["stages"][0])
        self.act("send", text=preview)
        agent.start_session("m", "llm")
        self.assertEqual(stages.send_status(self.read()["stages"][0]), "UNKNOWN")
        with self.assertRaises(ValueError):
            self.act("send", text=preview)
        self.send.assert_not_called()

    def test_concurrent_close_during_event_request(self):
        def during_fetch(_):
            self.act("close")
            return [speech("e2", "发言")], None, None
        self.poll.side_effect = during_fetch
        self.tick()
        s = self.read()
        self.assertEqual(s["stages"][0]["status"], "CLOSED")
        self.assertEqual(s["pending_stage_texts"][0]["text"], "发言")

    def test_auto_reply_only_for_active_stage_with_opt_in(self):
        self.tick(speech("e2", "助手你好"))
        self.model.assert_not_called()
        self.model.return_value = "建议"
        self.tick(speech("e3", "助手你好"), auto=True)
        self.send.assert_called_once_with("m", "建议")
        self.act("close")
        self.tick(speech("e4", "助手你好"), auto=True)
        self.send.assert_called_once()

    def test_model_failure_does_not_lose_polled_text(self):
        self.model.side_effect = RuntimeError("失败")
        with patch.object(agent, "context_compression_threshold", return_value=1):
            with self.assertRaises(RuntimeError):
                self.tick(speech("e2", "保留的原文"))
        self.assertEqual(self.read()["meeting_context"][-1], "保留的原文")

    def test_two_clients_only_claim_one_review(self):
        self.act("close")
        target = self.target()

        def submit(_):
            try:
                return self.submit("review", target)
            except ValueError:
                return None

        with ThreadPoolExecutor(4) as clients:
            results = list(clients.map(submit, range(4)))
            self.assertEqual(sum(bool(value) for value in results), 1)
            snapshot = self.read()
            list(clients.map(agent.run_job, [snapshot] * 4))
        self.model.assert_called_once()
        self.assertEqual(self.read()["stages"][0]["status"], "REVIEWED")

    def test_send_final_write_failure_cannot_duplicate(self):
        self.review()
        self.act("send", text=stages.send_preview(self.read()["stages"][0]))
        snapshot = self.read()
        original = agent.save_state

        def fail_completion(state):
            if not state.get("send_job"):
                raise OSError("disk full")
            original(state)

        with patch.object(agent, "save_state", side_effect=fail_completion):
            with self.assertRaises(OSError):
                agent.run_job(snapshot)
        agent.run_job(snapshot)
        agent.run_job(self.read())
        agent.start_session("m", "llm")
        self.send.assert_called_once()
        self.assertEqual(stages.send_status(self.read()["stages"][0]), "UNKNOWN")

    def test_compression_drops_stale_result_and_excludes_history(self):
        self.review()
        self.act("next")
        def model(system, prompt):
            self.assertNotIn("已确认", prompt)
            self.assertIn("新的原文", prompt)
            self.act("close")
            return "过期摘要"
        self.model.side_effect = model
        with patch.object(agent, "context_compression_threshold", return_value=1):
            self.tick(speech("e2", "新的原文"))
        stage = self.read()["stages"][-1]
        self.assertEqual(stage["context_summary"], "")
        self.assertEqual(stage["status"], "CLOSED")
        self.assertEqual(stage["working_context"], ["新的原文"])

    def test_control_detects_crashed_poller(self):
        self.assertTrue(self.read()["poller_running"])
        self.owner.close()
        self.assertFalse(self.read()["poller_running"])
        with self.assertRaises(ValueError):
            self.act("close")

    def test_lock_is_taken_before_join(self):
        with patch.object(agent, "join_meeting") as join:
            with self.assertRaises(RuntimeError):
                self.cli("start", "--meeting-number", "123456789")
            join.assert_not_called()
