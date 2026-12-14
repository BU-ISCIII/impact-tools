# Annotate sites-only VCFs with SnpEff on Slurm

`impact-tools beacon annotate-sites` adds SnpEff `INFO/ANN` to sites-only VCFs, one
Slurm array task per VCF. It is step 3 of the [VCF preprocessing for Beacon](wgs.md),
and `beacon wgs` runs it after PGx. This page covers running it on its own.

## Inputs

| `-i` | What is annotated |
| --- | --- |
| A `beacon pgx` analysis folder | `af/chunks/<chunk>/results/<prefix>_<chunk>.<kind>.vcf.gz` of every chunk, in `chunks.bed` order. `--kind` chooses `sites.pass` (default) or `sites.all`. |
| A folder with `*.vcf.gz` | Every sites-only VCF of the folder, each with its `.tbi` or `.csi`. |
| One `*.vcf.gz` | That VCF. |

A PGx folder can be prepared while its chunks are still running: each annotation task
checks that its PGx chunk has finished when it starts.

## Prepare and run

```bash
cd /data/ucct/bi/research/<service>
impact-tools beacon annotate-sites prepare -i /path/to/<DATE>_ANALYSIS02_PGX
cd ANALYSIS
bash lablog_annotation             # ANALYSIS03_ANNOTATION -> <DATE>_ANALYSIS03_ANNOTATION
cd <DATE>_ANALYSIS03_ANNOTATION
bash lablog                        # writes chunks.tsv and the Slurm scripts
bash _01_annotation.sh             # submits the array (and the concat with --concat)
bash _02_status_annotation.sh
```

Add `--concat` to `prepare` to also join the annotated chunks, in order, into
`concat/<prefix>.<kind>.annotated.vcf.gz`. It is a single job and slow on the whole
genome; the Beacon can ingest the chunks instead.

## What each task does

1. Decompresses its VCF into a temporary folder of the node (`$SLURM_TMPDIR`, or `/tmp`).
2. Runs SnpEff 5.4 with the configured genome (`GRCh38.p14` by default).
3. Merges `ANN` into the original records: every record and field is kept as it was
   (`AC`, `AN`, `AF`, `QC_STATUS`...) and only `INFO/ANN` is added. The task fails if a
   record is lost or its identity changes. Records left without `ANN` are reported as
   a warning.
4. Compresses, indexes and publishes `chunks/<chunk>/<chunk>.annotated.vcf.gz(.tbi)`,
   `summary.tsv` (records, records with `ANN` and seconds per stage) and `COMPLETED`.

Resources and tool paths are in the `annotate` section of `DOC/impact_tools_beacon.json`
(see the [configuration reference](wgs.md#configuration-reference)).

## Delivery

`prepare` writes `RESULTS/lablog_annotation_results`. Run it inside `RESULTS` to create
`<DATE>_entrega01/annotated_sites/` with links to the annotated chunks (and the joined
VCF, if any).

## Evidence from the 833-sample run

The PGx run produced 287 chunks with 57,961,624 records in `sites.all` and 46,008,740 in
`sites.pass`. All 46,008,740 PASS records received `ANN` with SnpEff 5.4a and
`GRCh38.p14`. In that run, staging the uncompressed VCFs on `tmpfs` caused Slurm memory
failures: if `/tmp` of the nodes is in memory, the uncompressed chunk counts against the
memory of the task (`beacon.annotate.mem_gb`).
