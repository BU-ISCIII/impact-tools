# VCF preprocessing for Beacon on the HPC

From one DRAGEN gVCF per sample to sites-only VCFs with cohort allele frequencies
(PGx QC) and SnpEff annotations, ready for the Beacon ingest. Everything runs on
Slurm with a layout: `prepare` lays out the service, each analysis
folder has a `lablog` that writes its scripts, and `_01_*.sh` submits them.

| Step | Command | Analysis folder | What it does |
| --- | --- | --- | --- |
| 1 | `beacon glnexus` | `<DATE>_ANALYSIS01_GLNEXUS` | Joint genotyping of the gVCFs with GLnexus, in chunks of the genome. |
| 2 | `beacon pgx` | `<DATE>_ANALYSIS02_PGX` | pgx_pilot AF/QC per chunk (allele frequencies, QC, `sites.pass`) and PyPGx on the pharmacogenes. |
| 3 | `beacon annotate-sites` | `<DATE>_ANALYSIS03_ANNOTATION` | SnpEff `INFO/ANN` on the PGx sites, per chunk (optionally one joined VCF). |
| all | `beacon wgs` | the three above | Prepares the three steps and submits them chained with Slurm dependencies. |

## Before you start

**Environment.** Activate the environment where impact-tools is installed
(`micromamba activate impact-tools`). The lablogs call `impact-tools`, so it has to be
active whenever you run one.

**Tool paths.** `impact_tools/conf/configuration.json`: reference, GLnexus and bcftools images, pgx_pilot checkout
and environment, PyPGx bundle, SnpEff environment and database. On another machine, or
to use other paths, override them in `~/.impact_tools/extra_config.json` or with
`impact-tools --config-file FILE ...`. `prepare` writes the settings of each step into
the service's `DOC/impact_tools_beacon.json`, and the lablogs read that file: to change
the paths or the Slurm resources of one service, edit it before running the lablogs.

**Inputs.**

| Input | Format |
| --- | --- |
| gVCFs | A folder with `<sample>.hard-filtered.gvcf.gz` and its `.tbi` (DRAGEN output, not searched recursively). |
| Sample sheet | `samples.tsv`: `sample_id <TAB> sex <TAB> country_code`, header optional, sex `M` or `F`. IDs are kept as text (leading zeros are preserved). |

The sample sheet defines the cohort: GLnexus genotypes exactly those samples, PGx uses
the sex for the ploidy of chrX/chrY and the country for the population frequencies.

## The whole chain: `beacon wgs`

Run `prepare` from the service folder (or give it with `-o`):

```bash
cd /data/ucct/bi/research/<service>
impact-tools beacon wgs prepare -i /path/to/RAW --samples-tsv samples.tsv --prefix goe833
```

| Option | Default | Meaning |
| --- | --- | --- |
| `-i, --input` | required | Folder with the gVCFs. |
| `--samples-tsv` | required | Sample sheet. |
| `--prefix` | `pgx` | Prefix of the PGx and annotation files: `<prefix>_<chunk>.sites.pass.vcf.gz`. |
| `--chromosomes` | `chr1-chr22,chrX,chrY` | Chromosomes or ranges, e.g. `chr20-chr22` or `chr17,chrX`. chrM is not supported. |
| `--chunk-mb`, `--padding` | `10`, `5000` | Chunk size (Mb) and bp genotyped on each side of a chunk. |
| `--ref-fasta` | from the configuration | Reference the gVCFs were called against (its `.fai` defines the chunks). |
| `--no-pypgx` | | Do not run PyPGx. |
| `--concat` | | Also join the annotated chunks into one VCF (the Beacon can ingest the chunks). |
| `-o, --output-dir` | current folder | Service folder. |

`prepare` lays out the service and submits nothing:

```text
<service>/
├── ANALYSIS/
│   ├── samples.tsv                 sample sheet of the service
│   ├── samples_id.txt              samples to genotype
│   ├── lablog_wgs                  dates the three folders, writes _01_wgs.sh and _02_status_wgs.sh
│   ├── lablog_glnexus  lablog_pgx  lablog_annotation
│   ├── ANALYSIS01_GLNEXUS/lablog
│   ├── ANALYSIS02_PGX/lablog
│   └── ANALYSIS03_ANNOTATION/lablog
├── DOC/impact_tools_beacon.json    paths and Slurm resources read by the lablogs
├── RAW/                            links to the gVCFs (+ .tbi) of the sample sheet
├── REFERENCES/                     links to the reference FASTA and its .fai
├── RESULTS/lablog_beacon_results   builds the delivery
└── TMP/                            GLnexus work folders (one per running chunk)
```
The lablogs read the gVCFs from `../../RAW` and the reference from `../../REFERENCES`,
so the service keeps track of its inputs. The links point to the original files,
which are never copied or moved.

Then, in `ANALYSIS`:

```bash
cd ANALYSIS
bash lablog_wgs        # ANALYSIS0N_* -> <DATE>_ANALYSIS0N_*, writes _01_wgs.sh and _02_status_wgs.sh
bash _01_wgs.sh        # submits the whole chain
bash _02_status_wgs.sh # progress of the three steps and logs with errors
```

`_01_wgs.sh` runs the `lablog` of each dated folder that has no scripts yet, in order,
and submits GLnexus, then PGx (AF/QC and PyPGx) with `afterok` on GLnexus, then the
annotation with `afterok` on the AF/QC array. If a step fails, Slurm cancels the later
ones. Run `_01_wgs.sh` again after fixing the cause: finished chunks are not repeated.
It refuses to submit while jobs of the analysis are still in the queue.

To go step by step instead, run `bash lablog` and then `bash _01_*.sh` inside each dated
folder, in order (GLNEXUS, PGX, ANNOTATION). The PGx lablog finds the GLnexus folder of
the same `ANALYSIS`, and the annotation lablog finds the PGx folder.

## Step 1: GLnexus joint genotyping

The genome is cut into chunks of `--chunk-mb` (10 Mb); a last piece shorter than half a
chunk is joined to the previous one. With hg38 that gives 287 chunks for chr1-chr22 and
309 with chrX and chrY. Each array task:

1. extracts the chunk plus `--padding` (5 kb) on each side from every gVCF,
2. runs GLnexus 1.4.1 (Singularity) on that region,
3. keeps the records whose POS falls inside the chunk, so the chunk VCFs never overlap
   and need no merging,
4. checks that the VCF has exactly the samples of `samples_id.txt`.

The GLnexus configuration is the bundled `goe_dragen_unfiltered_allfields.yml`
(`beacon.glnexus.glnexus_config` to use another YAML or a GLnexus preset). It keeps every
call (no quality filters, `revise_genotypes: false`) and lifts the DRAGEN INFO fields to
per-sample `FORMAT/INFO_*` fields.

**chrX and chrY.** DRAGEN calls males haploid there, and GLnexus only writes diploid
genotypes. Two things are done for the chunks of chrX and chrY:

- They use `glnexus_config_chrXY.yml`, the same configuration without the FORMAT fields
  whose number of values depends on ploidy (`GP`, `PL`, `PRI`, `SPL`). With them,
  GLnexus stops at the first haploid call (`GP vector length 3, expected 6`).
- GLnexus writes a haploid call `N` as `./N`. For the males of the sample sheet it is
  rewritten as `N/N`, the same diploid form as their `0/0`. pgx_pilot `fix_ploidy` turns
  `N/N` into the haploid `N`; from `./N` it would keep the empty allele and lose the call.

That is why chrX and chrY need the sample sheet: `beacon glnexus` asks for
`--samples-tsv` when they are included (`beacon wgs` passes it).

Before writing the scripts, the lablog checks that a task fits in a node of the
partition and that `TMP` has room for the chunks running at once.

```text
<DATE>_ANALYSIS01_GLNEXUS/
├── chunks.bed                       chrom, start, end, chunk, padded start, padded end
├── glnexus_config.yml               autosomes
├── glnexus_config_chrXY.yml         chrX and chrY
├── glnexus.sbatch  _01_glnexus.sh  _02_status_glnexus.sh
├── chunks/<chunk>.vcf.gz(.tbi)      joint genotypes of the chunk
├── chunks/<chunk>.timing.tsv        seconds of each stage
├── chunks/<chunk>.done              written last
├── timing_glnexus.tsv               all chunks (written by _02_status_glnexus.sh)
├── jobs.txt                         Slurm jobs of this analysis
└── logs/
```

