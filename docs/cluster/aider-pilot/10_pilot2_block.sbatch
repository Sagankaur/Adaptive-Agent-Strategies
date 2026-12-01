#!/bin/bash
# One BLOCK of pilot 2 (S0 vs S1 on the same 15 tasks, gpt-oss-20b). Protocol:
# docs/experiments/aider-pilot2-protocol-2026-12.md. Derived from 06_pilot_chunk.sbatch (pilot 1 stays unchanged).
# NOT approved to run until the protocol's gates are recorded at THIS commit.
# A block = ONE task run under BOTH arms back to back (arm order alternates by draw index: even index S0 first),
# through 06_run_pilot.py run2 -> `harbor run`; nothing else runs task code. AAS_REPLICATE=1 instead runs the S0r
# noise-reference pass: S0 only, up to 3 tasks (AAS_CHUNK_INDICES like 0-2), results in <root>/S0r, with its own frozen
# seed root in AAS_SEED_ROOT. Time bounds (protocol section 7): paired block 3 trials worst case, S0r chunk 4 trials. GPU: no default and no #SBATCH --gpus line.
# Submit with   sbatch --gpus=<type>:1 10_pilot2_block.sbatch   and set AAS_GPU_TYPE=<same type> (pilot 1 used L40S).
# Required environment (no defaults for frozen or pinned values):
#   AAS_EXPECTED_SOURCE_COMMIT, AAS_DRAW_JSON, AAS_CHUNK_INDICES (one index like 4; with AAS_REPLICATE=1 up to 3 like 0-2; not with AAS_LIFECYCLE=1),
#   AAS_RESULTS_DIR (pilot-2 results ROOT; arms use <root>/S0 and <root>/S1; must NOT be pilot 1's results dir),
#   AAS_MAX_OUTPUT_TOKENS, AAS_SEED_ROOT, AAS_GPU_TYPE, AAS_EXPECTED_DRAW_SHA256, AAS_EXPECTED_POOL_SHA256,
#   AAS_EXPECTED_TASK_SIF_SHA256, AAS_EXPECTED_PATCH_SHA256, AAS_EXPECTED_MANIFEST_SHA256,
#   AAS_EXPECTED_S0_SHA256, AAS_EXPECTED_S1_SHA256 (sha256 of strategy.to_json() + newline, per arm),
#   AAS_EXPECTED_SYSTEM_PROMPT_SHA256_S0, AAS_EXPECTED_SYSTEM_PROMPT_SHA256_S1,
#   AAS_PROVIDER_RETRY_MAX, AAS_RUN_TESTS_MAX_CALLS, AAS_RUN_TESTS_TAIL_CHARS, AAS_RUN_TESTS_TIMEOUT_S (frozen),
#   AAS_TAMPER_EVIDENCE, AAS_ISOLATION_EVIDENCE, AAS_EGRESS_EVIDENCE (gates 6/7, rerun at this commit),
#   (optional, ONLY with AAS_LIFECYCLE=1: AAS_ALLOW_PROVISIONAL_GATE6=1, AAS_LIFECYCLE_RESULTS_DIR),
#   AAS_EVIDENCE_MAX_AGE_HOURS, and AAS_PRIOR_CHUNK_SUMMARY (RESULTS/block-summaries/block-*.json of the previous
#   block, complete=true) or AAS_FIRST_CHUNK=1 for the first block.
#SBATCH --job-name=aas-aider-pilot2-block
#SBATCH --output=/scratch/%u/aider-pilot/fresh/p2-slurm-%j.out
#SBATCH --error=/scratch/%u/aider-pilot/fresh/p2-slurm-%j.err
#SBATCH --partition=gpu
#SBATCH --qos=short
#SBATCH --cpus-per-task=8
#SBATCH --mem=64G
#SBATCH --time=02:00:00

set -eo pipefail
source /etc/profile
set -euo pipefail
log() { echo "[$(date -Is)] $*"; }
module load apptainer/apptainer

