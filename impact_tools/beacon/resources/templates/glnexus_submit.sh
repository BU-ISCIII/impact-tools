#!/bin/bash
# Submit the chunks without a .done marker (all of them the first time).
# Run it again after a failure: finished chunks are not repeated.
# DEPENDENCY (optional, e.g. afterok:123): Slurm dependency of the array.
# Prints a "JOB glnexus <id>" line when it submits.
set -euo pipefail
cd {{ANALYSIS_DIR}}

if [ -s jobs.txt ]; then
    active=$(squeue -h -u "$(id -un)" -o %F | sort -u | grep -Fxf jobs.txt || true)
    if [ -n "$active" ]; then
        echo "ERROR: jobs of this analysis are still in the queue: $(echo $active)" >&2
        exit 1
    fi
fi

dep=()
if [ -n "${DEPENDENCY:-}" ]; then dep=(--dependency="$DEPENDENCY" --kill-on-invalid-dep=yes); fi

pending=$(awk '{print NR"\t"$4}' chunks.bed | while read -r i region; do
    [ -s "chunks/$region.done" ] || echo "$i"
done | paste -sd, -)
if [ -z "$pending" ]; then
    echo "All chunks are done."
    exit 0
fi

jid=$(sbatch --parsable ${dep[@]+"${dep[@]}"} --array="${pending}%{{MAX_PARALLEL}}" glnexus.sbatch)
echo "$jid" >> jobs.txt
echo "GLnexus: job $jid ($(echo "$pending" | tr ',' '\n' | wc -l) chunks, {{MAX_PARALLEL}} at once). Logs: logs/"
echo "JOB glnexus $jid"
