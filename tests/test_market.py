import unittest

from tools.market import VARIANTS, dataset, grade, paired


class MarketTests(unittest.TestCase):
    def setUp(self):
        self.data = dataset()
        self.rows = [
            {
                "id": case["id"],
                "variant": variant,
                "answer": case["expected"],
                "steps": [{"slot": "primary", "result": "ok"}],
                "http": 200,
            }
            for case in self.data["cases"]
            for variant in VARIANTS
        ]

    def test_gate_accepts_complete_exact_outputs(self):
        self.assertEqual(grade(self.rows, self.data)["guarded"]["gate"], "pass")

    def test_class_recall_cannot_hide_behind_overall_accuracy(self):
        for row in self.rows:
            if row["id"] in ("g1", "g2"):
                row["answer"] = "BUY"
        result = grade(self.rows, self.data)["small"]
        self.assertGreater(result["accuracy"], 0.9)
        self.assertEqual(result["reasons"], ["recall_GIVE"])
        self.assertEqual(result["wrong_valid"], 2)

    def test_invalid_output_and_matched_replay(self):
        self.rows[0]["answer"] = "BUY please"
        self.assertIn("format", grade(self.rows, self.data)["small"]["reasons"])
        replay = paired(self.rows, self.data)
        self.assertEqual(replay["correct"], 24)
        self.assertEqual(replay["routed"], ["b1"])

    def test_rejects_missing_or_duplicate_pairs(self):
        with self.assertRaises(ValueError):
            grade(self.rows[:-1] + [self.rows[0]], self.data)