SCR=/scratch/$USER
ROOT=$SCR/harbor-smoke
STAGE=$ROOT/egress-probe
FRESH=$SCR/aider-pilot/fresh
SOURCE=${AAS_SOURCE:-$FRESH/source}
TASKROOT=${AAS_TASKROOT:-$FRESH/tasks_no_oracle}
OUT=$FRESH/runs/${SLURM_JOB_ID}
# Shared across chunks and resubmissions: final rows, attempts, chunk summaries (resume + stop-rule streak).
if [ "${AAS_LIFECYCLE:-0}" = 1 ]; then RESULTS=${AAS_LIFECYCLE_RESULTS_DIR:?separate directory for the lifecycle run}; else RESULTS=${AAS_RESULTS_DIR:?pilot-2 results root (no default)}; fi
[ "$RESULTS" != "$FRESH/results" ] || { echo "pilot1_results_dir_refused"; exit 2; }
MODEL=$SCR/models/gpt-oss-20b-MXFP4.gguf
MODEL_ID=/models/gpt-oss-20b-MXFP4.gguf
SERVER_IMAGE=$SCR/images/llama-server-cuda12-b11515.sif
TASK_IMAGE=$ROOT/images/aider-python311-buildpack-jammy.sif
PATCH_FILE=$STAGE/harbor-0.23.0-uds.patch
BOOTSTRAP=$STAGE/04_aider_harbor_bootstrap.sh
VENV=$SCR/venvs/harbor-0.23.0
PYTHON=$VENV/bin/python
SITE=$VENV/lib/python3.12/site-packages
PORT=$((30000 + SLURM_JOB_ID % 20000))
SERVER_PID=
VRAM_GUARD_PID=
LOCAL_TMP=
GPU_ID=${CUDA_VISIBLE_DEVICES%%,*}
VRAM_CSV=$OUT/vram.csv

mkdir -p "$OUT" "$OUT/bin" "$RESULTS"
exec > >(tee "$OUT/job.log") 2>&1
export HARBOR_TELEMETRY=off
export PYTHONDONTWRITEBYTECODE=1

cleanup() {
  touch "$OUT/stop-vram-guard" 2>/dev/null || true
  if [ -n "${VRAM_GUARD_PID:-}" ]; then
    kill "$VRAM_GUARD_PID" 2>/dev/null || true
    wait "$VRAM_GUARD_PID" 2>/dev/null || true
  fi
  if [ -n "${SERVER_PID:-}" ]; then
    kill "$SERVER_PID" 2>/dev/null || true
    wait "$SERVER_PID" 2>/dev/null || true
  fi
  case "${LOCAL_TMP:-}" in "/data/$USER/aas-pilot-$SLURM_JOB_ID."*) rm -rf -- "$LOCAL_TMP";; esac
}
trap cleanup EXIT

