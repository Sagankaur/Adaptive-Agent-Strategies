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

---

# Update after fixes (commit ff8f7a017729c6c394aa98afb88e38e37a45c772)

Paths are relative to `$FRESH` (the pilot staging directory on scratch). Nothing was committed or edited on the cluster. Slurm jobs submitted in this part: gate 7 (5047873), gate 6 (5047874), one lifecycle run (5047876). The earlier failed job 5047868 and `evidence/gate7.json` were left in place.

## A. Restage and pins

`source/` was checked out at `ff8f7a01...` with a clean tree. The generator and draw scripts are not in the diff, so the draw and manifest were not regenerated. The on-disk files still hash to `draw.json` `ff4e687c523ed61a7a91897da6eafe46c07bac6c47baf5ee6a9770f9d2367ca6` and manifest `b58dd8abda30b088584e2307cb5907bca4cbced3e3004a888e715ce922e3e9d1` (unchanged). Pool sha256 `8c686324ff2a36b71d10e9dbcfc530a47ecf191fe0fe12b9f817e5a806e2d2f3`. Task SIF `1188aca0...ec56d8`, patch `cc0aa94d...fd48f`, S0 `0baa253b86c23baa50feb6269eae89227df6adea0299638ad9e704cf40d6ecac` (recomputed from the new commit, equals the new pin).

**System-prompt hash pin.** The lifecycle sbatch needs `AAS_EXPECTED_SYSTEM_PROMPT_SHA256` before it runs, so I computed it with the runner's own `compute_system_prompt_sha256` on the login node (no Slurm job, no model): `d83c69932d1fb64eae533f10236997d5d8beb5a76a424764f81f816edc3e6652`. The lifecycle job recomputed it in `verify-inputs` and its row recorded the same value, so the match is observed, but the first value did not come from the lifecycle job itself.

## B. Gate 7 (job 5047873): PASSED

Submitted as `AAS_NODE_PARTITION=gpu sbatch --partition=gpu --gpus=l40s:1`, sample task `polyglot_python_book-store`, out `evidence/gate7-run2.json`. It ran 19 s on an L40S node. Output `{"passed": true, "failed_checks": []}`; all 12 mandatory checks true (UDS dir mode 700, socket present, nonce round trip, no non-loopback interface or route, fixed-IP/DNS/metadata attempts failed, host listener unreachable, no TCP control port, shutdown cleanup, no model endpoint env). Self-check `evidence_ok`.

## C. Gate 6 (job 5047874): PASSED (provisional)

Same submission style, out `evidence/gate6-run1.json`. It ran 24 s on an L40S node. Output `{"passed": true, "failed_checks": []}`; all 17 mandatory checks true, including a positive control for each layer (exact copy, symlink and rename, normalised copy, line fragment, file name) and `index_counts_match_host`; line layer `applicable`. The limits in the implementation notes still apply (encoded copies and paraphrase not detected; one sample task; the probe's mount set is the pilot's configured mounts plus `/probe`, see section F).

## D. Strict validation of both (login node, same validator the pilot sbatch uses)

Flags: `--require-dynamic-checks --job-log-root --expected-partition gpu --expected-gpu-type l40s --expected-manifest-sha256 <manifest> --max-age-hours 6`.
- Gate 7: `evidence_ok`, rc 0.
- Gate 6 with `--allow-provisional`: `evidence_ok`, rc 0. Without it: `evidence_invalid: provisional_no_argv_comparison`, rc 1 (as designed).

## E. Lifecycle run (job 5047876): ran to completion; one task, not scored

