"""Length lane and reviewer parse: the two walls run 49337602590 hit.

The plan arrived at the reviewer at about 17m40s against an 8-15 minute lane, and
the visual reviewer answered without a boolean, so that axis scored zero. Both are
fixed here without relaxing either gate.
"""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "long-videos"))

import multi_llm_pipeline as mlp  # noqa: E402
import reviewer_agents as reviewer  # noqa: E402


def scene(words):
    return {"narration": " ".join(["word"] * words), "keyword": "desk"}


def plan_of(chapters, scenes_per_chapter, words=40):
    return {"title": "T", "hook": "H",
            "chapters": [{"title": f"C{i}", "scenes": [scene(words) for _ in range(scenes_per_chapter)]}
                         for i in range(chapters)]}


class LengthLaneTests(unittest.TestCase):
    def test_estimate_uses_the_pacing_reviewers_rule(self):
        # 150 words a minute: 150 words is 60 seconds.
        self.assertAlmostEqual(mlp.estimate_plan_seconds(plan_of(1, 1, words=150)), 60.0, places=1)

    def test_a_plan_inside_the_lane_is_returned_untouched(self):
        plan = plan_of(4, 4, words=40)  # 640 words, about 4m16s
        out, before, after, dropped = mlp.cap_plan_to_target(plan)
        self.assertIs(out, plan)
        self.assertEqual(dropped, 0)
        self.assertEqual(before, after)

    def test_an_overlong_plan_is_capped_under_the_target(self):
        # The run's own shape: 8 chapters of 8 scenes at about 40 words each.
        plan = plan_of(8, 8, words=42)
        self.assertGreater(mlp.estimate_plan_seconds(plan), mlp.TARGET_MAX_SECONDS)
        out, before, after, dropped = mlp.cap_plan_to_target(plan)
        self.assertGreater(dropped, 0)
        self.assertLessEqual(after, mlp.TARGET_MAX_SECONDS)
        self.assertGreater(before, after)
        # the original plan is not mutated
        self.assertEqual(sum(len(c["scenes"]) for c in plan["chapters"]), 64)

    def test_capping_keeps_every_chapter_usable(self):
        out, _, after, _ = mlp.cap_plan_to_target(plan_of(6, 10, words=50))
        self.assertLessEqual(after, mlp.TARGET_MAX_SECONDS)
        for chapter in out["chapters"]:
            self.assertGreaterEqual(len(chapter["scenes"]), mlp.MIN_SCENES_PER_CHAPTER)

    def test_trimming_is_even_not_one_chapter_emptied(self):
        out, _, _, _ = mlp.cap_plan_to_target(plan_of(5, 12, words=45))
        counts = [len(c["scenes"]) for c in out["chapters"]]
        self.assertLessEqual(max(counts) - min(counts), 1)


class ReviewerRetryTests(unittest.TestCase):
    def test_a_prose_answer_costs_a_retry_not_an_axis(self):
        answers = [("I think this looks fine overall.", "groq-a"),
                   ('{"pass": true, "score": 8, "issues": [], "suggestions": []}', "groq-b")]
        with patch.object(reviewer, "_call_reviewer", side_effect=answers):
            data = reviewer._review_with_retry("prompt", 7)
        self.assertTrue(data["pass"])
        self.assertEqual(data["attempts"], 2)
        self.assertEqual(data["model"], "groq-b")

    def test_first_answer_good_costs_one_attempt(self):
        with patch.object(reviewer, "_call_reviewer",
                          return_value=('{"pass": false, "score": 3}', "groq-a")):
            data = reviewer._review_with_retry("prompt", 7)
        self.assertFalse(data["pass"])
        self.assertEqual(data["attempts"], 1)

    def test_unreadable_twice_says_so_rather_than_scoring_zero(self):
        with patch.object(reviewer, "_call_reviewer", return_value=("nope", "groq-a")):
            with self.assertRaises(ValueError) as caught:
                reviewer._review_with_retry("prompt", 7)
        self.assertIn("unreadable", str(caught.exception))

    def test_the_retry_prompt_asks_for_the_contract(self):
        seen = []

        def call(prompt, **kwargs):
            seen.append(prompt)
            if len(seen) == 1:
                return "prose", "groq-a"
            return '{"pass": true, "score": 9}', "groq-b"

        with patch.object(reviewer, "_call_reviewer", side_effect=call):
            reviewer._review_with_retry("base prompt", 7)
        self.assertEqual(seen[0], "base prompt")
        self.assertIn('"pass": true', seen[1])
        self.assertIn("JSON boolean", seen[1])


if __name__ == "__main__":
    unittest.main()