# ---- required inputs and frozen parameters (fail closed; no defaults for frozen values)
: "${AAS_EXPECTED_SOURCE_COMMIT:?set reviewed source commit}"
: "${AAS_DRAW_JSON:?set frozen draw JSON}"
[ "${AAS_LIFECYCLE:-0}" = 1 ] || : "${AAS_CHUNK_INDICES:?set chunk indices}"
: "${AAS_MAX_OUTPUT_TOKENS:?set frozen output cap}"
: "${AAS_SEED_ROOT:?set frozen seed root}"
: "${AAS_EXPECTED_TASK_SIF_SHA256:?}"
: "${AAS_EXPECTED_PATCH_SHA256:?}"
: "${AAS_EXPECTED_S0_SHA256:?}"
: "${AAS_EXPECTED_S1_SHA256:?}"
: "${AAS_EXPECTED_SYSTEM_PROMPT_SHA256_S0:?}"
: "${AAS_EXPECTED_SYSTEM_PROMPT_SHA256_S1:?}"
: "${AAS_PROVIDER_RETRY_MAX:?frozen request-retry K}"
: "${AAS_RUN_TESTS_MAX_CALLS:?frozen}"
: "${AAS_RUN_TESTS_TAIL_CHARS:?frozen}"
: "${AAS_RUN_TESTS_TIMEOUT_S:?frozen}"
: "${AAS_EXPECTED_MANIFEST_SHA256:?}"
: "${AAS_ISOLATION_EVIDENCE:?gate 6 evidence file}"
: "${AAS_TAMPER_EVIDENCE:?gate 6 reward-tamper evidence file}"
: "${AAS_EGRESS_EVIDENCE:?gate 7 evidence file}"
: "${AAS_EVIDENCE_MAX_AGE_HOURS:?max evidence age in hours}"
: "${AAS_GPU_TYPE:?set the GPU type (no default)}"
: "${AAS_EXPECTED_DRAW_SHA256:?}"
: "${AAS_EXPECTED_POOL_SHA256:?}"
case "$AAS_MAX_OUTPUT_TOKENS$AAS_SEED_ROOT${AAS_CHUNK_INDICES:-}$AAS_PROVIDER_RETRY_MAX$AAS_RUN_TESTS_MAX_CALLS$AAS_RUN_TESTS_TAIL_CHARS$AAS_RUN_TESTS_TIMEOUT_S" in *"[TO FREEZE]"*) echo "placeholder_value"; exit 2;; esac
[[ "$AAS_MAX_OUTPUT_TOKENS" =~ ^[0-9]+$ && "$AAS_SEED_ROOT" =~ ^[0-9]+$ && "$AAS_PROVIDER_RETRY_MAX" =~ ^[0-9]+$ && "$AAS_RUN_TESTS_MAX_CALLS" =~ ^[0-9]+$ && "$AAS_RUN_TESTS_TAIL_CHARS" =~ ^[0-9]+$ && "$AAS_RUN_TESTS_TIMEOUT_S" =~ ^[0-9]+$ ]] || { echo "non_integer_frozen_value"; exit 2; }
[ -f "$AAS_ISOLATION_EVIDENCE" ] || { echo "isolation_evidence_missing"; exit 2; }
[ -f "$AAS_EGRESS_EVIDENCE" ] || { echo "egress_evidence_missing"; exit 2; }
[ -f "$AAS_TAMPER_EVIDENCE" ] || { echo "tamper_evidence_missing"; exit 2; }
# Gate 6 evidence is PROVISIONAL until the lifecycle trial's real Apptainer argv is attached (notes section 9).
# The lifecycle run therefore may accept provisional gate 6 evidence; a scored chunk NEVER may, and refuses the flag.
PROVISIONAL_ARG=()
if [ -n "${AAS_ALLOW_PROVISIONAL_GATE6:-}" ]; then
  [ "${AAS_LIFECYCLE:-0}" = 1 ] || { echo "provisional_gate6_refused_in_scored_mode"; exit 2; }
  [ "$AAS_ALLOW_PROVISIONAL_GATE6" = 1 ] || { echo "provisional_gate6_flag_must_be_1"; exit 2; }
  PROVISIONAL_ARG=(--allow-provisional)
  echo "WARNING: lifecycle run accepting PROVISIONAL gate 6 evidence (no argv comparison yet)"
fi
# Block size is a time bound (protocol section 7): one task per paired block, at most 3 per S0r chunk. Refuse before any work.
if [ "${AAS_LIFECYCLE:-0}" != 1 ]; then
  if [ "${AAS_REPLICATE:-0}" = 1 ]; then
    [[ "$AAS_CHUNK_INDICES" =~ ^([0-9]+)(-([0-9]+))?$ ]] || { echo "replicate_indices_must_be_a_range"; exit 2; }
    [ $(( ${BASH_REMATCH[3]:-${BASH_REMATCH[1]}} - ${BASH_REMATCH[1]} )) -le 2 ] || { echo "replicate_chunk_over_3_tasks"; exit 2; }
  else
    [[ "$AAS_CHUNK_INDICES" =~ ^[0-9]+$ ]] || { echo "paired_block_must_be_one_task"; exit 2; }
  fi
fi
if [ "${AAS_REPLICATE:-0}" = 1 ] && [ "${AAS_LIFECYCLE:-0}" = 1 ]; then echo "replicate_is_not_a_lifecycle_mode"; exit 2; fi
# A replaced agent (scripted probe) is allowed in lifecycle runs only; refuse before any work.
if [ -n "${AAS_AGENT_IMPORT_PATH:-}" ] && [ "${AAS_LIFECYCLE:-0}" != 1 ]; then echo "agent_import_path_refused_in_scored_mode"; exit 2; fi
[ -n "${CUDA_VISIBLE_DEVICES:-}" ] || { echo "no_gpu_allocated_submit_with_gpus"; exit 2; }
if [ "${AAS_FIRST_CHUNK:-0}" != 1 ]; then
  [ -n "${AAS_PRIOR_CHUNK_SUMMARY:-}" ] && [ -s "$AAS_PRIOR_CHUNK_SUMMARY" ] || { echo "prior_chunk_summary_missing"; exit 2; }
  "$PYTHON" -c 'import json,sys; sys.exit(0 if json.load(open(sys.argv[1])).get("complete") is True else 1)' \
    "$AAS_PRIOR_CHUNK_SUMMARY" || { echo "prior_chunk_not_complete"; exit 2; }
fi

