#!/bin/bash
# Progress of the SnpEff annotation: finished, queued and missing chunks.
set -euo pipefail
cd {{ANALYSIS_DIR}}
CONCAT={{CONCAT}}

total=$(wc -l < chunks.tsv)
done_n=$(find chunks -mindepth 2 -maxdepth 2 -name COMPLETED | wc -l)
echo "Annotation chunks done: $done_n / $total"
if [ "$done_n" -gt 0 ]; then
    for f in chunks/*/COMPLETED; do tail -n 1 "$(dirname "$f")/summary.tsv"; done \
        | awk -F'\t' '{n++; r += $2; a += $3; t += $10; if ($10 > m) m = $10}
            END {printf "  records: %d | without ANN: %d | task-hours: %.1f | longest chunk: %.1f h\n",
                 r, r - a, t / 3600, m / 3600}'
fi
missing=$(cut -f1 chunks.tsv | while read -r name; do [ -f "chunks/$name/COMPLETED" ] || echo "$name"; done)
if [ -n "$missing" ]; then
    echo "  missing ($(echo "$missing" | wc -l)): $(echo "$missing" | head -20 | tr '\n' ' ')"
fi
if [ "$CONCAT" = yes ]; then
    if [ -f concat/COMPLETED ]; then
        echo "Concat: done -> $(ls concat/*.vcf.gz)"
    else
        echo "Concat: not finished"
    fi
fi
if [ -s jobs.txt ]; then
    queued=$(squeue -h -u "$(id -un)" -o '%F %T' | awk 'NR == FNR {job[$1]; next} $1 in job {print $2}' jobs.txt - \
        | sort | uniq -c | awk '{printf "%s %s ", $1, $2}')
    echo "in queue: ${queued:-none}"
fi
