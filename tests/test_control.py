"""Exercise the actual HTTP parser and handlers without opening a socket."""
import json
import unittest
from http.client import parse_headers
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from stage_control import ControlRequestHandler


class InMemoryHandler(ControlRequestHandler):
    def setup(self):
        self.rfile, self.wfile = self.request

    def finish(self):
        pass  # Keep the response buffer open for assertions.


class ControlTests(unittest.TestCase):
    def setUp(self):
        self.server = SimpleNamespace(server_port=8765, read_status=Mock(),
                                      submit=Mock(return_value="command-1"))
        self.target = {"stage_id": "stage-2", "revision": 3}

    def request(self, method, path, expected, payload=None, headers=None):
        body = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode()
        fields = {"Host": "127.0.0.1:8765"}
        if method == "POST":
            fields.update({"Content-Type": "application/json; charset=utf-8", "Content-Length": len(body)})
        else:
            body = b""
        fields.update(headers or {})
        lines = [f"{method} {path} HTTP/1.1"]
        lines.extend(f"{key}: {value}" for key, value in fields.items() if value is not None)
        request = BytesIO(("\r\n".join(lines) + "\r\n\r\n").encode() + body)
        response = BytesIO()
        InMemoryHandler((request, response), ("127.0.0.1", 9000), self.server)
        response.seek(0)
        self.assertEqual(int(response.readline().split()[1]), expected)
        fields = parse_headers(response)
        body = response.read()
        self.assertEqual(int(fields["Content-Length"]), len(body))
        self.assertEqual(fields["Cache-Control"], "no-store")
        self.assertEqual(fields["X-Content-Type-Options"], "nosniff")
        self.assertIn("frame-ancestors 'none'", fields["Content-Security-Policy"])
        if fields.get_content_type() == "text/html":
            return body
        self.assertEqual(fields.get_content_type(), "application/json")
        result = json.loads(body)
        if expected >= 400:
            self.assertTrue(result["error"])
        return result

    def test_real_control_page(self):
        page = Path(__file__).resolve().parents[1].joinpath("control.html").read_bytes()
        for path in ("/", "/index.html?test=1"):
            self.assertEqual(self.request("GET", path, 200), page)
        for label in ("结束本阶段", "阶段复盘", "进入下一阶段", "恢复本阶段", "复制简报"):
            self.assertIn(label, page.decode())
        self.server.read_status.assert_not_called()

    def test_status_includes_history_and_hides_raw_model_output(self):
        self.server.read_status.return_value = {
            "meeting_id": "meeting-1", "mode": "llm", "current_stage_id": "stage-2",
            "revision": 3, "meeting_context_info": "技术评审",
            "stages": [{"stage_id": "stage-1", "review": {
                "overview": "已确认", "raw_output": "private", "send_result": "private"}},
                {"stage_id": "stage-2", "transcript": [{"text": "部署时间待定"}],
                 "failed_output": "private", "working_context": ["private"]}],
            "pending_stage_texts": [{"text": "private"}],
            "pending_command": {"command_id": "queued"},
            "last_control_result": {"command_id": "done", "ok": True, "debug": "private"},
        }
        result = self.request("GET", "/api/status", 200)
        self.assertEqual(result["current_stage_id"], "stage-2")
        self.assertEqual(result["revision"], 3)
        self.assertEqual(result["stages"][0]["review"], {"overview": "已确认"})
        self.assertEqual(result["stages"][1]["transcript"], [{"text": "部署时间待定"}])
        self.assertEqual(result["pending_stage_texts"], 1)
        self.assertEqual(result["pending_command_id"], "queued")
        self.assertNotIn("private", json.dumps(result))
        self.server.read_status.return_value["review_job"] = {"command_id": "running"}
        self.assertEqual(self.request("GET", "/api/status", 200)["pending_command_id"], "running")

    def test_rejects_other_origins_and_hosts_before_access(self):
        for headers in ({"Host": None}, {"Host": "127.0.0.1:8000"}, {"Host": "example.org:8765"},
                        {"Origin": "null"}, {"Origin": "http://example.org"},
                        {"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"}):
            with self.subTest(headers=headers):
                self.request("GET", "/api/status", 403, headers=headers)
                self.request("POST", "/api/stage/close", 403, self.target, headers)
        self.server.read_status.assert_not_called()
        self.server.submit.assert_not_called()

    def test_bad_target_fingerprint_or_json(self):
        for payload in (None, [], {}, {"stage_id": "s"}, {"revision": 1},
                        {"stage_id": 1, "revision": 1}, {"stage_id": None, "revision": 1},
                        {"stage_id": "s", "revision": "3"}, {"stage_id": "s", "revision": False},
                        {"stage_id": "s", "revision": 3.0}, b"{", b"\xff", b"", b"[" * 3000):
            with self.subTest(payload=str(payload)[:48]):
                self.request("POST", "/api/stage/review", 400, payload)
        self.server.submit.assert_not_called()

    def test_bad_headers_or_unknown_route(self):
        for size in (None, -1, 0, 16385, "invalid"):
            self.request("POST", "/api/stage/close", 400, self.target, {"Content-Length": size})
        for content_type in (None, "text/plain", "application/x-www-form-urlencoded"):
            self.request("POST", "/api/stage/close", 415, self.target, {"Content-Type": content_type})
        self.request("GET", "/unknown", 404)
        self.request("POST", "/api/stage/delete", 404, self.target)
        self.server.submit.assert_not_called()

    def test_conflicts_are_reported_to_the_client(self):
        self.server.read_status.side_effect = ValueError("会议不匹配")
        self.assertEqual(self.request("GET", "/api/status", 409)["error"], "会议不匹配")
        self.server.submit.side_effect = ValueError("阶段已变化")
        result = self.request("POST", "/api/stage/next", 409, self.target)
        self.assertEqual(result["error"], "阶段已变化")

    def test_all_supported_actions_forward_the_exact_target_and_payload(self):
        for action in ("close", "review", "reopen", "rename", "next", "summary", "questions", "context"):
            with self.subTest(action=action):
                payload = dict(self.target)
                if action in ("next", "rename"):
                    payload["title"] = "技术部署"
                if action == "context":
                    payload["info"] = "确认议程"
                result = self.request("POST", "/api/stage/" + action, 202, payload,
                                      {"Origin": "http://127.0.0.1:8765", "Sec-Fetch-Site": "same-origin"})
                self.server.submit.assert_called_once_with(action, payload)
                self.assertEqual(result, {"queued": True, "command_id": "command-1"})
                self.server.submit.reset_mock()


if __name__ == "__main__":
    unittest.main()