for required in "$MODEL" "$SERVER_IMAGE" "$TASK_IMAGE" "$AAS_DRAW_JSON" "$TASKROOT/generation-manifest.json" \
  "$SOURCE/docs/cluster/aider-pilot/06_run_pilot.py" "$SOURCE/docs/cluster/aider-pilot/06_summarize.py" \
  "$SOURCE/docs/cluster/aider-pilot/10_summarize_paired.py" "$SOURCE/environments/run_tests_tool.py" \
  "$SOURCE/environments/harbor_agent.py" "$SOURCE/llm/async_openai_compatible.py" \
  "$SOURCE/strategy_schema/defaults.py" "$PATCH_FILE" "$BOOTSTRAP" \
  "$SITE/harbor/environments/singularity/singularity.py" "$VENV/bin/harbor"; do
  [ -e "$required" ] || { echo "missing_required_input: $required"; exit 2; }
done
[ -x "$PYTHON" ] || { echo "pinned_python_unavailable"; exit 4; }

if find "$TASKROOT" \( -iname .oracle -o -iname solution.enc -o -path '*/solution/solve.sh' -o -path '*/.meta/example*' \) -print -quit | grep -q .; then
  echo "oracle_or_reference_artifact_detected"; exit 5
fi

# ---- hash COMPARISONS (model, server SIF, task SIF, UDS patch, manifest) and commit/clean tree
EXPECTED_MODEL=27cd6c432c7672cb812a92f611cf3ba7bbc35928262bb1e1253ff4ee6ae35901
EXPECTED_SERVER=dd8110164788b9deb354e06cb984214b2ef8b6b0598c2ef73dd0ab9828957d56
MODEL_HASH=$(sha256sum "$MODEL" | awk '{print $1}')
SERVER_HASH=$(sha256sum "$SERVER_IMAGE" | awk '{print $1}')
TASK_SIF_HASH=$(sha256sum "$TASK_IMAGE" | awk '{print $1}')
PATCH_HASH=$(sha256sum "$PATCH_FILE" | awk '{print $1}')
MANIFEST_HASH=$(sha256sum "$TASKROOT/generation-manifest.json" | awk '{print $1}')
[ "$MODEL_HASH" = "$EXPECTED_MODEL" ] || { echo "model_hash_mismatch"; exit 3; }
[ "$SERVER_HASH" = "$EXPECTED_SERVER" ] || { echo "server_hash_mismatch"; exit 3; }
[ "$TASK_SIF_HASH" = "$AAS_EXPECTED_TASK_SIF_SHA256" ] || { echo "task_sif_hash_mismatch"; exit 3; }
[ "$PATCH_HASH" = "$AAS_EXPECTED_PATCH_SHA256" ] || { echo "uds_patch_hash_mismatch"; exit 3; }
[ "$MANIFEST_HASH" = "$AAS_EXPECTED_MANIFEST_SHA256" ] || { echo "generation_manifest_hash_mismatch"; exit 3; }

