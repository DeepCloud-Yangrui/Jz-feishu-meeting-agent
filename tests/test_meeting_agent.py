import unittest

from meeting_agent import (
    contains_bot_mention,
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


if __name__ == "__main__":
    unittest.main()
