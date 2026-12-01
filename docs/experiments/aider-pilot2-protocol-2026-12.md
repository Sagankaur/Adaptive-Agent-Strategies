# Aider pilot 2: S0 versus a hand-written S1 on the same 15 tasks, with an S0 replicate (pre-declared protocol, 2026-12)

**Status:** DRAFT v2 (2026-12-01), written before any pilot-2 trial, probe or lifecycle run. The researcher confirmed the parameters in section 3 on 2026-12-01 (cap 4,096, K = 2, tail 3,000 characters, 5 calls, 60 s, model seed roots 20261201 and 20261202, S0 replicate added, failed-attempt retry tokens charged 0). The protocol becomes binding when a freeze commit is written into the freeze record at the end (**Freeze commit: [TO RECORD]**). After the freeze nothing here changes because of a result; a later change is dated, says what changed, and is written without reference to which outcome it would favour. No performance claim is made anywhere in this document.

**Terms.** *S0*: the frozen default strategy of pilot 1 (`strategy_schema/defaults.py`, JSON sha256 `0baa253b...cac`, visible-test check a no-op, so "no test feedback"). *S1*: S0 plus ONE hand-written edit to the `verification` field. *S0r*: the S0 strategy again (same hashes) under another model seed root, run as a separate pass; the noise reference. *run_tests*: the host-side tool S1 may call (`environments/run_tests_tool.py`). *Block*: one task run under both arms, one Slurm job. *Pilot 1*: `aider-fresh-pilot-protocol-2026-11.md` and its result note `aider-fresh-pilot-result-2026-12-01.md` (code frozen at `d3c06d3`). Other terms (nudge, tripwire, UDS patch, lifecycle check) are as in the pilot-1 protocol.

## 1. Purpose and limits

**Purpose.** The project's first S0 versus S1 comparison, as a descriptive pilot: on the same 15 tasks, same model, serving and budgets, how often does each arm obtain a verifier pass, what does the run_tests feedback cost (tokens, steps, time), and, from the S0 replicate, how often does a task flip between two runs of the SAME strategy (the noise that any S0 versus S1 difference must be read against). It also exercises, on real runs, the typed-edit path S0 to S1 and the strategy hash recorded per row.

**Can show.** Per-task pass/fail for each arm and the discordant pairs S0 versus S1 and S0 versus S0r; what the S1 agent did with the tool (calls, counts, first and last test result); the cost difference; whether the new tool and the request retry run without harming isolation (the integrity checks).

**Cannot show.** That S1 is better or worse than S0 in general; that the feedback caused any difference (one sample per task and arm; even with S0r only the count of flips of one strategy is observed, not a noise distribution; S0r is a separate pass in time, not paired in time with S0); anything about unseen tasks; a capability estimate; any effect of an agent-proposed edit. S1 is a **hand-written edit chosen by the researcher after seeing pilot-1 results**. It is NOT an edit proposed by the agent from its own failures; rows and documents label it `edit_origin = hand_written`. No significance test, no p-value, no interval for a difference.

**Seen tasks, stated plainly.** The 15 tasks and the draw are exactly those of pilot 1 (draw sha256 `ff4e687c...ca6`, seed 20261130, pool sha256 `8c686324...2f3`, lifecycle task `affine-cipher`). Their pilot-1 outcomes are known (0 PASS, 10 FAIL, 1 CONTEXT, 4 PROVIDER; near misses list-ops, simple-linked-list, transpose, connect) and the S1 edit was motivated by them. The pairings exist only inside pilot 2: pilot-1 rows are not pooled with, or paired against, pilot-2 rows. The **11 pool tasks not in the sample stay reserved and unseen** for the later adaptation round.

## 2. Arms