SOURCE_COMMIT=$(git -C "$SOURCE" rev-parse HEAD)
[ "$SOURCE_COMMIT" = "$AAS_EXPECTED_SOURCE_COMMIT" ] || { echo "source_commit_mismatch"; exit 3; }
EXPECTED_HARBOR_COMMIT=1e5c5c6db929a10a140d05e606882c671ae20729
DRAW_HASH=$(sha256sum "$AAS_DRAW_JSON" | awk '{print $1}')
[ "$DRAW_HASH" = "$AAS_EXPECTED_DRAW_SHA256" ] || { echo "draw_hash_mismatch"; exit 3; }
SOURCE_STATUS=$(git -C "$SOURCE" status --porcelain=v1)
[ -z "$SOURCE_STATUS" ] || { echo "source_tree_dirty"; exit 3; }
CHECKER="$SOURCE/docs/cluster/aider-pilot/06_check_evidence.py"
[ -f "$CHECKER" ] || { echo "evidence_checker_missing"; exit 2; }
# Gates 6 and 7: JSON evidence validated against this job's own hashes (fail closed).
"$PYTHON" "$CHECKER" validate --file "$AAS_ISOLATION_EVIDENCE" --gate 6 --kinds dynamic   --task-sif-sha256 "$TASK_SIF_HASH" --patch-sha256 "$PATCH_HASH" --source-commit "$SOURCE_COMMIT"   --max-age-hours "$AAS_EVIDENCE_MAX_AGE_HOURS" --require-dynamic-checks --job-log-root "$FRESH/gate6" --expected-partition "$SLURM_JOB_PARTITION" --expected-gpu-type "$AAS_GPU_TYPE" --expected-manifest-sha256 "$MANIFEST_HASH" ${PROVISIONAL_ARG[@]+"${PROVISIONAL_ARG[@]}"} || { echo "isolation_evidence_invalid"; exit 3; }
"$PYTHON" "$CHECKER" validate --file "$AAS_EGRESS_EVIDENCE" --gate 7 --kinds dynamic   --task-sif-sha256 "$TASK_SIF_HASH" --patch-sha256 "$PATCH_HASH" --source-commit "$SOURCE_COMMIT"   --max-age-hours "$AAS_EVIDENCE_MAX_AGE_HOURS" --require-dynamic-checks --job-log-root "$FRESH/gate7" --expected-partition "$SLURM_JOB_PARTITION" --expected-gpu-type "$AAS_GPU_TYPE" --expected-manifest-sha256 "$MANIFEST_HASH" || { echo "egress_evidence_invalid"; exit 3; }
"$PYTHON" "$CHECKER" validate --file "$AAS_TAMPER_EVIDENCE" --gate 6 --kinds dynamic   --task-sif-sha256 "$TASK_SIF_HASH" --patch-sha256 "$PATCH_HASH" --source-commit "$SOURCE_COMMIT"   --max-age-hours "$AAS_EVIDENCE_MAX_AGE_HOURS" --require-dynamic-checks --profile tamper --job-log-root "$FRESH/gate6tamper" --expected-partition "$SLURM_JOB_PARTITION" --expected-gpu-type "$AAS_GPU_TYPE" --expected-manifest-sha256 "$MANIFEST_HASH" || { echo "tamper_evidence_invalid"; exit 3; }
RUNNER_HASH=$(sha256sum "$SOURCE/docs/cluster/aider-pilot/06_run_pilot.py" | awk '{print $1}')
AGENT_HASH=$(sha256sum "$SOURCE/environments/harbor_agent.py" | awk '{print $1}')
RUN_TESTS_TOOL_HASH=$(sha256sum "$SOURCE/environments/run_tests_tool.py" | awk '{print $1}')
export PYTHONPATH="$SOURCE"

# ---- local scratch (as 02)
if [ ! -d /data ] || [ ! -w /data ]; then echo "local_data_scratch_unavailable"; exit 4; fi
mkdir -p "/data/$USER"
DATA_FREE_KB=$(df -Pk /data | awk 'NR == 2 {print $4}')
if [ -z "$DATA_FREE_KB" ] || [ "$DATA_FREE_KB" -lt 6291456 ]; then echo "local_data_scratch_below_6GiB"; exit 4; fi
LOCAL_TMP=$(mktemp -d "/data/$USER/aas-pilot-${SLURM_JOB_ID}.XXXXXX")
export TMPDIR=$LOCAL_TMP APPTAINER_TMPDIR=$LOCAL_TMP APPTAINER_CACHEDIR=$ROOT/cache_apptainer

source "$VENV/bin/activate"
log "job=$SLURM_JOB_ID host=$(hostname) source_commit=$SOURCE_COMMIT runner_sha256=$RUNNER_HASH agent_sha256=$AGENT_HASH run_tests_tool_sha256=$RUN_TESTS_TOOL_HASH"
log "apptainer=$(apptainer --version) harbor=$(harbor --version)"
log "model_sha256=$MODEL_HASH server_sif_sha256=$SERVER_HASH task_sif_sha256=$TASK_SIF_HASH patch_sha256=$PATCH_HASH manifest_sha256=$MANIFEST_HASH"
log "block_indices=${AAS_CHUNK_INDICES:-lifecycle} max_output_tokens=$AAS_MAX_OUTPUT_TOKENS seed_root=$AAS_SEED_ROOT context=32768 retry_max=$AAS_PROVIDER_RETRY_MAX run_tests_max_calls=$AAS_RUN_TESTS_MAX_CALLS tail_chars=$AAS_RUN_TESTS_TAIL_CHARS test_timeout_s=$AAS_RUN_TESTS_TIMEOUT_S"
nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv
GPU_NAME=$(nvidia-smi --id="${CUDA_VISIBLE_DEVICES%%,*}" --query-gpu=name --format=csv,noheader | head -1)
echo "gpu_name=$GPU_NAME expected_type=$AAS_GPU_TYPE"
echo "$GPU_NAME" | tr '[:upper:]' '[:lower:]' | tr -d ' -' | grep -qF "$(echo "$AAS_GPU_TYPE" | tr '[:upper:]' '[:lower:]' | tr -d ' -')" || { echo "gpu_type_mismatch"; exit 3; }

