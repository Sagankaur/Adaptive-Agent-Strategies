"""Static (text-only) checks of 06_pilot_chunk.sbatch. Nothing is executed."""

from __future__ import annotations

from pathlib import Path

TEXT = (Path(__file__).resolve().parents[1] / "docs" / "cluster" / "aider-pilot" / "06_pilot_chunk.sbatch").read_bytes()


def test_lf_endings_and_time_limit():
    assert b"\r" not in TEXT
    assert b"#SBATCH --time=02:00:00" in TEXT


def test_context_and_comparisons_present():
    text = TEXT.decode()
    assert "-c 32768" in text and "-c 8192" not in text
    for needle in (
        "model_hash_mismatch", "server_hash_mismatch", "task_sif_hash_mismatch", "uds_patch_hash_mismatch",
        "generation_manifest_hash_mismatch", "s0_hash_mismatch", "source_commit_mismatch", "source_tree_dirty",
        "effective_context_mismatch", "vram-guard-failed", "prior_chunk_not_complete",
        "isolation_evidence_missing", "egress_evidence_missing",
    ):
        assert needle in text


def test_no_frozen_value_is_hard_coded():
    text = TEXT.decode()
    assert "AAS_MAX_OUTPUT_TOKENS:?" in text and "AAS_SEED_ROOT:?" in text
    assert "--max-output-tokens 4096" not in text and "20261119" not in text


def test_review_fix_checks_present_text_only():
    """Presence only: these do not prove the shell logic behaves (the sbatch is never executed here)."""
    text = TEXT.decode()
    for needle in (
        "isolation_evidence_invalid", "egress_evidence_invalid", "06_check_evidence.py", "draw_hash_mismatch",
        "input_verification_failed", "server_not_alive_after_ready", "props_model_mismatch", "gpu_type_mismatch",
        "AAS_EXPECTED_DRAW_SHA256:?", "AAS_EXPECTED_POOL_SHA256:?", "AAS_EXPECTED_SYSTEM_PROMPT_SHA256:?",
        "EXPECTED_HARBOR_COMMIT=1e5c5c6db929a10a140d05e606882c671ae20729", "AAS_LIFECYCLE_RESULTS_DIR:?",
    ):
        assert needle in text, needle
    assert "[ -s \"$AAS_ISOLATION_EVIDENCE\" ]" not in text and "[ -s \"$AAS_EGRESS_EVIDENCE\" ]" not in text


def test_no_default_gpu_type():
    text = TEXT.decode()
    assert not any(l.startswith("#SBATCH --gpu") for l in text.splitlines()) and "AAS_GPU_TYPE:?" in text
