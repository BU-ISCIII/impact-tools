#!/bin/bash
# Dry run (snakemake -n) of the AF/QC workflow on the first input VCF: nothing is executed.
# prepare_reference / download_reference_source must NOT appear (the reference is linked).
set -euo pipefail
cd {{ANALYSIS_DIR}}
export PATH={{PGX_ENV}}/bin:$PATH
export PYTHONPATH={{PGX_DIR}}

read -r name vcf < af/chunks.tsv
# --config input_vcf: the per-chunk sample subset does not exist before the job runs
snakemake -s {{PGX_DIR}}/Snakefile --directory "af/chunks/$name" --cores {{AF_CPUS}} -n \
    --config input_vcf="$vcf"
