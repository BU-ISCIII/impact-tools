#!/bin/bash
# Written by lablog_wgs (impact-tools {{VERSION}} beacon wgs).
# Whole Beacon WGS chain:
#   1. writes the scripts of each step with its lablog, if they are not written yet
#   2. submits GLnexus -> PGx AF/QC + PyPGx -> SnpEff annotation, each step waiting
#      (afterok) for the jobs of the previous one and submitting only what is not finished
# Run it again after a failure to resume. Step 1 needs impact-tools: micromamba activate {{ENV}}
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"

step_dir() {
    local found=( *_"$1" )
    if [ ${#found[@]} -ne 1 ] || [ ! -d "${found[0]}" ]; then
        echo "ERROR: expected one *_$1 folder in $PWD" >&2
        return 1
    fi
    echo "$PWD/${found[0]}"
}
GLNEXUS=$(step_dir ANALYSIS01_GLNEXUS)
PGX=$(step_dir ANALYSIS02_PGX)
ANNOTATION=$(step_dir ANALYSIS03_ANNOTATION)

# 1. Scripts of each step (in order: PGx reads the GLnexus chunks.bed, annotation the PGx chunks)
for step in "$GLNEXUS" "$PGX" "$ANNOTATION"; do
    if ! compgen -G "$step/_01_*.sh" > /dev/null; then
        echo "== lablog of $(basename "$step")"
        (cd "$step" && bash lablog)
    fi
done

# job_id STEP OUTPUT: id printed by a _01 script as "JOB <step> <id>" (empty if none)
job_id() { awk -v step="$1" '$1 == "JOB" && $2 == step {print $3}' <<< "$2"; }

# 2. Submission chain
echo "== GLnexus ($(basename "$GLNEXUS"))"
out=$(bash "$GLNEXUS/_01_glnexus.sh")
echo "$out" | grep -v '^JOB ' || true
glnexus_job=$(job_id glnexus "$out")

echo "== PGx ($(basename "$PGX"))"
out=$(DEPENDENCY="${glnexus_job:+afterok:$glnexus_job}" bash "$PGX/_01_pgx.sh")
echo "$out" | grep -v '^JOB ' || true
af_job=$(job_id pgx_af "$out")

echo "== Annotation ($(basename "$ANNOTATION"))"
out=$(DEPENDENCY="${af_job:+afterok:$af_job}" bash "$ANNOTATION/_01_annotation.sh")
echo "$out" | grep -v '^JOB ' || true

echo "Progress: bash _02_status_wgs.sh"
