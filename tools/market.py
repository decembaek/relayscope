"""Grade a paired Korean intent dataset and apply a service-specific offline release gate."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VARIANTS = ("small", "forced", "guarded")


def dataset() -> dict:
    return json.loads((ROOT / "evaluation/market-v1.json").read_text(encoding="utf-8"))


def grade(rows: list[dict], data: dict) -> dict:
    cases = {item["id"]: item["expected"] for item in data["cases"]}
    labels = data["labels"]
    if len(cases) != len(data["cases"]) or set(cases.values()) != set(labels):
        raise ValueError("Missing label or duplicate case id")
    expected_pairs = Counter((variant, key) for key in cases for variant in VARIANTS)
    if Counter((r["variant"], r["id"]) for r in rows) != expected_pairs:
        raise ValueError("The three variants must see every case exactly once")
    result = {}
    gate = data["gate"]
    for variant in VARIANTS:
        matrix = {label: dict.fromkeys([*labels, "invalid"], 0) for label in labels}
        backup_calls = 0
        recovered = 0
        for item in (r for r in rows if r["variant"] == variant):
            if (item["http"] == 200) != isinstance(item["answer"], str):
                raise ValueError("HTTP status and answer disagree")
            output = (item["answer"] or "").strip()
            prediction = output if output in labels else "invalid"
            actual = cases[item["id"]]
            matrix[actual][prediction] += 1
            steps = item["steps"]
            went_to_backup = steps[-1]["slot"] == "backup"
            if variant == "guarded" and went_to_backup and steps[0]["result"] != "invalid_label":
                raise ValueError("A transport error would confound the label experiment")
            backup_calls += went_to_backup
            recovered += went_to_backup and prediction == actual
        n = len(cases)
        valid = n - sum(row["invalid"] for row in matrix.values())
        correct = sum(matrix[label][label] for label in labels)
        recalls = {label: row[label] / sum(row.values()) for label, row in matrix.items()}
        reasons = []
        if gate["requireAllValid"] and valid != n:
            reasons.append("format")
        if correct / n < gate["minAccuracy"]:
            reasons.append("accuracy")
        reasons.extend("recall_" + k for k, v in recalls.items() if v < gate["minClassRecall"])
        result[variant] = {
            "n": n,
            "valid": valid,
            "correct": correct,
            "wrong_valid": valid - correct,
            "backup_calls": backup_calls,
            "correct_via_backup": recovered,
            "accuracy": round(correct / n, 4),
            "recall": {k: round(v, 4) for k, v in recalls.items()},
            "gate": "hold" if reasons else "pass",
            "reasons": reasons,
            "matrix": matrix,
        }
    return result


def paired(rows: list[dict], data: dict) -> dict:
    """Hold the two observed strings fixed. This models only the allowed-label check."""
    by_key = {(r["variant"], r["id"]): r["answer"] for r in rows}
    replays, changed, corrected = [], [], 0
    for case in data["cases"]:
        key = case["id"]
        small = (by_key["small", key] or "").strip()
        forced = (by_key["forced", key] or "").strip()
        pick = small if small in data["labels"] else forced
        if small not in data["labels"]:
            replays.append(key)
        if pick != (by_key["guarded", key] or "").strip():
            changed.append(key)
        corrected += pick == case["expected"]
    return {"routed": replays, "correct": corrected, "differs_from_rerun": changed}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=Path("local-reports/market.json"))
    parser.add_argument("--out", type=Path, default=Path("local-reports/graded.json"))
    parser.add_argument("--require-pass", choices=VARIANTS)
    args = parser.parse_args()
    data = dataset()
    raw = json.loads(args.input.read_text(encoding="utf-8"))
    rows = raw if isinstance(raw, list) else raw["observations"]
    summary = grade(rows, data)
    report = {
        "dataset": data["id"],
        "gate": data["gate"],
        "summary": summary,
        "paired_replay": paired(rows, data),
        "observations": rows,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    for name, entry in summary.items():
        print(name, {k: v for k, v in entry.items() if k != "matrix"})
    if args.require_pass and summary[args.require_pass]["gate"] != "pass":
        raise SystemExit(1)
