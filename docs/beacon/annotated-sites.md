# Annotate PGx PASS sites on Slurm

Run this stage after PGx allele-frequency calculation and variant QC. It accepts
indexed `sites.pass` VCFs and produces a single indexed sites-only VCF for Beacon.
Each variant retains the PGx record fields, including `AC`, `AN`, `AF`, population
statistics and `QC_STATUS`. SnpEff contributes `INFO/ANN`. PGx retains genotypes in
`full_sample_data` and GLnexus retains its joint VCF for genotype analyses.

## Inputs and requirements

- The BED used to distribute the cohort, in genomic order. Columns are
  chromosome, zero-based start, end and chunk name. Extra columns, such as a
  padded interval used during genotyping, are accepted.
- The PGx **chunks** directory. With prefix `glnexus_833`, a chunk named
  `chr1_001` must have `chr1_001/results/glnexus_833_chr1_001.sites.pass.vcf.gz`,
  its TBI or CSI index, and a `chr1_001/done` marker. The marker contains
  `chunk<TAB>seconds<TAB>sites.all count<TAB>sites.pass count`. A count of zero
  is valid.
- Python with `impact-tools` installed, `gzip`, SnpEff with a locally installed
  genome database and bcftools 1.20 or another version supporting
  `--write-index=csi` for `view` and `concat`. All binaries and reference files
  must be accessible on the compute nodes. Absolute executable paths or
  executable container wrappers can be passed explicitly.
- A disk-backed scratch directory visible from the compute nodes. The worker
  stages one compressed input chunk there and streams the annotation pipeline.
  The output workspace and Slurm logs must be on shared storage. Allow space
  for the indexed annotated chunks and a second copy in the combined VCF.

## Prepare, submit and resume

Run in the environment you want the Slurm scripts to use. The generated
scripts invoke the Python interpreter used at preparation time.

```bash
impact-tools beacon annotate-sites prepare \
  --bed /project/glnexus/chunks_10Mb.bed \
  --pgx-chunks /project/pgx/01-pgx-833-chunks/chunks \
  --prefix glnexus_833 \
  --genome GRCh38.p14 \
  --snpeff-config /resources/snpeff/snpEff.config \
  --snpeff-data /resources/snpeff/data \
  --scratch-dir /scratch/project \
  --output-dir /project/annotation/pass \
  --concurrency 8

impact-tools beacon annotate-sites submit /project/annotation/pass --partition short_idx
impact-tools beacon annotate-sites status /project/annotation/pass
```

Preparation records the BED order, input paths and file metadata, expected
counts, SnpEff database and job resources in `plan.json`. It also writes
`annotate.sbatch` and `concat.sbatch`. To change a prepared configuration, use a
new output directory.

Submission runs missing chunk tasks and schedules concatenation with an
`afterok` dependency. The job IDs go in `jobs.tsv`. After a failed run has left
the queue, run `submit` again with the same workspace to recover missing chunks
or retry concatenation. Use `status` for published chunks and the Slurm logs
under `logs/` to diagnose failed tasks.

The worker checks every record's allele identity, `QC_STATUS=PASS` and `ANN`.
An empty chunk is published with zero records. The gather step checks genomic
order and duplicate alleles across chunk boundaries, skips empty chunks when
building a nonempty combined VCF, verifies the CSI record count, and publishes:

- `combined/sites.pass.annotated.vcf.gz`
- `combined/sites.pass.annotated.vcf.gz.csi`
- `combined/summary.json` and `combined/COMPLETED`

PGx normalization can shift positions left of a BED boundary. The reports
count sites outside their original BED core. The gather step accepts shifted
sites that preserve global order and rejects out-of-order or duplicated
boundary alleles. Review the affected source chunks if that check fails.

## Evidence from the 833-sample run

The original PGx run produced 287 chunks with 57,961,624 records in
`sites.all` and 46,008,740 in `sites.pass`. All 46,008,740 PASS records received
`ANN` with SnpEff 5.4a and `GRCh38.p14`.

Staging uncompressed PGx VCFs on `tmpfs` caused Slurm memory failures. Moving
temporaries to shared disk let the work finish, but 30 concurrent tasks made
validation and compression slow. Eight concurrent tasks worked better in that
run. The automated workflow uses compressed scratch and streaming to reduce
temporary I/O. Benchmark the optimal concurrency on the target HPC with the
new workflow and its storage setup.