Default resources (`beacon.glnexus`, measured with 833 samples): `short_idx`, 10 CPUs,
120 GB per task (GLnexus `--mem-gbytes 110`), 30 tasks at once. With 100 samples a
chunk takes a few minutes; with 833, up to about an hour.

## Step 2: PGx

pgx_pilot v0.2.2 from a local checkout with its micromamba environment. The checkout
must have `dtype=str` in the `pd.read_csv` calls of `generate_groups.py`,
`extract_pgx_samples.py` and `generate_sex_map.py`, so that sample IDs with leading
zeros are not read as numbers; the lablog refuses an unpatched checkout.

- **AF/QC** (`Snakefile`), one array task per GLnexus chunk: normalisation, allele
  frequencies, genotype masking, sex-aware ploidy (`fix_ploidy`) and variant QC.
  Outputs per chunk, in `af/chunks/<chunk>/results/`:
  - `<prefix>_<chunk>.sites.pass.vcf.gz`: sites that pass QC, for the Beacon;
  - `<prefix>_<chunk>.sites.all.vcf.gz`: every site;
  - `<prefix>_<chunk>.full_sample_data.vcf.gz`: genotypes with QC tags.
- **PyPGx** (`Snakefile.pypgx`, PyPGx 0.27.0 with its bundle), one job on the regions of
  the pharmacogenes: `pypgx/results/pgx/merged_*.csv` with alleles, genotypes and
  phenotypes per sample. Skip it with `--no-pypgx`.

The sample sheet may list fewer samples than the VCF: the others are removed before
both workflows. A sample of the sheet that is not in the VCF is an error.

```text
<DATE>_ANALYSIS02_PGX/
├── samples.tsv -> ../samples.tsv    linked by the lablog
├── samples_id.txt                   samples analysed
├── pgx_af.sbatch  pypgx.sbatch
├── _00_test_pgx.sh                  dry run (snakemake -n) of the first chunk
├── _01_pgx.sh  _02_status_pgx.sh  _03_report_pgx.sh
├── af/chunks/<chunk>/results/       AF/QC outputs of each chunk
├── pypgx/results/pgx/merged_*.csv
├── pgx_metrics.json  pgx_report.html   (refreshed by _03_report_pgx.sh)
└── logs/
```

Default resources (`beacon.pgx.af` and `beacon.pgx.pypgx`): `middle_idx`; AF/QC 4 CPUs,
16 GB, 15 tasks at once (2-3 minutes per chunk with 100 samples); PyPGx 8 CPUs, 32 GB.

**Missing genotypes on chrX/chrY.** pgx_pilot masks low-quality genotypes with the same
thresholds for both sexes. Males have one copy of chrX, so about half the depth, and
end up with more masked genotypes than females there (in a 100-sample test, 60 % against
18 % in the first chrX chunk). That is pgx_pilot behaviour and it is not changed here.

## Step 3: SnpEff annotation

SnpEff 5.4 (`GRCh38.p14`) on each PGx chunk. The annotated VCF keeps every original
record and field (`AC`, `AN`, `AF`, `QC_STATUS`...) and adds `INFO/ANN`. Records that
SnpEff leaves without `ANN` are reported as a warning, not an error. The task checks
that no record was lost or changed.

```text
<DATE>_ANALYSIS03_ANNOTATION/
├── chunks.tsv
├── annotate.sbatch  annotate_concat.sbatch  _01_annotation.sh  _02_status_annotation.sh
├── chunks/<chunk>/<chunk>.annotated.vcf.gz(.tbi)   plus summary.tsv and COMPLETED
├── concat/<prefix>.sites.pass.annotated.vcf.gz     only with --concat
└── logs/
```

Default resources (`beacon.annotate`): `short_idx`, 2 CPUs, 12 GB (Java 8 GB), 30 tasks
at once. The concat (`--concat`) is a single job submitted after the chunks. On the
whole genome it is slow, and the Beacon can ingest the chunks instead.

## Running one step alone

Each step can be prepared on its own, for instance to genotype without PGx, or to
annotate VCFs that come from elsewhere. Each `prepare` lays out its own service, so use
a different service folder for each one:

```bash
# GLnexus only (--samples-tsv is needed with chrX/chrY; --samples TXT genotypes a subset)
impact-tools beacon glnexus prepare -i /path/to/RAW --samples-tsv samples.tsv

# PGx on a GLnexus folder, a folder of joint VCFs or a single joint VCF
impact-tools beacon pgx prepare -i /path/to/<DATE>_ANALYSIS01_GLNEXUS --samples-tsv samples.tsv --prefix goe833

# Annotation of a PGx folder (--kind sites.pass|sites.all), a folder of sites VCFs or one VCF
impact-tools beacon annotate-sites prepare -i /path/to/<DATE>_ANALYSIS02_PGX
```

Then, as always:
1. `cd ANALYSIS` and `bash lablog_<step>`, which dates the folder;
2. `cd` into the dated folder and `bash lablog`, which writes the scripts;
3. `bash _01_<step>.sh`, which submits them.

PGx accepts a GLnexus folder whose chunks are still running: each task checks its chunk
when it starts.

## Progress, errors and resuming

- `_02_status_<step>.sh` in each dated folder, or `_02_status_wgs.sh` in `ANALYSIS`:
  chunks done, jobs in the queue and missing chunks.
- `logs/` in each dated folder: one log per array task, named
  `<DATE>_<step>_<job>_<task>.log`. The task number is the line of `chunks.bed` (GLnexus)
  or of `chunks.tsv` (PGx, annotation).
- To resume, run `_01_<step>.sh` (or `_01_wgs.sh`) again: only chunks without their
  `done` marker are submitted.
- To redo a finished chunk, delete its outputs (for GLnexus, `chunks/<chunk>.*`) and
  run `_01_<step>.sh` again.

## Delivery

`prepare` writes a delivery lablog in `RESULTS`: `lablog_beacon_results` for
`beacon wgs`, or `lablog_glnexus_results`, `lablog_pgx_results` and
`lablog_annotation_results` for a step alone. Run it inside `RESULTS` once the analysis
is finished. It creates `<DATE>_entrega01` with relative links to the outputs. For
`beacon wgs`:

| Folder | Contents |
| --- | --- |
| `annotated_sites/` | Annotated chunks (and the joined VCF with `--concat`), for the Beacon ingest. |
| `pypgx/` | `merged_*.csv` of PyPGx. |
| `reports/` | `pgx_report.html`, `pgx_metrics.json`, `timing_glnexus.tsv`. |

Then close the run:

```bash
impact-tools beacon wgs finish /path/to/<service>/ANALYSIS
impact-tools beacon wgs finish /path/to/<service>/ANALYSIS --transfer user@host:/path/to/target
```

`finish` refuses a run with unfinished chunks. It refreshes the PGx report and
`timing_glnexus.tsv`, lists the temporary work files (GLnexus folders of this analysis
in `TMP`, Snakemake temporaries of PGx) and deletes them after asking (`--yes` to skip
the question). It never deletes results. With `--transfer` it copies the latest
delivery, following its links, with `rsync`.

## Configuration reference

The `beacon` sections of `configuration.json` (see `impact_tools/conf/initial_config.yaml`
for the commented version). Change them per service in `DOC/impact_tools_beacon.json`.

| Section | Keys |
| --- | --- |
| `glnexus` | `ref_fasta`, `glnexus_image`, `bcftools_image`, `glnexus_config`, `tmp_dir` (default: service `TMP`), `module_load`, `chromosomes`, `chunk_mb`, `padding`, `partition`, `time`, `cpus`, `mem_gb`, `glnexus_mem_gb` (below `mem_gb`), `max_parallel`, `gb_per_mb_per_sample` (TMP estimate). |
| `pgx` | `pgx_pilot_dir`, `pgx_env`, `pypgx_bundle`, `ref_fasta`; `af` and `pypgx`: `partition`, `time`, `cpus`, `mem_gb` (and `max_parallel`, `read_thread`, `write_thread` for `af`). |
| `annotate` | `snpeff_env`, `snpeff_config`, `snpeff_data`, `genome`, `java_heap`, `bcftools_image`, `module_load`, `partition`, `time`, `cpus`, `mem_gb`, `max_parallel`; `concat`: `partition`, `time`, `cpus`, `mem_gb`. |
