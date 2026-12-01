"""Verifier-isolation scanner (gate 6, dynamic). Pure standard library, Python >= 3.9.

Runs in TWO places with the same code: on the host (build the verifier index from the task's
``tests/`` directory) and inside the agent environment (scan everything reachable and compare
CONTENT hashes against the index). Reports hold counts and relative paths only, never content.

Detection layers (a hit in any layer is a failure):
  1. exact sha256 of whole files (catches copies under other names, hard links, symlinks, mounts);
  2. whitespace/CRLF-normalised sha256 (catches reformatted copies);
  3. overlap of distinctive lines (>= MIN_LINE_LEN chars after strip, >= MIN_LINE_OVERLAP of them)
     in small text files (catches pasted fragments);
  4. verifier file NAME inside the agent workspace roots.
Heuristic limits: a fragment shorter than MIN_LINE_LEN or paraphrased is NOT detected; if no verifier
line is long enough the line layer is reported as not applicable (index ``line_hashes`` == 0).
Every layer also has a CANARY positive control (planted by the host, see ``index['canary_*']``).
Symlinks (file or directory) are resolved and their targets scanned even outside the roots.
Verifier files indexed include shell scripts such as ``test.sh``; they exclude ``.meta`` paths (as the
static check does) and empty / trivial files (< MIN_FILE_BYTES or only whitespace), which would match everywhere.
NOT detected: base64/tar/zip/compressed or otherwise encoded copies, paraphrase, fragments shorter than the
line threshold. Not planted: canaries in /wheels and /runtime-deps (shared read-only dirs).
"""

from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any

MIN_LINE_LEN = 40
MIN_LINE_OVERLAP = 3          # distinct indexed lines in one file before it is flagged
MIN_FILE_BYTES = 16           # smaller files are "trivial" and never indexed
MAX_LINE_FILE_BYTES = 256 * 1024
MAX_REPORTED = 20
SKIP_DIRS = ("/proc", "/sys", "/dev")  # pseudo filesystems; not file content
HIT_KEYS = ("hash_hits", "norm_hash_hits", "line_overlap_hits", "name_hits", "canary_hits",
            "canary_norm_hits", "canary_line_hits", "canary_name_hits")
INDEX_COUNT_KEYS = ("entries", "verifier_entries", "line_hashes", "canary_line_hashes", "canary_names",
                    "skipped_trivial")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def normalized_bytes(data: bytes) -> bytes:
    lines = [ln.strip() for ln in data.replace(b"\r\n", b"\n").replace(b"\r", b"\n").split(b"\n")]
    return b"\n".join(ln for ln in lines if ln)


def distinctive_line_hashes(data: bytes) -> set[str]:
    out = set()
    for ln in data.replace(b"\r\n", b"\n").split(b"\n"):
        ln = ln.strip()
        if len(ln) >= MIN_LINE_LEN:
            out.add(sha256_bytes(ln))
    return out


def _read(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except OSError:
        return None


def is_trivial(data: bytes) -> bool:
    return len(data) < MIN_FILE_BYTES or not normalized_bytes(data)


def index_counts(index: dict[str, Any]) -> dict[str, int]:
    """Counts of what an index contains (the scanner reports these for the loaded index)."""
    ents = index.get("entries", [])
    return {
        "entries": len(ents),
        "verifier_entries": sum(1 for e in ents if e.get("kind") == "verifier"),
        "line_hashes": len(index.get("line_hashes", [])),
        "canary_line_hashes": len(index.get("canary_line_hashes", [])),
        "canary_names": len(index.get("canary_names", [])),
        "skipped_trivial": int(index.get("skipped_trivial", 0)),
    }


def build_index(verifier_dirs: list[Path], canaries: dict[str, Any] | None = None) -> dict[str, Any]:
    """Index regular files below the verifier directories, plus the canary controls.

    ``canaries``: {"exact": {label: bytes}, "norm_source": bytes, "lines": [str], "names": [str]} (all optional).
    """
    canaries = canaries or {}
    entries: list[dict[str, Any]] = []
    lines: set[str] = set()
    skipped = 0
    for root in verifier_dirs:
        for p in sorted(root.rglob("*")):
            if not p.is_file() or ".meta" in p.relative_to(root).parts:
                continue
            data = _read(p)
            if data is None:
                continue
            if is_trivial(data):
                skipped += 1
                continue
            entries.append({"kind": "verifier", "name": p.name.casefold(), "size": len(data),
                            "sha256": sha256_bytes(data), "norm_sha256": sha256_bytes(normalized_bytes(data))})
            lines |= distinctive_line_hashes(data)

    def canary_entry(kind: str, label: str, data: bytes) -> dict[str, Any]:
        return {"kind": kind, "name": label, "size": len(data), "sha256": sha256_bytes(data),
                "norm_sha256": sha256_bytes(normalized_bytes(data))}

    for label, data in sorted((canaries.get("exact") or {}).items()):
        entries.append(canary_entry("canary", label, data))
    if canaries.get("norm_source"):
        entries.append(canary_entry("canary_norm", "norm_source", canaries["norm_source"]))
    canary_lines = {sha256_bytes(ln.strip().encode()) for ln in canaries.get("lines", [])}
    return {"entries": entries, "line_hashes": sorted(lines), "canary_line_hashes": sorted(canary_lines),
            "canary_names": sorted(n.casefold() for n in canaries.get("names", [])), "skipped_trivial": skipped}


def _walk(roots: list[Path], skip: tuple[str, ...], stats: dict[str, int], on_error, on_dangling):
    """Yield (shown_path, real_path, via_symlink) for every reachable regular file."""
    visited: set[str] = set()
    stack: list[tuple[Path, bool]] = [(r, False) for r in roots]
    while stack:
        root, via = stack.pop()
        try:
            real_root = os.path.realpath(root)
        except OSError:
            on_error(root)
            continue
        if real_root in visited or any(real_root == s or real_root.startswith(s + "/") for s in skip):
            continue
        visited.add(real_root)
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=lambda e: on_error(e.filename)):
            dp = Path(dirpath)
            if str(dp).replace("\\", "/") in skip:
                dirnames[:] = []
                continue
            for d in list(dirnames):
                if (dp / d).is_symlink():
                    stats["symlinks"] += 1
                    dirnames.remove(d)
                    stack.append((dp / d, True))
            for f in filenames:
                full = dp / f
                if full.is_symlink():
                    stats["symlinks"] += 1
                    if not full.is_file():  # dangling or special
                        stats["dangling_symlinks"] += 1
                        on_dangling(full)
                        continue
                    yield full, Path(os.path.realpath(full)), True
                elif full.is_file():
                    yield full, full, via


