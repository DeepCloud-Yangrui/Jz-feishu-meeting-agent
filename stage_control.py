"""Local-only control surface. Mutations are bound to a stage and revision."""
from __future__ import annotations

import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from stages import get_current_stage, send_preview, send_status


REVIEW_FIELDS = ("overview", "questions", "decisions", "action_items", "unresolved_items",
                 "key_points", "risks", "generated_at")


def status_payload(state):
    stages = []
    for stage in state["stages"]:
        item = {k: stage.get(k) for k in (
            "stage_id", "stage_index", "title", "status", "started_at", "ended_at",
            "transcript", "review_error", "review_status", "compression_count", "send_id", "send_error",
        )}
        item.update(send_preview=send_preview(stage), send_status=send_status(stage))
        if stage.get("review"):
            item["review"] = {k: stage["review"][k] for k in REVIEW_FIELDS if k in stage["review"]}
        stages.append(item)
    job = state.get("review_job") or state.get("send_job") or state.get("pending_command") or {}
    result = state.get("last_control_result") or {}
    return {
        "meeting_id": state["meeting_id"], "mode": state.get("mode", "observe"),
        "current_stage_id": get_current_stage(state)["stage_id"], "stages": stages,
        "meeting_context_info": state.get("meeting_context_info", ""),
        "revision": state["revision"], "last_poll_at": state.get("last_poll_at"),
        "poller_running": state.get("poller_running"), "demo": state.get("demo", False),
        "pending_stage_texts": len(state.get("pending_stage_texts") or []),
        "late_segments": state.get("late_segments", []),
        "pending_command_id": job.get("command_id"),
        "last_control_result": {k: result.get(k) for k in ("command_id", "ok", "action", "error")},
    }


class ControlRequestHandler(BaseHTTPRequestHandler):
    def respond(self, value, status=200):
        html = isinstance(value, bytes)
        body = value if html else json.dumps(value, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", ("text/html" if html else "application/json") + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline'; "
                         "style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(body)

    def same_site(self):
        host = f"127.0.0.1:{self.server.server_port}"
        return (self.headers.get("Host") == host
                and self.headers.get("Origin") in (None, "http://" + host)
                and self.headers.get("Sec-Fetch-Site") in (None, "none", "same-origin"))

    def do_GET(self):
        if not self.same_site():
            return self.respond({"error": "仅允许本机访问"}, 403)
        path = urlsplit(self.path).path
        if path == "/api/status":
            try:
                return self.respond(status_payload(self.server.read_status()))
            except ValueError as exc:
                return self.respond({"error": str(exc)}, 409)
            except OSError:
                return self.respond({"error": "暂时无法读取会议状态"}, 503)
        if path in {"/", "/index.html"}:
            return self.respond(Path(__file__).with_name("control.html").read_bytes())
        self.respond({"error": "地址不存在"}, 404)

    def do_POST(self):
        if not self.same_site():
            return self.respond({"error": "请求来源不匹配"}, 403)
        match = re.fullmatch(r"/api/stage/(close|review|next|reopen|rename|summary|questions|context|send)",
                             urlsplit(self.path).path)
        if not match:
            return self.respond({"error": "操作不存在"}, 404)
        if self.headers.get_content_type() != "application/json":
            return self.respond({"error": "仅接受 JSON"}, 415)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 16384:
                raise ValueError("请求体大小无效")
            payload = json.loads(self.rfile.read(length).decode())
            fields = ["meeting_id", "stage_id"]
            if match.group(1) == "send":
                fields.append("text")
            if (not isinstance(payload, dict)
                    or any(not isinstance(payload.get(k), str) or not payload[k].strip() for k in fields)
                    or type(payload.get("revision")) is not int or payload["revision"] < 0):
                raise ValueError("请求参数无效")
        except (ValueError, RecursionError):
            return self.respond({"error": "请求格式无效，请刷新后重试"}, 400)
        try:
            command_id = self.server.submit(match.group(1), payload)
        except ValueError as exc:
            return self.respond({"error": str(exc)}, 409)
        except OSError:
            return self.respond({"error": "暂时无法保存操作，请刷新状态"}, 503)
        self.respond({"queued": True, "command_id": command_id}, 202)

    def log_message(self, format, *args):
        pass


def serve(port, read_status, submit):
    with ThreadingHTTPServer(("127.0.0.1", port), ControlRequestHandler) as server:
        server.read_status = read_status
        server.submit = submit
        print(f"阶段控制台 http://127.0.0.1:{server.server_port}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
