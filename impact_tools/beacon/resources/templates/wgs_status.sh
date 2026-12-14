#!/bin/bash
# Written by lablog_wgs (impact-tools {{VERSION}} beacon wgs).
# Progress of every step (their _02_status scripts) and the logs that report errors.
set -uo pipefail
cd "$(dirname "$(readlink -f "$0")")"

for name in ANALYSIS01_GLNEXUS ANALYSIS02_PGX ANALYSIS03_ANNOTATION; do
    for step in *_"$name"; do
        [ -d "$step" ] || continue
        echo "== $step"
        if ! compgen -G "$step/_02_status_*.sh" > /dev/null; then
            echo "  scripts not written yet (bash lablog in $step, or bash _01_wgs.sh)"
            continue
        fi
        bash "$step"/_02_status_*.sh | grep -v '^HTML report'
        failed=$(grep -l -E '^ERROR|\[error\]|Error in rule|slurmstepd: error|CANCELLED' "$step"/logs/*.log 2>/dev/null || true)
        if [ -n "$failed" ]; then
            echo "  logs with errors ($(echo "$failed" | wc -l)): $(echo "$failed" | tail -5 | xargs -n1 basename | tr '\n' ' ')"
        fi
    done
done
echo "Logs: <step>/logs/ | PGx HTML report: bash *_ANALYSIS02_PGX/_03_report_pgx.sh"
