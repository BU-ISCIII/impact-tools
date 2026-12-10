#!/bin/bash
# Progress of the GLnexus chunks: finished, running and missing chunks, plus timing.
set -euo pipefail
cd {{ANALYSIS_DIR}}

total=$(wc -l < chunks.bed)
done_n=$(find chunks -maxdepth 1 -name '*.done' | wc -l)
echo "chunks done: $done_n / $total"

if [ "$done_n" -gt 0 ]; then
    (printf 'region\tn_samples\tstep\tseconds\tn_records\n'; cat chunks/*.timing.tsv) > timing_glnexus.tsv
    cat chunks/*.done | awk -F'\t' '{n++; s += $2; r += $3; if ($2 > m) m = $2}
        END {printf "task-hours: %.1f | longest chunk: %.1f h | records: %d (timing_glnexus.tsv)\n", s / 3600, m / 3600, r}'
fi

if [ -s jobs.txt ]; then
    queued=$(squeue -h -u "$(id -un)" -o '%F %T' | awk 'NR == FNR {job[$1]; next} $1 in job {print $2}' jobs.txt - \
        | sort | uniq -c | awk '{printf "%s %s ", $1, $2}')
    echo "in queue: ${queued:-none}"
fi

missing=$(cut -f4 chunks.bed | while read -r region; do
    [ -s "chunks/$region.done" ] || echo "$region"
done)
if [ -n "$missing" ]; then
    echo "missing ($(echo "$missing" | wc -l)): $(echo "$missing" | head -20 | tr '\n' ' ')"
fi