| | S0 | S0r (replicate) | S1 |
|---|---|---|---|
| Strategy | `s0()`, JSON sha256 `0baa253b86c23baa50feb6269eae89227df6adea0299638ad9e704cf40d6ecac` | identical (same file hash, same prompt hash) | `s1_run_tests()` = `apply_edits(s0(), [edit], version=1)`, JSON sha256 `2d3ae94424b3c67550095d40db112c22e7e822844c5925ca657ad982e9ae378e` |
| Edit | none | none | one `add` on `/verification/checks/-`, value `run_tests_tool` (new `Check` member), `diagnosis_ids = []`, rationale "Hand-written pilot-2 edit (not agent-proposed)". Diff S0 to S1: exactly one field, `/verification/checks` |
| Rendered system prompt sha256 | `d83c69932d1fb64eae533f10236997d5d8beb5a76a424764f81f816edc3e6652` (unchanged from pilot 1) | same | `30468413a14e66db209bb0e2549430ffb0e79f04e77becbd10dd3fcd45a52475` (S0 prompt plus one "Test feedback" line) |
| Tools sent to the model | `terminal`, `submit` (identical to pilot 1) | same | `terminal`, `submit`, `run_tests` (frozen numbers in its description; sha256 in `context.metadata['aas_tools_sha256']`) |
| Model seed root | 20261201 | **20261202** | 20261201 |
| When it runs | paired blocks | separate pass after all paired blocks | paired blocks |
| Request retry (4.2) | yes | yes | yes |

All arms keep every S0 budget (60 steps, 64,000 output tokens, 1,200 s wall, 120 s command timeout, 4,000 observation characters), the 32,768-token window with the guard, the 4,096 output cap, the nudge behaviour, the pre-verifier kill and purge, and the runner's cross-checks. The runner regenerates each arm's strategy JSON from the typed objects and compares it byte for byte with the file it was given, in addition to the pinned hash: a hand-edited JSON cannot pass as S1 (S0r is checked against `s0()`). Each row carries `arm` (`S0`, `S1` or `S0r`), `strategy_sha256`, `system_prompt_sha256`, `edit_origin` (`null` for S0 and S0r) and `pilot = 2`. Each arm has its own results directory (`<root>/S0`, `<root>/S1`, `<root>/S0r`) with its own `meta.json` fingerprint (arm, strategy hash, prompt hash, run_tests parameters, retry K, draw, pool, cap, seed root, source commit, context settings, model), so the arms cannot be mixed; the summarizer refuses unless S0 and S1 differ only in arm fields and S0 and S0r only in arm and seed root.

