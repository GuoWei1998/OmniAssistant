"""Build reports from the experiment plan and the trial journal."""

import json
import sys
from collections import Counter
from pathlib import Path
from statistics import mean, median


def read_json(path: Path):
    return json.loads(path.read_text())


def write_json(path: Path, value) -> None:
    data = json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(data + "\n")
    tmp.replace(path)


def trial_rows(root: Path) -> list[dict]:
    rows = []
    with (root / "trials.jsonl").open("rb") as journal:
        for number, line in enumerate(journal, 1):
            try:
                rows.append(json.loads(line))
            except (ValueError, UnicodeDecodeError) as error:
                if line.endswith(b"\n"):
                    raise ValueError(f"Invalid trial record at {root}, line {number}") from error
                print(f"Incomplete last trial record at {root}, line {number}", file=sys.stderr)
    return rows


def metrics(rows: list[dict]) -> dict:
    stats = {}
    for key, aggregate in (
        ("steps", mean),
        ("input_tokens", mean),
        ("output_tokens", mean),
        ("run_ms", median),
    ):
        values = [row[key] for row in rows if row.get(key) is not None]
        stats[key] = {"value": aggregate(values) if values else None, "n": len(values)}
    return stats


def summarize(plan: dict, rows: list[dict]) -> dict:
    counts = Counter(r["verdict"] for r in rows)
    scorable = counts["pass"] + counts["fail"]
    per_case = {}
    any_pass = all_pass = eligible = 0
    for case in plan["cases"]:
        trials = [r for r in rows if r["case_id"] == case["id"]]
        wins = sum(r["verdict"] == "pass" for r in trials)
        per_case[case["id"]] = {
            "passed": wins,
            "attempted": len(trials),
            "metrics": metrics(trials),
        }
        if len(trials) == plan["repeat"] and all(r["verdict"] in {"pass", "fail"} for r in trials):
            any_pass += wins > 0
            all_pass += wins == len(trials)
            eligible += 1
    return {
        "planned": len(plan["cases"]) * plan["repeat"],
        "attempted": len(rows),
        "counts": {key: counts[key] for key in ("pass", "fail", "error", "cancelled")},
        "success_rate": counts["pass"] / len(rows) if rows else None,
        "scorable_pass_rate": counts["pass"] / scorable if scorable else None,
        "metrics": metrics(rows),
        "repeated_cases": {
            "k": plan["repeat"],
            "at_least_one_pass": any_pass,
            "all_pass": all_pass,
            "eligible": eligible,
            "excluded": len(per_case) - eligible,
        },
        "per_case": per_case,
    }


def report(plan: dict, rows: list[dict]) -> dict:
    groups = {}
    for category in sorted({c["category"] for c in plan["cases"]}):
        group_plan = plan | {"cases": [c for c in plan["cases"] if c["category"] == category]}
        groups[category] = summarize(group_plan, [r for r in rows if r["category"] == category])
    return {
        "experiment_id": plan["experiment_id"],
        "profile": plan["profile"],
        "by_category": groups,
        **summarize(plan, rows),
    }


def compare(baseline: Path, candidate: Path) -> dict:
    left, right = (read_json(p / "manifest.json") for p in (baseline, candidate))
    changes = {
        k: [left.get(k), right.get(k)]
        for k in (
            "suite",
            "suite_hash",
            "profile",
            "environment",
            "config",
            "provider",
            "prompt_hash",
            "runtime_hash",
            "repeat",
            "trial_timeout",
            "grader_timeout",
        )
        if left.get(k) != right.get(k)
    }
    result = {
        "changes": changes,
        "comparable": not ({"suite", "suite_hash", "profile", "environment"} & changes.keys()),
    }
    old, new = trial_rows(baseline), trial_rows(candidate)
    if not result["comparable"]:
        return result | {"baseline": report(left, old), "candidate": report(right, new)}

    def index(rows):
        return {(r["case_id"], r["case_version"], r["trial"]): r for r in rows}

    before, after = index(old), index(new)
    pairs = []
    for key in sorted(before.keys() | after.keys()):
        a, b = before.get(key, {}), after.get(key, {})
        statuses = [a.get("verdict"), b.get("verdict")]
        if None in statuses:
            outcome = "unpaired"
        elif "error" in statuses or "cancelled" in statuses:
            outcome = "unscorable"
        elif statuses == ["pass", "fail"]:
            outcome = "regression"
        elif statuses == ["fail", "pass"]:
            outcome = "improvement"
        else:
            outcome = "unchanged"
        deltas = {
            m: b[m] - a[m] if a.get(m) is not None and b.get(m) is not None else None
            for m in ("steps", "input_tokens", "output_tokens", "run_ms")
        }
        pairs.append(
            {
                "case_id": key[0],
                "version": key[1],
                "trial": key[2],
                "outcome": outcome,
                "verdicts": statuses,
                "runs": [a.get("run_id"), b.get("run_id")],
                "delta": deltas,
            }
        )
    return result | {"baseline": report(left, old), "candidate": report(right, new), "pairs": pairs}
