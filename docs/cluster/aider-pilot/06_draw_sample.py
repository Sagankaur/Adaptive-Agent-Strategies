"""Deterministic task draw for the fresh Aider Polyglot Python pilot.

Protocol: docs/experiments/aider-fresh-pilot-protocol-2026-11.md, section 2.1.

Pure function of its inputs: a sorted names file (directory names only, from Git tree
metadata), the source commit, SEED, N and the exclusion lists. Nothing is hard-coded:
SEED, N and every exclusion name come from the command line. No network, no task
content is read; only names are used.

Rule (recorded verbatim in the output):
  1. Remove the attempted IDs (each must be present in the names file).
  2. Remove the lyric/title-rule IDs (may be absent; absences are recorded).
  3. Lifecycle task = first name in sorted order of what remains; removed BEFORE the draw.
  4. Draw pool = remaining names, sorted.
  5. sample = sorted(random.Random(SEED).sample(pool, N)); tasks run in that sorted order.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
from pathlib import Path
from typing import Any

PLACEHOLDER = "[TO FREEZE]"
RULE_TEXT = (
    "1. Remove the attempted IDs (each must be in the names file). "
    "2. Remove the lyric/title-rule IDs (absent names are recorded, not an error). "
    "3. Lifecycle task = first name in sorted order of the remaining names; it is removed "
    "BEFORE the draw and never scored. "
    "4. Draw pool = remaining names, sorted ascending (Python str ordering). "
    "5. sample = sorted(random.Random(SEED).sample(pool, N)); tasks run in sorted order. "
    "Pool SHA-256 = sha256 of the pool names joined by LF with a trailing LF, UTF-8."
)


class DrawRefused(SystemExit):
    """Raised (as SystemExit) when an input is missing, a placeholder or invalid."""


def _refuse(message: str) -> DrawRefused:
    return DrawRefused(f"refused: {message}")


def parse_names(text: str) -> list[str]:
    names = [line.strip() for line in text.splitlines() if line.strip()]
    if not names:
        raise _refuse("names file is empty")
    if len(set(names)) != len(names):
        raise _refuse("names file has duplicates")
    if PLACEHOLDER in text:
        raise _refuse("names file contains a placeholder")
    return sorted(names)


def parse_list(value: str | None) -> list[str]:
    if value is None:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def pool_sha256(pool: list[str]) -> str:
    return hashlib.sha256(("\n".join(pool) + "\n").encode("utf-8")).hexdigest()


def _require_value(label: str, value: Any) -> str:
    if value is None or str(value).strip() == "":
        raise _refuse(f"{label} is missing")
    if PLACEHOLDER in str(value):
        raise _refuse(f"{label} is still a placeholder")
    return str(value).strip()


def draw(
    names: list[str],
    *,
    source_commit: str,
    seed: Any,
    n: Any,
    attempted: list[str],
    lyric: list[str],
) -> dict[str, Any]:
    seed_s = _require_value("seed", seed)
    n_s = _require_value("N", n)
    commit = _require_value("source commit", source_commit)
    try:
        seed_i = int(seed_s)
        n_i = int(n_s)
    except ValueError as exc:
        raise _refuse("seed and N must be integers") from exc
    if n_i < 1:
        raise _refuse("N must be positive")
    if any(PLACEHOLDER in item for item in attempted + lyric):
        raise _refuse("an exclusion list contains a placeholder")

    universe = sorted(names)
    missing_attempted = [a for a in attempted if a not in universe]
    if missing_attempted:
        raise _refuse(f"attempted IDs not in names file: {missing_attempted}")
    absent_lyric = [x for x in lyric if x not in universe]
    remaining = [x for x in universe if x not in set(attempted) | set(lyric)]
    if not remaining:
        raise _refuse("nothing remains after exclusions")
    lifecycle = remaining[0]
    pool = remaining[1:]
    if n_i > len(pool):
        raise _refuse(f"N={n_i} exceeds pool size {len(pool)}")
    sample = sorted(random.Random(seed_i).sample(pool, n_i))
    return {
        "source_commit": commit,
        "python_version": sys.version.split()[0],
        "python_version_full": sys.version,
        "seed": seed_i,
        "n": n_i,
        "names_total": len(universe),
        "attempted_excluded": sorted(attempted),
        "lyric_excluded_requested": sorted(lyric),
        "lyric_excluded_absent_from_names": sorted(absent_lyric),
        "lifecycle_task": lifecycle,
        "pool": pool,
        "pool_size": len(pool),
        "pool_sha256": pool_sha256(pool),
        "sample": sample,
        "rule": RULE_TEXT,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--names-file", type=Path, required=True)
    parser.add_argument("--source-commit")
    parser.add_argument("--seed")
    parser.add_argument("--n")
    parser.add_argument("--attempted", help="comma-separated attempted IDs")
    parser.add_argument("--lyric-exclude", help="comma-separated lyric/title-rule IDs")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    names = parse_names(args.names_file.read_text(encoding="utf-8"))
    result = draw(
        names,
        source_commit=args.source_commit,
        seed=args.seed,
        n=args.n,
        attempted=parse_list(args.attempted),
        lyric=parse_list(args.lyric_exclude),
    )
    text = json.dumps(result, indent=2, sort_keys=True) + "\n"
    if args.output:
        if args.output.exists():
            raise _refuse("output exists; refusing to overwrite a frozen draw")
        args.output.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
