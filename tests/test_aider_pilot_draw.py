"""Offline tests for 06_draw_sample.py using a synthetic names fixture (no network)."""

from __future__ import annotations

import importlib.util
import json
import random
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[1] / "docs" / "cluster" / "aider-pilot" / "06_draw_sample.py"
_spec = importlib.util.spec_from_file_location("aas_draw_sample_06", _PATH)
draw_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(draw_mod)

# Synthetic fixture names (not the real task list).
FIXTURE = [f"task-{c}" for c in "abcdefghijklmnopqrstuvwxyz"] + ["song-x", "attempt-1", "attempt-2"]
COMMIT = "0" * 40


def _draw(**over):
    kwargs = dict(
        source_commit=COMMIT, seed="11", n="5", attempted=["attempt-1", "attempt-2"], lyric=["song-x", "absent-song"]
    )
    kwargs.update(over)
    return draw_mod.draw(sorted(FIXTURE), **kwargs)


def test_lifecycle_is_first_sorted_remaining_and_not_in_pool_or_sample():
    r = _draw()
    assert r["lifecycle_task"] == "task-a"
    assert "task-a" not in r["pool"] and "task-a" not in r["sample"]
    assert r["pool_size"] == 25
    assert not {"attempt-1", "attempt-2", "song-x"} & set(r["pool"])
    assert r["lyric_excluded_absent_from_names"] == ["absent-song"]


def test_deterministic_sorted_and_matches_rule():
    a, b = _draw(), _draw()
    assert a == b
    assert a["sample"] == sorted(a["sample"]) and len(a["sample"]) == 5
    assert a["sample"] == sorted(random.Random(11).sample(a["pool"], 5))
    assert a["pool_sha256"] == draw_mod.pool_sha256(a["pool"])
    assert a["python_version"] and "random.Random(SEED).sample" in a["rule"]


def test_input_order_does_not_matter():
    shuffled = list(FIXTURE)
    random.Random(3).shuffle(shuffled)
    assert draw_mod.draw(
        shuffled, source_commit=COMMIT, seed="11", n="5", attempted=["attempt-1", "attempt-2"], lyric=["song-x"]
    )["sample"] == _draw()["sample"]


def test_different_seed_differs():
    assert _draw(seed="12")["sample"] != _draw()["sample"]


@pytest.mark.parametrize(
    "over",
    [
        {"seed": None},
        {"seed": ""},
        {"n": None},
        {"seed": "[TO FREEZE]"},
        {"n": "[TO FREEZE]"},
        {"source_commit": "[TO FREEZE]"},
        {"seed": "abc"},
        {"n": "0"},
        {"n": "26"},  # exceeds pool of 25
        {"attempted": ["not-there"]},
    ],
)
def test_refuses_bad_inputs(over):
    with pytest.raises(SystemExit):
        _draw(**over)


def test_cli_refuses_missing_seed_and_writes_json(tmp_path):
    names = tmp_path / "names.txt"
    names.write_text("\n".join(FIXTURE) + "\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        draw_mod.main(["--names-file", str(names), "--source-commit", COMMIT, "--n", "5"])
    out = tmp_path / "draw.json"
    rc = draw_mod.main(
        [
            "--names-file", str(names), "--source-commit", COMMIT, "--seed", "7", "--n", "4",
            "--attempted", "attempt-1,attempt-2", "--lyric-exclude", "song-x", "--output", str(out),
        ]
    )
    assert rc == 0
    data = json.loads(out.read_text())
    assert len(data["sample"]) == 4 and data["seed"] == 7
    with pytest.raises(SystemExit):  # never overwrite a frozen draw
        draw_mod.main(
            ["--names-file", str(names), "--source-commit", COMMIT, "--seed", "7", "--n", "4",
             "--attempted", "attempt-1,attempt-2", "--output", str(out)]
        )
