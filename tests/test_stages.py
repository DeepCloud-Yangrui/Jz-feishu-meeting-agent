"""Stage state transitions without files or external services."""
import unittest
from copy import deepcopy

import stages


class StageTests(unittest.TestCase):
    def setUp(self):
        self.state = stages.initialize_stage_state({"meeting_id": "m", "mode": "llm"})
        self.stage = stages.get_current_stage(self.state)
        self.review = {"overview": "采用甲方案", "questions": [{"question": "谁负责？"}]}

    def command(self, action, **payload):
        return dict(command_id="c" + str(self.state["revision"]), action=action,
                    meeting_id="m", stage_id=self.state["current_stage_id"],
                    revision=self.state["revision"], payload=payload)

    def act(self, action, **payload):
        return stages.transition(self.state, self.command(action, **payload))

    def reviewed(self):
        self.act("close")
        self.assertTrue(self.act("review"))
        stages.finish_review(self.state, result=self.review)

    def test_required_fingerprint_and_strict_types(self):
        before = deepcopy(self.state)
        for key in ("meeting_id", "stage_id", "revision"):
            command = self.command("close")
            del command[key]
            with self.assertRaises(ValueError):
                stages.transition(self.state, command)
        for override in ({"revision": False}, {"revision": 0.0}, {"revision": "0"},
                         {"meeting_id": "other"}, {"stage_id": "old"}, {"payload": []}):
            with self.assertRaises(ValueError):
                stages.transition(self.state, dict(self.command("close"), **override))
        self.assertEqual(self.state, before)

    def test_observe_by_default_and_no_observe_send(self):
        state = stages.initialize_stage_state({"meeting_id": "m", "recent_texts": ["旧发言"]})
        self.assertEqual(state["mode"], "observe")
        self.assertEqual(state["meeting_context"], ["旧发言"])
        self.reviewed()
        self.state["mode"] = "observe"
        for action in ("send", "summary", "questions"):
            with self.assertRaises(ValueError):
                self.act(action, text=stages.send_preview(self.stage))

    def test_late_timestamps_and_frozen_boundary(self):
        close = self.command("close")
        close["created_at"] = "2026-01-01T00:00:00+00:00"
        stages.transition(self.state, close)
        stages.append_stage_texts(self.state, ["迟到1"], event_time=1767225600000)
        stages.append_stage_texts(self.state, ["暂存"], event_time=1767225601000)
        self.act("review")
        stages.finish_review(self.state, result=self.review)
        self.act("next")
        stages.append_stage_texts(self.state, ["迟到2"], event_time="2025-12-31T23:59:59Z")
        stages.append_stage_texts(self.state, ["新发言"])
        self.assertEqual(self.stage["transcript"], [])
        self.assertEqual(self.state["meeting_context"], ["暂存", "新发言"])
        self.assertEqual([row["text"] for row in self.state["late_segments"]], ["迟到1", "迟到2"])

    def test_regeneration_failure_and_restart_preserve_review(self):
        stages.append_stage_texts(self.state, ["原文"])
        self.reviewed()
        self.assertTrue(self.act("summary"))
        stages.finish_review(self.state, error=ValueError("格式错误"))
        self.assertEqual(self.stage["review"], self.review)
        self.assertTrue(self.act("questions"))
        self.assertTrue(stages.recover_jobs(self.state))
        self.assertEqual(self.stage["status"], "REVIEWED")
        self.assertEqual(self.stage["review"], self.review)
        self.assertFalse(stages.recover_jobs(self.state))
        self.assertFalse(self.state["last_control_result"]["ok"])
        self.act("reopen")
        self.assertEqual(self.state["meeting_context"], ["原文"])
        self.assertIsNone(self.stage["review"])

    def test_legacy_reviewing_without_job(self):
        self.stage["status"] = "REVIEWING"
        self.assertTrue(stages.recover_jobs(self.state))
        self.assertEqual(self.stage["status"], "CLOSED")
        self.assertTrue(self.act("review"))

    def test_preview_includes_questions_and_bounds_text(self):
        self.assertEqual(stages.send_preview(self.stage), "")
        self.reviewed()
        preview = stages.send_preview(self.stage)
        self.assertIn("谁负责？", preview)
        self.assertIn("采用甲方案", preview)
        self.review["overview"] = "长" * 200
        preview = stages.send_preview(self.stage)
        self.assertEqual(len(preview), 180)
        self.assertTrue(preview.endswith("…"))
        with self.assertRaises(ValueError):
            self.act("send", text=preview + " ")
        self.assertTrue(self.act("send", text=preview))
        self.assertEqual(stages.send_status(self.stage), "SENDING")
        with self.assertRaises(ValueError):
            self.act("next")

    def test_retry_and_duplicate_even_after_regeneration(self):
        self.reviewed()
        preview = stages.send_preview(self.stage)
        self.act("send", text=preview)
        stages.finish_send(self.state, error=RuntimeError("失败"))
        self.assertEqual(stages.send_status(self.stage), "FAILED")
        self.assertTrue(self.stage["send_error"])
        self.act("send", text=preview)
        stages.finish_send(self.state, result={"data": {"action_id": "a1"}})
        self.assertEqual(stages.send_status(self.stage), "SENT")
        self.assertEqual(self.stage["send_id"], "a1")
        self.assertEqual([r["status"] for r in self.stage["send_history"]], ["FAILED", "SENT"])
        self.assertFalse(self.stage["send_error"])
        self.act("summary")
        stages.finish_review(self.state, result={"overview": "修订内容"})
        self.assertIsNone(stages.send_status(self.stage))
        self.assertIsNone(self.stage["send_id"])
        self.act("summary")
        stages.finish_review(self.state, result=self.review)
        self.assertEqual(self.stage["send_id"], "a1")
        with self.assertRaises(ValueError):
            self.act("send", text=preview)

    def test_send_interrupted_or_timeout_blocks_retry(self):
        self.reviewed()
        preview = stages.send_preview(self.stage)
        self.act("send", text=preview)
        self.assertTrue(stages.recover_jobs(self.state))
        self.assertFalse(stages.recover_jobs(self.state))
        self.assertIsNone(self.state["send_job"])
        self.assertEqual(stages.send_status(self.stage), "UNKNOWN")
        with self.assertRaises(ValueError):
            self.act("send", text=preview)
        self.act("questions")
        stages.finish_review(self.state, result={"overview": "修订内容"})
        self.act("send", text=stages.send_preview(self.stage))
        stages.finish_send(self.state, error=TimeoutError(), unknown=True)
        self.assertEqual(stages.send_status(self.stage), "UNKNOWN")

    def test_legacy_sent_review_migration(self):
        self.reviewed()
        self.review.update(sent_message="旧版简报", send_result={"data": {"message_id": "m1"}})
        self.stage.pop("send_history", None)
        stages.initialize_stage_state(self.state)
        stages.initialize_stage_state(self.state)
        self.assertEqual(stages.send_status(self.stage), "SENT")
        self.assertEqual(self.stage["send_id"], "m1")
        self.assertEqual(len(self.stage["send_history"]), 1)
        with self.assertRaises(ValueError):
            self.act("send", text=stages.send_preview(self.stage))

    def test_legacy_page_without_receipt_is_not_replayed(self):
        self.reviewed()
        self.stage.pop("send_history")
        self.state["last_control_result"] = dict(
            command_id="local", action="send", ok=True, result={"ok": True})
        stages.initialize_stage_state(self.state)
        self.assertEqual(stages.send_status(self.stage), "UNKNOWN")
        self.assertIsNone(self.stage["send_id"])
        with self.assertRaises(ValueError):
            self.act("send", text=stages.send_preview(self.stage))

    def test_missing_or_invalid_delivery_receipt(self):
        self.reviewed()
        preview = stages.send_preview(self.stage)
        for result in (None, {}, {"ok": True}, {"data": {"id": "unrelated"}},
                       {"data": {"message_id": " "}}, {"action_id": True}):
            with self.subTest(result=result):
                state = deepcopy(self.state)
                stages.transition(state, self.command("send", text=preview))
                stages.finish_send(state, result=result)
                stage = stages.get_current_stage(state)
                self.assertEqual(stages.send_status(stage), "UNKNOWN")
                self.assertIsNone(stage["send_id"])
                self.assertFalse(state["last_control_result"]["ok"])

    def test_explicit_failure_then_nested_receipt(self):
        self.reviewed()
        preview = stages.send_preview(self.stage)
        for result in ({"ok": False}, {"data": {"success": False}}, {"code": 1234}):
            self.act("send", text=preview)
            stages.finish_send(self.state, result=result)
            self.assertEqual(stages.send_status(self.stage), "FAILED")
            self.assertIsNone(self.stage["send_id"])
        self.act("send", text=preview)
        stages.finish_send(self.state, result={"data": {"message": {"id": "m2"}}})
        self.assertEqual(stages.send_status(self.stage), "SENT")
        self.assertEqual(self.stage["send_id"], "m2")


if __name__ == "__main__":
    unittest.main()
