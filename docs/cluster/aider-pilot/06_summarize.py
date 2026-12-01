"""Summarize sanitized pilot rows: counts, three denominator views, exact and Wilson 95% intervals.

Descriptive only. No p-values, no comparison, no single headline rate (protocol section 4).
Pure standard library (no scipy).
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from collections import Counter
from pathlib import Path
from typing import Any

CLASSES = ("PASS", "FAIL", "UNSCORED_HARNESS", "UNSCORED_PROVIDER", "UNSCORED_PROTOCOL", "UNSCORED_CONTEXT")
Z_975 = 1.959963984540054


def wilson_interval(k: int, n: int, z: float = Z_975) -> tuple[float, float]:
    if n <= 0 or not 0 <= k <= n:
        raise ValueError("need n > 0 and 0 <= k <= n")
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def _binom_sf_ge(k: int, n: int, p: float) -> float:
    """P(X >= k) for X ~ Binomial(n, p)."""
    return sum(math.comb(n, i) * p**i * (1 - p) ** (n - i) for i in range(k, n + 1))


def _binom_cdf_le(k: int, n: int, p: float) -> float:
    return sum(math.comb(n, i) * p**i * (1 - p) ** (n - i) for i in range(0, k + 1))


def clopper_pearson_interval(k: int, n: int, alpha: float = 0.05) -> tuple[float, float]:
    """Exact interval by bisection on the binomial tails (monotone in p)."""
    if n <= 0 or not 0 <= k <= n:
        raise ValueError("need n > 0 and 0 <= k <= n")

    def bisect(f: Any, increasing: bool) -> float:
        lo, hi = 0.0, 1.0
        for _ in range(200):
            mid = (lo + hi) / 2
            if (f(mid) < alpha / 2) == increasing:
                lo = mid
            else:
                hi = mid
        return (lo + hi) / 2

    # lower: smallest p with P(X >= k | p) >= alpha/2; P(X>=k) increases with p
    lower = 0.0 if k == 0 else bisect(lambda p: _binom_sf_ge(k, n, p), True)
    # upper: largest p with P(X <= k | p) >= alpha/2; P(X<=k) decreases with p
    upper = 1.0 if k == n else bisect(lambda p: _binom_cdf_le(k, n, p), False)
    return lower, upper


def _interval_block(k: int, n: int) -> dict[str, Any]:
    if n <= 0:
        return {"k": k, "n": n, "proportion": None, "wilson_95": None, "clopper_pearson_95": None}
    w, c = wilson_interval(k, n), clopper_pearson_interval(k, n)
    return {
        "k": k,
        "n": n,
        "proportion": round(k / n, 4),
        "wilson_95": [round(w[0], 4), round(w[1], 4)],
        "clopper_pearson_95": [round(c[0], 4), round(c[1], 4)],
    }


def check_completeness(rows: list[dict[str, Any]], planned_ids: list[str] | None, planned_n: int | None) -> None:
    """Refuse to summarize when the rows are not exactly the planned tasks (lists missing ids)."""
    if planned_ids is None and planned_n is None:
        raise ValueError("planned_ids or planned_n is required")
    if any(row.get("lifecycle") for row in rows):
        raise ValueError("lifecycle rows must never be summarized with scored rows")
    ids = [row["task_id"] for row in rows]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate task rows")
    if planned_ids is not None:
        missing = sorted(set(planned_ids) - set(ids))
        extra = sorted(set(ids) - set(planned_ids))
        if missing or extra:
            raise ValueError(f"rows do not match the plan: missing={missing} unexpected={extra}")
    if planned_n is not None and len(rows) != planned_n:
        raise ValueError(f"expected {planned_n} rows, found {len(rows)}")


def summarize(
    rows: list[dict[str, Any]], *, planned_ids: list[str] | None = None, planned_n: int | None = None,
    safety_excluded: list[str] | None = None,
) -> dict[str, Any]:
    """rows: one final row per attempted task; must equal the plan (see check_completeness)."""
    excluded = sorted(safety_excluded or [])
    expected_ids = sorted(set(planned_ids) - set(excluded)) if planned_ids is not None else None
    check_completeness(rows, expected_ids, planned_n if planned_ids is None else None)
    counts = Counter(row["class"] for row in rows)
    unknown = set(counts) - set(CLASSES)
    if unknown:
        raise ValueError(f"unknown classes: {sorted(unknown)}")
    attempted = len(rows)
    passes, fails = counts["PASS"], counts["FAIL"]
    unscored = attempted - passes - fails
    tokens = [sum(row.get("tokens", {}).values()) for row in rows]
    seconds = [row["wall_seconds"] for row in rows if row.get("wall_seconds") is not None]
    return {
        "planned_n": planned_n if planned_ids is None else len(expected_ids),
        "safety_excluded_after_draw": excluded,
        "attempted": attempted,
        "counts": {name: counts.get(name, 0) for name in CLASSES},
        "views": {
            "scored_only": _interval_block(passes, passes + fails),
            "lower_bound_pass_of_attempted": _interval_block(passes, attempted),
            "upper_bound_pass_plus_unscored_of_attempted": _interval_block(passes + unscored, attempted),
        },
        "nudges_total": sum(int(row.get("nudge_count", 0)) for row in rows),
        "tasks_with_nudges": sorted(row["task_id"] for row in rows if row.get("nudge_count", 0)),
        "tokens_total": sum(tokens),
        "tokens_median": statistics.median(tokens) if tokens else None,
        "wall_seconds_total": round(sum(seconds), 3),
        "wall_seconds_median": statistics.median(seconds) if seconds else None,
        "tripwire_flag_tasks": sorted(row["task_id"] for row in rows if row.get("tripwire_flags")),
        "needs_review": sorted(row["task_id"] for row in rows if row.get("needs_review")),
        "note": "descriptive counts only; intervals show uncertainty width; no significance claim",
    }


def load_rows(final_dir: Path) -> list[dict[str, Any]]:
    rows = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(final_dir.glob("*.json"))]
    return sorted(rows, key=lambda r: r.get("draw_index", 0))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--final-dir", type=Path, required=True, help="directory of final/<task>.json rows")
    parser.add_argument("--draw", type=Path, help="frozen draw JSON: planned ids = its sample")
    parser.add_argument("--planned-n", type=int)
    parser.add_argument("--safety-excluded", default="", help="comma-separated task ids (needs --draw)")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    if args.draw is None and args.planned_n is None:
        raise SystemExit("refused: give --draw or --planned-n")
    planned_ids = json.loads(args.draw.read_text(encoding="utf-8"))["sample"] if args.draw else None
    excluded = [x for x in args.safety_excluded.split(",") if x]
    if excluded and planned_ids is None:
        raise SystemExit("refused: --safety-excluded needs --draw")
    try:
        result = summarize(load_rows(args.final_dir), planned_ids=planned_ids, planned_n=args.planned_n,
                           safety_excluded=excluded)
    except ValueError as exc:
        raise SystemExit(f"refused: {exc}") from None
    text = json.dumps(result, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
