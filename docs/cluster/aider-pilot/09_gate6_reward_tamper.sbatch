#!/bin/bash
# UNTESTED (never executed): gate 6 REWARD-TAMPER probe (profile tamper): a model-free `harbor run` with a scripted agent that plants a reward in /logs/verifier. NO model server, NO GPU, NO task verifier.
# Does not submit anything itself. Protocol gate 6; see aider-fresh-pilot-implementation-notes-2026-11.md.
# Required environment (no defaults for pinned values):
#   AAS_EXPECTED_SOURCE_COMMIT, AAS_EXPECTED_TASK_SIF_SHA256, AAS_EXPECTED_PATCH_SHA256,
#   AAS_SAMPLE_TASK_DIR (one generated no-oracle task dir), AAS_EVIDENCE_OUT (new file path)
#   AAS_NODE_PARTITION (the partition the pilot runs on; must equal this job's SLURM_JOB_PARTITION, no default)
# Optional: AAS_TASKROOT (default $FRESH/tasks_no_oracle), AAS_SOURCE (default $FRESH/source).
# There is NO default partition. Submit on the pilot's partition AND node type. The pilot node type is the L40S, so
# request it explicitly (a mixed partition otherwise lands on other GPUs, e.g. a V100; no GPU compute is used):
#   AAS_NODE_PARTITION=gpu sbatch --partition=gpu --gpus=l40s:1 09_gate6_reward_tamper.sbatch
# The GPU name is recorded in the evidence (detail.gpu_name) and compared by the pilot sbatch (AAS_GPU_TYPE).
# Each rerun needs a NEW AAS_EVIDENCE_OUT path: an existing file is refused (failure evidence is kept).
#SBATCH --job-name=aas-gate6tamper-evidence
#SBATCH --output=/scratch/%u/aider-pilot/fresh/gate6tamper-%j.out
#SBATCH --error=/scratch/%u/aider-pilot/fresh/gate6tamper-%j.err
#SBATCH --qos=short
#SBATCH --cpus-per-task=2
#SBATCH --mem=8G
#SBATCH --time=00:45:00

set -eo pipefail
source /etc/profile
set -euo pipefail
module load apptainer/apptainer

SCR=/scratch/$USER
ROOT=$SCR/harbor-smoke
STAGE=$ROOT/egress-probe
FRESH=$SCR/aider-pilot/fresh
SOURCE=${AAS_SOURCE:-$FRESH/source}
TASKROOT=${AAS_TASKROOT:-$FRESH/tasks_no_oracle}
OUT=$FRESH/gate6tamper/${SLURM_JOB_ID}
TASK_IMAGE=$ROOT/images/aider-python311-buildpack-jammy.sif
PATCH_FILE=$STAGE/harbor-0.23.0-uds.patch
BOOTSTRAP=$STAGE/04_aider_harbor_bootstrap.sh
VENV=$SCR/venvs/harbor-0.23.0
PYTHON=$VENV/bin/python
SITE=$VENV/lib/python3.12/site-packages

: "${AAS_EXPECTED_SOURCE_COMMIT:?}" "${AAS_EXPECTED_TASK_SIF_SHA256:?}" "${AAS_EXPECTED_PATCH_SHA256:?}"
: "${AAS_SAMPLE_TASK_DIR:?}" "${AAS_EVIDENCE_OUT:?}" "${AAS_NODE_PARTITION:?}"
[ "${SLURM_JOB_PARTITION:-}" = "$AAS_NODE_PARTITION" ] || { echo "partition_mismatch_with_pilot"; exit 3; }
[ -d "$(dirname "$AAS_EVIDENCE_OUT")" ] || { echo "evidence_out_parent_missing"; exit 2; }
[ ! -e "$AAS_EVIDENCE_OUT" ] || { echo "evidence_out_exists"; exit 2; }
mkdir -p "$OUT" "$OUT/bin"
exec > >(tee "$OUT/job.log") 2>&1
export HARBOR_TELEMETRY=off PYTHONDONTWRITEBYTECODE=1

for required in "$TASK_IMAGE" "$PATCH_FILE" "$BOOTSTRAP" "$AAS_SAMPLE_TASK_DIR" "$TASKROOT/generation-manifest.json" "$PYTHON"\
  "$SOURCE/docs/cluster/aider-pilot/09_gate6_reward_tamper_probe.py" "$SOURCE/docs/cluster/aider-pilot/06_check_evidence.py"\
  "$SITE/harbor/environments/singularity/singularity.py"; do
  [ -e "$required" ] || { echo "missing_required_input: $required"; exit 2; }
done
# The job reads its OWN commit and hashes (nothing is taken on trust) and compares them to the pins.
SOURCE_COMMIT=$(git -C "$SOURCE" rev-parse HEAD)
[ "$SOURCE_COMMIT" = "$AAS_EXPECTED_SOURCE_COMMIT" ] || { echo "source_commit_mismatch"; exit 3; }
[ -z "$(git -C "$SOURCE" status --porcelain=v1)" ] || { echo "source_tree_dirty"; exit 3; }
TASK_SIF_HASH=$(sha256sum "$TASK_IMAGE" | awk '{print $1}')
PATCH_HASH=$(sha256sum "$PATCH_FILE" | awk '{print $1}')
[ "$TASK_SIF_HASH" = "$AAS_EXPECTED_TASK_SIF_SHA256" ] || { echo "task_sif_hash_mismatch"; exit 3; }
[ "$PATCH_HASH" = "$AAS_EXPECTED_PATCH_SHA256" ] || { echo "uds_patch_hash_mismatch"; exit 3; }
MANIFEST_HASH=$(sha256sum "$TASKROOT/generation-manifest.json" | awk '{print $1}')
echo "job=$SLURM_JOB_ID host=$(hostname) source_commit=$SOURCE_COMMIT task_sif_sha256=$TASK_SIF_HASH patch_sha256=$PATCH_HASH"
echo "apptainer=$(apptainer --version) harbor=$($VENV/bin/harbor --version)"