**The S0 arm is not byte-identical to pilot-1 S0 code.** Pilot-1 S0 plus: (a) the request retry; (b) a one-line fix of a latent crash (an `UnboundLocalError` when the model calls a tool the strategy does not offer; with S1 in the project a hallucinated `run_tests` call under S0 becomes plausible); (c) `Check.RUN_TESTS_TOOL` exists in the enum (S0's JSON and prompt are unchanged: hashes above). New S0 results are not "pilot 1 again"; S0 is re-run, not reused.

### 2.1 The run_tests tool (what S1 may call)

The agent calls `run_tests` with no arguments. Per call, all steps are counted and recorded (counts only):

1. Host: stage the verifier's python test files (`test_*.py`, `*_test.py`) from `<task>/tests` into a host temp dir. The source is an explicit per-task setting, not a mount (the static isolation preflight still passes). Not staged: `.meta/*` and every `*.sh` (`test.sh` holds the reward logic). **Support-file check (read-only listing of names on the cluster task root, 2026-12-01):** in all 15 tasks `tests/` holds exactly one `*_test.py` (paasio also `test_utils.py`), `.meta/config.json` (all 15), `.meta/tests.toml` (12 tasks) and `test.sh`; there is no data file or `conftest.py`, so the staged set equals the verifier's python test set for every drawn task. The tool counts any file in `tests/` that is neither test-named python, `.meta`, nor `*.sh` as `unstaged_unexpected` (0 expected) and the runner flags a nonzero count (`run_tests_staged_set_differs_from_verifier`). What the real `test.sh` does (how pytest is invoked, whether it reads `.meta`) was NOT inspected (verifier content) and is unverified; if a test reads `.meta/config.json` the staged run would differ from the verifier's.
2. Container: create `/tmp/.aas_rt_<random>` (mode 700, outside `/app`), upload the staged files with the Harbor environment's `upload_dir` (30 s limit).
3. Container, one exec: copy the CURRENT `/app` into `<scratch>/work` (refused if it contains any symlink); delete from the copy the agent's `conftest.py`, `sitecustomize.py`, `usercustomize.py`, `*.pth`, `pytest.ini`, `tox.ini`, `setup.cfg`, `pyproject.toml` and any top-level `pytest`, `pytest.py`, `_pytest`, `pluggy`, `iniconfig`, `packaging`, `exceptiongroup`, `tomli`, `py.py` (counted as `shadowing_removed`); remove each test file's path, overlay the tests; run pytest from the scratch dir with `PYTHONSAFEPATH=1` (no cwd on `sys.path`), the work dir appended to `sys.path`, `--import-mode=append` (stdlib and installed packages win over agent files such as `json.py`), `--noconftest`, `-p no:cacheprovider`, `PYTHONDONTWRITEBYTECODE=1`, `--basetemp` and `TMPDIR` inside the scratch dir, under `timeout -k 5 <limit>`. `du` and `cp` run under `timeout`. `/app` is never the working directory; nothing is written to `/logs/*`.
4. Host: the model receives the exit code and ONLY the last 3,000 characters of the output (a fixed prefix marks truncation). The step log holds counts only; the full output is discarded.
5. Container: always delete the scratch dir and verify it is gone, then scan `/app`, `/tmp`, `/var/tmp`, `/dev/shm`, `/logs/agent`, `/logs/artifacts`, `/staging`, `$HOME` for a regular file whose SIZE equals a staged file's size and whose SHA-256 equals its hash. The claim is exactly: **no byte-identical copy of a staged file in those places**; renamed copies are found, reformatted, encoded or partial ones are not. The scan is bounded (300,000 entries, 20 s inside the script, 40 s exec limit) and reports `scan_incomplete` when a budget is hit, the scan did not run, or a candidate-sized file could not be read (walk errors elsewhere are recorded, not failing). Cheap by construction: only candidate-sized files are hashed. A remaining scratch dir, a hit or an incomplete scan means `cleanup_ok = false`: the agent stops with `HarborRunTestsCleanupError`, the kill and purge still run, and the row is not scored (`run_tests_cleanup_not_verified` or its own label `run_tests_scan_incomplete`). The scan failing closed is attrition of S1 rows by design; it is reported and never loosened.

**Time bound of one call (computed from the code's timeouts, enforced by exec timeouts; assumes Harbor honours `timeout_sec`, unverified):** setup 30 + upload 30 + prep 90 (du 10, copy 30, overlay 30, find/rm 10, slack) + kill grace/slack 10 + removal 30 + scan 40 = **230 s** plus the pytest limit (60 s) = at most 290 s. A call is refused unless at least 240 s of wall budget remain (230 + a 10 s minimum test time), and the pytest limit is clamped to `remaining - 230`, so a call that starts finishes inside the 1,200 s episode wall budget by construction. Harbor's own agent timeout in the generated `task.toml` is **1,800 s** (read-only look at one generated task; `[agent] timeout_sec = 1800.0`, same for the verifier), larger than the 1,200 s S0 wall budget, so Harbor's timeout does not cut an episode inside the budget; the post-loop kill and purge (worst case about 125 s) also fit before 1,800 s.

Charges: one step per call (also a refused one), the wall-clock the call takes, and the returned text enters the message history (context and guard count). Cap: 5 calls per task; a sixth is refused without touching the container and still costs a step (such a refused call is not a cleanup failure; tested through the real tool and the real classifier). Failed attempts of the model request retry (4.2) cost wall time and no steps.

**The leak, stated plainly.** Failing output shows test source lines, assertion values and expected values, as in the original Aider benchmark; the model may fit its solution to that text (hard-coding expected values) and that is part of what S1 is. What the model does not get: the test files at any path after the call, the full output, `test.sh`, tests of other tasks. Whether a solution is a genuine implementation or a fit to leaked values is not decided by the verifier; **every S1 PASS keeps the class PASS and gets a human review** of the agent's own workspace diff (names and hashes are in the row; the researcher may read the agent's solution files, never the test files).

## 3. Frozen parameters (confirmed by the researcher, 2026-12-01)

| Parameter | Value | Note |
|---|---|---|
| Tasks, draw | the 15 of pilot 1, same draw file, pool and manifest pins | section 1 |
| Output cap per request | 4,096 | as pilot 1 |
| Window, guard margin | 32,768, 1,024 | as pilot 1 |
| Request retry K | 2 | section 4.2; failed-attempt tokens charged 0 (accepted) |
| run_tests tail | last 3,000 characters | about 1,000 tokens per call |
| run_tests max calls | 5 per task | |
| run_tests timeout | 60 s per call, clamped to `remaining wall - 230 s` | |
| run_tests limits | workspace copy refused above 20 MiB; at most 50 staged files, 2 MiB | |
| Model seed root | S0 and S1: 20261201; S0r: 20261202 | fresh, not pilot 1's; arms of one block share the run id and so the per-task base seed |
| Sampler, timeout, serving, GPU | as pilot 1 (temperature 0.6, top-p 0.95, top-k 20, 180 s provider timeout, `-c 32768`, one slot, L40S) | same GPU type for all jobs |
| Paired blocks | 15 jobs, one task each (indices 0 to 14) | section 7 |
| S0r chunks | 5 jobs of 3 tasks (0-2, 3-5, 6-8, 9-11, 12-14) | section 7 |

## 4. Changes to the agent and classification

### 4.1 Classes and views

Classes are pilot 1's (`PASS`, `FAIL`, `UNSCORED_PROTOCOL`, `UNSCORED_CONTEXT`, `UNSCORED_PROVIDER`, `UNSCORED_HARNESS`), the same decision tree, the same retry rule for harness failures only (once, attempt index 1, pristine workspace), the same stop rules (per arm results directory; a stop in either arm ends the block). New integrity rules (a numeric reward is not scored if they fail; the row becomes `UNSCORED_PROTOCOL` with an anomaly label): an S0 or S0r row with any run_tests activity (`run_tests_in_s0_arm`); an S1 row without a run_tests record in the trial result metadata (`run_tests_record_missing`); an S1 row whose metadata shows a failed or never-finished cleanup or any residue hit (`run_tests_cleanup_not_verified`); an incomplete residue scan (`run_tests_scan_incomplete`). The workspace-tamper review flag no longer fires on VERIFIER ARTIFACTS: a file with the same relative path and the same sha256 as one of the task's verifier test files, and `.pytest_cache`/`__pycache__` content, are counted separately in the row (`verifier_artifacts`: test files, cache files); a file with the verifier's name but other content, or with identical bytes under another name, is still flagged. (Pilot-1 correction: the 11 flagged `<task>_test.py` files in pilot 1 were byte-identical to the verifier's own files, not written by the model; see the pilot-1 result note.) Review labels that keep the class: S1 tool called but never got a successful run (`run_tests_tool_never_ran`, the arm behaved like S0), staged set differs from the verifier's (`run_tests_staged_set_differs_from_verifier`). The metadata copy in Harbor's `result.json` is authoritative; the step log in `/logs/agent` is agent-writable and descriptive only.

