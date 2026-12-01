"""Guard: a literal backslash-n typed where a line continuation belonged corrupted evidence
(commit hash got a trailing 'n') in the tamper sbatch. Flag any `\n` outside printf/python strings."""
import re
from pathlib import Path

SBATCH_DIR = Path(__file__).resolve().parents[1] / "docs" / "cluster" / "aider-pilot"
# Allowed: inside printf format strings or quoted python/json strings.
ALLOWED = re.compile(r"""printf\s+'[^']*\n|["'][^"']*\n[^"']*["']""")


def test_no_stray_literal_backslash_n_in_sbatch():
    offenders = []
    for path in sorted(SBATCH_DIR.glob("*.sbatch")):
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if "\n" in line and not ALLOWED.search(line):
                offenders.append(f"{path.name}:{number}")
    assert offenders == []


def test_tamper_sbatch_source_commit_line_is_continued():
    text = (SBATCH_DIR / "09_gate6_reward_tamper.sbatch").read_text(encoding="utf-8")
    continued = '--source-commit "$SOURCE_COMMIT" ' + chr(92) + chr(10)
    assert continued in text
