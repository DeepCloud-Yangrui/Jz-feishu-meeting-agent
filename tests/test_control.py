"""Exercise the actual HTTP parser and handlers without opening a socket."""
import json
import re
import shutil
import subprocess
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
        self.target = {"meeting_id": "meeting-1", "stage_id": "stage-2", "revision": 3}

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
        for label in ("结束本阶段", "阶段复盘", "进入下一阶段", "恢复本阶段", "复制简报", "发送复盘到会议", "确认发送"):
            self.assertIn(label, page.decode())
        self.server.read_status.assert_not_called()

    @unittest.skipUnless(shutil.which("node"), "Node.js is optional for offline browser logic tests")
    def test_console_confirmation_and_disconnect(self):
        """Run the shipped JS with an in-memory DOM and HTTP responses."""
        page = Path(__file__).resolve().parents[1].joinpath("control.html").read_text(encoding="utf-8")
        script = page.split("<script>", 1)[1].split("</script>", 1)[0]
        fixture = r"""
const assert = require('node:assert/strict');
const nodes = new Map();
class Element {
  set id(id) { nodes.set(id, this); }
  setAttribute() {}
  append() {}
  replaceChildren() {}
  showModal() { this.open = true; }
  close() { this.open = false; }
}
global.document = {
  createElement: () => new Element(),
  getElementById: id => nodes.get(id)
};
for (const id of process.argv.slice(1)) new Element().id = id;
global.setInterval = () => {};
global.location = {protocol:'http:'};
const current = {stage_id:'s', status:'REVIEWED', title:'技术评审', review:{overview:'已确认'},
                 send_preview:'确定交付\n待确认问题 <谁负责？>'};
const state = {meeting_id:'m', current_stage_id:'s', revision:1, mode:'llm',
               stages:[{stage_id:'old', status:'NEXT_STARTED', review:{overview:'已完成'}}, current]};
const posted = [];
let disconnected = false;
global.fetch = async (path, options) => {
  if (disconnected) throw new Error('offline');
  if (path === '/api/status') return {ok:true, json:async () => JSON.parse(JSON.stringify(state))};
  posted.push([path, JSON.parse(options.body)]);
  return {ok:true, json:async () => ({queued:true, command_id:'queued'})};
};
const tick = () => new Promise(resolve => setImmediate(resolve));
"""
        checks = r"""
(async () => {
  await tick();
  assert.equal($('send').disabled, false);
  $('send').onclick();
  assert.equal($('dialog').open, true);
  assert.equal($('preview').textContent, current.send_preview);
  $('cancel').onclick();
  assert.equal(posted.length, 0);
  const confirm = () => $('form').onsubmit({preventDefault(){}});
  $('send').onclick();
  state.revision++;
  await refresh();
  confirm();
  assert.equal(posted.length, 0);
  $('send').onclick();
  confirm();
  $('send').onclick();
  await tick();
  assert.deepEqual(posted, [['/api/stage/send',
    {meeting_id:'m', stage_id:'s', revision:2, text:current.send_preview}]]);
  assert.equal($('send').disabled, true);
  state.last_control_result = {command_id:'queued', ok:true};
  state.revision++;
  for (const status of ['SENT', 'UNKNOWN', 'SENDING']) {
    current.send_status = status;
    await refresh();
    assert.equal($('send').disabled, true);
  }
  current.send_status = 'FAILED';
  await refresh();
  assert.equal($('send').disabled, false);
  state.mode = 'observe';
  await refresh();
  assert.equal($('send').disabled, true);
  state.mode = 'llm';
  state.poller_running = false;
  await refresh();
  assert.equal($('send').disabled, true);
  state.poller_running = true;
  await refresh();
  selected = 'old'; render();
  assert.equal($('send').disabled, true);
  $('back').onclick();
  $('send').onclick();
  disconnected = true;
  await refresh();
  assert.equal($('confirm').disabled, true);
  assert.equal($('send').disabled, true);
  assert.equal($('connection').textContent, '未连接');
  confirm();
  assert.equal(posted.length, 1);
})().catch(error => {console.error(error); process.exitCode = 1;});
"""
        result = subprocess.run(["node", "-e", fixture + script + checks, *re.findall(r'id="(\w+)"', page)],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_status_includes_history_and_hides_raw_model_output(self):
        self.server.read_status.return_value = {
            "meeting_id": "meeting-1", "mode": "llm", "current_stage_id": "stage-2",
            "revision": 3, "meeting_context_info": "技术评审",
            "stages": [{"stage_id": "stage-1", "review": {
                "overview": "已确认", "raw_output": "private", "send_result": "private", "debug": "private"}},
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

    def test_status_includes_send_preview_and_pending_send(self):
        self.server.read_status.return_value = {
            "meeting_id": "meeting-1", "mode": "llm", "current_stage_id": "stage-2",
            "revision": 3, "send_job": {"command_id": "sending", "payload": "private"}, "poller_running": False,
            "stages": [{"stage_id": "stage-2", "title": "评审", "status": "REVIEWED",
                        "review": {"overview": "已确认", "questions": [{"question": "谁负责？"}]},
                        "send_id": "msg-1", "send_result": "private"}],
        }
        result = self.request("GET", "/api/status", 200)
        self.assertEqual(result["pending_command_id"], "sending")
        self.assertFalse(result["poller_running"])
        stage = result["stages"][0]
        self.assertIn("已确认", stage["send_preview"])
        self.assertIn("谁负责？", stage["send_preview"])
        self.assertEqual(stage["send_id"], "msg-1")
        self.assertNotIn("private", json.dumps(result))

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
                        {"stage_id": "s", "revision": 1}, dict(self.target, meeting_id=" "),
                        dict(self.target, meeting_id=123), dict(self.target, stage_id=1),
                        dict(self.target, stage_id=""), dict(self.target, revision=False),
                        dict(self.target, revision=-1), dict(self.target, revision="3"),
                        dict(self.target, revision=3.0), b"{", b"\xff", b"", b"[" * 3000):
            with self.subTest(payload=str(payload)[:48]):
                self.request("POST", "/api/stage/review", 400, payload)
        for extra in ({}, {"text": ""}, {"text": False}):
            self.request("POST", "/api/stage/send", 400, dict(self.target, **extra))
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

    def test_storage_error_does_not_leak_local_paths(self):
        self.server.read_status.side_effect = OSError("private path")
        self.server.submit.side_effect = OSError("private path")
        self.assertNotIn("private", self.request("GET", "/api/status", 503)["error"])
        self.assertNotIn("private", self.request("POST", "/api/stage/close", 503, self.target)["error"])

    def test_all_supported_actions_forward_the_exact_target_and_payload(self):
        for action in ("close", "review", "reopen", "rename", "next", "summary", "questions", "context", "send"):
            with self.subTest(action=action):
                payload = dict(self.target)
                if action in ("next", "rename"):
                    payload["title"] = "技术部署"
                if action == "context":
                    payload["info"] = "确认议程"
                if action == "send":
                    payload["text"] = "已确认\n谁负责？"
                result = self.request("POST", "/api/stage/" + action, 202, payload,
                                      {"Origin": "http://127.0.0.1:8765", "Sec-Fetch-Site": "same-origin"})
                self.server.submit.assert_called_once_with(action, payload)
                self.assertEqual(result, {"queued": True, "command_id": "command-1"})
                self.server.submit.reset_mock()


if __name__ == "__main__":
    unittest.main()