Per arm, three denominator views as in pilot 1 (scored only, pass of all attempted with unscored as not passed, pass plus unscored), each with exact (Clopper-Pearson) and Wilson 95% intervals for that arm alone. No single headline rate.

### 4.2 Request retry (all arms)

When the server answers HTTP 500 and the error text contains the exact substring `does not match the expected peg-native format`, the agent re-sends the SAME messages, up to K = 2 times; any other error is not retried. The wording is **observed in pilot 1** (4 of 15 runs: dominoes, phone-number, sgf-parsing, tree-building; short generation of 44 to 129 tokens after a normal terminal call, at requests 20, 42, 17 and 18); its cause is not established. Each retry is a new request with a new seed (the client advances its seed; a replay of the same seed would likely reproduce the same sample). A failed attempt returns no usage, so its tokens are not observable and are **charged as 0** to the token budget (accepted; the tokens of the attempt that succeeds count as usual; the wall time of every attempt is charged). Each attempt is a `model_retry` step row (counts only); the total is `aas_provider_retries` in the metadata and `provider_retries` in the row, and the paired table reports retry counts per arm. If retries run out the run ends as before: `UNSCORED_PROVIDER`. Some pilot-1 PROVIDER rows may become scored rows in pilot 2; that is a change of the S0 arm and is reported as such.

## 5. Paired comparison (descriptive)

