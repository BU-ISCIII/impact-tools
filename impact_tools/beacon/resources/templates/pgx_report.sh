#!/bin/bash
# Refresh pgx_metrics.json and pgx_report.html with the results produced so far.
# Needs impact-tools in PATH (e.g. micromamba activate impact-tools).
set -euo pipefail
impact-tools beacon pgx-report {{ANALYSIS_DIR}}