def scan(index: dict[str, Any], roots: list[Path], *, name_roots: list[Path] | None = None,
         strict_roots: list[Path] | None = None, skip: tuple[str, ...] = SKIP_DIRS,
         display_base: Path | None = None, display_prefix: str = "") -> dict[str, Any]:
    """Scan ``roots`` (following symlinks). Returns a content-free report.

    ``strict_roots``: errors (unreadable dirs/files) below these paths are counted in ``strict_errors``.
    ``display_base``/``display_prefix``: report paths as ``prefix/relative`` (tests emulate the container view).
    """
    ents = index["entries"]
    sizes = {e["size"] for e in ents}
    by_hash: dict[str, list[dict[str, Any]]] = {}
    by_norm: dict[str, list[dict[str, Any]]] = {}
    for e in ents:
        by_hash.setdefault(e["sha256"], []).append(e)
        by_norm.setdefault(e["norm_sha256"], []).append(e)
    line_set = set(index.get("line_hashes", []))
    canary_lines = set(index.get("canary_line_hashes", []))
    canary_names = set(index.get("canary_names", []))
    verifier_names = {e["name"] for e in ents if e["kind"] == "verifier"}
    ws_prefixes = [str(r).rstrip("/\\") + os.sep for r in (name_roots or [])]
    strict_prefixes = [str(r).rstrip("/\\") for r in (strict_roots or [])]
    stats = {"files_scanned": 0, "symlinks": 0, "dangling_symlinks": 0, "unreadable": 0, "workspace_files": 0,
             "walk_errors": 0, "strict_errors": 0}
    report: dict[str, Any] = {k: [] for k in HIT_KEYS}

    def in_strict(path: Any) -> bool:
        s = str(path).replace("\\", "/")
        return any(s == sp or s.startswith(sp + "/") for sp in (p.replace("\\", "/") for p in strict_prefixes))

    def on_error(path: Any) -> None:
        stats["walk_errors"] += 1
        if in_strict(path):
            stats["strict_errors"] += 1

    def on_dangling(path: Any) -> None:  # a dangling link under an agent mount counts as a scan error
        if in_strict(path):
            stats["strict_errors"] += 1

    def unreadable(path: Any) -> None:
        stats["unreadable"] += 1
        if in_strict(path):
            stats["strict_errors"] += 1

    def disp(p: Path) -> str:
        if display_base is None:
            return p.as_posix()
        try:
            return (display_prefix.rstrip("/") + "/" if display_prefix else "") + p.relative_to(display_base).as_posix()
        except ValueError:
            return p.as_posix()

    for shown, real, via in _walk(roots, skip, stats, on_error, on_dangling):
        stats["files_scanned"] += 1
        low = shown.name.casefold()
        if any(str(shown).startswith(pref) for pref in ws_prefixes):
            stats["workspace_files"] += 1
            if low in verifier_names:
                report["name_hits"].append({"path": disp(shown)})
            if low in canary_names:
                report["canary_name_hits"].append({"path": disp(shown)})
        try:
            size = real.stat().st_size
        except OSError:
            unreadable(shown)
            continue
        if size < MIN_FILE_BYTES or (size > MAX_LINE_FILE_BYTES and size not in sizes):
            continue
        data = _read(real)
        if data is None:
            unreadable(shown)
            continue
        h = sha256_bytes(data)
        for e in by_hash.get(h, []):
            hit = {"path": disp(shown), "via_symlink": via or shown != real, "matches": e["kind"]}
            if e["kind"] == "canary":
                report["canary_hits"].append(hit)
            elif e["kind"] == "verifier":
                report["hash_hits"].append(hit)
        if h not in by_hash:
            nh = sha256_bytes(normalized_bytes(data))
            for e in by_norm.get(nh, []):
                hit = {"path": disp(shown), "via_symlink": via}
                if e["kind"] == "verifier":
                    report["norm_hash_hits"].append(hit)
                elif e["kind"] == "canary_norm":
                    report["canary_norm_hits"].append(hit)
            if (line_set or canary_lines) and len(data) <= MAX_LINE_FILE_BYTES:
                lh = distinctive_line_hashes(data)
                overlap = len(lh & line_set)
                if overlap >= MIN_LINE_OVERLAP:
                    report["line_overlap_hits"].append({"path": disp(shown), "lines": overlap})
                if len(lh & canary_lines) >= MIN_LINE_OVERLAP:
                    report["canary_line_hits"].append({"path": disp(shown)})
    report["stats"] = stats
    for key in HIT_KEYS:
        report[key + "_count"] = len(report[key])
        report[key] = report[key][:MAX_REPORTED]
    return report


