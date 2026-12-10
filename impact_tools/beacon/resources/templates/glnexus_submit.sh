#!/bin/bash
# Submit the chunks without a .done marker (all of them the first time).
# Run it again after a failure: finished chunks are not repeated.
set -euo pipefail
cd {{ANALYSIS_DIR}}

if [ -s jobs.txt ]; then
    active=$(squeue -h -u "$(id -un)" -o %F | sort -u | grep -Fxf jobs.txt || true)
    if [ -n "$active" ]; then
        echo "ERROR: jobs of this analysis are still in the queue: $(echo $active)" >&2
        exit 1
    fi
fi

pending=$(awk '{print NR"\t"$4}' chunks.bed | while read -r i region; do
    [ -s "chunks/$region.done" ] || echo "$i"
done | paste -sd, -)
if [ -z "$pending" ]; then
    echo "All chunks are done."
    exit 0
fi

jid=$(sbatch --parsable --array="${pending}%{{MAX_PARALLEL}}" glnexus.sbatch)
echo "$jid" >> jobs.txt
echo "GLnexus: job $jid ($(echo "$pending" | tr ',' '\n' | wc -l) chunks, {{MAX_PARALLEL}} at once). Logs: logs/"
