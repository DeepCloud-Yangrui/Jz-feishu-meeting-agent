import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch

import meeting_agent
from stage_review import parse_review_output
from stages import transition, finish_review
from meeting_agent import (
    contains_bot_mention,
    initialize_state,
    append_stage_texts,
    process_once,
    load_state,
    text_calls_bot_name,
    render_context,
    estimate_tokens,
    summarize_event,
)


class MeetingAgentTests(unittest.TestCase):
    def test_detects_mention_by_identity(self):
        event = {"payload": {"mentions": [{"id": "bot-1", "name": "AI会议助理"}]}}
        self.assertTrue(contains_bot_mention(event, "bot-1", ["AI会议助理"]))

    def test_detects_name_trigger(self):
        self.assertTrue(text_calls_bot_name("AI会议助理，请关注库存缺口", ["AI会议助理"]))
        self.assertFalse(text_calls_bot_name("请关注库存缺口", ["AI会议助理"]))


    def test_keeps_all_text_items_in_one_event(self):
        event = {
            "event_id": "evt-1",
            "event_type": "speech",
            "payload": {
                "sentences": [
                    {"transcript": "第一段字幕"},
                    {"transcript": "第二段字幕"},
                ]
            },
        }
        summary = summarize_event(event)
        self.assertEqual(summary["texts"], ["第一段字幕", "第二段字幕"])
        self.assertEqual(summary["text"], "第一段字幕")

    def test_same_words_from_different_speakers(self):
        summary = summarize_event({"payload": {"sentences": [
            {"text": "是", "speaker": {"name": "甲"}, "event_time": 1600000001},
            {"text": "是", "speaker": "乙", "event_time": 1600000002},
        ]}})
        self.assertEqual(summary["texts"], ["是", "是"])
        self.assertEqual([s["speaker"] for s in summary["segments"]], ["甲", "乙"])
        self.assertEqual(summary["segments"][1]["event_time"], 1600000002)

    def test_context_contains_summary_and_all_unsummarized_text(self):
        state = {
            "context_summary": "已确认日均销售40件。",
            "meeting_context": ["库存300件。", "到货需要10天。"],
        }
        rendered = render_context(state)
        self.assertIn("已确认日均销售40件", rendered)
        self.assertIn("库存300件", rendered)
        self.assertIn("到货需要10天", rendered)
        self.assertGreater(estimate_tokens(rendered), 0)

    def test_migrates_legacy_context_into_first_stage(self):
        state = initialize_state({
            "meeting_id": "meeting-1",
            "meeting_context": ["库存300件"],
            "context_summary": "会议摘要",
        }, "meeting-1")
        self.assertEqual(len(state["stages"]), 1)
        stage = state["stages"][0]
        self.assertEqual(stage["status"], "ACTIVE")
        self.assertEqual(stage["working_context"], ["库存300件"])
        self.assertEqual(stage["context_summary"], "会议摘要")

    def test_closed_stage_keeps_later_text_pending(self):
        state = initialize_state({}, "meeting-1")
        stage = state["stages"][0]
        stage["status"] = "CLOSED"
        append_stage_texts(state, ["下一阶段内容"], source_event_id="event-1")
        self.assertEqual(stage["transcript"], [])
        self.assertEqual(state["pending_stage_texts"][0]["text"], "下一阶段内容")

    def test_stage_lifecycle_and_context_carryover(self):
        state = initialize_state({}, "meeting-1")
        append_stage_texts(state, ["需求讨论原文"])
        state["mode"] = "llm"

        def command(action, **payload):
            return transition(state, {"command_id": action, "action": action, "payload": payload,
                                      "meeting_id": "meeting-1", "stage_id": state["current_stage_id"],
                                      "revision": state["revision"]})

        command("close")
        self.assertEqual(state["stages"][0]["status"], "CLOSED")
        review = {
            "overview": "需求已经确认",
            "key_points": ["重点"],
            "decisions": ["采用方案 A"],
            "unresolved_items": ["确认排期"],
            "questions": [{"question": "谁负责排期"}],
            "action_items": [{"task": "确认排期", "owner": "项目经理", "deadline": "周五"}],
            "risks": [],
        }
        self.assertTrue(command("review"))
        finish_review(state, result=review)
        self.assertEqual(state["stages"][0]["status"], "REVIEWED")
        command("next", title="技术讨论")
        self.assertEqual(state["stages"][0]["status"], "NEXT_STARTED")
        next_stage = state["stages"][1]
        self.assertEqual(next_stage["status"], "ACTIVE")
        self.assertEqual(next_stage["title"], "技术讨论")
        self.assertIn("采用方案 A", next_stage["carryover_context"])
        self.assertNotIn("需求讨论原文", render_context(state))

    def test_review_output_accepts_markdown_fenced_json(self):
        parsed = parse_review_output('```json\n{"overview":"已确认","questions":[]}\n```')
        self.assertEqual(parsed["overview"], "已确认")
        self.assertEqual(parsed["questions"], [])

    def test_process_once_assigns_new_text_to_current_stage(self):
        event = {
            "event_id": "event-1",
            "event_type": "speech",
            "payload": {"transcript": "本阶段的发言"},
        }
        with tempfile.TemporaryDirectory() as directory:
            state_file = Path(directory) / "state.json"
            event_file = Path(directory) / "events.ndjson"
            with patch.object(meeting_agent, "STATE_FILE", state_file), \
                 patch.object(meeting_agent, "EVENT_LOG_FILE", event_file), \
                 patch.object(meeting_agent, "poll_events", return_value=([event], None, None)):
                process_once("meeting-1", "observe", 0, 600, [])
                state = load_state()
            self.assertEqual(state["stages"][0]["transcript"][0]["text"], "本阶段的发言")
            self.assertEqual(state["current_stage_id"], state["stages"][0]["stage_id"])


if __name__ == "__main__":
    unittest.main()
