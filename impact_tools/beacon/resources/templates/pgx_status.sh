#!/bin/bash
# Progress of both PGx workflows: finished, queued and missing parts.
set -euo pipefail
cd {{ANALYSIS_DIR}}
RUN_AF={{RUN_AF}}
RUN_PYPGX={{RUN_PYPGX}}

if [ "$RUN_AF" = yes ]; then
    total=$(wc -l < af/chunks.tsv)
    done_n=$(find af/chunks -mindepth 2 -maxdepth 2 -name done | wc -l)
    echo "AF/QC chunks done: $done_n / $total"
    if [ "$done_n" -gt 0 ]; then
        cat af/chunks/*/done | awk -F'\t' '{n++; t += $2; a += $3; p += $4; if ($2 > m) m = $2}
            END {printf "  task-hours: %.1f | longest chunk: %.1f h | sites all: %d | sites PASS: %d (%.1f%%)\n",
                 t / 3600, m / 3600, a, p, a ? 100 * p / a : 0}'
    fi
    missing=$(cut -f1 af/chunks.tsv | while read -r name; do [ -s "af/chunks/$name/done" ] || echo "$name"; done)
    if [ -n "$missing" ]; then
        echo "  missing ($(echo "$missing" | wc -l)): $(echo "$missing" | head -20 | tr '\n' ' ')"
    fi
fi

if [ "$RUN_PYPGX" = yes ]; then
    if [ -s pypgx/done ]; then
        echo "PyPGx: done in $(awk '{printf "%.1f h", $2 / 3600}' pypgx/done)"
    else
        echo "PyPGx: not finished"
    fi
    echo "  genes with PyPGx results: $(find pypgx/results/pgx -name results.zip 2>/dev/null | wc -l) / {{N_GENES}}"
fi

if [ -s jobs.txt ]; then
    queued=$(squeue -h -u "$(id -un)" -o '%F %T' | awk 'NR == FNR {job[$1]; next} $1 in job {print $2}' jobs.txt - \
        | sort | uniq -c | awk '{printf "%s %s ", $1, $2}')
    echo "in queue: ${queued:-none}"
fi
echo "HTML report with the current results: bash _03_report_pgx.sh"