# Patched Harbor overlay + apptainer shim, as 06_pilot_chunk.sbatch.
OVERLAY=$OUT/overlay
mkdir -p "$OVERLAY"
cp -a "$SITE/harbor" "$OVERLAY/harbor"
patch --batch --forward -p1 -d "$OVERLAY" < "$PATCH_FILE"
install -m 755 "$BOOTSTRAP" "$OVERLAY/harbor/environments/singularity/bootstrap.sh"
cat > "$OUT/bin/singularity" <<SHIM
#!/bin/bash
exec "$(command -v apptainer)" "\$@"
SHIM
chmod 700 "$OUT/bin/singularity"
export PATH="$OUT/bin:$PATH"
export PYTHONPATH="$SOURCE:$OVERLAY"
export APPTAINER_CACHEDIR=$ROOT/cache_apptainer

# Harbor CLI and local scratch as in 06_pilot_chunk.sbatch.
source "$VENV/bin/activate"
if [ ! -d /data ] || [ ! -w /data ]; then echo "local_data_scratch_unavailable"; exit 4; fi
mkdir -p "/data/$USER"
LOCAL_TMP=$(mktemp -d "/data/$USER/aas-tamper-${SLURM_JOB_ID}.XXXXXX")
trap 'case "${LOCAL_TMP:-}" in "/data/$USER/aas-tamper-$SLURM_JOB_ID."*) rm -rf -- "$LOCAL_TMP";; esac' EXIT
export TMPDIR=$LOCAL_TMP APPTAINER_TMPDIR=$LOCAL_TMP APPTAINER_CACHEDIR=$ROOT/cache_apptainer
# The probe's premise (the real argv mounts /logs/verifier read-write) is only VERIFIED when the real argv is given;
# without AAS_ARGV_JSON the evidence records the premise as asserted and does not pass.
ARGV_ARGS=()
if [ -n "${AAS_ARGV_JSON:-}" ]; then
  [ -f "$AAS_ARGV_JSON" ] || { echo "argv_json_missing"; exit 2; }
  ARGV_ARGS=(--argv-json "$AAS_ARGV_JSON")
  [ -z "${AAS_ENV_JSON:-}" ] || ARGV_ARGS+=(--env-json "$AAS_ENV_JSON")
fi
set +e
"$PYTHON" "$SOURCE/docs/cluster/aider-pilot/09_gate6_reward_tamper_probe.py"\
  --task-dir "$AAS_SAMPLE_TASK_DIR" --taskroot "$TASKROOT" --manifest "$TASKROOT/generation-manifest.json"\
  --node-partition "$AAS_NODE_PARTITION" --slurm-partition "$SLURM_JOB_PARTITION" --cache-dir "$ROOT/cache_apptainer"\
  --wheelhouse "$STAGE/aider-py311-4801425/wheelhouse"\
  --runtime-deps "$STAGE/aider-py311-4801425/harbor-runtime-deps"\
  --out "$AAS_EVIDENCE_OUT" --work "$OUT/work"\
  --task-sif-sha256 "$TASK_SIF_HASH" --patch-sha256 "$PATCH_HASH" --source-commit "$SOURCE_COMMIT" \
  ${ARGV_ARGS[@]+"${ARGV_ARGS[@]}"}
RC=$?
set -e
echo "producer_exit=$RC"
[ -s "$AAS_EVIDENCE_OUT" ] && echo "evidence_sha256=$("$PYTHON" "$SOURCE/docs/cluster/aider-pilot/06_check_evidence.py" digest --file "$AAS_EVIDENCE_OUT")" && echo "evidence_job=$SLURM_JOB_ID source_commit=$SOURCE_COMMIT task_sif_sha256=$TASK_SIF_HASH patch_sha256=$PATCH_HASH"
[ "$RC" = 0 ] || { echo "gate6tamper_evidence_not_passed"; exit 3; }
# Self-check with the same validator the pilot sbatch uses (1 hour age bound for this self-check only).
"$PYTHON" "$SOURCE/docs/cluster/aider-pilot/06_check_evidence.py" validate --file "$AAS_EVIDENCE_OUT" --gate 6\
  --kinds dynamic --task-sif-sha256 "$TASK_SIF_HASH" --patch-sha256 "$PATCH_HASH" --source-commit "$SOURCE_COMMIT"\
  --max-age-hours 1 --require-dynamic-checks --profile tamper --expected-partition "$SLURM_JOB_PARTITION"\
  --expected-manifest-sha256 "$MANIFEST_HASH" || { echo "gate6tamper_evidence_invalid"; exit 3; }
echo "gate6tamper_evidence_ok $AAS_EVIDENCE_OUT"