# ---- patched Harbor overlay (UDS patch) and apptainer shim, as 02
OVERLAY=$OUT/overlay
mkdir -p "$OVERLAY"
cp -a "$SITE/harbor" "$OVERLAY/harbor"
patch --batch --forward -p1 -d "$OVERLAY" < "$PATCH_FILE"
python -m py_compile "$OVERLAY/harbor/environments/singularity/singularity.py" \
  "$OVERLAY/harbor/environments/singularity/server.py"
install -m 755 "$BOOTSTRAP" "$OVERLAY/harbor/environments/singularity/bootstrap.sh"
cat > "$OUT/bin/singularity" <<SHIM
#!/bin/bash
exec "$(command -v apptainer)" "\$@"
SHIM
chmod 700 "$OUT/bin/singularity"
export PATH="$OUT/bin:$PATH"
export PYTHONPATH="$SOURCE:$OVERLAY"

# ---- the two arm strategies, both from the typed objects (S1 = apply_edits(S0, [hand-written edit])); hashes COMPARED
STRATEGY_S0=$OUT/strategy_s0.json
STRATEGY_S1=$OUT/strategy_s1.json
python - "$STRATEGY_S0" "$STRATEGY_S1" <<'PY'
import sys
from pathlib import Path
from strategy_schema.defaults import s0, s1_run_tests
Path(sys.argv[1]).write_text(s0().to_json() + "\n", encoding="utf-8")
Path(sys.argv[2]).write_text(s1_run_tests().to_json() + "\n", encoding="utf-8")
PY
S0_HASH=$(sha256sum "$STRATEGY_S0" | awk '{print $1}')
S1_HASH=$(sha256sum "$STRATEGY_S1" | awk '{print $1}')
log "strategy_s0_sha256=$S0_HASH strategy_s1_sha256=$S1_HASH"
[ "$S0_HASH" = "$AAS_EXPECTED_S0_SHA256" ] || { echo "s0_hash_mismatch"; exit 3; }
[ "$S1_HASH" = "$AAS_EXPECTED_S1_SHA256" ] || { echo "s1_hash_mismatch"; exit 3; }

# Compare draw, pool, manifest (harbor commit, exact task ids) and each arm's rendered system prompt with pinned values.
"$PYTHON" "$SOURCE/docs/cluster/aider-pilot/06_run_pilot.py" verify-inputs   --draw "$AAS_DRAW_JSON" --expected-draw-sha256 "$AAS_EXPECTED_DRAW_SHA256"   --expected-pool-sha256 "$AAS_EXPECTED_POOL_SHA256" --manifest "$TASKROOT/generation-manifest.json"   --expected-harbor-commit "$EXPECTED_HARBOR_COMMIT" --strategy-path "$STRATEGY_S0"   --expected-system-prompt-sha256 "$AAS_EXPECTED_SYSTEM_PROMPT_SHA256_S0" || { echo "input_verification_failed_s0"; exit 3; }
"$PYTHON" "$SOURCE/docs/cluster/aider-pilot/06_run_pilot.py" verify-inputs   --draw "$AAS_DRAW_JSON" --expected-draw-sha256 "$AAS_EXPECTED_DRAW_SHA256"   --expected-pool-sha256 "$AAS_EXPECTED_POOL_SHA256" --manifest "$TASKROOT/generation-manifest.json"   --expected-harbor-commit "$EXPECTED_HARBOR_COMMIT" --strategy-path "$STRATEGY_S1"   --expected-system-prompt-sha256 "$AAS_EXPECTED_SYSTEM_PROMPT_SHA256_S1" || { echo "input_verification_failed_s1"; exit 3; }

