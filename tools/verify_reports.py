"""Recompute every published aggregate from raw samples. No model or network access."""
import json
from collections import Counter
from pathlib import Path

from market import dataset, grade, paired
from evaluate import CASES, POLICIES, guard, summarize


def check(condition, message):
    if not condition:
        raise ValueError(message)


def verify():
    root = Path(__file__).resolve().parents[1] / "reports"
    report = json.loads((root / "run.json").read_text())
    check(report["rounds"] == 5, "Published sample size changed")
    samples = report["samples"]
    check(len(samples) == 400, "Expected 400 isolated samples")
    guard(samples)
    for policy in POLICIES:
        rows = [r for r in samples if r["policy"] == policy]
        check(Counter(r["case"] for r in rows) == Counter(CASES * report["rounds"]), policy)
        check(sorted(r["sample"] for r in rows) == list(range(100)), "Missing/duplicate sample")
        check(summarize(rows) == report["summary"][policy], f"Stale summary for {policy}")
    burst = report["shared_circuit_burst"]
    check([r["attempts"] for r in burst] == [3, 3] + [1] * 6, "Unexpected breaker result")
    for model in ("0.5b", "1.5b"):
        probe = json.loads((root / f"qwen-{model}.json").read_text())
        answers = probe["outputs"]
        check(len(probe["traces"]) == len(answers) == probe["completed"] == 12, model)
        check(len({(a["task"], a["stream"]) for a in answers}) == 12, model)
        for answer, trace in zip(answers, probe["traces"]):
            check(answer["exact"] == (answer["answer"].strip() == answer["expected"]), model)
            check(answer["stream"] == trace["streamed"] and trace["outcome"] == "recovered", model)
            check(trace["statuses"][-1] == 200 and answer["path"].endswith("fallback"), model)
        exact = sum(a["answer"].strip() == a["expected"] for a in answers)
        check(exact == probe["exact"], model)
        check(probe["qualityGate"] == ("pass" if exact == 12 else "hold"), model)
    data = dataset()
    market = json.loads((root / "market.json").read_text())
    check(market["dataset"] == data["id"] and market["gate"] == data["gate"], "Wrong gate")
    rows = market["observations"]
    check(market["summary"] == grade(rows, data), "Stale market summary")
    check(market["paired_replay"] == paired(rows, data), "Stale paired comparison")
    print("Verified 400 requests, 8 burst requests, 24 format probes and 72 classification runs.")


if __name__ == "__main__":
    verify()
