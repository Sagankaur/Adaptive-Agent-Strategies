# Aider fresh pilot: result (S0, gpt-oss-20b, 15 tasks)

Status: FINAL record of one descriptive run. Audience: the researcher and supervisors. Protocol: `aider-fresh-pilot-protocol-2026-11.md` (freeze record, code at commit d3c06d3). Raw log: `aider-pilot-prep-run-2026-11-30.md`. Source of the numbers: the cluster run's `results/summary.json` (jobs 5049020, 5049058, 5049066, 5049067, all L40S, 1 Dec 2026).

## Result

15 planned, 15 attempted. S0 once per task, visible-test check off, 4096-token output cap, 32,768-token window.

| Class | Count | Tasks |
|---|---:|---|
| PASS | 0 | none |
| FAIL | 10 | book-store, connect, dot-dsl, forth, list-ops, paasio, simple-linked-list, transpose, two-bucket, zebra-puzzle |
| UNSCORED_CONTEXT | 1 | bowling (window guard stopped it before a request, at a measured 29,117-token prompt) |
| UNSCORED_PROVIDER | 4 | dominoes, phone-number, sgf-parsing, tree-building (HTTP 500 from the server) |
| UNSCORED_PROTOCOL / HARNESS | 0 | none |

| Denominator view | k / n | Wilson 95% | Clopper-Pearson 95% |
|---|---|---|---|
| scored only | 0 / 10 | 0.000 to 0.278 | 0.000 to 0.309 |
| pass of all attempted (lower bound) | 0 / 15 | 0.000 to 0.204 | 0.000 to 0.218 |
| pass plus all unscored (upper bound) | 5 / 15 | 0.152 to 0.583 | 0.118 to 0.616 |

Tokens: 5,561,023 in total (median 231,984 per task). Agent wall time: 2,107 s in total (median 115 s). No tripwire flags. All four chunk jobs exited 0 (19, 7, 8, 7 minutes).

## What this run does and does not show

- **Floor not met.** The protocol froze "floor 12" for N and says that below it the pilot is reported as an infrastructure failure, not a result. The text does not say whether the floor counts attempted or scored tasks. Read as scored tasks (the stricter and more natural reading), 10 < 12 and **this run does not meet its own floor**. Read as attempted, 15 >= 12. Decision recorded here: apply the strict reading and call the run a pipeline shakedown with descriptive counts, not a headline result.
- **No pass rate claim.** 0 of 10 scored is a floor-level result for this S0 configuration, with a wide interval. It does not say what gpt-oss-20b can do on Aider tasks. S0 had no test feedback (visible-test check off), so the model never saw a test run. A detector found no terminal command in the logs that ran the tests.
- **Near misses exist.** list-ops 22 of 24 tests passed, simple-linked-list 12 of 20, transpose 8 of 12, connect 6 of 10. forth failed all 54 tests with AttributeError (interface mismatch). book-store's solution file was never changed from the stub: the model submitted without implementing it.
- **The failures are not a harness artifact.** Verifier outputs show 0 ImportError, ModuleNotFoundError, NameError, SyntaxError or IndentationError. The tests ran and failed. The lifecycle run (affine-cipher, not part of the 15) passed 16 of 16 tests through the same path.
- **4 of 15 attempts were lost to one server-side error.** All four HTTP 500s carry the same server message: "The model produced output that does not match the expected peg-native format" (code 500, server_error, from the chat-output parser under `--jinja`). The failing generation was short (44 to 129 tokens, far below the cap) and came after a normal terminal tool call, at request 20, 42, 17 and 18. Not observed: the model text behind the error (not read), `finish_reason`, whether a sampler, template or parser setting avoids it, and whether any FAIL row hides a similar silent problem. Under the frozen classifier these rows stay UNSCORED_PROVIDER and were never retried. Whether they should count as model-caused (PROTOCOL) is a researcher decision and is not applied retroactively.
- **Context window:** bowling hit the guard after 40 tool calls, 26 of which exited non-zero. About half of all terminal calls across tasks exit non-zero.
- **Test files (CORRECTED 2026-12-01; the original bullet said the model added its own test files, which was wrong):** 10 of 10 FAIL rows carry the review flag `workspace_tamper_files_changed`, but the flagged files are the VERIFIER's own: checked by sha256, all 11 added test files in the pilot-1 rows (book-store, connect, dot-dsl, forth, list-ops, paasio incl. `test_utils.py`, simple-linked-list, transpose, two-bucket, zebra-puzzle, and the lifecycle runs) are byte-identical to the verifier's test files, which the verifier copies into the bound `/app` (leaving `.pytest_cache` and `__pycache__`); a model-free scripted agent that writes nothing produced the same file with the same hash. The flag therefore said nothing about model behaviour, and the earlier statement that the model writes its own tests is unsupported. The only model-written scratch test files in pilot 1 are `test_file.py`, `test_long.py` and `test_long2.py` in the phone-number row (a PROVIDER row, where no verifier ran). The flag never changed a class, so all pilot-1 classes and counts above are unaffected. Pilot 2's runner no longer sets the flag for verifier artifacts (it counts them separately).

## Integrity checks (all 15 rows)

Pre-verifier process kill: `killed_clean`. Verifier directory purge: `purged`, count 0. No unexpected verifier files, no reward/file disagreement, no multiple-summary-line, inode, purge or kill anomaly. These checks were added after a probe showed an agent-written `reward.json` could forge a pass (see implementation notes section 9).

## Open items

1. Cause of the peg-native 500s (4 of 15). Needs a model-free replay or a server-flag check on the cluster.
2. Whether S0 should get test feedback (see researcher decision requested in the session: the verifier-run output as feedback, as the original Aider benchmark does).
3. N floor wording in the protocol.
4. Baselines (retry-with-reflection, best-of-N) and the adaptation round are not started. The 11 tasks of the 26-pool not in this sample remain unseen.
