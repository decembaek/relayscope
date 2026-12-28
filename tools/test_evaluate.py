import json
import unittest

from evaluate import guard, is_complete, local_base, percentile, summarize


class EvaluatorTests(unittest.TestCase):
    def test_incomplete_stream_is_not_success(self):
        event = b'data: {"choices":[{"delta":{"content":"a"},"finish_reason":"stop"}]}\n\n'
        self.assertFalse(is_complete(200, event, True))
        self.assertFalse(is_complete(200, event + b'data: {"error":{}}\n\ndata: [DONE]\n\n', True))
        self.assertTrue(is_complete(200, event + b'data: [DONE]\n\n', True))

    def test_ignores_empty_completion(self):
        empty = {"choices": [{"message": {"content": "  "}}]}
        self.assertFalse(is_complete(200, json.dumps(empty).encode(), False))
        self.assertFalse(is_complete(503, b'bad', False))

    def test_nearest_rank_and_denominator(self):
        self.assertEqual(percentile(list(range(1, 21)), .95), 19)
        rows = [{"http": 200, "complete": flag, "wall_ms": ms, "attempts": 1, "slot": "primary"}
                for flag, ms in [(True, 6), (False, 200)]]
        summary = summarize(rows)
        self.assertEqual(summary["completion_pct"], 50)
        self.assertEqual(summary["p95_ms"], 200)
        self.assertEqual(summary["incomplete_http_200"], 1)

    def test_regressions_block_the_report(self):
        with self.assertRaises(RuntimeError):
            guard([{"policy": "resilient", "case": "denied", "complete": False, "attempts": 2}])

    def test_only_local_lab_is_eligible(self):
        for url in ("https://example.com", "http://localhost@example.com", "http://127.0.0.1/x"):
            with self.assertRaises(ValueError):
                local_base(url)
