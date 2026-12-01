# Fresh Aider Polyglot Python pilot with S0: pre-declared protocol (2026-11)

**Status:** DRAFT v2 (2026-11-29), written before any task is drawn, generated or run; NOT approved; the independent review returned NO-GO on freezing until the gates in section 5 are met. Values marked **[TO FREEZE]** are filled in by the researcher (she owns N, SEED, seed root and output cap), dated, and committed. **Freeze commit: [TO RECORD]**. After the freeze nothing here changes because of a result; a later change is dated, says what changed, and is written without reference to which outcome it would favour. No performance claim is made.

**Terms.** *S0*: the frozen default strategy (`strategy_schema/defaults.py`). *Nudge*: the agent's fixed user message "Protocol error: return a terminal or submit tool call." sent after a reply with no tool call. *Tripwire*: per-command log flags for URL/IP/namespace/mount patterns. *UDS patch*: the local patch making Harbor's Apptainer control channel a private Unix socket (`harbor-egress-safety-2026-11.md`). *Lifecycle check*: one real-model trial on a task outside the sample that tests the whole path. *P-M2*: the Terminal-Bench Pro image/licence gate (`DECISIONS.md`). *Q9*: the model-choice question for Prof. Abdelrazek (`DECISIONS.md`, entries 23 and 24).

## 1. Purpose and limits

**Purpose.** The first scored run of the stack: **S0 minus the visible-test check** (the check is a no-op, see 2.3), pinned local gpt-oss-20b, Harbor's official verifier, one attempt on each of N fresh Aider Polyglot Python tasks. It records per task pass or fail, tokens and wall time.

**Can show.** How many attempts yield a verifier outcome and how the rest fail; a descriptive pass count for this model, setup and sample; cost per task.

**Cannot show.** A benchmark score, a capability estimate, any effect of strategy adaptation (S0 is the only arm), a model comparison, or anything about Terminal-Bench 2 or Pro. No power calculation, no significance test; intervals only show how wide the uncertainty is.

**Why not rerun the earlier pilot.** It (`aider-six-task-pilot-2026-11-19.md`) gave no verifier reward: three invalid-JSON tool-call errors, one context-related HTTP 400, and one verifier harness failure (Poker, first trial), at an 8,192-token window. Task-free checks since then (`aider-tool-protocol-diagnostic-2026-11-20.md`, `s0-history-check-v2-protocol-2026-11.md`) suggest the output cap and window as contributors but did not establish a cause.

## 2. Frozen design choices

### 2.1 Task population, lifecycle task and draw

