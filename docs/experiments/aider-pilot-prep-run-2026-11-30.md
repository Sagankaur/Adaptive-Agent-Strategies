# Aider fresh pilot: pre-pilot chain run log (2026-11-30)

**Result: the chain stopped at the first failure. Gate 7 job 5047868 failed on a code bug before any container work. Gate 6 and the lifecycle run were NOT submitted. No model was run. Nothing was committed, no committed code was edited on the cluster, nothing was deleted.** No performance claim.

## 1. Staged on the cluster (`/scratch/$USER/aider-pilot/fresh`, new)

| Item | Value |
|---|---|
| `source/` | clone of `https://github.com/Sagankaur/Adaptive-Agent-Strategies.git`, checked out at `ae78e982c8c24f64a007f181fb1bdb2f1c18d8c1`, `git status --porcelain` empty (detached HEAD) |
| `deps/polyglot` | `Aider-AI/polyglot-benchmark` at `7e0611e77b54e2dea774cdc0aa00cf9f7ed6144f` (cloned from GitHub on the login node; needed by `generate`) |
| `deps/harbor` | `harbor-framework/harbor` at `1e5c5c6db929a10a140d05e606882c671ae20729` (same reason) |
| `names.txt` | 34 directory names from `deps/polyglot/python/exercises/practice` (names only), sha256 `e46c2c6ca0780f6aecd184b4a92412edfb1a0efe111593ea58df3c702296c61a` |
| `evidence/gate7.json` | the failure evidence of job 5047868 (see 4) |
| `s0tmp/` | scratch JSON files used to compare S0 hashes (mine) |

Paths required by `06_pilot_chunk.sbatch`: model, server SIF, TASK_IMAGE, PATCH_FILE, BOOTSTRAP, venv python and harbor (0.23.0, Python 3.12.16), Harbor `singularity.py` in site-packages, wheelhouse, runtime-deps and the apptainer cache all exist. `/data` does not exist on the login node (the sbatch needs it on the compute node; not yet observed there). `module`/`apptainer` are not available on the login node (expected; the jobs load the module themselves).

## 2. Draw and generation

Command: `06_draw_sample.py --seed 20261130 --n 15 --attempted hangman,poker,rest-api,variable-length-quantity --lyric-exclude beer-song,food-chain,bottle-song --source-commit 7e0611e7...` (system Python 3.10.12; `proverb` kept per the 2026-11-30 addendum).

- Lifecycle task: `affine-cipher`. Pool size 26. Pool sha256 `8c686324ff2a36b71d10e9dbcfc530a47ecf191fe0fe12b9f817e5a806e2d2f3`.
- Sample (sorted): book-store, bowling, connect, dominoes, dot-dsl, forth, list-ops, paasio, phone-number, sgf-parsing, simple-linked-list, transpose, tree-building, two-bucket, zebra-puzzle.
- `draw.json` sha256 `ff4e687c523ed61a7a91897da6eafe46c07bac6c47baf5ee6a9770f9d2367ca6`.
- `06_run_pilot.py generate` (venv Python, `PYTHONPATH=source`) produced `tasks_no_oracle` with 16 tasks (lifecycle plus 15) and `generation-manifest.json`, sha256 `b58dd8abda30b088584e2307cb5907bca4cbced3e3004a888e715ce922e3e9d1`.
- Name scan of the task root: no `.oracle*`, `solution*`, `solve*`, `*example*` or `reference` entries. Only `tests/.meta/config.json` (16) and `tests/.meta/tests.toml` (12) exist under `.meta`, which are the generator's allow-listed safe files. Task content was not read.

## 3. Pins computed

