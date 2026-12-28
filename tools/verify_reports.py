"""Rebuild published metrics from observations, with no models or network access."""

import json
from pathlib import Path

from tools.evaluate import verify
from tools.evaluate_models import TASKS
from tools.market import dataset, grade, paired

ROOT = Path(__file__).resolve().parents[1] / "reports"


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def load(name):
    return json.loads((ROOT / name).read_text(encoding="utf-8"))


def verify_reports():
    policy = load("run.json")
    require(policy["rounds"] == 5, "Unexpected benchmark size")
    verify(policy)
    data = dataset()
    market = load("market.json")
    rows = market["observations"]
    require(
        market["dataset"] == data["id"] and market["gate"] == data["gate"], "Market inputs changed"
    )
    require(grade(rows, data) == market["summary"], "Stale market results")
    require(paired(rows, data) == market["paired_replay"], "Stale paired comparison")
    probes = [load("probe-small.json"), load("probe-large.json")]
    for report in probes:
        obs = report["outputs"]
        require(len(obs) == report["completed"] == 2 * len(TASKS), "Missing observation")
        require(report["inputs"] == len(TASKS), "Input count")
        expected = [(task, stream, answer) for task, _, answer in TASKS for stream in (False, True)]
        require(
            [(r["task"], r["stream"], r["expected"]) for r in obs] == expected,
            "Probe inputs changed",
        )
        for r in obs:
            require(r["path"][-1] == "fallback" and r["answer"].strip(), "Empty answer")
            require((r["answer"].strip() == r["expected"]) == r["exact"], "Invalid exact match")
        require(sum(r["exact"] for r in obs) == report["exact"], "Stale accuracy")
    recovery = load("process-recovery.json")["requests"]
    require(
        [r["path"] for r in recovery]
        == [
            "call",
            "call",
            "call,retry,fallback",
            "call,retry,fallback",
            "skip,fallback",
            "probe",
            "call",
        ],
        "Recovery sequence changed",
    )
    require(all(r["steps"][-1] == "ok" for r in recovery), "Incomplete recovery")
    require(
        [x["model"] for x in recovery] == [probes[i]["model"] for i in (0, 0, 1, 1, 1, 0, 0)],
        "Wrong model selected",
    )


if __name__ == "__main__":
    verify_reports()
    print(
        "Verified 400 HTTP requests, 8 burst requests, 7 process-recovery requests, "
        "24 model probes and 72 classification requests."
    )