Input: the final row of each arm for each of the 15 tasks. Tables by `10_summarize_paired.py`, which refuses (with a message naming the tasks) unless the arms cover exactly the same tasks without duplicates, and unless the results directories have the same draw, pool, cap, commit and settings and differ only where allowed (section 2):

1. Per-task table: arm run first (S0-first or S1-first, from the draw index), S0 class, S0r class, S1 class, retries S0/S1, tokens, wall seconds, review flags, S1 run_tests calls, first and last test result (passed/failed counts).
2. **S0 versus S1, scored in both**: 2 x 2 counts: both pass, S0 only (`b`), S1 only (`c`), neither; discordant pairs `b + c`.
3. **S0 versus S1, all attempted, unscored counted as not passed**: the same 2 x 2 over all 15 tasks.
4. **Noise reference S0 versus S0r**: the same two 2 x 2 tables for the same strategy run twice. Read S0 versus S1 against it.
5. Tasks with an unscored arm, with their classes; retries per arm and the tasks that needed them.
6. S1 tool use: tasks with at least one call, total calls, tasks with calls but no successful run, tasks whose last run_tests showed no failure yet the class is not PASS.
7. Per-arm summaries (counts, three views, intervals).

Exact McNemar-style counts only: `b` and `c` are reported, no p-value, no test statistic, no interval for a difference, no "improvement" wording. With 15 tasks and an S0 that passed 0 of 10 scored tasks in pilot 1, few discordant pairs are expected; the tables are a description, not a test.

## 6. What a result would and would not show

| Observed | Shows | Does not show |
|---|---|---|
| `c > 0, b = 0` (S1 passes where S0 did not) | In this setup the S1 agent, after seeing test output, produced solutions that pass the verifier on `c` tasks where the S0 attempt did not. If S0 versus S0r shows no flips, the `c` is more than one extra flip of the same strategy. | That feedback causes it (S0 and S1 differ also by prompt, tool list and context length; S0r is one extra sample, not a distribution); that it generalises; that the solutions are genuine rather than fitted to leaked expected values (review needed); a rate. |
| `b > 0` (S0 passes where S1 did not) | Such flips happen under this setup. | A harm of feedback: the same flips may appear between S0 and S0r. |
| S0 versus S0r has discordant pairs | The size of run-to-run flipping of one strategy on these tasks, as counts; a difference S0 versus S1 of similar size is not distinguishable from it. | A noise distribution (one extra sample per task; S0r runs later in time and cannot be time-paired with S0). |
| `b = c = 0` or few scored pairs | Almost nothing; at S0 floor level a null is uninformative. | That feedback does not help. |
| Many unscored rows | The infrastructure and interface failure shares of each arm. | Anything about passing. |
| Tool calls rare or never made | How this model uses an optional tool. | Anything about what feedback would do if used. |
| An integrity anomaly (residue hit, cleanup failure, incomplete scan, unexpected verifier file) | A defect of the S1 mechanism or isolation, to be fixed before any claim. | The affected rows are not evidence about the strategy. |

## 7. Order of runs and time bounds

**Paired blocks first, then the S0r pass.** Each paired block is ONE task run under both arms back to back; the arm run first alternates with the draw index (even index S0 first, odd index S1 first: 8 tasks S0-first, 7 S1-first). Why: both arms of a task share a node, GPU state, server process and time window, so cluster and time effects fall inside each pair; alternating the first arm balances order effects; running a whole S0 arm first would let S0 results be seen before S1 starts (researcher freedom) and would put arm and calendar together; alternating whole chunks was rejected because it pairs a task's two trials across jobs and nodes. The S0r pass runs after all paired blocks (sorted task order, S0 only): it is NOT time-paired with S0, which is a stated limit. It uses a different model seed root so that it is a new sample of the same strategy, not a replay.

**Time bound, explicit.** Per trial, worst case from configuration (no hung-verifier case, see below): agent wall budget 1,200 s (run_tests calls fit inside it by construction, section 2.1) + post-loop kill and purge worst case 125 s (two passes of 30 + 1.5 + 30 s exec limits) + container start and verifier 90 s (lifecycle job 5049003 took 127 s in total including server start and a 43 s agent run, so at most 84 s for server start, container start and verifier) = **1,415 s**. Per job: server start and readiness 180 s (the lifecycle logs show about 2 minutes in total; 3 minutes used).