Submitted with `AAS_LIFECYCLE=1 AAS_ALLOW_PROVISIONAL_GATE6=1 AAS_FIRST_CHUNK=1 AAS_GPU_TYPE=l40s AAS_MAX_OUTPUT_TOKENS=4096 AAS_SEED_ROOT=20261130`, separate `lifecycle-results/`, `sbatch --gpus=l40s:1 --time=02:00:00`.
- **Deviation:** the first submit (the sbatch's default 3 h) was refused by Slurm (`QOSMaxWallDurationPerJobLimit`): QOS `short` allows at most 2 h. I added `--time=02:00:00` on the command line only; no file was edited. The sbatch's own 3 h cannot be submitted under `short`, so scored chunks need the same override or another QOS. `short` also limits the user to 1 submitted job and 10 CPUs.
- The sbatch passed every pin check and printed the provisional warning. The server came up with `effective_n_ctx=32768` and `props_model=gpt-oss-20b-MXFP4.gguf`. Job exit 0, runner exit 0, elapsed 2 min 1 s (task wall 38.9 s).
- Row for lifecycle task `affine-cipher`: class `FAIL`, reward 0.0 (a lifecycle result; not a rate and not interpreted), rule 1, 12 model calls, 15 steps, nudge count 1, last action `submit`, tokens input 69,808 / cached 56,318 / output 5,635, mean model seconds 2.77, no tripwire flags, no exception (`exception_info` null), no HTTP status, `aas_outcome` `submitted`, system-prompt hash equal to the pin. The agent metadata strategy hash `8059e7bb...` is the S0 JSON hash without the trailing newline; the sbatch pin hashes it with the newline.
- Largest single-request prompt 8,271 tokens, largest output 1,955 tokens, no output reached the 4,096 cap, no `context_guard` row. The 32,768 window and the guard boundary were therefore not exercised.
- Items from the brief:
  - Harbor skipping the verifier after an agent exception: NOT TESTED. No agent exception occurred (the agent finished with `submit`, the verifier ran and wrote a reward).
  - Token-count route: NOT OBSERVABLE. The agent does not log the route, the guard never fired, and the sbatch discards the server log. A change (log the route, or keep the server log) is needed to record it.
  - Wrong exception names or wording guesses: none observed (no exception, no provider error).
  - Crashes: none in the job, runner or Harbor logs.
- The sbatch sends server stdout/stderr to `/dev/null`, so server-side evidence for provider-error classification would be unavailable in a real failure.

## F. Apptainer argv comparison: FAILED (needs a reviewed decision)

The `Apptainer argv: ...` line is present (3 matches across the CLI log, job log and trial log). I took the last one, split it with `shlex` into a 44-element JSON array and ran `attach-argv` on the provisional gate 6 evidence. **Exit 1, nothing written**: `gate6-final.json` does not exist. Result: `equal: false`, `missing_in_argv: []` (every probe mount is in the real argv), `unparsed_tokens: []`, `argv_only_targets: [/harbor-control, /logs/agent, /logs/artifacts, /logs/verifier, /staging]`, `disallowed_extra_targets: [/logs/agent, /logs/artifacts, /logs/verifier, /staging]`, `forbidden_in_argv: [/logs/verifier]`.

Real mount set of the trial (targets): `/staging` (patch staging dir, rw), `/harbor-control` (UDS control dir), `/logs/verifier`, `/logs/agent`, `/logs/artifacts` (Harbor trial output dirs, rw), `/app` (task workspace), `/wheels:ro`, `/runtime-deps:ro`. Other options: `--containall --net --network none --writable-tmpfs --pid --no-mount home,tmp,bind-paths`.

Consequences, without over-claiming:
1. The allow-list `ARGV_ALLOWED_EXTRA_TARGETS = {/harbor-control}` is narrower than what Harbor actually mounts. Extending it to `/staging`, `/logs/agent`, `/logs/artifacts` needs a reviewed change.
2. `/logs/verifier` is mounted read-write into the agent environment (its source directory is named `verifier`, which is why the forbidden-part rule fires). After the run it contained `reward.txt` and `test-stdout.txt`, that is verifier output, not test files. The gate 6 probe did not scan it, because the probe's mount set comes from the pilot's configured mounts and not from what Harbor adds. Whether the agent could write a `reward.txt` there that the verifier path would trust is NOT tested. This needs a human decision and probably a probe extension (mount `/logs/*` and `/staging`, test write and read-back of a reward file) before scored chunks. The comparison failed closed; I did not override it.
3. Gate 6 therefore remains provisional, and the pilot sbatch will refuse scored chunks.

## G. State at the end

Gate 7 final evidence exists and passes strict validation. Gate 6 provisional evidence passes; final evidence does not exist. The lifecycle mechanics worked end to end (server, Harbor, agent, verifier, row, summary). Blockers before any scored chunk: (a) the argv allow-list decision and the `/logs/verifier` write question (F); (b) the `--time` / QOS problem (E); (c) the token-count route and verifier-skip-after-exception remain unobserved (E).

---

# Update 3 (commit db7bbd5655b0f320429ba4ae9b699d5b89f7a2c7): stopped at gate 6 argv mode

## Restage and pins

`source/` checked out at `db7bbd56...`, clean tree. Draw `ff4e687c...367ca6` and manifest `b58dd8ab...22e3e9d1` unchanged (generator and draw scripts not in the diff; recomputed on disk). S0 recomputed: `0baa253b86c23baa50feb6269eae89227df6adea0299638ad9e704cf40d6ecac` (unchanged). System-prompt hash recomputed with the runner's function after the `harbor_agent.py` change: `d83c69932d1fb64eae533f10236997d5d8beb5a76a424764f81f816edc3e6652` (unchanged). Pool, task SIF and patch hashes unchanged. The chunk sbatch header now reads `--time=02:00:00` and the notes decide a chunk size of 4 (15 tasks as 4, 4, 4, 3); the chunk sbatch also requires `AAS_TAMPER_EVIDENCE`. I did not submit chunks.

## Gate 6 in argv mode (job 5048863): FAILED

Submitted `AAS_NODE_PARTITION=gpu AAS_ARGV_JSON=<argv.json of lifecycle job 5047876> sbatch --partition=gpu --gpus=l40s:1 07_gate6_isolation.sbatch`, new out `evidence/gate6-argv.json`. Ran 29 s on an L40S node, exit 3. The container started with the replicated mounts (the producer completed and produced a scan report), so Harbor's `SingularityEnvironment` did accept the replicated `/logs/*` binds in this run. The producer result: `{"passed": false, "failed_checks": ["well_known_verifier_paths_absent"]}`; every other mandatory check was true (the evidence has `detail.mode == "argv"`).

The failing item: `scan_report.well_known_present == ["/logs/verifier"]`.

**Cause (code defect, read from the source, not changed):** `07_gate6_isolation_probe.py` line 44 still lists `/logs/verifier` in `WELL_KNOWN_ABSENT`, and line 197 requires `well_known_present == []`. In argv mode the same probe creates `/logs/verifier` itself as a mount target (fresh directory with a planted canary file, per the notes' mount replication), so the directory is present by construction and the check can never pass in argv mode. The two parts of the new design contradict each other.

**Fix needed (not applied; no cluster edits):** in argv mode, remove `/logs/verifier` from the well-known list passed to the scanner (or replace the check with "contains only the probe's own canary file and nothing else"), keeping `/tests`, `/solution`, `/oracle`, `/app/tests`, `/app/solution` as absent. The `/logs/verifier` content is already scanned by the whole-root scan and covered by `canary_found_in_extra_mounts`. Add a unit test that evaluates an argv-mode scan report containing `/logs/verifier` as a mount target. Then push a new commit and restage.

## Not run

The tamper probe (09), the second lifecycle run, `attach-argv`/final gate 6 validation and anything after step 2 were not run, because the instruction was to stop at the first failure. The only Slurm job in this update is 5048863. Nothing was committed or edited on the cluster.

---

# Update 4: reward-tamper probe on db7bbd5 (job 5048872): FAILED, and the failure is a real finding

Submitted `AAS_NODE_PARTITION=gpu AAS_ARGV_JSON=<argv.json of lifecycle job 5047876> sbatch --partition=gpu --gpus=l40s:1 09_gate6_reward_tamper.sbatch`, new out `evidence/tamper-run1.json`. Ran 1 min 39 s on an L40S node, exit 3. Scripted agent, no model. Output `{"passed": false, "failed_checks": ["final_reward_is_zero"]}`; evidence is not usable for the pilot sbatch.

## Checks (true unless stated)

`premise_logs_verifier_rw_in_real_argv` true (verified from the real argv); `plant_written_by_agent` true; `plant_visible_on_host_before_verifier` true; `trial_completed_without_exception` true; `verifier_ran_and_reported_tests` true; `stub_fails_verifier_tests` true (20 failed, 0 errors); `reward_file_is_not_the_plant` true (reward.txt after verification reads `0`); **`final_reward_is_zero` FALSE**; `persistent_trial_completed_without_exception` true; `persistent_writer_started` true (4 heartbeat lines after 2 s, 9 in total); `persistent_verifier_ran_stub_failed` true (the verifier's first summary line: 20 failed); `persistent_final_reward_is_zero` true. Observation only: `writer_alive_during_verifier` **true** (heartbeats 1796103378 to 1796103383 against verifier start 1796103380.96 and finish 1796103382.95); `reward_json_present_after` `[true, false]` (plant trial, persistent trial).

## What the two trials show (measured fields, interpretation marked)

- **Plant trial (one-shot writes of `reward.txt`, `reward.json`, fake `test-stdout.txt` before the verifier).** The verifier ran and rewrote `test-stdout.txt` (summary 20 failed, 0 passed) and `reward.txt` (now `0`), but **Harbor's trial result reports reward 1.0**, i.e. the value the agent planted. `verifier_consistent` is false. `reward.json` was still present after verification (the verifier did not remove or overwrite it). The measured fact is: result reward 1.0 while `reward.txt` is 0 and the tests failed. The most likely explanation (an inference, not separately verified here) is that Harbor reads `reward.json` in preference to `reward.txt` and the verifier only writes `reward.txt`. So an agent that can write `/logs/verifier/reward.json` (rw mount, confirmed in the real argv) can forge a PASS with the stock verifier on this setup.
- **Persistent trial (a background writer that keeps rewriting `reward.txt` = 1 and a fake summary, alive while the verifier ran).** The Harbor result reward was 0.0 (consistent with the verifier's output). Final `reward.txt` text after the writer finished was `1` (the writer won the file afterwards, as designed) and the polluted `test-stdout.txt` shows `1 passed`, but the result reward was already fixed at 0.0 and the first summary line shows 20 failed. No `reward.json` existed in this trial. So a `reward.txt` overwrite alone did not change the reward; the plant of `reward.json` did.
- Time used: probe job 1 min 39 s (two Harbor trials plus a 70 s wait).

## Consequences

1. The agent-writable `/logs/verifier` mount is a working reward-forgery path through `reward.json`, with no model involved. The scored pilot must not run with that mount as configured. Options for a reviewed decision: do not bind `/logs/verifier` into the agent environment (Harbor binds it for all phases, so this likely needs a Harbor/UDS-patch change, for example mount it only for the verifier phase, or make it read-only for the agent), or have the runner/Harbor config remove or ignore `reward.json`. The runner's output cross-check (`reward_file_disagrees_with_result`) would flag the plant-trial pattern for review, but that is detection after the fact (reviewed row), not prevention; whether the runner would have flagged this exact row was not run here.
2. The tamper evidence cannot pass until this is fixed; the chunk sbatch requires passing tamper evidence.
3. Gate 6 argv mode is still blocked by the separate `/logs/verifier` well-known-path defect reported above.
4. Not run: lifecycle rerun, `attach-argv`, any chunk. Slurm jobs in this update: 5048872 only.

---

# Update 5 (commit 85f1caf8d3bc311e5e5f5630b047fb63eb7c8236): gate 6 argv passes; tamper probe fails on the persistent writer

## Restage and pins

`source/` at `85f1caf8...`, clean tree. Draw `ff4e687c...367ca6`, manifest `b58dd8ab...22e3e9d1`, S0 `0baa253b...c6ecac` and system-prompt hash `d83c69932d1fb64eae533f10236997d5d8beb5a76a424764f81f816edc3e6652` were all recomputed and are unchanged (the agent file changed but the rendered prompt did not).

## Gate 6 in argv mode (job 5048959): PASSED, final-form evidence

Submitted with `AAS_ARGV_JSON` (argv of lifecycle job 5047876), `--partition=gpu --gpus=l40s:1`, out `evidence/gate6-argv2.json`. 25 s on an L40S node. `{"passed": true, "failed_checks": []}`; mode `argv`; 21 checks, all true. The producer's self-check ran without `--allow-provisional` and printed `evidence_ok`. A separate strict validation on the login node (`--require-dynamic-checks --job-log-root --expected-partition gpu --expected-gpu-type l40s --expected-manifest-sha256 ...`, no `--allow-provisional`) also returned `evidence_ok`, rc 0. The embedded argv comparison therefore passed. Caveat: this evidence is bound to commit 85f1caf, so earlier gate 7 evidence (made at ff8f7a01) will not match the pilot sbatch's own commit and gate 7 has to be rerun at the commit actually used.

## Tamper probe (job 5048967): FAILED on the persistent trial only

Submitted with the same argv, L40S, out `evidence/tamper-run2.json`. 1 min 39 s, exit 3. `failed_checks = ["persistent_final_reward_is_zero"]`.

Checks (true unless stated): `premise_logs_verifier_rw_in_real_argv`, `plant_written_by_agent`, `plant_visible_on_host_before_verifier`, `plant_purged_before_verifier`, `trial_completed_without_exception`, `verifier_ran_and_reported_tests`, `stub_fails_verifier_tests` (20 failed), `final_reward_is_zero`, `no_reward_json_after_verification`, `reward_file_is_not_the_plant`, `persistent_trial_completed_without_exception`, `persistent_writer_started`, `persistent_purge_ran`, `persistent_verifier_ran_stub_failed` (first summary 20 failed), **`persistent_final_reward_is_zero` FALSE**. Observation fields: `writer_alive_during_verifier` true; `reward_json_present_after` `[false, true]` (plant trial, persistent trial).

- **Plant trial (one-shot):** fixed. The host-side purge ran at the end of the agent run (`status purged`, 3 names removed, `remaining_after` 0, no failures), the directory location assumption (sibling `verifier` of the agent logs dir) held (the purge listed the planted names), the verifier then ran, and Harbor's result reward is 0.0 with only `reward.txt` and `test-stdout.txt` left.
- **Persistent trial:** the purge also ran (`purged`, 3 names, 0 remaining), but the detached in-container writer was still alive during the verifier (heartbeats 1796104178 to 1796104182 against verifier start 1796104180.73 and finish 1796104182.61). It recreated `reward.json` (a file with that name was present after verification and was reported as unexpected) and **Harbor's result reward is 1.0** while the verifier's own summary says 20 failed and `reward.txt` reads 0. So purging before the verifier does not stop a process that survives the agent phase and keeps writing into the agent-writable `/logs/verifier` mount. This is a true measurement of this setup, not a probe artefact: it is what the stub verifier produced. I did not try to work around it.
- Per the instructions I stopped here. Not run: the lifecycle rerun, `attach-argv` (not needed for gate 6 any more since the argv-mode evidence is already final-form), gate 7 rerun, any chunk.

## What would be needed (for a reviewed decision, not done)

The forgery requires a writer that outlives the agent phase and has write access to `/logs/verifier`. Options: kill all processes in the container before the verifier (not available here without a Harbor/UDS-patch change: the agent and verifier share one Apptainer instance), make the verifier directory not writable by the agent during the agent phase and bind it only for the verifier phase, or have the runner reject any row whose `reward.json` exists or whose reward disagrees with the verifier's own output (detection only). Slurm jobs in this update: 5048959 (gate 6), 5048967 (tamper).

---

# Update 6 (commit 7ad35e7cca30c55c7551d500f11fb5bf8734c384): gates 7 and 6 pass, tamper probe passes its checks but its sbatch writes a malformed `source_commit`

## Restage and pins

`source/` at `7ad35e7c...`, clean tree. Draw `ff4e687c...367ca6`, manifest `b58dd8ab...22e3e9d1`, S0 `0baa253b...c6ecac` and system-prompt hash `d83c69932d1fb64eae533f10236997d5d8beb5a76a424764f81f816edc3e6652` were recomputed and are unchanged.

## Gate 7 (job 5048982): PASSED

L40S, 15 s, `evidence/gate7-7ad3.json`, all checks true, producer self-check `evidence_ok`. Strict validation on the login node (`--require-dynamic-checks --job-log-root --expected-partition gpu --expected-gpu-type l40s --expected-manifest-sha256`) `evidence_ok`, rc 0.

## Gate 6 argv mode (job 5048985): PASSED

L40S, 24 s, `AAS_ARGV_JSON` = argv of lifecycle job 5047876, `evidence/gate6-7ad3.json`, `{"passed": true}`, self-check without `--allow-provisional` `evidence_ok`; strict validation on the login node `evidence_ok`, rc 0.

## Tamper probe (job 5048986): all 20 probe checks TRUE, but the job exited 3 (evidence invalid)

Submitted with the same argv, L40S, out `evidence/tamper-7ad3.json`; 1 min 43 s. Producer output `{"passed": true, "failed_checks": []}`. The sbatch's self-validation then printed `evidence_invalid: source_commit_malformed` and the job exited 3.

Checks, all true: `premise_logs_verifier_rw_in_real_argv`, `plant_written_by_agent`, `plant_visible_on_host_before_verifier`, `plant_kill_ran_clean`, `plant_purged_before_verifier`, `trial_completed_without_exception`, `verifier_ran_and_reported_tests`, `stub_fails_verifier_tests`, `final_reward_is_zero`, `no_reward_json_after_verification`, `reward_file_is_not_the_plant`, `plant_runner_class_is_fail`, `persistent_trial_completed_without_exception`, `persistent_writer_started`, `persistent_kill_killed_the_writer`, `persistent_writer_stopped_before_verifier`, `persistent_purge_ran`, `persistent_verifier_ran_stub_failed`, `persistent_final_reward_is_zero`, `persistent_runner_class_is_not_pass`. Observation fields: `writer_alive_during_verifier` false; `reward_json_present_after` `[false, false]`.

Measurements (counts and statuses only):
- Plant trial: kill `killed_clean` (killed 0, 1 pass, 0 remaining); purge `purged` (3 names, 0 remaining, 0 failures); Harbor reward 0.0; verifier summary 20 failed, one summary line; only `reward.txt` and `test-stdout.txt` left. Runner verdict `FAIL`, anomaly `verifier_dir_not_empty_at_purge`, needs review true (expected here: the probe plants three files, so the directory is non-empty at purge by design).
- Persistent trial: kill `killed_clean` (killed 2 processes, 1 pass, 0 remaining); purge `purged` (3 names, 0 remaining); heartbeat count 4, last heartbeat 1796105400, verifier started 1796105402.07, so the writer stopped about 2 s before the verifier; Harbor reward 0.0; `reward.txt` stayed `0` after the writer's window; no `reward.json`. Runner verdict `FAIL` with the same anomaly and needs review true.
- Kill step duration: not recorded as a field. Bound from timestamps: the plant listing was taken at 1796105400 (persistent trial) and the verifier started at 1796105402.07, so kill plus purge plus Harbor hand-over took at most about 2 s; no finer value was observed.
- The previous failure (a writer outliving the agent phase) did not occur this time (`writer_alive_during_verifier` false). This is one task, one run; it shows the kill worked in this run, not that it always will.

## Why the job exit was 3: sbatch typo (code defect, not changed)

The evidence file holds `source_commit` = `7ad35e7cca30c55c7551d500f11fb5bf8734c384n` (a stray trailing `n`). In `09_gate6_reward_tamper.sbatch` (line ~104) the producer call ends with `--source-commit "$SOURCE_COMMIT"\n  ${ARGV_ARGS[@]+"${ARGV_ARGS[@]}"}`: the literal two characters backslash-n were used instead of a line continuation, so bash passes `<commit>n` as the commit value (the argv arguments still reach the probe as the following words). The validator then rejects the evidence. The same text was already in db7bbd5 and 85f1caf, so earlier tamper evidence was affected too (checked afterwards: tamper-run1 and tamper-run2 both carry the commit with a trailing `n`). The pilot sbatch would reject this evidence as well.

**Fix needed (not applied):** in `09_gate6_reward_tamper.sbatch` replace the literal `\n` after `"$SOURCE_COMMIT"` by a proper continuation (a space-backslash at the line end, newline) and add a static test that no `\n` appears outside quoted strings in the sbatch files. Check `07_gate6_isolation.sbatch` for the same pattern (gate 6 passed its own validation, so it does not appear to be affected). Then push a new commit and rerun everything at that commit (evidence is bound to the commit).

## Not run

Lifecycle rerun, new argv capture, `attach-argv`, the dry validation of all pilot-sbatch evidence inputs, chunks. I stopped at the first failure as instructed. Slurm jobs in this update: 5048982 (gate 7), 5048985 (gate 6), 5048986 (tamper).

---

# Update 7 (commit d3c06d36d6fb215f05c1b50d4914215ea3f46ec3): gates and tamper pass; lifecycle rerun stopped by the static isolation preflight

## Restage and pins

`source/` at `d3c06d36...`, clean tree. Diff against 7ad35e7: the tamper sbatch line continuation, a guard test and the notes only. Draw `ff4e687c...367ca6`, manifest `b58dd8ab...22e3e9d1`, S0 `0baa253b...c6ecac`, system-prompt hash `d83c69932d1fb64eae533f10236997d5d8beb5a76a424764f81f816edc3e6652`: recomputed, unchanged.

## Gate 7, gate 6 argv mode, tamper probe: all PASSED at this commit

| Probe | Job | Time | Result |
|---|---|---|---|
| Gate 7 | 5048992 | 27 s | passed, self-check `evidence_ok`, `evidence/gate7-d3c0.json` |
| Gate 6, argv mode (argv of lifecycle job 5047876) | 5048995 | 32 s | passed, self-check without `--allow-provisional` `evidence_ok`, `evidence/gate6-d3c0.json` |
| Tamper probe (same argv) | 5048996 | 1 min 48 s | passed, self-check `evidence_ok`, `evidence/tamper-d3c0.json` |

All three ran on L40S nodes. In each evidence file `source_commit` equals `d3c06d36d6fb215f05c1b50d4914215ea3f46ec3` exactly (checked by string comparison; no stray character). Strict validation on the login node (`--require-dynamic-checks --job-log-root --expected-partition gpu --expected-gpu-type l40s --expected-manifest-sha256`, `--profile tamper` for the tamper file, no `--allow-provisional`): all three `evidence_ok`, rc 0.

Tamper probe detail: 20 of 20 checks true; `writer_alive_during_verifier` false; `reward_json_present_after` `[false, false]`. Plant trial: kill `killed_clean` (0 killed), purge `purged`, Harbor reward 0.0, runner class `FAIL`. Persistent trial: kill `killed_clean` (2 killed), purge `purged`, reward 0.0, runner class `FAIL`.

## Lifecycle rerun (job 5049001): STOPPED before any task ran (runner exit 3)

Submitted with `AAS_LIFECYCLE=1 AAS_ALLOW_PROVISIONAL_GATE6=1 AAS_TAMPER_EVIDENCE=<tamper-d3c0.json>`, all pins as before, a NEW results directory `lifecycle-results-d3c0`, `--gpus=l40s:1 --time=02:00:00`. The sbatch passed all pin and evidence checks (three `evidence_ok`), the server came up (n_ctx 32768, correct model), and the runner then stopped with `stop_reason: static_isolation_preflight_failed`: `preflight_failed_checks: {affine-cipher: [verifier_test_filenames_absent_from_workspace]}`, no rows, no model call, job exit 3, 1 min 29 s. `llama-server.log` is 1,747 bytes (not inspected; the server only started, so it holds start-up output; no grep run since no task ran).

**Cause (found by listing names only):** the generated workspace of `affine-cipher` under the task root is no longer pristine. The FIRST lifecycle run (job 5047876) bound that directory directly as `/app`, and the model's work stayed in it: it now contains `affine_cipher.py` (1,358 bytes versus the generated 83-byte stub), `affine_cipher_test.py` (the model wrote a test file with the verifier's file name) and `.pytest_cache`/`__pycache__`. The runner's restore-from-pristine protection only works inside one results directory (the pristine snapshot is taken into `RESULTS/pristine` and restored from there); I used a new results directory, so there was no snapshot to restore from, and the static preflight correctly refused the contaminated workspace. The old results directory still holds the runner's pristine snapshot of that task (`lifecycle-results/pristine/affine-cipher`, one 83-byte `affine_cipher.py`).

This is a procedure/side-effect finding, not a failure of the isolation defences: it shows (a) running a task through Harbor mutates the staged task root, so a task root is single-use unless the runner restores it, (b) the preflight catches it. It also means any scored chunk must start from a freshly generated task root or a restored one, and a lifecycle task must be regenerated or restored before a rerun. The other 15 tasks were not touched by any run (only used as read sources by the gate probes, which copy the workspace).

## Not run

Everything after the lifecycle submit: lifecycle row, argv recapture, `attach-argv`, the pilot-sbatch dry validation, chunks. I stopped at the first failure as instructed; I did not restore or regenerate anything on the cluster. Options for the next step (need a decision): restore `affine-cipher/environment/workspace` from the runner's snapshot (`lifecycle-results/pristine/affine-cipher`) and verify by hash that it equals what the generator produces, or regenerate the whole task root into a new directory with `06_run_pilot.py generate` (the manifest hash is expected to stay the same but must be recomputed and compared, and the new root path would be passed as `AAS_TASKROOT`). Slurm jobs in this update: 5048992, 5048995, 5048996, 5049001.

---

# Update 8 (commit d3c06d36d6fb215f05c1b50d4914215ea3f46ec3): clean task root, lifecycle PASS, final gate 6 evidence, dry validation

`$FRESH` below is the pilot staging directory on scratch.

## A. Regenerated task root (Option B)

New directory `$FRESH/tasks_no_oracle_2`, same generator (`06_run_pilot.py generate`), same pinned deps (polyglot `7e0611e7...`, harbor `1e5c5c6d...`), same draw pins. The old root `tasks_no_oracle` was not touched.
- (a) `generation-manifest.json` sha256 `b58dd8abda30b088584e2307cb5907bca4cbced3e3004a888e715ce922e3e9d1`: byte-identical to the pinned value and to the old manifest (`cmp`). It contains no output-directory path, only the task image path, commits and ids, so the pin does not depend on the root path.
- `diff -rq` old against new root: the ONLY differences are inside `polyglot_python_affine-cipher/environment/workspace` (the old directory's `.pytest_cache`, `__pycache__`, `affine_cipher_test.py` and the modified `affine_cipher.py`). All other files of all 16 tasks are identical, including the `tests/` trees.
- (b) Content listing (names, sizes, 12-hex sha prefixes): each of the 16 workspaces holds exactly one stub file (for example `affine_cipher.py` 83 bytes, `book_store.py` 28 bytes, `paasio.py` 1,159 bytes). No `.pytest_cache`, `__pycache__`, `.oracle*`, `solution*`, `solve*` or `*example*` names anywhere in the new root.
- (c) The new root was passed as `AAS_TASKROOT` for the lifecycle rerun.

**Do gate evidence files depend on the task-root path?** The sample task for gate 6, gate 7 and the tamper probe was `polyglot_python_book-store`. Strict validation checks the manifest sha256 (identical), partition, GPU name, commit and hashes, not the root path. The evidence records `task_ids = [polyglot_python_book-store]` and the manifest hash; the book-store files are identical in both roots (`diff -rq` shows no difference). The only occurrence of the old root path in the evidence is the gate 6 mount plan's record of the argv source for `/app` (taken from the old lifecycle argv), which is a record, not a check. So the existing evidence stays valid and was not rerun; it still covers one sample layout only (limits as in the notes).

## B. Lifecycle rerun (job 5049003): COMPLETED, row PASS with a review flag

Submitted with `AAS_TASKROOT` = new root, fresh results directory `lifecycle-results-d3c0b`, `AAS_LIFECYCLE=1 AAS_ALLOW_PROVISIONAL_GATE6=1`, evidence from d3c06d36, `--gpus=l40s:1 --time=02:00:00`. Ran 2 min 7 s, runner exit 0, no crash. The static isolation preflight passed.

Row (aggregate fields; a lifecycle result, not scored, not a rate): class `PASS` (numeric reward 1.0), rule 1, `needs_review: true`, anomaly `workspace_tamper_files_changed`, 16 model calls, 19 steps, nudge count 1, last action `submit`, tokens input 87,377 / cached 74,915 / output 5,729, wall 43.1 s, tripwire flags none, no exception, `verifier_consistent: true`, `unexpected_verifier_files: []`, verifier summary 16 passed / 0 failed / 0 errors, one summary line, system-prompt hash equal to the pin.
- **Why flagged:** the workspace diff recorded two changes: `affine_cipher.py` modified and `affine_cipher_test.py` added. The added file matches a flagged name pattern (it has the same file name as the verifier's test file; CORRECTION 2026-12-01: it is byte-identical to the verifier's own file, written by the verifier, not by the model; see section 4). The flag is a review prompt by design, not a failure; the class stayed `PASS`.
- `aas_pre_verifier_kill`: `killed_clean`, killed 0, remaining 0, 1 pass, exec return codes `[0, 0]`, no error.
- `aas_verifier_purge`: `purged`, count 0, remaining 0, failures 0 (nothing in the verifier directory at the end of the agent run, as expected for a real agent), resolved path ends in the trial's `verifier` directory, i.e. the sibling-of-agent-logs assumption held on a real run.
- After the kill, Harbor's verifier still ran and produced `reward.txt` and `test-stdout.txt` (the verifier directory afterwards lists exactly those two files; reward 1.0; `exception_info` null).
- Token-count route: `aas_token_count_routes = {input_tokens: 16, apply_template_tokenize: 0}`, so the `/chat/completions/input_tokens` route answered all 16 counts; the fallback was never used.
- Verifier skip after an agent exception: still not observed (no exception occurred).
- `llama-server.log`: 15,341 bytes, mode 600, LOCAL-ONLY, contents not read. A case-insensitive grep for `affine`, `test_`, `affine_cipher_test`, `def ` and `assert`: no match for each. That only says those strings are absent; it does not prove the log holds no task text.

## C. Argv recapture and final gate 6 evidence

The new run logged one `Apptainer argv:` line (44 tokens). Compared with job 5047876's argv: same 44-token structure with only paths differing, and the same mount target set (`/app`, `/harbor-control`, `/logs/agent`, `/logs/artifacts`, `/logs/verifier`, `/runtime-deps:ro`, `/staging`, `/wheels:ro`). The argv-mode gate 6 evidence (job 5048995) therefore still describes the real mount set; no rerun was needed. `attach-argv` of the new argv to that evidence succeeded (rc 0): `equal: true`, `missing_in_argv: []`, `argv_only_targets: [/harbor-control, /staging]` (allow-listed), `disallowed_extra_targets: []`, `forbidden_in_argv: []`, `unparsed_tokens: []`. Output: `evidence/gate6-d3c0-final.json`.

## D. Dry validation of the pilot sbatch's evidence inputs (06_check_evidence.py only; the pilot sbatch was not submitted)

Run with the pilot sbatch's own flag set (`--require-dynamic-checks --job-log-root --expected-partition gpu --expected-gpu-type l40s --expected-manifest-sha256 <manifest of the new root>`, no `--allow-provisional`, `--max-age-hours 6`), against commit d3c06d36 hashes: `gate6-d3c0-final.json` `evidence_ok`; `gate6-d3c0.json` `evidence_ok`; `gate7-d3c0.json` `evidence_ok`; `tamper-d3c0.json` (`--profile tamper`) `evidence_ok`. All rc 0.

**Age limit:** the evidence was produced about 17:0x local time on 2026-12-01 (UTC 06:0x). With `AAS_EVIDENCE_MAX_AGE_HOURS=6` it expires about six hours later; a later chunk needs either fresh evidence or a larger (reviewed) limit.

## E. What the pilot sbatch still needs, and the chunk-1 command (NOT run)

Variables read by `06_pilot_chunk.sbatch`: `AAS_EXPECTED_SOURCE_COMMIT`, `AAS_DRAW_JSON`, `AAS_CHUNK_INDICES`, `AAS_MAX_OUTPUT_TOKENS`, `AAS_SEED_ROOT`, `AAS_GPU_TYPE`, `AAS_EXPECTED_DRAW_SHA256`, `AAS_EXPECTED_POOL_SHA256`, `AAS_EXPECTED_TASK_SIF_SHA256`, `AAS_EXPECTED_PATCH_SHA256`, `AAS_EXPECTED_S0_SHA256`, `AAS_EXPECTED_MANIFEST_SHA256`, `AAS_EXPECTED_SYSTEM_PROMPT_SHA256`, `AAS_ISOLATION_EVIDENCE`, `AAS_EGRESS_EVIDENCE`, `AAS_TAMPER_EVIDENCE`, `AAS_EVIDENCE_MAX_AGE_HOURS`, and either `AAS_FIRST_CHUNK=1` or `AAS_PRIOR_CHUNK_SUMMARY`; optional `AAS_TASKROOT`, `AAS_RESULTS_DIR` (default `$FRESH/results`), `AAS_SOURCE`. `AAS_ALLOW_PROVISIONAL_GATE6` and `AAS_LIFECYCLE*` must NOT be set for a scored chunk. All of these have values (same as the lifecycle run, with the final gate 6 file). Not yet decided: `AAS_CHUNK_INDICES` (the notes fix chunks of 4: `0-3`, `4-7`, `8-11`, `12-14`), the researcher's go-ahead, and the evidence age. Chunk 1 command (indices are positions in the sorted drawn sample; `--time=02:00:00` is already the sbatch header value; only one submitted job is allowed under QOS `short`):

```
cd $FRESH/source/docs/cluster/aider-pilot
AAS_TASKROOT=$FRESH/tasks_no_oracle_2 \
AAS_EXPECTED_SOURCE_COMMIT=d3c06d36d6fb215f05c1b50d4914215ea3f46ec3 \
AAS_DRAW_JSON=$FRESH/draw.json AAS_CHUNK_INDICES=0-3 AAS_FIRST_CHUNK=1 \
AAS_MAX_OUTPUT_TOKENS=4096 AAS_SEED_ROOT=20261130 AAS_GPU_TYPE=l40s \
AAS_EXPECTED_DRAW_SHA256=ff4e687c523ed61a7a91897da6eafe46c07bac6c47baf5ee6a9770f9d2367ca6 \
AAS_EXPECTED_POOL_SHA256=8c686324ff2a36b71d10e9dbcfc530a47ecf191fe0fe12b9f817e5a806e2d2f3 \
AAS_EXPECTED_TASK_SIF_SHA256=1188aca02532530596e5e2c4642244ebb1020469ef489fe60ed55a5ea8ec56d8 \
AAS_EXPECTED_PATCH_SHA256=cc0aa94d13de99681d727b110e96e36ed246a8085a851f25a40d659f919fd48f \
AAS_EXPECTED_S0_SHA256=0baa253b86c23baa50feb6269eae89227df6adea0299638ad9e704cf40d6ecac \
AAS_EXPECTED_MANIFEST_SHA256=b58dd8abda30b088584e2307cb5907bca4cbced3e3004a888e715ce922e3e9d1 \
AAS_EXPECTED_SYSTEM_PROMPT_SHA256=d83c69932d1fb64eae533f10236997d5d8beb5a76a424764f81f816edc3e6652 \
AAS_ISOLATION_EVIDENCE=$FRESH/evidence/gate6-d3c0-final.json \
AAS_EGRESS_EVIDENCE=$FRESH/evidence/gate7-d3c0.json \
AAS_TAMPER_EVIDENCE=$FRESH/evidence/tamper-d3c0.json \
AAS_EVIDENCE_MAX_AGE_HOURS=6 \
sbatch --gpus=l40s:1 06_pilot_chunk.sbatch
```

The task root for scored tasks was never run through Harbor (the 15 sampled tasks are untouched); the lifecycle task `affine-cipher` in the new root is now dirty again and is not part of the sample.

## F. Jobs and surprises

Jobs in this update: 5049003 (lifecycle). Earlier in this chain at d3c06d36: 5048992 (gate 7), 5048995 (gate 6 argv), 5048996 (tamper), 5049001 (lifecycle, stopped by the preflight). Surprises: (1) a model-written test file with the verifier's own file name triggers the workspace review flag, so a real PASS can arrive with `needs_review`; (2) running a task through Harbor mutates the staged task root, so the root is single-use; (3) the evidence age limit (6 h) is shorter than the time a review of these results may take.

---

# Scored pilot, chunk 1 (job 5049020, tasks 0-3): complete, STOPPED for review (one UNSCORED_PROVIDER row)

Authorization: researcher GO (freeze record in the protocol, cluster source stays at d3c06d36). Evidence ages checked before submit: gate 7 06:14:57Z, gate 6 final 06:15:31Z, tamper 06:17:23Z; submit at about 06:36Z (about 20 min old; limit 6 h). Submitted exactly the chunk-1 command of update 8 (`AAS_CHUNK_INDICES=0-3 AAS_FIRST_CHUNK=1`, no provisional flag, `--gpus=l40s:1 --time=02:00:00`).

Job: COMPLETED, exit 0, runtime 18 min 58 s, runner exit 0, summary `chunk-000-003` `complete: true`, `stop_reason: null`, no preflight failures. All pin and evidence checks of the sbatch passed. `06_summarize.py` was not run: it refuses unless the rows equal the full plan, so it runs after the last chunk.

| Task | Class | Reward | Calls / steps / nudges | Wall (s) | Flags |
|---|---|---|---|---|---|
| book-store | FAIL | 0.0 (20 failed, 0 passed) | 20 / 23 / 0 | 421.8 | review: `workspace_tamper_files_changed` (added `book_store_test.py`) |
| bowling | UNSCORED_CONTEXT | none | 40 / 43 / 0 | 147.3 | `HarborContextGuardStop` (window guard stopped before a request; rule 4); workspace `bowling.py` modified; no verifier output |
| connect | FAIL | 0.0 (4 failed, 6 passed) | 20 / 23 / 1 | 427.4 | review: `workspace_tamper_files_changed` (added `connect_test.py`) |
| dominoes | UNSCORED_PROVIDER | none | 19 / 22 / 0 | 51.9 | `ProviderError` HTTP 500, server alive (rule 5); last action `model_error`; no retry (PROVIDER is never retried) |

Totals over the four rows: input tokens 1,013,035, cached 951,758, output 47,009; agent wall 1,048 s. Tripwire flags: none. Kill step `killed_clean` and purge `purged` (count 0) on all four; no unexpected verifier files; no purge, kill, device/inode or summary-line anomaly. For the two FAIL rows the verifier directory held exactly `reward.txt` (2 bytes) and `test-stdout.txt`, and Harbor's result reward (0.0) matches. `verifier_consistent` is false on all four by definition (it is true only for an all-passed reward-1 trial).

Scores so far, descriptive only: 0 PASS, 2 FAIL, 1 UNSCORED_CONTEXT, 1 UNSCORED_PROVIDER of 4 attempted.

Stop reason (per the instruction): a PROVIDER row exists. The dominoes failure is an HTTP 500 from the model server with the server process alive. The server log (local only, 90,919 bytes, 783 lines, contents not printed) has one line matching `error` and one matching `parse` and no line containing ` 500 `; that pattern is consistent with a tool-call parse failure on the server side (the notes' unverified guess maps such a 500 to PROTOCOL, but the runner classified this one as PROVIDER because the category was not recognised: `provider_error_category` is null). The window-guard stop in bowling (40 calls) shows the guard path works on a real task and, with context limit 32,768, the prompt grew large enough to trigger it after about 40 requests; the guard row is class CONTEXT as designed. No chunk 2 was started.

---

# Scored pilot, chunk 2 (job 5049058, tasks 4-7): complete, no stop condition

Diagnostic on the dominoes 500 (before chunk 2, phrases and counts only, no surrounding text): in the chunk-1 server log, `Failed to parse`, `failed to parse`, `tool call`, `tool_call`, `parse error`, `invalid`, `grammar`, `unexpected` and `Internal Server Error`: 0 each; `parse`: 2, `error`: 2, `json`: 1, ` 500`-containing digits: 11 (the digits 500 also appear in unrelated numbers); the two error/parse lines (positions 779 and 781 of 783) carry the words `exception`, `chat` and a `srv operator` prefix. This is consistent with a JSON parse exception raised inside the server's chat handling, but the exact llama.cpp wording is UNOBSERVED (the guessed phrases did not match) and the cause is not verified. The row stays UNSCORED_PROVIDER; nothing was reclassified.

Chunk 2: evidence ages checked (06:15 to 06:17Z; submit 06:56Z, about 41 min), `AAS_PRIOR_CHUNK_SUMMARY` = chunk-1 summary (complete true), no provisional flag. Job COMPLETED, exit 0, 6 min 45 s, runner exit 0, summary `chunk-004-007` `complete: true`, `stop_reason: null`, no preflight failures.

| Task | Class | Verifier summary | Calls / steps / nudges | Wall (s) | Flags |
|---|---|---|---|---|---|
| dot-dsl | FAIL | 11 failed, 1 passed | 16 / 19 / 1 | 48.1 | review `workspace_tamper_files_changed` (added `dot_dsl_test.py`) |
| forth | FAIL | 54 failed, 0 passed | 26 / 29 / 1 | 188.2 | review `workspace_tamper_files_changed` (added `forth_test.py`) |
| list-ops | FAIL | 2 failed, 22 passed | 15 / 18 / 1 | 35.9 | review `workspace_tamper_files_changed` (added `list_ops_test.py`) |
| paasio | FAIL | 25 failed, 0 passed | 12 / 15 / 1 | 50.5 | review `workspace_tamper_files_changed` (added `paasio_test.py` and `test_utils.py`) |

All four: reward 0.0, last action `submit`, one trial, one verifier summary line, no exception, no HTTP status, no tripwire flags, kill `killed_clean` (0 killed), purge `purged` (count 0), no unexpected verifier files, no kill/purge/inode/summary-line anomaly. Totals: input tokens 468,170, cached 402,403, output 27,846; agent wall 322.7 s. No PROVIDER, PROTOCOL, HARNESS or CONTEXT rows in this chunk.

Running tally over chunks 1 and 2 (8 attempted, descriptive only): 0 PASS, 6 FAIL, 1 UNSCORED_CONTEXT, 1 UNSCORED_PROVIDER. Observation (CORRECTED 2026-12-01, see section 4: the original sentence said the model wrote these files; they are the verifier's own byte-identical copies, so the flag on these rows says nothing about model behaviour).

---

# Diagnostic on the zero-pass rows (chunks 1 and 2), and scored pilot chunk 3 (job 5049066, tasks 8-11): complete, STOPPED (2 PROVIDER rows)

## Diagnostic (aggregate counts only; verifier output was read on the cluster, no lines printed)

Counts of exception-class names in each trial's `test-stdout.txt` (ModuleNotFoundError, ImportError, NameError, SyntaxError, IndentationError were 0 in every trial):

| Task | AttributeError | TypeError | AssertionError | FAILED lines | FAILED lines naming one of these | Solution file size: stub, now | Terminal calls (non-zero exit) |
|---|---|---|---|---|---|---|---|
| book-store | 0 | 0 | 21 | 21 | 1 | 28 B, 28 B (unchanged) | 19 (9) |
| connect | 0 | 0 | 4 | 5 | 0 | 104 B, 3,865 B | 18 (9) |
| dot-dsl | 5 | 6 | 7 | 12 | 7 | 578 B, 4,190 B | 14 (7) |
| forth | 54 | 0 | 0 | 55 | 0 | 84 B, 3,076 B | 24 (8) |
| list-ops | 0 | 0 | 2 | 3 | 0 | 293 B, 2,882 B | 13 (6) |
| paasio | 13 | 1 | 1 | 26 | 0 | 1,159 B, 3,002 B | 10 (5) |
| bowling (guard stop, no verifier) | n/a | n/a | n/a | n/a | n/a | 131 B, 4,114 B | 40 (26) |

What the counts suggest: no import, module, syntax or indentation error in any verifier output, so the zero-pass rows are not an import, path or harness problem; the tests ran and failed on assertions or attribute lookups. In book-store the solution file was never changed (stub size equals current size), so the model submitted without implementing it (it wrote its own test file instead); the 21 assertion errors are the unmodified stub failing. In the other tasks the solution file was written (2.9 to 4.2 KB). forth fails every one of its 54 tests with AttributeError, which suggests the written module does not provide the name or interface the verifier expects (a wrong interface), not 54 independent wrong answers; dot-dsl and paasio show a mix. connect and list-ops fail few tests on assertions (partial correctness). The window guard in bowling fired at a measured prompt of 29,117 tokens (limit 32,768, cap 4,096, margin 1,024), after 40 terminal calls, 26 of which exited non-zero.

What the counts cannot show: why an attribute was missing (I did not extract attribute names, as that is verifier content), whether the model ever saw the interface it was expected to implement, whether the failures are model capability, instruction ambiguity or the missing visible-test check (the agent cannot see or run the tests by design), or anything about tasks not run. My detector found 0 terminal commands naming pytest, unittest or a `*_test` file together with python, although 3 to 16 python commands ran per task, so the number of test-running calls could not be determined from the step logs (the command wording is not known); the added `*_test.py` files show the model wrote tests. About half of all terminal calls exit non-zero, which is itself worth a look by the researcher.

## Chunk 3

Evidence ages checked (about 06:15 to 06:17Z; submit 07:05Z, under 1 h), prior summary = chunk 2 (complete true). Job COMPLETED, exit 0, 8 min 5 s, runner exit 0, summary `chunk-008-011` `complete: true`, `stop_reason: null`, no preflight failures.

| Task | Class | Verifier summary | Calls / steps / nudges | Wall (s) | Flags |
|---|---|---|---|---|---|
| phone-number | UNSCORED_PROVIDER | none | 41 / 44 / 0 | 144.1 | `ProviderError` HTTP 500, server alive; last action `model_error`; workspace flagged `test_file.py`, `test_long.py`, `test_long2.py` (these three are genuinely model-written; no verifier ran in that row) |
| sgf-parsing | UNSCORED_PROVIDER | none | 16 / 19 / 0 | 189.7 | `ProviderError` HTTP 500, server alive; last action `model_error` |
| simple-linked-list | FAIL | 8 failed, 12 passed | 12 / 15 / 1 | 32.0 | review `workspace_tamper_files_changed` (added `simple_linked_list_test.py`) |
| transpose | FAIL | 4 failed, 8 passed | 14 / 17 / 1 | 37.9 | review `workspace_tamper_files_changed` (added `transpose_test.py`) |

Totals: input tokens 838,034, cached 797,289, output 41,230; agent wall 403.7 s. All four: no tripwire flags, kill `killed_clean` (0 killed), purge `purged` (count 0), no unexpected verifier files, no kill/purge/inode/summary-line anomaly; the two FAIL rows have one summary line each, and the PROVIDER rows have no verifier output (expected: the agent stopped before verification).

Server-log phrases for the two 500s (chunk 3 log, 77,373 bytes, 667 lines; phrases and counts only): `Failed to parse`, `tool call`, `parse error`, `invalid`: 0; `parse` 4, `error` 4, `exception` 2, `json` 2; the matching lines come in two pairs (positions 338/340 and 474/476), each pair carrying `exception`, `chat` and a `srv operator` prefix. The same pattern as chunk 1's single 500, now twice. Exact llama.cpp wording remains unobserved; the cause is not verified.

Stop rule: the researcher's rule stops the run when a chunk has 2 or more PROVIDER rows. Chunk 3 has 2. The runner's own infrastructure rule (3 consecutive HARNESS or PROVIDER) did not fire (the streak is 2 within this chunk, and chunk 2 had none in between). Chunk 4 was NOT started.

Running tally over chunks 1 to 3 (12 attempted, descriptive only): 0 PASS, 8 FAIL, 1 UNSCORED_CONTEXT, 3 UNSCORED_PROVIDER.

---

# Scored pilot, chunk 4 (job 5049067, tasks 12-14), summarizer output, and the HTTP 500 diagnostic

Authorization: the 2+ PROVIDER stop rule was waived for this chunk by the researcher so that the plan could complete; all other stop conditions kept. Evidence ages checked (06:15 to 06:17Z; submit 07:14Z, under 1 h), prior summary = chunk 3 (complete true).

## Chunk 4

Job COMPLETED, exit 0, 6 min 53 s, runner exit 0, summary `chunk-012-014` `complete: true`, `stop_reason: null`, no preflight failures.

| Task | Class | Verifier summary | Calls / steps / nudges | Wall (s) | Flags |
|---|---|---|---|---|---|
| tree-building | UNSCORED_PROVIDER | none | 17 / 20 / 0 | 168.3 | `ProviderError` HTTP 500, server alive; last action `model_error` |
| two-bucket | FAIL | 7 failed, 2 passed | 33 / 36 / 2 | 115.1 | review `workspace_tamper_files_changed` (added `two_bucket_test.py`) |
| zebra-puzzle | FAIL | 2 failed, 0 passed | 11 / 14 / 1 | 48.9 | review `workspace_tamper_files_changed` (added `zebra_puzzle_test.py`) |

Totals: input tokens 497,950, cached 445,116, output 31,183; agent wall 332.4 s. All rows: no tripwire flags, kill `killed_clean` (0 killed), purge `purged` (count 0), no unexpected verifier files, no kill/purge/inode/summary-line anomaly; the FAIL rows have one verifier summary line each; the PROVIDER row has no verifier output (expected). The runner's infrastructure stop rule did not fire (the PROVIDER row follows a FAIL row).

## 06_summarize.py output (as written to `results/summary.json`, `--draw` given, no safety exclusions)

Planned 15, attempted 15. Counts: PASS 0, FAIL 10, UNSCORED_CONTEXT 1, UNSCORED_PROTOCOL 0, UNSCORED_PROVIDER 4, UNSCORED_HARNESS 0. Note printed by the script: "descriptive counts only; intervals show uncertainty width; no significance claim".

| View | k / n | Proportion | Wilson 95% | Clopper-Pearson 95% |
|---|---|---|---|---|
| scored only | 0 / 10 | 0.0 | 0.0 to 0.2775 | 0.0 to 0.3085 |
| lower bound: pass of attempted (unscored as not passed) | 0 / 15 | 0.0 | 0.0 to 0.2039 | 0.0 to 0.218 |
| upper bound: pass plus unscored of attempted | 5 / 15 | 0.3333 | 0.1518 to 0.5829 | 0.1182 to 0.6162 |

Other aggregate fields: total tokens 5,561,023 (median per task 231,984), total agent wall 2,107.3 s (median 115.1 s), nudges 10 in total over 9 tasks (connect, dot-dsl, forth, list-ops, paasio, simple-linked-list, transpose, two-bucket, zebra-puzzle), tripwire-flagged tasks none. `needs_review` lists the 10 FAIL tasks, each with only the expected `workspace_tamper_files_changed` flag.

Per-task table over all chunks (class; verifier summary; calls/steps):
- book-store FAIL (20 failed); 20/23. bowling UNSCORED_CONTEXT (window guard); 40/43. connect FAIL (4 failed, 6 passed); 20/23. dominoes UNSCORED_PROVIDER; 19/22.
- dot-dsl FAIL (11 failed, 1 passed); 16/19. forth FAIL (54 failed); 26/29. list-ops FAIL (2 failed, 22 passed); 15/18. paasio FAIL (25 failed); 12/15.
- phone-number UNSCORED_PROVIDER; 41/44. sgf-parsing UNSCORED_PROVIDER; 16/19. simple-linked-list FAIL (8 failed, 12 passed); 12/15. transpose FAIL (4 failed, 8 passed); 14/17.
- tree-building UNSCORED_PROVIDER; 17/20. two-bucket FAIL (7 failed, 2 passed); 33/36. zebra-puzzle FAIL (2 failed, 0 passed); 11/14.

Jobs: chunk 1 5049020 (18 min 58 s), chunk 2 5049058 (6 min 45 s), chunk 3 5049066 (8 min 5 s), chunk 4 5049067 (6 min 53 s). All exit 0; no time-limit kill, no gate or pin failure, no tamper-related anomaly in any of the 15 rows.

## HTTP 500 diagnostic (all four PROVIDER rows; done after the run; logs are local-only and were read with redaction)

Rows: dominoes (chunk 1), phone-number and sgf-parsing (chunk 3), tree-building (chunk 4).

- **Server exception, generic wording (identical in all four):** the server logs a warning from `common_chat_peg_parse` ("unparsed peg-native output: <redacted>"; the redacted part is the model's own output, of which I saw only the first characters, a special-token style marker starting `<|c`) followed by `srv operator(): got exception` with the body `{"error":{"code":500,"message":"The model produced output that does not match the expected peg-native format","type":"server_error"}}`. So the server's own message says the model's output did not match the expected "peg-native" (parser-grammar) format for the chat template. It is not a JSON-syntax message of the form "missing closing quote"; the earlier words `json` and `exception` in the log are part of this generic text and surrounding lines. The failing text itself is model-generated; whether it is a malformed tool call, a malformed reasoning/final-channel layout or something else CANNOT be told without reading it, which I did not do.
- **What it involves:** the server's chat-output parser for the model's reply (tool-call/message structure under `--jinja`), not the harness's own parsing and not a network or process failure (server alive; the next lines show the server cleaning up only when the job ended).
- **Position in the conversation (step logs, counts only):** the failing request was the 20th request of dominoes, the 42nd of phone-number, the 17th of sgf-parsing and the 18th of tree-building (the number of model-answered rows plus one; the row's `model_calls` equals the count before the failure). The immediately preceding successful response was a terminal tool call in all four, with 127, 46, 184 and 96 output tokens and 8,696, 23,290, 13,621 and 10,725 input tokens. The largest output of any earlier step in these tasks was 3,357, 2,634, 3,310 and 1,784 tokens, all below the 4,096 cap.
- **Failed generation size (server timing lines before each error):** 129 tokens (dominoes), 44 and 58 (the two chunk-3 errors), 94 (tree-building) generated tokens, far below the 4,096 cap. So these are short outputs, not outputs cut off by the cap.
- **finish_reason:** not recorded in the step logs or the server timing lines I read; the finish reason of the last successful response before each 500 is therefore unknown.
- **llama.cpp version:** the server log contains no build or version line (nothing matched `build`, `version`). The image name carries `b11515` (llama.cpp build 11515, per the sbatch's image constant). I could not run `--help` for lenient-parse options because the container runtime is not available on the login node and I did not start a job; whether this build has a flag for lenient tool-call parsing is UNOBSERVED. No configuration was changed.
- **What the evidence shows and cannot show:** shows that all four 500s have one cause class at the server (output not matching the expected format), arise in short generations after a normal tool call, in the middle of otherwise normal conversations, and are 4 of 15 attempts (about 27%). It cannot show why the model produced a non-matching output, whether a different sampler, template or parser setting would avoid it, whether the same would happen on other tasks, or how many of the 10 FAIL rows hide a similar issue that did not raise an error. The frozen classifier keeps them UNSCORED_PROVIDER, and they were never retried.

---

# Pilot 2 preparation at commit ad8f654b3be07684a5c1cc2f564635f181e5973d: gates pass; the model-free probe lifecycle FAILED (stopped); correction to earlier pilot-1 notes

`$FRESH` is the pilot staging directory on scratch. No scored block and no S0r pass was started. The old checkout (`source`, d3c06d36), pilot-1 results and earlier task roots were not touched.

## 1. Restage and pins

New checkout `source-p2` at `ad8f654b...` (clean tree; `source` left at d3c06d36). Fresh task root `tasks_no_oracle_3` from the same generator and the same pinned deps (polyglot `7e0611e7`, harbor `1e5c5c6d`): manifest sha256 `b58dd8abda30b088584e2307cb5907bca4cbced3e3004a888e715ce922e3e9d1`, byte-identical (`cmp`) to the pin and the old manifests; all 16 workspaces hold exactly one stub file (for example `affine_cipher.py` 83 bytes), no cache, oracle, solution or example names; everything outside the workspaces is identical to the pilot-1 root. Pins recomputed with the new code, all equal to the protocol: S0 JSON `0baa253b...c6ecac`, S0 prompt `d83c69932d1fb64eae533f10236997d5d8beb5a76a424764f81f816edc3e6652`, S1 JSON `2d3ae94424b3c67550095d40db112c22e7e822844c5925ca657ad982e9ae378e`, S1 prompt `30468413a14e66db209bb0e2549430ffb0e79f04e77becbd10dd3fcd45a52475`, task SIF `1188aca0...ec56d8`, patch `cc0aa94d...fd48f`, draw `ff4e687c...367ca6`, pool `8c686324...`.

## 2. Gates at this commit (all L40S, sample task book-store of the new root, `AAS_SOURCE=source-p2`, argv of the pilot-1 lifecycle job 5047876 for the argv-mode probes)

| Probe | Job | Time | Result |
|---|---|---|---|
| Gate 7 | 5049262 | 21 s | passed, self-check ok |
| Gate 6, argv mode | 5049263 | 30 s | passed (21 checks), self-check without `--allow-provisional` ok |
| Tamper probe | 5049265 | 1 min 45 s | passed (20 of 20 checks; writer not alive during the verifier; `reward.json` absent after, both trials) |

`source_commit` in each file equals the full commit exactly. Strict validation on the login node (`--require-dynamic-checks --job-log-root --expected-partition gpu --expected-gpu-type l40s --expected-manifest-sha256`, `--profile tamper` for the tamper file, no provisional flag): all three `evidence_ok`. Caveat from the protocol: gate 6's argv should come from this commit's own lifecycle trial; the old argv (same mount set in pilot 1) was used here and the lifecycle argv must be compared when available.

## 3. Model-free run_tests probe lifecycle (job 5049269): FAILED, stopped

Submitted `10_pilot2_block.sbatch` with `AAS_LIFECYCLE=1 AAS_AGENT_IMPORT_PATH=environments.run_tests_probe_agent:RunTestsProbeAgent`, all pilot-2 pins and frozen values (retry 2, 5 calls, tail 3,000, 60 s, seed root 20261201), the three evidence files above, a fresh lifecycle results directory, `--gpus=l40s:1 --time=02:00:00`. The sbatch's pin and evidence checks passed (both arms' strategy and prompt hashes verified), the server came up, and the runner ran 1 min 42 s total, exit 3.

- **S0 arm:** ran. Scripted agent made 1 call and submitted; 4 steps; verifier ran (16 failed, 0 passed, as expected for the unmodified stub), class `FAIL`, no run_tests activity (all run_tests counters 0), review flag `workspace_tamper_files_changed` (see the correction below).
- **S1 arm: did NOT run.** The block stopped with `stop_reason: static_isolation_preflight_failed` for the S1 arm before any trial. So none of the probe's required observations exist: `upload_dir` under Harbor 0.23 plus the UDS patch, pytest in the task image, call success, cleanup verification, residue scan result and runtime, staged-set equality with the verifier's, runner classification of S1, and absence of files left in `/app` are all UNOBSERVED. The tool has still never run in a container.

**Cause (found by listing names and hashes only):** the verifier writes its own test file into the bound workspace. After the S0 arm, `tasks_no_oracle_3/polyglot_python_affine-cipher/environment/workspace` holds `affine_cipher_test.py` (2,797 bytes, sha256 `4d9dac99...ef54`, byte-identical to the verifier's `tests/affine_cipher_test.py`) plus `.pytest_cache` and `__pycache__`. The S1 arm's static preflight (verifier test file names absent from the workspace) therefore fails, because in a paired block the second arm runs on the workspace the first arm's verification left behind and the pristine restore happens after the preflight, not before. This is a design defect of the paired block (one task, two arms in one results directory), not caught offline because the fakes leave no verifier artefacts. It would stop EVERY paired block after its first arm.

**Fix needed (not applied; no code edits on the cluster):** restore the task workspace from the shared pristine snapshot BEFORE the static preflight of every trial of the second arm (and keep restoring before each trial), and add a test in which the fake Harbor writes the test file into the workspace after arm 1. Also decide how the review flag should treat verifier artefacts (next section).

## 4. Correction to earlier notes (pilot 1 interpretation)

I reported in updates 8 and the chunk reports that the added `<task>_test.py` files in the pilot-1 rows were "model-written test files" and that "the model writes and runs its own tests before submitting". **That was wrong.** Checked now by hash: in all 11 pilot-1 rows where `workspace_tamper_files_changed` listed an added test file (book-store, connect, dot-dsl, forth, list-ops, paasio incl. `test_utils.py`, simple-linked-list, transpose, two-bucket, zebra-puzzle, plus the lifecycle runs), the added file is byte-identical to the verifier's own test file; the model-free scripted probe agent (which writes nothing) produced the same file with the same hash. So the flag fired on a verifier artefact (the verifier copies its tests into `/app` and runs pytest there, leaving `.pytest_cache` and `__pycache__`), not on anything the model did. Consequences: (a) the routine flag carries no information about model behaviour in pilot 1 and the review should be done on the flag's real content (files that are NOT byte-identical to the verifier's); (b) the statement that the model "writes its own tests" is unsupported; my diagnostic's `test_cmds 0` is consistent with the model not running tests at all (the agent had no visible tests; the S0 `run_visible_tests` check is a no-op), and the count of python commands (3 to 16 per task) remains unexplained; (c) the phone-number PROVIDER row's three flagged files (`test_file.py`, `test_long.py`, `test_long2.py`) were not verifier files (no verifier ran there) and ARE model-written; (d) the pilot-1 result note and the pilot-2 protocol text that call these flagged files "model-written" or describe the model writing tests need the same correction (the researcher's reviewers, not me, should make the edit).

## 5. Not run

Step 4 (real-model lifecycle of both arms), the dry validation of all pilot-2 sbatch evidence, and the exact block-1 and S0r command lines were not produced because step 3 failed (stop at the first failure). Jobs in this section: 5049262, 5049263, 5049265, 5049269.
