"""Rebuild published metrics from observations, with no models or network access."""

import json
from pathlib import Path

from relayscope.config import load_config
from tools.evaluate import verify
from tools.evaluate_models import TASKS
from tools.market import dataset, grade, paired

ROOT = Path(__file__).resolve().parents[1] / "reports"


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def load(name):
    return json.loads((ROOT / name).read_text(encoding="utf-8"))


def verify_managed():
    local = load_config(ROOT.parent / "local.yaml").local_models()
    a, b = [m.name for m in local]
    for key, layers, devices in (
        ("auto", "auto", None),
        ("cpu", 0, None),
        ("device", "all", ["MTL0"]),
        ("replicas", 0, None),
    ):
        report = load(f"managed-{key}.json")
        rows = report["requests"]
        require(report["config"] == "local.yaml" and report["children_reaped"], "Unclean shutdown")
        require(report["environment"]["llama_cpp_build"] == "13368", "Unknown runtime")
        require(all(row["output_chars"] > 0 and row["latency_ms"] > 0 for row in rows), "No output")
        if key == "replicas":
            require(
                report["model"] == a
                and report["sha256"] == local[0].sha256
                and report["gpu_layers"] == 0
                and report["replicas"] == 2
                and report["restarts"] == [1, 0],
                "Replica setup or restart changed",
            )
            require(
                len(rows) == 4
                and all(r["model"] == r["route"] == a and r["path"] == "call" for r in rows)
                and {r["replica"] for r in rows[:2]} == {0, 1}
                and [r["replica"] for r in rows[2:]] == [1, 0]
                and [r["stream"] for r in rows] == [False, False, True, False],
                "Unexpected replica routing",
            )
            continue
        require(
            report["models"]
            == [
                {"name": m.name, "sha256": m.sha256, "gpu_layers": layers, "devices": devices}
                for m in local
            ],
            "Published weights or device changed",
        )
        require(report["primary_restarts"] == 1 and report["kill_to_ready_ms"] > 0, "No restart")
        require(
            [(r["route"], r["stream"], r["model"], r["path"]) for r in rows]
            == [
                (a, False, a, "call"),
                (b, True, b, "call"),
                ("chat", False, a, "call"),
                ("chat", True, b, "call,fallback"),
                ("chat", False, a, "call"),
            ],
            "Invalid managed failover sequence",
        )


def verify_reports():
    verify_managed()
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
        "24 model probes, 72 classification requests and 19 managed serving requests."
    )