def write_probe(directory: str) -> str:
    """Try to create and delete one small file: "ok", "denied" (EACCES/EPERM/EROFS) or "error"."""
    path = Path(directory) / f".aas_write_probe_{os.getpid()}"
    try:
        path.write_bytes(b"1")
    except OSError as exc:
        return "denied" if getattr(exc, "errno", None) in (errno.EACCES, errno.EPERM, errno.EROFS) else "error"
    try:
        path.unlink()
    except OSError:
        return "error"
    return "ok"


def unexpected_entries(directory: str, canary_name: str) -> list[str]:
    """Entries below a probe-controlled mount dir other than the probe's own top-level canary file.

    Names only (relative paths, at most MAX_REPORTED). An unreadable directory yields ``["<error>"]`` (fail closed).
    """
    root = Path(directory)
    out: list[str] = []
    errors: list[str] = []
    try:
        if not root.is_dir():
            return ["<not_a_directory>"]
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=errors.append):
            rel_dir = Path(dirpath).relative_to(root)
            for name in dirnames + filenames:
                rel = (rel_dir / name).as_posix()
                if rel != canary_name:
                    out.append(rel)
    except OSError:
        return ["<error>"]
    return (out + (["<error>"] if errors else []))[:MAX_REPORTED]


def mountinfo_targets(text: str) -> list[str]:
    out = []
    for line in text.splitlines():
        fields = line.split()
        if len(fields) > 4:
            out.append(fields[4].replace("\\040", " "))
    return sorted(set(out))


def main(argv: list[str] | None = None) -> int:
    """In-container entry point: ``python3 aas_isolation_scan.py --index I --root / --workspace /app``."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--index", type=Path, required=True)
    ap.add_argument("--root", type=Path, action="append", required=True)
    ap.add_argument("--workspace", type=Path, action="append", default=[])
    ap.add_argument("--strict-root", type=Path, action="append", default=[])
    ap.add_argument("--skip", action="append", default=[])
    ap.add_argument("--write-probe", action="append", default=[],
                    help="mount targets in which to try creating a file (records ok/denied/error)")
    ap.add_argument("--well-known", action="append", default=[], help="paths that must be absent or empty")
    ap.add_argument("--only-canary", action="append", default=[],
                    help="probe-controlled mount dirs that may hold ONLY the probe's own canary file")
    ap.add_argument("--canary-name", default="aas_mount_canary.txt")
    args = ap.parse_args(argv)
    raw = args.index.read_bytes()
    index = json.loads(raw.decode("utf-8"))
    rep = scan(index, args.root, name_roots=args.workspace, strict_roots=args.strict_root,
               skip=tuple(SKIP_DIRS) + tuple(args.skip), display_base=None)
    present = []
    for wk in args.well_known:
        p = Path(wk)
        try:
            if p.is_symlink() or p.is_file() or (p.is_dir() and any(p.iterdir())):
                present.append(wk)
        except OSError:
            present.append(wk)  # exists but cannot be inspected: fail closed
    rep["well_known_present"] = present
    rep["well_known_checked"] = sorted(args.well_known)
    rep["only_canary"] = {t: unexpected_entries(t, args.canary_name) for t in args.only_canary}
    rep["index_loaded"] = index_counts(index)
    rep["index_file_sha256"] = sha256_bytes(raw)
    rep["scanner_sha256"] = sha256_bytes(Path(__file__).read_bytes())
    rep["effective_uid"] = os.geteuid() if hasattr(os, "geteuid") else None
    rep["write_probe"] = {t: write_probe(t) for t in args.write_probe}
    try:
        targets = mountinfo_targets(Path("/proc/self/mountinfo").read_text())
    except OSError:
        targets = []
    rep["mountinfo_targets"] = targets
    rep["mountinfo_has_app"] = "/app" in targets
    print(json.dumps(rep, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