- Source: `Aider-AI/polyglot-benchmark` commit `7e0611e77b54e2dea774cdc0aa00cf9f7ed6144f` (the earlier pilot's, so the attempted and excluded lists stay valid). Population: the 34 names under `python/exercises/practice`, from Git tree metadata only.
- Excluded before any draw, from names alone: the 4 attempted IDs (`hangman`, `poker`, `rest-api`, `variable-length-quantity`; never rerun) and the 2 lyric IDs (`beer-song`, `food-chain`).
- **Pre-draw title rule (proposed, researcher to confirm):** also exclude any remaining name whose title denotes reproducing a song or nursery-rhyme text (`twelve-days`, `house`, `bottle-song` if present). Basis: same category as the two named exclusions, judged from the title only. If the researcher declines, this rule is dropped and the post-draw metadata check below is the only screen. Either way the rule is fixed before the draw.
- **Lifecycle task:** the first name in sorted order of the list after the exclusions above. It is removed from the pool **before** drawing, selected by a rule independent of the draw, and never scored.
- **Draw pool** = at most 27 names (28 minus the lifecycle task, minus any title-rule exclusions); sorted. `random.Random(SEED).sample(pool, N)`, **SEED = [TO FREEZE]**, **N = [TO FREEZE]**. Names not drawn are simply unused. Record the Python version and SHA-256 of the sorted pool list in the freeze commit; the draw script is committed with them. Run tasks in sorted order of the drawn IDs.
- After the draw only the earlier metadata-only audit (instructions, `config.json`) is allowed, to apply the lyric rule. A task so removed is recorded as a safety exclusion, not replaced; the denominator falls by one. No other post-draw exclusion.
- **Recommended N = 20, floor 12.** Reasons: the pool is large enough that N = 20 needs no replacement. Cost anchors: the earlier pilot used 50 model calls in five trials (four tasks; Poker had two trials), mean 42,100 input and 4,563 output tokens per trial. Per task, trials used 6 to 10 calls per task (Hangman 10, Rest API 6, VLQ 9) except Poker, 25 calls over two trials. Those stopped early; a trial to the 60-step limit costs more and is bounded only by the 1,200 s wall limit. Worst-case agent time is 20 x 1,200 s = 6.7 h plus start-up; no expected time is claimed. Generation speed in `gpt-oss-tool-context-diagnostic-2026-11-19.md` (RTX Pro 6000, rows 8,192/4,096 to 32,768/24,576) was 255 to 282 tok/s on synthetic prompts; real-turn speed is unmeasured. For scale only: 10 passes of 20 gives a Wilson 95% interval of about 30% to 70%. No power claim.

### 2.2 Model, serving, window, cap

- Model `ggml-org/gpt-oss-20b-GGUF` rev `41e8a94d15d62070b36cf4553a0250717ecf46b8`, SHA-256 `27cd6c43...e35901`; llama.cpp CUDA 12 `b11515` SIF SHA-256 `dd811016...957d56`; Harbor 0.23.0 at `1e5c5c6db929a10a140d05e606882c671ae20729`; UDS patch `cc0aa94d...fd48f`; Python task SIF `1188aca0...ec56d8`. Full values are in the earlier report. Localhost only, one slot, `--jinja`, `-ngl 999`.
- **Window `-c 32768`, fail closed on `/props` n_ctx.** The 8,192 window left little room with full history. The v2 check ran 8 conversations at 32,768: no guard stop, at least 33.7 GiB VRAM free on an L40S, all reached `submit`. It never approached the limit, so behaviour near the window is untested; 65,536 is not needed.
- **Sampler:** temperature 0.6, top-p 0.95, top-k 20, non-streaming, 180 s provider timeout. **Seed root [TO FREEZE]**, fresh (not 20261119).
- **Output cap per request: [TO FREEZE], recommended 4,096; 1,024 is the tested fall-back** (the only value with task-free evidence: 23/24 valid first terminal calls). The Harbor agent as written sends `max_tokens = 64,000 - used` per request, above the window; the earlier HTTP 400 may be related (unverified). Real turns may write whole files in one call, so 1,024 might truncate; 4,096 is untested on real turns. A **pre-request window guard is mandatory**: stop before any request if measured prompt + cap + 1,024 margin >= 32,768, record its own outcome (`UNSCORED_CONTEXT`, guard).

### 2.3 S0, prompt and plain-text replies

- S0 budgets unchanged: full history, 60 steps, 64,000 output-token budget, 1,200 s wall, 120 s command timeout, `max_observation_chars` 4,000. S0 JSON SHA-256 (of `s0().to_json() + "\n"`, the method the sbatch uses) pinned to `0baa253b86c23baa50feb6269eae89227df6adea0299638ad9e704cf40d6ecac` (60 steps, 64,000 tokens at the pushed commit); any difference stops the run.
- **Correction (2026-11-30, pre-pilot run).** The value `f188aec0...48c273a` quoted earlier in this protocol (full value `f188aec01596b279f90867a9c7770935d4a7f917d8da0bc402631c86d48f273a`, also quoted in `aider-six-task-pilot-2026-11-19.md`, which is left unchanged as a record) is the hash of the OLDER S0 configuration with `max_steps` 40 and `max_tokens` 200000, reproduced from an old checkout. It does not describe the 60-step, 64,000-token S0 used here. The older report's statement about its own S0 stays true for that run only.
- **Prompt.** Not "unchanged text only": `environments/harbor_agent.py` (about lines 257 to 262) renders S0 and **appends** "Use the terminal tool for task work. Never inspect hidden tests, verifier files, or reward data. Call submit only when finished.", then the task instruction and setup-probe results as user messages. The exact rendered system prompt (hash) and the instruction template are recorded; their hashes must match between the lifecycle check and the sample. The v2 four-terminal-call instruction was task-free only and is not used.
- **Plain-text replies.** v2: 3 of 43 requests were short prose instead of `submit` (stop, 11 to 12 tokens), all recovered after the nudge. The agent nudges after **every** no-tool reply (not once), each costing one of the 60 steps, with no cap. Pre-declared: agent unchanged on this point; every no-tool reply and nudge is counted per task and reported; tasks ending without `submit` after an unanswered no-tool reply are listed. A nudge cap would need an agent edit and a new protocol date.
- **Visible-test check.** S0 lists `run_visible_tests`, but `AAS_CHECK_RUN_VISIBLE_TESTS` was never set, so the agent logs a skip with exit 0. It stays unset; "S0" here always means S0 minus this check. Enabling it needs a safe command and a new protocol date.

### 2.4 Budgets, network, verifier, tripwire

- One attempt per task, sequential, `n_concurrent_trials=1`. Budgets as S0.
- Network `no-network` for environment, agent and verifier in each `task.toml`; Apptainer `--net --network none --writable-tmpfs --containall`, no fakeroot, private UDS. "Verified" means the model-free egress/UDS recheck passed on the same node type, SIF and patch before each chunk; there is no per-trial external probe (state this in the report). Earlier jobs showed empty cgroup limit files, so no hard CPU/RAM enforcement is claimed.
- Verifier: Harbor's official verifier, no Oracle, no reference solution, no `.meta/example*`. Score = verifier reward only.
- Tripwire: counts per task are reported. A `namespace_tool` or `mount_tool` flag stops the run automatically; URL/IP flags are reported and reviewed by the researcher between chunks (the run itself does not pause).

## 3. Outcome classes

| Class | Meaning | In pass/fail count |
|---|---|---|
| `PASS` / `FAIL` | Verifier returned a numeric reward | Yes |
| `UNSCORED_PROTOCOL` | Model/agent interface failure: invalid tool-call JSON, empty command, limit reached without reward | No |
| `UNSCORED_CONTEXT` | Window guard stop or HTTP 400 with a context message (counted with the model/agent interface, not infrastructure) | No |
| `UNSCORED_PROVIDER` | Server error or timeout while the server process was alive | No |
| `UNSCORED_HARNESS` | Not attributable to the model: setup, server or Slurm failure, task image error, verifier could not execute | No |

**Decision tree** (first match from logs, applied by the researcher and recorded with the evidence): (1) numeric verifier reward: `PASS`/`FAIL`. (2) No model request in the step log and the cause is generation, image, server start or Slurm: `HARNESS`. (3) Verifier raised an execution error after a normal agent finish (for example script not executable): `HARNESS`. (4) Guard stop or HTTP 400 naming context or tokens: `CONTEXT`. (5) Other provider error or timeout: server log shows the process alive: `PROVIDER`; process dead or crashed: `HARNESS`. (6) `HarborAgentProtocolError`, empty command, step/token/wall limit without reward, or anything unmatched: `PROTOCOL` (the default, never `HARNESS` without a recorded reason).

- Unscored is neither a zero nor a free exclusion. Report three views: scored only; pass out of N attempted (unscored as not passed, lower bound); pass plus unscored out of N attempted (upper bound). No single headline rate.
- **Retry.** Only `HARNESS` cases from step 2 or 3, once per task, unchanged settings, `AAS_ATTEMPT_INDEX=1` (different model seed, recorded). The original trial stays in the record as its own row. `PROTOCOL`, `CONTEXT` and `PROVIDER` are never retried; a trial with a verifier reward is never retried. A second harness failure ends the task as `HARNESS`.

## 4. Outputs and table

Raw prompts, commands, task files and logs stay on scratch. A sanitized artifact in `docs/experiments/artifacts/` has: commits, script and agent hashes, all pins, S0 and rendered-prompt hashes, cap, seed root, SEED, N, Python version, pool hash and drawn list, Slurm resources, task-package hashes, and rows. No prompts, completions or tool arguments.

Per-task row: task ID, trials (original/retry), class, reward, model calls, input/cached/output tokens, no-tool replies, steps, last action, wall seconds (Harbor trial start to finish), mean model seconds, tripwire flags, exception class and HTTP status, evidence line for the class. Totals: attempted, `PASS`, `FAIL`, each unscored class, total and median tokens and seconds. For k of n scored, and for k of N attempted: exact (Clopper-Pearson) and Wilson 95% intervals. No p-values, no comparison with other benchmarks or the proposal's numbers, no pooling with earlier runs.

## 5. Gates and stop rules

All met and recorded before the first scored episode:

0. **Q9 / model approval recorded** by Prof. Abdelrazek (`DECISIONS.md` entries 23, 24); P-M2 does not apply to this non-Pro benchmark but is stated as not involved. No default; no run without it.
1. Protocol frozen: N, SEED, seed root, cap, title-rule choice filled in, dated, freeze commit recorded; reviewed by Prof. Abdelrazek and an independent reviewer.
2. **Agent code edit** reviewed and merged: per-request output-cap parameter, and the pre-request window guard with its own outcome (`UNSCORED_CONTEXT`); unit test; commit hash; independent review; all hashes recomputed after the edit.
3. **Draw script and pool**: committed in the freeze commit with the pool SHA-256 and Python version.
4. Reviewed source commit supplied as `AAS_EXPECTED_SOURCE_COMMIT`, clean tree, runner hash recorded; hash checks that **compare** (model, server SIF, task SIF, UDS patch, generation manifest, S0, rendered prompt, Harbor).
5. No-Oracle generation succeeds for all drawn IDs plus the lifecycle task; path checks find no `.oracle`, solve script or example file.
6. **Independent verifier-isolation test**, with recorded output: inside the agent's mount, verifier and test files are neither readable nor writable.
7. Model-free egress/UDS recheck under the exact invocation; `/props` n_ctx = 32768; at least 1 GiB VRAM free.
8. **Lifecycle check** (the task from 2.1, real model, verified isolation): a verifier reward is produced, no HTTP 400, the guard and cap work, logs and tokens captured. Not scored or reported as a rate. Fixes are made, dated and hashed before the sample starts; none after.
9. **Slurm.** The sample runs as sequential chunks of 4 tasks (15 tasks: 4, 4, 4 and 3), each its own job, from one frozen draw and one frozen task order. Slurm QOS `short` allows at most 2 h per job (and 1 submitted job, 10 CPUs), so the limit is `--time=02:00:00`. Worst case per task from configured numbers and the lifecycle job (job 5047876, 121 s in total including one server start, one container start and one verifier run): 1,200 s agent wall budget + 121 s = 1,321 s; 4 x 1,321 s = 88.1 min (a chunk of 5 would be 110.1 min, too close to the 120 min limit, and one harness retry would exceed it). Calculation and its limits are in the implementation notes, section 9. Resume rule: chunk k starts only if chunk k-1's summary exists; each chunk re-runs hash and isolation checks; a chunk that fails before its first model request is resubmitted once for its unstarted tasks only; no task is skipped, reordered or replaced.

Stop rules: automatic stop on a tripwire namespace/mount flag, hash drift, VRAM below 1 GiB, or three consecutive `HARNESS` or `PROVIDER` outcomes. That last rule concerns infrastructure only and is never a function of `PASS`/`FAIL`; `PROTOCOL` and `CONTEXT` outcomes never trigger it. No early stopping for good or poor results.

## 6. Threats to validity and what not to do

Small N and wide intervals; a possibly large unscored share (hence three views); model and agent-interface behaviour are mixed (both reported); the cap and window are untested on real turns beyond one lifecycle task; one sample per task and a nondeterministic server; isolation rests on configuration plus a prior probe; the title rule is a judgement from names. Do not: run TB2 or Pro; rerun the four attempted tasks; change the parser, cap or prompt after seeing results and call it the same pilot; replace an unscored, excluded or lifecycle task; compare models; give one headline rate; open test or solution files; claim any effect of strategy adaptation.

## 7. Open decisions (researcher and Prof. Abdelrazek)

1. Q9 and whether gpt-oss-20b is acceptable (gate 0; the earlier Aider and TB2 Entry 26 runs were permitted by the researcher as exploratory, and whether that suffices here is the professor's call).
2. N, SEED, seed root (researcher).
3. Output cap, 4,096 versus the tested 1,024.
4. Title rule on other lyric-like tasks: confirm or drop before the draw.
5. Nudge cap and visible-test check: leave as in 2.3, or amend with a new date.

## 8. Executability gaps in existing scripts (not edited)

- `01_generate_no_oracle_subset.py`: `ELIGIBLE_TASKS` fixed to the four attempted IDs; no input for a drawn list; no draw script.
- `02_run_four_tasks.py`: rejects IDs outside `DEFAULT_TASK_IDS`; hard-codes denominator 6, the exclusion list and seed root 20261119; no attempt-index, cap or retry; statuses do not map to section 3 (no `CONTEXT`/`PROTOCOL` split); breaks the run when Harbor exits non-zero without a result; no cross-chunk resume or three-consecutive stop; no Wilson/exact table; no `finish_reason`.
- `02_four_task_pilot.sbatch`: `-c 8192`; four task names and `aas-source-e094856` hard-coded; hashes printed but not compared; no commit, clean-tree, `/props`, VRAM or isolation checks; 2 h limit.
- `environments/harbor_agent.py`: no output-cap parameter (`_new_model` never sets `max_tokens`), no window guard, uncapped nudges (gate 2).
- `05_s0_history_check_v2.*`: has the hash, commit, n_ctx and VRAM machinery to copy, but is task-free; a template only.

## Addendum (2026-11-29): eligible names checked from tree metadata

The 34 directory names under `python/exercises/practice` at commit `7e0611e77b54e2dea774cdc0aa00cf9f7ed6144f` were listed from public Git tree metadata only (no task content read): affine-cipher, beer-song, book-store, bottle-song, bowling, connect, dominoes, dot-dsl, food-chain, forth, go-counting, grade-school, grep, hangman, list-ops, paasio, phone-number, pig-latin, poker, pov, proverb, react, rest-api, robot-name, scale-generator, sgf-parsing, simple-linked-list, transpose, tree-building, two-bucket, variable-length-quantity, wordy, zebra-puzzle, zipper. This matches the earlier pilot's count of 34.

Consequences for the proposed pre-draw title rule: `twelve-days` and `house` are **not** in the list. `bottle-song` **is**, and by its title it is a song-lyrics task like the two already excluded (`beer-song`, `food-chain`); excluding it gives 27 eligible names. Removing the lifecycle-check task first (alphabetically first of the 27: `affine-cipher`) leaves a draw pool of **26**, so N = 20 would be 77% of the pool, not 20 of 27 as written above. `proverb` (a short traditional rhyme) is not clearly a song; whether to exclude it is left to the researcher and must be decided from the title only, before the draw. The earlier exclusions came from a content audit; this rule is title-only and weaker, so the researcher confirms it before freezing.

## Addendum (2026-11-29): Gate 0 status

The researcher approved `gpt-oss-20b-MXFP4.gguf` for this descriptive pilot on 2026-11-29 (`DECISIONS.md`, Entry 31). Gate 0 is therefore **partly met**: no approval from Prof. Abdelrazek is recorded and Q9 stays open for the main study. Prof. Abdelrazek is to be told in the next update; the pilot does not start if he objects. Gates 1 to 9, and the freezing of N, seed, output cap and lyric rule, are unchanged and still open.

## Addendum: pilot parameter decisions (2026-11-30, status: DRAFT until the freeze commit)

Decided by the researcher ("use recommendation"); reasoning below. Values become binding only when the freeze commit hash is written here. No outcome has been seen for any of these choices.

| Parameter | Value | Reasoning |
|---|---|---|
| N (tasks) | 15 (floor 12) | Pool is 26. With 15 tasks a 95% Wilson interval is about ±25 points at 50% pass, versus ±22 at 20: little gain. The larger reason is reserve: S1 must be tested on tasks the edit never saw, and baselines (B1, B2) cost several times S0 per task. N=15 leaves 11 unseen tasks for the adaptation round; N=20 would leave 6. 15 tasks is 4 chunks of 4, 4, 4 and 3 tasks (2 h limit each, QOS `short`). Floor 12: below that, report as an infrastructure failure, not a result. |
| Seed | 20261130 | Arbitrary, fixed before any run; the draw script records the pool hash and draw hash. A seed has no better justification than being declared in advance. |
| Output cap per request | 4096 tokens (fallback 1024 only if the guard stops on prompt size, not for speed) | gpt-oss-20b emits reasoning text before a tool call; 1024 risks truncating mid-call and producing invalid JSON, which the earlier pilot saw. 4096 fits the 32,768 window with the 1,024 margin and the 64,000-token task budget. |
| Lyric rule | Keep the three already excluded (beer-song, food-chain, bottle-song). Keep proverb. | The exclusion concerns tasks whose text a model can recall verbatim. proverb builds a sentence list from input; that is logic, not recall. Revisit if the draw includes it and the run looks like recall. |
| GPU | L40S, the same type for all chunks | 48 GB holds the MXFP4 20B model plus a 32k context. Mixing GPU types across chunks would confound time and possibly output. Check `sinfo` availability before submit; if L40S is unavailable, switch the whole run, not one chunk. Availability is an assumption I have not checked. |
| Visible-test check in S0 | OFF | The Aider tests are the verifier. Letting the agent run them requires them in its workspace, which contradicts gate 6 (verifier isolation). The pilot S0 is "S0 minus run_visible_tests" (DECISIONS.md Entry 31). |

## Addendum: freeze record (2026-12-01; status: FROZEN for the code and values below, run not yet started)

Code frozen at commit `d3c06d36d6fb215f05c1b50d4914215ea3f46ec3` (branch experiment-aider-nonqwen-pilot). The cluster checkout is at that commit with a clean tree. Later commits on the branch are docs only; the run uses the cluster checkout, not the branch head.

| Item | Value |
|---|---|
| N / seed / seed root | 15 / 20261130 / 20261130 |
| Draw sha256 | ff4e687c523ed61a7a91897da6eafe46c07bac6c47baf5ee6a9770f9d2367ca6 |
| Pool sha256 (26 tasks) | 8c686324ff2a36b71d10e9dbcfc530a47ecf191fe0fe12b9f817e5a806e2d2f3 |
| Sample | book-store, bowling, connect, dominoes, dot-dsl, forth, list-ops, paasio, phone-number, sgf-parsing, simple-linked-list, transpose, tree-building, two-bucket, zebra-puzzle (lifecycle task: affine-cipher, never scored) |
| Chunks | 4, 4, 4, 3 (indices 0-3, 4-7, 8-11, 12-14); 2 h per job (QOS short) |
| Output cap | 4096 tokens per request |
| GPU | L40S for all chunks |
| Task manifest sha256 | b58dd8abda30b088584e2307cb5907bca4cbced3e3004a888e715ce922e3e9d1 (task root regenerated, byte-identical manifest) |
| Task SIF / UDS patch sha256 | 1188aca02532530596e5e2c4642244ebb1020469ef489fe60ed55a5ea8ec56d8 / cc0aa94d13de99681d727b110e96e36ed246a8085a851f25a40d659f919fd48f |
| S0 sha256 | 0baa253b86c23baa50feb6269eae89227df6adea0299638ad9e704cf40d6ecac (60 steps, 64,000 tokens, 1,200 s; visible-test check off) |
| System-prompt sha256 | d83c69932d1fb64eae533f10236997d5d8beb5a76a424764f81f816edc3e6652 |
| Gate evidence (all validated at this commit, no provisional flag) | gate 7 (job 5048992), gate 6 argv-mode final, reward-tamper probe (job 5048996), lifecycle rerun (job 5049003: PASS with review flag, kill/purge records present, verifier still produced its files) |

Known limits carried into the run (see implementation notes section 9): a determined adversarial agent is out of scope; the pre-verifier kill and purge were observed to work in one probe and one lifecycle run, not shown to always work; tests/conftest tampering that yields a genuine pass is only flagged for review; only one sample task was used for the isolation probes; the lifecycle run did not exercise the context-window guard or an agent-exception path (Harbor skipping the verifier after an exception is unobserved); evidence expires after 6 h and needs regenerating for later chunks.

Pre-condition recorded in DECISIONS.md Entry 31: Prof. Abdelrazek is to be informed, and the pilot does not start if he objects. As of this record no reply from him is on file.
