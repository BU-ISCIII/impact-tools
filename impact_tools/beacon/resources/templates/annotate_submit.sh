#!/bin/bash
# Submit the chunks without COMPLETED and, if requested, the concat after them.
# Run it again after a failure: finished chunks are not repeated.
# DEPENDENCY (optional, e.g. afterok:123): Slurm dependency for the first job.
# Prints one "JOB <step> <id>" line per submitted job.
set -euo pipefail
cd {{ANALYSIS_DIR}}
CONCAT={{CONCAT}}

if [ -s jobs.txt ]; then
    active=$(squeue -h -u "$(id -un)" -o %F | sort -u | grep -Fxf jobs.txt || true)
    if [ -n "$active" ]; then
        echo "ERROR: jobs of this analysis are still in the queue: $(echo $active)" >&2
        exit 1
    fi
fi
dep=()
if [ -n "${DEPENDENCY:-}" ]; then dep=(--dependency="$DEPENDENCY" --kill-on-invalid-dep=yes); fi

pending=$(awk '{print NR"\t"$1}' chunks.tsv | while read -r i name; do
    [ -f "chunks/$name/COMPLETED" ] || echo "$i"
done | paste -sd, -)
jid=""
if [ -n "$pending" ]; then
    jid=$(sbatch --parsable ${dep[@]+"${dep[@]}"} --array="${pending}%{{MAX_PARALLEL}}" annotate.sbatch)
    echo "$jid" >> jobs.txt
    echo "Annotation: job $jid ($(echo "$pending" | tr ',' '\n' | wc -l) chunks, {{MAX_PARALLEL}} at once)"
    echo "JOB annotate $jid"
    dep=(--dependency="afterok:$jid" --kill-on-invalid-dep=yes)
else
    echo "Annotation: all chunks are done."
fi

if [ "$CONCAT" = yes ]; then
    if [ -f concat/COMPLETED ]; then
        echo "Concat: done."
    else
        cid=$(sbatch --parsable ${dep[@]+"${dep[@]}"} annotate_concat.sbatch)
        echo "$cid" >> jobs.txt
        echo "Concat: job $cid"
        echo "JOB annotate_concat $cid"
    fi
fi