| Job | Trials (incl. one harness retry) | Worst case | Margin to 02:00:00 |
|---|---|---|---|
| Paired block, 1 task | 2 + 1 = 3 | 3 x 1,415 + 180 = 4,425 s = 73.8 min | 46 min |
| (rejected) paired block, 2 tasks | 4 + 1 = 5 | 5 x 1,415 + 180 = 7,255 s = 120.9 min | negative |
| S0r chunk, 3 tasks | 3 + 1 = 4 | 4 x 1,415 + 180 = 5,840 s = 97.3 min | 22.7 min |
| (rejected) S0r chunk, 4 tasks (pilot 1's size) | 4 + 1 = 5 | 7,255 s = 120.9 min | negative |

A 2-task paired block without a retry (4 trials, 5,840 s = 97 min) would fit, but with the single allowed harness retry it does not, so blocks are 1 task; pilot 1's 4-task chunks (with its more optimistic 1,321 s per trial formula) had only a 7 min margin and the S0r chunk of 4 is rejected on the same arithmetic. Total: **20 jobs** (15 paired + 5 S0r), submitted one at a time (QOS `short` allows one submitted job). The runner and the sbatch refuse larger blocks (`MAX_PAIRED_BLOCK_TASKS = 1`, `MAX_REPLICATE_CHUNK_TASKS = 3`). Limits of the bound: the verifier's own timeout in `task.toml` is 1,800 s, so a hung verifier could exceed any bound (pilot-1 verifier runs took seconds; unobserved otherwise); Harbor honouring `timeout_sec` for exec calls is assumed; a job that times out is incomplete (runner exit 4) and resumable, never silently partial. Typical times are far lower: pilot-1 chunks of 4 trials took 7 to 19 minutes.

Resume: job k starts only if the previous job's summary says `complete`; finished (task, arm) rows are skipped; a stopped block resumes without changing the order. The arms share one pristine workspace snapshot per task (`<root>/pristine/<task>`). Cluster finding (model-free probe lifecycle): the verifier copies its own test file into the bound `/app` and leaves `.pytest_cache` and `__pycache__`, so after the first arm the workspace is dirty and the second arm's static preflight (verifier test file names absent from the workspace) failed. The runner therefore restores the workspace from the shared snapshot BEFORE the static preflight of every trial (all arms, S0r included), verifies the restored tree equals the snapshot by names and sha256 (`pristine_workspace_unavailable` otherwise), still refuses a first snapshot when any arm already ran on the task, and leaves the task root clean at rest after each trial (also restored before every attempt, as in pilot 1). The agent's final workspace is kept for review in `<root>/<arm>/agent_workspaces/<task>-attempt<k>` (LOCAL-ONLY: it also holds the verifier's test copy and caches); the S1 PASS reviews read these.

## 8. Threats to validity

Small N and wide intervals; one sample per task and arm and a nondeterministic server; the S0r pass gives one extra S0 sample per task (it shows flip counts, not a noise distribution, and is separated in time from S0); the S1 edit is chosen after seeing pilot-1 outcomes on these tasks; S1 changes prompt, tool list and context length together with the feedback; the tool's feedback is a test oracle with leaked expected values, so a pass can be a fit; the retry changes the S0 arm relative to pilot 1; the first real-container run of `upload_dir` and the scratch/scan scripts is the lifecycle probe; the staged test run may differ from the verifier's own invocation (unobserved; the real `test.sh` was not read); verifier isolation rests on configuration plus pilot-1 probes (gate evidence is commit-bound and must be rerun).

## 9. Threat-model addition for run_tests

