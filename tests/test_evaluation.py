import pytest

from relayscope.demo import run_demo
from tools.evaluate import evaluate, percentile, verify
from tools.evaluate_models import stream_text
from tools.verify_reports import verify_reports


def test_review_published_results():
    verify_reports()


def test_sse_requires_done():
    with pytest.raises(ValueError):
        stream_text('data: {"choices":[{"delta":{"content":"partial"}}]}\n\n')


def test_nearest_rank():
    assert percentile(list(range(1, 21)), 95) == 19


async def test_embedded_demo_requires_no_credentials(capsys):
    await run_demo()
    output = capsys.readouterr().out
    assert output.count("call,retry,fallback") == 2 and output.count("skip,fallback") == 1


async def test_short_policy_replay_and_regression_detection():
    result = await evaluate(1, 4, 42)
    assert [s["complete"] for s in result["summary"].values()] == [10, 12, 17, 17]
    result["samples"][0]["complete"] = not result["samples"][0]["complete"]
    with pytest.raises(ValueError):
        verify(result)
