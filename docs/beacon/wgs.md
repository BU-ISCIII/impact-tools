# WGS cohort preprocessing and annotation

Use `impact-tools beacon wgs` to run a cohort from indexed DRAGEN gVCFs to an
annotated PGx PASS-site VCF on Slurm. The workflow retains one GLnexus VCF
with genotypes and one PGx `full_sample_data` VCF per chunk. For existing PGx
PASS chunks, use [annotation alone](annotated-sites.md).

## Prepare and submit

Load Singularity and the Python environment with impact-tools before preparing
or submitting the plan. Use local, compute-node-readable images and resources:

- The DRAGEN-compatible reference FASTA with its `.fai` and matching GLnexus
  preset or configuration YAML. Provide the same genome assembly in SnpEff.
- A sample metadata TSV with `sample_id`, `sex` and `country_code` (plus optional
  `batch_id` and `ancestry_group`), and either `--gvcf-list`
  (`sample_id<TAB>absolute path` without a header, one indexed gVCF per sample) or
  `--gvcf-dir` to discover indexed DRAGEN gVCFs by sample ID.
- The GLnexus and pgx_pilot Singularity images. The PGx image supplies Snakemake,
  samtools and the PGx ploidy resources. The packaged PGx Snakefile comes from
  impact-tools.
- Host-accessible bcftools 1.20 or another version with output indexing,
  SnpEff and its installed database, and a disk-backed scratch directory.
  The output workspace and Slurm logs must be on shared storage.

```bash
module load singularity

impact-tools beacon wgs prepare \
  --samples-tsv /project/cohort.samples.tsv \
  --gvcf-list /project/cohort.gvcfs.tsv \
  --ref-fasta /refs/GRCh38.fa \
  --glnexus-image /images/glnexus.sif \
  --glnexus-config /configs/dragen.yaml \
  --pgx-image /images/pgx_pilot.sif \
  --prefix release_833 \
  --output-dir /project/wgs/release_833 \
  --scratch-dir /scratch/project \
  --snpeff-config /refs/snpeff/snpEff.config \
  --snpeff-data /refs/snpeff/data \
  --genome GRCh38.p14

impact-tools beacon wgs submit /project/wgs/release_833 --partition middle_idx
impact-tools beacon wgs status /project/wgs/release_833
```

Preparation tiles the reference into 10 Mb cores with 10 kb padding by default,
clipped to the chromosome bounds. The default contigs are `chr1`–`chr22`. To
start with a smaller validation run, repeat `--chromosome` for the contigs to
include. `--chunk-size`, `--padding`, the resource options and the two
concurrency limits let you tune the job to the cluster. Keep the GLnexus memory
budget below the preprocessing job's Slurm memory request, allowing room for
the process and filesystem overhead.

## Stages and outputs

1. A single job generates and indexes a shared uppercase reference for PGx.
2. Each preprocessing task extracts the padded interval from **every gVCF**,
   runs GLnexus once on that subset and verifies that the cohort matches the
   sample TSV. It writes the core joint VCF with all genotypes.
3. PGx normalizes variants on the padded joint VCF and assigns normalized
   positions to the BED core before allele-frequency calculation and QC. It
   publishes `sites.all`, `sites.pass`, `full_sample_data`, their indexes and a
   completion record. The padded VCF is removed after successful publication.
4. An annotation preparation job validates the PGx completion records, then
   the annotation array adds `ANN` to `sites.pass`. A final job concatenates
   the verified chunks in BED order, builds a CSI and checks the total count.

```text
wgs-plan.json
chunks.bed
jobs.tsv
logs/
reference/reference.fa
pgx-chunks/<chunk>/data/<release>_<chunk>.core.vcf.gz
pgx-chunks/<chunk>/results/<release>_<chunk>.full_sample_data.vcf.gz
pgx-chunks/<chunk>/results/<release>_<chunk>.sites.{all,pass}.vcf.gz
pgx-chunks/<chunk>/done
annotation/combined/sites.pass.annotated.vcf.gz
annotation/combined/sites.pass.annotated.vcf.gz.csi
annotation/combined/COMPLETED
```

All Slurm jobs are submitted from the login node with dependencies. If a
stage fails, wait for the remaining queued jobs to exit, inspect `logs/`
and run `submit` again on the same workspace. Completed chunks are reused.
A failed PGx step can reuse its verified padded joint VCF.

Before using a full run as a Beacon release, compare representative intervals
against an unscattered run with the same configuration. Include indels near
chunk boundaries and check variant identity, cohort frequencies and PASS
counts. A finite padding window does not guarantee equivalence for every
variant in a long repeat. Benchmark preprocessing and annotation separately
on the selected storage before increasing concurrency.