Added to implementation notes section 9's model (non-adversarial 20B model; goal is to catch accidents and obvious tampering and to measure, not to defeat a determined attacker). Covered by design: test files exist only in a random scratch dir outside `/app` for the duration of one call, in a host temp dir that is deleted, and in the model-visible tail (the deliberate leak); the scratch dir is deleted and its deletion and the absence of byte-identical copies in the agent-readable locations are verified after every call, failing closed; `/app`, `/logs/*` and the verifier directory are never written by the tool (nothing it does can create `reward.*` or `test-stdout.txt`); the copy is refused if it holds symlinks, the agent's hook, config and shadowing files are removed from the copy and stdlib/installed packages take precedence over agent files; the pre-verifier kill and purge run after the last tool call exactly as in pilot 1; the runner cross-checks are unchanged and run on S1 rows too, plus the run_tests metadata checks. NOT covered: agent solution modules (ordinary names) are imported next to the tests and run with them present (an import-time copy that is not byte-identical, or a write by such code, is not found); a detached process from an earlier step that survives (the kill runs only at the end) and reads the scratch files during a call (same uid); copies of test text that are not byte-identical, in the listed roots or anywhere else (the model may also copy leaked text from the tail by hand: the point of S1); `upload_dir` semantics in Harbor 0.23 with the UDS patch (it may route through the `/staging` mount; the scan covers `/staging`, but the behaviour is unobserved); `python3 -m pytest` working in the task container without extra `PYTHONPATH`, and the availability of `timeout`, `du`, `find` there (unobserved); tmpfs space. An agent that reads another trial's artifacts is out of scope as in pilot 1.

## 10. Gates that must be rerun at the final commit

Evidence is bound to the commit hash and the inputs it was produced with; the agent, runner, strategy schema, sbatch and tests changed, so nothing from pilot 1 counts. At the final commit, in this order, each recorded with its job id and evidence file:

1. Unit suite (`python -m pytest -q`) and `bash -n` on every sbatch file in `docs/cluster/aider-pilot`; LF line endings there.
2. Pin recomputation: S0 JSON and rendered prompt hashes (must equal pilot 1's), S1 JSON and prompt hashes (section 2), draw, pool, manifest, task SIF, UDS patch, model, server SIF, Harbor commit.
3. Gate 7, model-free egress/UDS recheck (L40S).
4. Gate 6 isolation probe in argv mode (needs the real Apptainer argv from the lifecycle trial below; confirm S1's mount set equals S0's and pilot 1's; S1 adds no mount).
5. Reward-tamper probe with `AAS_ARGV_JSON`.
6. **Model-free run_tests probe lifecycle (mandatory)**: `10_pilot2_block.sbatch` with `AAS_LIFECYCLE=1` and `AAS_AGENT_IMPORT_PATH=environments.run_tests_probe_agent:RunTestsProbeAgent`. S1 must show 2 `ran` calls with a parsed pytest summary, `cleanup_ok` true, zero residue hits, no incomplete scan, the scratch dir gone, rows classified by the production code with no anomaly other than expected review flags; S0 must show no tool. First real-container exercise of the tool; if it fails nothing else starts. A run in which no call reached `ran` (dead tool) fails this gate.
7. **Real-model lifecycle** of both arms (same sbatch, `AAS_LIFECYCLE=1`, a separate lifecycle results directory, different from step 6's): verifier reward in both arms, no HTTP 400, guard and cap working, kill and purge records present, and for S1 either a clean tool call or a recorded zero-call outcome. S0r needs no lifecycle of its own (same code path as S0).
8. Researcher records: Prof. Abdelrazek informed (as in the pilot-1 pre-condition), freeze commit and values.

Stop rules as in pilot 1 plus: a `run_tests` residue hit or failed cleanup in any trial stops the block and the whole pilot until the researcher decides; it is never loosened.

## 11. Decisions recorded and still open

Recorded (2026-12-01): frozen numbers and seed roots (section 3); S0 replicate added (S0r, seed root 20261202, separate pass); retry token charge 0 accepted; a PASS using fitted expected values stays PASS with human review of every S1 PASS; the generic "limited number of calls" prompt line stays; the model-free run_tests probe lifecycle is mandatory. Open: whether the S0r pass may be dropped if the paired blocks show an infrastructure problem; whether S0r chunks of 3 (not pilot 1's 4) are acceptable (they are forced by the time arithmetic above); what to do if the lifecycle probe shows `upload_dir` unavailable (a different upload route would be a new reviewed change and a new protocol date).

## Freeze record

**Not yet frozen.** To be filled at freeze: freeze commit, pins from step 2 of section 10, job ids of gates and lifecycle runs.