| Pin | Value |
|---|---|
| source commit | `ae78e982c8c24f64a007f181fb1bdb2f1c18d8c1` |
| task SIF sha256 | `1188aca02532530596e5e2c4642244ebb1020469ef489fe60ed55a5ea8ec56d8` (equals the protocol's `1188aca0...ec56d8`) |
| UDS patch sha256 | `cc0aa94d13de99681d727b110e96e36ed246a8085a851f25a40d659f919fd48f` (equals protocol) |
| model sha256 | `27cd6c432c7672cb812a92f611cf3ba7bbc35928262bb1e1253ff4ee6ae35901` (equals sbatch constant) |
| server SIF sha256 | `dd8110164788b9deb354e06cb984214b2ef8b6b0598c2ef73dd0ab9828957d56` (equals sbatch constant) |
| S0 sha256 (sbatch method: `s0().to_json() + "\n"`) | `0baa253b86c23baa50feb6269eae89227df6adea0299638ad9e704cf40d6ecac` |
| system prompt sha256 | not computed; the notes say it comes from the lifecycle check (not reached) |

**Finding (S0 hash mismatch with the protocol text).** The protocol says S0 JSON sha256 is expected to be `f188aec0...48c273a`. The pushed commit produces `0baa253b...`. I reproduced both values from the older checkouts on scratch: `harbor-smoke/aas-source-639ba1d` gives `f188aec0...`, and `harbor-smoke/aas-source-8902548` and `aas-source-e094856` give `0baa253b...`. The only difference is `budget.max_steps` 40 -> 60 and `budget.max_tokens` 200000 -> 64000. The protocol's prose already says 60 steps and 64,000 tokens, so the pushed commit matches the prose and the quoted hash in protocol section 2.3 (and in `aider-six-task-pilot-2026-11-19.md`) is stale or belongs to a different S0. The sbatch takes S0 as `AAS_EXPECTED_S0_SHA256`, so this does not block, but the researcher must decide which S0 is meant and correct the protocol; I would pin `0baa253b...` (matches the stated budgets) and have it reviewed.

## 4. Gate 7 (job 5047868): FAILED

- Submitted: `AAS_NODE_PARTITION=gpu sbatch --partition=gpu 08_gate7_egress_uds.sbatch` with sample task `polyglot_python_book-store`, evidence out `fresh/evidence/gate7.json`. Ran on host `v100-f-02` for 11 s, exit 3. Apptainer `1.3.3+342-g42a8ae13e`, Harbor 0.23.0. Overlay patch applied cleanly.
- The sbatch's own pin checks (commit, clean tree, SIF hash, patch hash) passed. The producer wrote failure evidence: `checks = {"producer_completed": false}`, error `ValueError: task_not_in_generation_manifest`. Log line: `{"passed": false, "failed_checks": ["producer_completed"]}`, then `gate7_evidence_not_passed`.
- **Root cause (code bug, found by reading the source, not run elsewhere):** `docs/cluster/aider-pilot/aas_gate_env.py`, `check_task_in_manifest` (lines 122-137) strips the `polyglot_python_` prefix from the task directory name and then tests the bare id (`book-store`) against `manifest["generated_task_ids"]`. The real manifest, written by the generator and required by `06_run_pilot.check_manifest`, holds the full ids (`polyglot_python_book-store`). The offline test used a manifest with the bare id `foo`, so it never saw the mismatch. Both producers call this function (`07_gate6_isolation_probe.py:199`, `08_gate7_egress_uds_recheck.py:175`), so gate 6 would fail the same way. Because I stopped at the first failure, gate 6 was not run.
- **Exact fix needed (not applied; committed code may not be edited on the cluster):** in `check_task_in_manifest`, test `task_dir.name` (the full id) against `ids`, for example `if not isinstance(ids, list) or task_dir.name not in ids`, keep the `polyglot_python_` prefix check, and return `{"task_ids": [task_dir.name], ...}` only if downstream code expects full ids (check how `task_ids` is consumed in 07 and 08 before choosing bare or full). Change the unit test manifest (`tests/test_gate_probes.py`, about line 639) to use `["polyglot_python_foo"]`. Then push a new commit and restage; the pins (`AAS_EXPECTED_SOURCE_COMMIT`) change with it.

## 5. Other issues to settle before resubmitting

1. **Evidence out path:** `fresh/evidence/gate7.json` now exists (failure evidence), so a rerun needs a new `AAS_EVIDENCE_OUT`; the sbatch refuses an existing file. I did not delete it.
2. **Node type:** the gate 7 job landed on a V100 node because partition `gpu` is mixed and no `--gpus` was given. The protocol wants the recheck on the same node type as the pilot (L40S). The sbatch only compares the partition name. For gates 6 and 7 to be comparable submit them with `--gpus=l40s:1` (or `--nodelist` of an L40S node); the sbatch header says a GPU request is allowed. `sinfo` showed 4 L40S nodes in `mix` state (availability at run time is not guaranteed).
3. **Circularity for the lifecycle run (predicted from the scripts, not observed):** `06_pilot_chunk.sbatch` validates gate 6 evidence without `--allow-provisional`, and the validator reports `provisional_no_argv_comparison` unless `detail.argv_comparison` is present. The notes say the argv comparison must be attached from the lifecycle run's Harbor log (gate 8). So the lifecycle sbatch should exit 3 with `isolation_evidence_invalid` on provisional gate 6, and the argv it needs only exists after a trial has run. The notes do not prescribe a lifecycle-mode exception. A fix needs a reviewed change (for example `AAS_ALLOW_PROVISIONAL_GATE6=1`, honoured only when `AAS_LIFECYCLE=1`, passing `--allow-provisional` to the validator) or a model-free way to get the real Apptainer argv. I did not work around it.
4. `/data` and its free space (6 GiB minimum) are unverified on compute nodes; `/data` is absent on the login node.
5. Protocol hash text for S0 is stale (section 3).

## 6. Not observed (do not infer)

Gate 6 result, gate 7 container checks, whether Harbor skips the verifier after an agent exception, the token-count route, the rendered system prompt hash, the real Apptainer argv and its mount comparison, exception-name guesses, and any lifecycle behaviour: none of these were reached. No Slurm job other than 5047868 was submitted.
