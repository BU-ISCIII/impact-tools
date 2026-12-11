#!/bin/bash
# Submit what is not finished: the AF/QC chunks without done and, unless it is done,
# the PyPGx job. Both workflows are independent and run at the same time.
# Run it again after a failure: finished parts are not repeated.
# DEPENDENCY (optional, e.g. afterok:123): Slurm dependency of both jobs.
# Prints "JOB pgx_af <id>" / "JOB pypgx <id>" lines for the submitted jobs.
set -euo pipefail
cd {{ANALYSIS_DIR}}
RUN_AF={{RUN_AF}}
RUN_PYPGX={{RUN_PYPGX}}

if [ -s jobs.txt ]; then
    active=$(squeue -h -u "$(id -un)" -o %F | sort -u | grep -Fxf jobs.txt || true)
    if [ -n "$active" ]; then
        echo "ERROR: jobs of this analysis are still in the queue: $(echo $active)" >&2
        exit 1
    fi
fi

dep=()
if [ -n "${DEPENDENCY:-}" ]; then dep=(--dependency="$DEPENDENCY" --kill-on-invalid-dep=yes); fi

if [ "$RUN_AF" = yes ]; then
    pending=$(awk '{print NR"\t"$1}' af/chunks.tsv | while read -r i name; do
        [ -s "af/chunks/$name/done" ] || echo "$i"
    done | paste -sd, -)
    if [ -n "$pending" ]; then
        jid=$(sbatch --parsable ${dep[@]+"${dep[@]}"} --array="${pending}%{{AF_MAX_PARALLEL}}" pgx_af.sbatch)
        echo "$jid" >> jobs.txt
        echo "AF/QC: job $jid ($(echo "$pending" | tr ',' '\n' | wc -l) chunks, {{AF_MAX_PARALLEL}} at once)"
        echo "JOB pgx_af $jid"
    else
        echo "AF/QC: all chunks are done."
    fi
fi

if [ "$RUN_PYPGX" = yes ]; then
    if [ -s pypgx/done ]; then
        echo "PyPGx: done."
    else
        jid=$(sbatch --parsable ${dep[@]+"${dep[@]}"} pypgx.sbatch)
        echo "$jid" >> jobs.txt
        echo "PyPGx: job $jid"
        echo "JOB pypgx $jid"
    fi
fi
echo "Logs: logs/ | progress: bash _02_status_pgx.sh"
