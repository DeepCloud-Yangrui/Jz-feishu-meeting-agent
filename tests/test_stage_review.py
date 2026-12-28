import json
import unittest
from unittest.mock import Mock

from stage_review import ReviewError, generate_review, parse_review_output

VALID = '{"overview":"周三交付","questions":[]}'


class StageReviewTests(unittest.TestCase):
    def test_empty_stage_does_not_review_background(self):
        model = Mock()
        stage = {"transcript": [{"text": "  "}], "carryover_context": "上个议题"}
        review = generate_review(stage, model, 1000, "项目目标")
        model.assert_not_called()
        self.assertFalse(review["decisions"])
        self.assertFalse(review["questions"])
        self.assertIn("没有", review["overview"])

    def test_fenced_json_and_normalization(self):
        raw = {"overview": " 筹备 ", "questions": ["谁负责？"],
               "action_items": [{"task": "排期", "owner": None}]}
        parsed = parse_review_output("```json\n" + json.dumps(raw) + "\n```")
        self.assertEqual(parsed["overview"], "筹备")
        self.assertEqual(parsed["questions"][0]["question"], "谁负责？")
        self.assertEqual(parsed["action_items"], [{"task": "排期", "owner": "", "deadline": ""}])

    def test_reject_unusable_outputs_and_keep_raw(self):
        for raw in ("", "没有 JSON", "[]", "{}", '{"overview":"无问题"}',
                    '{"overview":"无问题","questions":[null]}',
                    '{"overview":"无问题","questions":"不是列表"}',
                    '{"overview":"无问题","questions":[],"action_items":[{"task":4}]}'):
            with self.subTest(raw=raw), self.assertRaises(ReviewError) as caught:
                parse_review_output(raw)
            self.assertEqual(caught.exception.raw_output, raw)

    def test_compressed_current_stage_and_bounded_background(self):
        stage = {"context_summary": "已确认报价", "working_context": ["交付改至周三"],
                 "transcript": [{"text": "曾经讨论过的原文"}], "carryover_context": "历史" * 10000}
        model = Mock(return_value=VALID)
        result = generate_review(stage, model, 600, "按期交付")
        model.assert_called_once()
        system, prompt = model.call_args.args
        self.assertLessEqual(len(system) + len(prompt), 1200)
        for text in ("已确认报价", "交付改至周三", "历史", "按期交付"):
            self.assertIn(text, prompt)
        self.assertNotIn("曾经讨论过的原文", prompt)
        self.assertTrue(result["generated_at"])
        self.assertTrue(result["prompt_version"])
        self.assertEqual(result["raw_output"], VALID)

    def test_compressed_only_stage_survives_retry_after_format_failure(self):
        stage = {"context_summary": "已确认报价", "working_context": []}
        model = Mock(side_effect=["NO_REPLY", VALID])
        with self.assertRaises(ReviewError) as error:
            generate_review(stage, model, 500)
        self.assertEqual(error.exception.raw_output, "NO_REPLY")
        self.assertEqual(generate_review(stage, model, 500)["overview"], "周三交付")
        self.assertEqual(model.call_args_list[0], model.call_args_list[1])
        self.assertIn("已确认报价", model.call_args.args[1])

    def test_regeneration_preserves_other_fields(self):
        stage = {"transcript": [{"text": "测试延期"}],
                 "review": {"overview": "旧总结", "questions": [{"question": "旧问题"}],
                            "decisions": ["原有决定"]}}
        model = Mock(return_value='{"overview":"新总结","questions":[]}')
        summary = generate_review(stage, model, 1000, part="summary")
        self.assertEqual(summary["overview"], "新总结")
        self.assertEqual(summary["questions"], stage["review"]["questions"])
        model.return_value = '{"questions":[{"question":"新问题"}]}'
        questions = generate_review(stage, model, 1000, part="questions")
        self.assertEqual(questions["overview"], "旧总结")
        self.assertEqual(questions["decisions"], ["原有决定"])
        self.assertEqual(questions["questions"][0]["question"], "新问题")
        self.assertIn("旧总结", model.call_args.args[1])
        self.assertEqual(stage["review"]["questions"][0]["question"], "旧问题")

    def test_long_transcript_reaches_model_in_order(self):
        source = "计划" * 1500 + "\n" + "附注" * 1500 + "末尾修订"
        chunks = []

        def model(system, prompt):
            self.assertLessEqual(len(system) + len(prompt), 1000)
            if "压缩" in system:
                chunks.append(prompt)
                return "保留修订"
            self.assertIn("保留修订", prompt)
            return VALID

        stage = {"transcript": [{"text": source}]}
        generate_review(stage, model, 500)
        self.assertEqual("".join(chunks), source)
        self.assertEqual(stage["transcript"][0]["text"], source)

    def test_compression_error_is_recoverable(self):
        stage = {"working_context": ["a" * 5000]}
        for model in (Mock(return_value=""), Mock(side_effect=lambda system, prompt: prompt)):
            with self.assertRaises(ReviewError):
                generate_review(stage, model, 500)
            self.assertEqual(stage["working_context"], ["a" * 5000])

    def test_small_budget_fails_before_any_request(self):
        model = Mock()
        with self.assertRaises(ReviewError):
            generate_review({"working_context": ["测试"]}, model, 2)
        model.assert_not_called()


if __name__ == "__main__":
    unittest.main()