# ---- VRAM guard (copied from 05)
[ -n "$GPU_ID" ] || { echo "allocated_gpu_id_unavailable"; exit 6; }
echo "sample_utc,gpu_uuid,used_mib,total_mib,free_mib" > "$VRAM_CSV"
cat > "$OUT/vram_guard.sh" <<'SH'
#!/bin/bash
set -Eeuo pipefail
guard_failure() {
  if [ -s "$OUT/server.pid" ]; then kill "$(cat "$OUT/server.pid")" 2>/dev/null || true; fi
  touch "$OUT/vram-guard-failed" 2>/dev/null || true
}
trap guard_failure ERR
while [ ! -e "$OUT/stop-vram-guard" ]; do
  if ! row=$(nvidia-smi --id="$GPU_ID" --query-gpu=uuid,memory.used,memory.total \
      --format=csv,noheader,nounits 2>/dev/null); then
    [ ! -s "$OUT/server.pid" ] || kill "$(cat "$OUT/server.pid")" 2>/dev/null || true
    touch "$OUT/vram-guard-failed" 2>/dev/null || true
    exit 1
  fi
  IFS=, read -r uuid used total <<< "$row"
  uuid=${uuid//[[:space:]]/}
  used=${used//[[:space:]]/}
  total=${total//[[:space:]]/}
  if [[ ! "$used" =~ ^[0-9]+$ || ! "$total" =~ ^[0-9]+$ ]]; then
    [ ! -s "$OUT/server.pid" ] || kill "$(cat "$OUT/server.pid")" 2>/dev/null || true
    touch "$OUT/vram-guard-failed" 2>/dev/null || true
    exit 1
  fi
  free=$((total - used))
  printf '%s,%s,%s,%s,%s\n' "$(date -u +%FT%TZ)" "$uuid" "$used" "$total" "$free" >> "$VRAM_CSV"
  if [ "$free" -lt 1024 ]; then
    [ ! -s "$OUT/server.pid" ] || kill "$(cat "$OUT/server.pid")" 2>/dev/null || true
    touch "$OUT/vram-guard-failed" 2>/dev/null || true
    exit 1
  fi
  sleep 1
done
SH
chmod 700 "$OUT/vram_guard.sh"
export OUT GPU_ID VRAM_CSV
"$OUT/vram_guard.sh" &
VRAM_GUARD_PID=$!
sleep 2
[ ! -e "$OUT/vram-guard-failed" ] || { echo "vram_guard_failed_before_server"; exit 6; }
kill -0 "$VRAM_GUARD_PID" 2>/dev/null || { echo "vram_guard_not_running_before_server"; exit 6; }
[ "$(wc -l < "$VRAM_CSV")" -ge 2 ] || { echo "vram_guard_no_valid_startup_sample"; exit 6; }

# ---- model server: localhost only, one slot, -c 32768
log "starting localhost-only model server on port $PORT"
apptainer exec --nv --containall --bind "$SCR/models:/models:ro" "$SERVER_IMAGE" \
  env LD_LIBRARY_PATH="/app:/usr/local/cuda/lib64:/.singularity.d/libs" \
  /app/llama-server -m "$MODEL_ID" --host 127.0.0.1 --port "$PORT" \
  -c 32768 -np 1 -ngl 999 -t 8 -tb 8 --jinja --metrics >"$OUT/llama-server.log" 2>&1 &
SERVER_PID=$!
echo "$SERVER_PID" > "$OUT/server.pid"
# LOCAL-ONLY: the server log may contain model output or prompt fragments (task text). Never copy it into docs/ or
# an artifact before it has been inspected; permissions are restricted.
chmod 600 "$OUT/llama-server.log" 2>/dev/null || true

READY=0
for _ in $(seq 1 90); do
  [ ! -e "$OUT/vram-guard-failed" ] || { echo "vram_headroom_guard_stopped_server"; exit 6; }
  kill -0 "$VRAM_GUARD_PID" 2>/dev/null || { echo "vram_guard_died_during_startup"; exit 6; }
  if curl -fsS "http://127.0.0.1:$PORT/health" >/dev/null 2>&1; then READY=1; break; fi
  if ! kill -0 "$SERVER_PID" 2>/dev/null; then echo "server_exited_before_health"; exit 5; fi
  sleep 2
done
[ "$READY" = 1 ] || { echo "server_health_timeout"; exit 5; }
kill -0 "$SERVER_PID" 2>/dev/null || { echo "server_not_alive_after_ready"; exit 5; }

EFFECTIVE_CTX=$(curl -fsS "http://127.0.0.1:$PORT/props" | "$PYTHON" -c 'import json,sys; d=json.load(sys.stdin); print(d["default_generation_settings"]["n_ctx"])' 2>/dev/null || true)
echo "effective_n_ctx=$EFFECTIVE_CTX"
[ "$EFFECTIVE_CTX" = "32768" ] || { echo "effective_context_mismatch"; exit 5; }
# /props field name (model_path or model_alias) is unverified for this llama.cpp build: fail closed if absent.
PROPS_MODEL=$(curl -fsS "http://127.0.0.1:$PORT/props" | "$PYTHON" -c 'import json,os,sys; d=json.load(sys.stdin); v=d.get("model_path") or d.get("model_alias") or ""; print(os.path.basename(v))' 2>/dev/null || true)
echo "props_model=$PROPS_MODEL"
[ "$PROPS_MODEL" = "$(basename "$MODEL_ID")" ] || { echo "props_model_mismatch"; exit 5; }
kill -0 "$SERVER_PID" 2>/dev/null || { echo "server_not_alive_after_props"; exit 5; }

# ---- the block: every task runs inside Harbor only, under both arms (06_run_pilot.py run2)
if [ "${AAS_LIFECYCLE:-0}" = 1 ]; then MODE_ARGS=(--lifecycle); else MODE_ARGS=(--indices "$AAS_CHUNK_INDICES"); fi
# Model-free scripted run_tests probe (lifecycle only): AAS_AGENT_IMPORT_PATH=environments.run_tests_probe_agent:RunTestsProbeAgent
if [ "${AAS_REPLICATE:-0}" = 1 ]; then MODE_ARGS+=(--replicate); fi
if [ -n "${AAS_AGENT_IMPORT_PATH:-}" ]; then
  MODE_ARGS+=(--agent-import-path "$AAS_AGENT_IMPORT_PATH")
fi
set +e
"$PYTHON" "$SOURCE/docs/cluster/aider-pilot/06_run_pilot.py" run2 \
  --draw "$AAS_DRAW_JSON" --expected-draw-sha256 "$AAS_EXPECTED_DRAW_SHA256" \
  --expected-pool-sha256 "$AAS_EXPECTED_POOL_SHA256" --manifest "$TASKROOT/generation-manifest.json" \
  --expected-harbor-commit "$EXPECTED_HARBOR_COMMIT" \
  --strategy-s0 "$STRATEGY_S0" --expected-strategy-sha256-s0 "$AAS_EXPECTED_S0_SHA256" \
  --expected-system-prompt-sha256-s0 "$AAS_EXPECTED_SYSTEM_PROMPT_SHA256_S0" \
  --strategy-s1 "$STRATEGY_S1" --expected-strategy-sha256-s1 "$AAS_EXPECTED_S1_SHA256" \
  --expected-system-prompt-sha256-s1 "$AAS_EXPECTED_SYSTEM_PROMPT_SHA256_S1" \
  --source-commit "$SOURCE_COMMIT" "${MODE_ARGS[@]}" \
  --taskroot "$TASKROOT" --out "$RESULTS" \
  --port "$PORT" --server-pid "$SERVER_PID" \
  --run-id "aider-pilot2-$SLURM_JOB_ID" --seed-root "$AAS_SEED_ROOT" \
  --max-output-tokens "$AAS_MAX_OUTPUT_TOKENS" --context-limit 32768 --context-margin 1024 \
  --provider-retry-max "$AAS_PROVIDER_RETRY_MAX" --run-tests-max-calls "$AAS_RUN_TESTS_MAX_CALLS" \
  --run-tests-tail-chars "$AAS_RUN_TESTS_TAIL_CHARS" --run-tests-timeout-s "$AAS_RUN_TESTS_TIMEOUT_S" \
  --model-name "$MODEL_ID" --cache-dir "$ROOT/cache_apptainer" \
  --wheelhouse "$STAGE/aider-py311-4801425/wheelhouse" \
  --runtime-deps "$STAGE/aider-py311-4801425/harbor-runtime-deps"
RUN_RC=$?
set -e
echo "$RUN_RC" > "$OUT/runner-exit-code.txt"
log "runner_exit=$RUN_RC (2 tripwire, 3 stop rule or failed pin, 4 incomplete)"

kill -0 "$VRAM_GUARD_PID" 2>/dev/null || { echo "vram_guard_died_during_run"; RUN_RC=6; }
touch "$OUT/stop-vram-guard"
wait "$VRAM_GUARD_PID" || true
VRAM_GUARD_PID=
if [ -e "$OUT/vram-guard-failed" ]; then echo "vram_guard_failed_during_run"; RUN_RC=6; fi
[ "$(wc -l < "$VRAM_CSV")" -ge 2 ] || { echo "vram_guard_samples_missing"; RUN_RC=6; }
nvidia-smi --query-gpu=memory.used,memory.total --format=csv
(exit "$RUN_RC")
