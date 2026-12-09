"""Plan and run a WGS release through GLnexus, PGx and SnpEff."""

from __future__ import annotations

import gzip
import json
import os
import re
import shlex
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

import click

from impact_tools.beacon import annotate_sites as annotation
from impact_tools.beacon import pgx

AUTOSOMES = tuple(f"chr{i}" for i in range(1, 23))
CANONICAL = (*AUTOSOMES, "chrX", "chrY", "chrM")


@dataclass(frozen=True)
class Interval:
    chrom: str
    start: int
    end: int
    name: str
    padded_start: int
    padded_end: int

    def bed(self, *, padded: bool = False) -> str:
        start, end = (
            (self.padded_start, self.padded_end) if padded else (self.start, self.end)
        )
        return f"{self.chrom}\t{start}\t{end}\n"


def _contig_lengths(fai: Path) -> dict[str, int]:
    lengths = {}
    for line in fai.read_text().splitlines():
        chrom, size, *_ = line.split()
        length = int(size)
        if length < 1 or chrom in lengths:
            raise ValueError(f"Invalid or duplicate reference contig: {chrom}")
        lengths[chrom] = length
    return lengths


def make_intervals(
    fai: Path, chromosomes: tuple[str, ...], size: int, padding: int
) -> list[Interval]:
    """Tile the chosen contigs in reference order and clip padding to contig bounds."""
    lengths = _contig_lengths(fai)
    requested = set(chromosomes)
    if (
        not requested
        or requested - set(CANONICAL)
        or requested - lengths.keys()
        or len(requested) != len(chromosomes)
        or size <= 0
        or padding < 0
    ):
        raise ValueError(
            "Check canonical chromosome selection, reference names, chunk size and padding"
        )
    return [
        Interval(
            chrom,
            start,
            min(start + size, length),
            f"{chrom}_{number:03}",
            max(0, start - padding),
            min(start + size + padding, length),
        )
        for chrom, length in lengths.items()
        if chrom in requested
        for number, start in enumerate(range(0, length, size), 1)
    ]


def _sample_dict(sample: pgx.BatchSample) -> dict:
    vcf = sample.gvcf.resolve(strict=True)
    if not vcf.is_file() or not vcf.stat().st_size:
        raise ValueError(f"Missing or empty gVCF for {sample.sample_id}")
    index = next(
        (
            path
            for path in (Path(f"{vcf}.tbi"), Path(f"{vcf}.csi"))
            if path.is_file() and path.stat().st_size
        ),
        None,
    )
    if index is None:
        raise ValueError(f"Missing gVCF index for {sample.sample_id}")
    return {**asdict(sample), "gvcf": str(vcf), "gvcf_index": str(index)}


def _plan(workspace: Path) -> dict:
    plan = json.loads((workspace / "wgs-plan.json").read_text())
    if plan.get("schema_version") != 1:
        raise ValueError("Unrecognised WGS plan version")
    return plan


def _write_scripts(workspace: Path, plan: dict) -> None:
    stages = {
        "reference": (1, "4G", "02:00:00", "%j"),
        "preprocess": (plan["cpus"], plan["memory"], plan["time"], "%A_%a"),
        "prepare_annotation": (1, "2G", "00:30:00", "%j"),
        "annotate": (
            plan["annotation"]["cpus"],
            plan["annotation"]["memory"],
            plan["annotation"]["time"],
            "%A_%a",
        ),
        "concat": (
            plan["annotation"]["concat_cpus"],
            plan["annotation"]["memory"],
            plan["annotation"]["concat_time"],
            "%j",
        ),
    }
    for stage, (cpus, memory, limit, log_id) in stages.items():
        command = shlex.join(
            [
                sys.executable,
                "-m",
                "impact_tools.beacon.wgs",
                "_run",
                stage,
                str(workspace),
            ]
        )
        (workspace / f"{stage}.sbatch").write_text(
            "#!/bin/bash\n"
            f"#SBATCH --job-name=wgs_{stage}\n#SBATCH --cpus-per-task={cpus}\n"
            f"#SBATCH --ntasks=1\n#SBATCH --mem={memory}\n#SBATCH --time={limit}\n"
            f"#SBATCH --output=logs/{stage}_{log_id}.log\n"
            f"set -euo pipefail\nexec {command}\n"
        )


def prepare_workspace(workspace: Path, plan: dict) -> None:
    workspace.mkdir(parents=True, exist_ok=True)
    with annotation._lock(workspace, "submit"):
        target = workspace / "wgs-plan.json"
        if target.exists() and _plan(workspace) != plan:
            raise ValueError("This workspace already has a different WGS plan")
        (workspace / "logs").mkdir(exist_ok=True)
        (workspace / "chunks.bed").write_text(
            "".join(
                "{chrom}\t{start}\t{end}\t{name}\t{padded_start}\t{padded_end}\n".format(
                    **chunk
                )
                for chunk in plan["intervals"]
            )
        )
        _write_scripts(workspace, plan)
        if not target.exists():
            annotation._write_json(target.with_suffix(".tmp"), plan)
            target.with_suffix(".tmp").replace(target)


def _container(
    image: str, mount: Path, *args: str, read_only: Path | None = None
) -> list[str]:
    command = ["singularity", "exec", "--cleanenv", "--bind", f"{mount}:{mount}"]
    if read_only is not None:
        command.extend(["--bind", f"{read_only}:{read_only}:ro"])
    return [*command, image, *args]


def _reference(workspace: Path) -> Path:
    return workspace / "reference" / "reference.fa"


def _reference_ready(workspace: Path) -> bool:
    fasta = _reference(workspace)
    return (fasta.parent / "COMPLETED").is_file() and all(
        path.is_file() and path.stat().st_size for path in (fasta, Path(f"{fasta}.fai"))
    )


def prepare_reference(workspace: Path) -> None:
    plan = _plan(workspace)
    with annotation._lock(workspace, "reference"):
        if _reference_ready(workspace):
            return
        reference = Path(plan["reference"])
        with TemporaryDirectory(dir=workspace, prefix=".reference-") as directory:
            staging = Path(directory)
            fasta = staging / "reference.fa"
            opener = gzip.open if reference.suffix == ".gz" else open
            with opener(reference, "rt") as source, fasta.open("w") as output:
                for line in source:
                    output.write(line if line.startswith(">") else line.upper())
            subprocess.run(
                _container(plan["pgx_image"], staging, "samtools", "faidx", str(fasta)),
                check=True,
            )
            if _contig_lengths(Path(f"{fasta}.fai")) != _contig_lengths(
                Path(f"{reference}.fai")
            ):
                raise ValueError("Prepared reference does not match the input FAI")
            (staging / "COMPLETED").touch()
            staging.rename(workspace / "reference")


def _batch(
    workspace: Path, plan: dict, interval: Interval
) -> tuple[pgx.PgxBatch, pgx.PgxPipelineConfig]:
    release = f"{plan['prefix']}_{interval.name}"
    directory = workspace / "pgx-chunks" / interval.name
    reference = _reference(workspace)
    samples = tuple(
        pgx.BatchSample(
            **{
                **sample,
                "gvcf": Path(sample["gvcf"]),
                "gvcf_index": Path(sample["gvcf_index"]),
            }
        )
        for sample in plan["samples"]
    )
    batch = pgx.PgxBatch(release, samples, directory, reference)
    config = pgx.PgxPipelineConfig(
        release_id=release,
        output_dir=workspace,
        ref_fasta=reference,
        pgx_image=Path(plan["pgx_image"]),
        executor="hpc",
        gvcf_list=workspace / "wgs-plan.json",
        glnexus_image=Path(plan["glnexus_image"]),
        glnexus_config=plan["glnexus_config"],
    )
    return batch, config


def _index_exists(vcf: Path) -> bool:
    index = Path(f"{vcf}.tbi")
    return all(path.is_file() and path.stat().st_size for path in (vcf, index))


def _genotype(plan: dict, interval: Interval, batch: pgx.PgxBatch) -> None:
    bcf = plan["annotation"]["bcftools"]
    with (
        TemporaryDirectory(
            dir=plan["annotation"]["scratch"], prefix="impact-glnexus-"
        ) as directory,
        TemporaryDirectory(dir=batch.joint_vcf_path.parent, prefix=".joint-") as target,
    ):
        scratch = Path(directory)
        bed = scratch / "padded.bed"
        bed.write_text(interval.bed(padded=True))

        def extract(sample: pgx.BatchSample) -> Path:
            dest = scratch / f"{sample.sample_id}.g.vcf.gz"
            subprocess.run(
                [
                    bcf,
                    "view",
                    "-R",
                    str(bed),
                    "--regions-overlap",
                    "1",
                    "-Oz",
                    "--write-index=tbi",
                    "-o",
                    str(dest),
                    str(sample.gvcf),
                ],
                check=True,
            )
            return dest

        with ThreadPoolExecutor(max_workers=plan["cpus"]) as pool:
            slices = list(pool.map(extract, batch.samples))
        inputs = scratch / "inputs.list"
        inputs.write_text("".join(f"{path}\n" for path in slices))
        config_path = Path(plan["glnexus_config"])
        command = _container(
            plan["glnexus_image"],
            scratch,
            "glnexus_cli",
            "--bed",
            str(bed),
            "--dir",
            str(scratch / "db"),
            "--threads",
            str(plan["cpus"]),
            "--mem-gbytes",
            str(plan["glnexus_memory_gib"]),
            "--config",
            plan["glnexus_config"],
            "--list",
            str(inputs),
            read_only=config_path.parent if config_path.is_absolute() else None,
        )
        output = Path(target) / "joint.vcf.gz"
        with subprocess.Popen(command, stdout=subprocess.PIPE) as glnexus:
            try:
                subprocess.run(
                    [bcf, "view", "-Oz", "--write-index=tbi", "-o", str(output), "-"],
                    stdin=glnexus.stdout,
                    check=True,
                )
            finally:
                glnexus.stdout.close()
            if glnexus.wait():
                raise subprocess.CalledProcessError(glnexus.returncode, command)
        ids = subprocess.check_output(
            [bcf, "query", "-l", str(output)], text=True
        ).splitlines()
        if sorted(ids) != sorted(batch.sample_ids):
            raise ValueError(f"GLnexus sample list differs for {interval.name}")
        output.replace(batch.joint_vcf_path)
        Path(f"{output}.tbi").replace(batch.joint_vcf_index_path)


def _core_vcf(batch: pgx.PgxBatch, bcf: str) -> Path:
    core = batch.workspace / "data" / f"{batch.release_id}.core.vcf.gz"
    if not _index_exists(core):
        with TemporaryDirectory(dir=core.parent, prefix=".core-") as directory:
            temp = Path(directory) / "core.vcf.gz"
            subprocess.run(
                [
                    bcf,
                    "view",
                    "-T",
                    str(batch.workspace / "resources" / "core.bed"),
                    "--targets-overlap",
                    "0",
                    "-Oz",
                    "--write-index=tbi",
                    "-o",
                    str(temp),
                    str(batch.joint_vcf_path),
                ],
                check=True,
            )
            temp.replace(core)
            Path(f"{temp}.tbi").replace(Path(f"{core}.tbi"))
    return core


def _pgx_vcfs(batch: pgx.PgxBatch) -> list[Path]:
    return [
        batch.workspace / "results" / f"{batch.release_id}.{kind}.vcf.gz"
        for kind in ("sites.all", "sites.pass", "full_sample_data")
    ]


def _chunk_ready(workspace: Path, plan: dict, row: dict) -> bool:
    name = row["name"]
    directory = workspace / "pgx-chunks" / name
    release = f"{plan['prefix']}_{name}"
    marker = directory / "done"
    if not marker.is_file():
        return False
    fields = marker.read_text().split()
    if (
        len(fields) != 4
        or fields[0] != name
        or not all(field.isdecimal() for field in fields[1:])
    ):
        raise ValueError(f"Invalid WGS completion record for {name}")
    if not _index_exists(directory / "data" / f"{release}.core.vcf.gz") or any(
        not _index_exists(directory / "results" / f"{release}.{kind}.vcf.gz")
        for kind in ("sites.all", "sites.pass", "full_sample_data")
    ):
        raise ValueError(f"Incomplete published WGS chunk: {name}")
    return True


def preprocess_chunk(workspace: Path, task: int) -> None:
    plan = _plan(workspace)
    if not _reference_ready(workspace) or not 1 <= task <= len(plan["intervals"]):
        raise ValueError(
            "Missing prepared reference or task index outside the WGS plan"
        )
    row = plan["intervals"][task - 1]
    interval = Interval(**row)
    with annotation._lock(workspace, f"wgs-{interval.name}"):
        if _chunk_ready(workspace, plan, row):
            return
        started = time.monotonic()
        batch, config = _batch(workspace, plan, interval)
        pgx.create_workspace(batch, config, input_mode="gvcf_list")
        (batch.workspace / "resources" / "core.bed").write_text(interval.bed())
        with (batch.workspace / "config.yaml").open("a") as handle:
            handle.write('core_bed: "resources/core.bed"\n')
            handle.write(f"prepared_ref: {json.dumps(str(batch.ref_fasta))}\n")
        if not _index_exists(batch.joint_vcf_path):
            _genotype(plan, interval, batch)
        bcf = plan["annotation"]["bcftools"]
        _core_vcf(batch, bcf)
        commands = pgx._stage_image_resources_lines(batch, config)
        commands += pgx._snakemake_lines(batch, config, snakefile="Snakefile")
        subprocess.run(
            [
                "bash",
                "-c",
                f"set -euo pipefail\nCPUS={plan['cpus']}\n" + "\n".join(commands),
            ],
            cwd=batch.workspace,
            check=True,
        )
        all_sites, pass_sites, genotypes = _pgx_vcfs(batch)
        if not all(_index_exists(vcf) for vcf in (all_sites, pass_sites, genotypes)):
            raise ValueError(f"Missing indexed PGx output for {interval.name}")
        ids = subprocess.check_output(
            [bcf, "query", "-l", str(genotypes)], text=True
        ).splitlines()
        if sorted(ids) != sorted(batch.sample_ids):
            raise ValueError(f"PGx sample list differs for {interval.name}")
        all_count = annotation._records(bcf, all_sites)
        pass_count = annotation._records(bcf, pass_sites)
        if (
            not 0 <= pass_count <= all_count
            or annotation._records(bcf, genotypes) != all_count
        ):
            raise ValueError(f"Inconsistent PGx record counts for {interval.name}")
        elapsed = int(time.monotonic() - started)
        marker = batch.workspace / ".done"
        marker.write_text(f"{interval.name}\t{elapsed}\t{all_count}\t{pass_count}\n")
        marker.replace(batch.workspace / "done")
        batch.joint_vcf_path.unlink()
        batch.joint_vcf_index_path.unlink()


def prepare_annotation(workspace: Path) -> None:
    plan = _plan(workspace)
    bed = workspace / "chunks.bed"
    chunks = annotation.read_pgx_chunks(bed, workspace / "pgx-chunks", plan["prefix"])
    annotation.prepare_workspace(
        workspace / "annotation",
        {
            **plan["annotation"],
            "schema_version": 1,
            "bed": str(bed),
            "pgx_prefix": plan["prefix"],
            "chunks": chunks,
        },
    )


@click.group("wgs")
def cli() -> None:
    """Process a WGS cohort through GLnexus, PGx QC and SnpEff on Slurm."""


def _file_option(*flags):
    return click.option(
        *flags,
        required=True,
        type=click.Path(exists=True, dir_okay=False, path_type=Path),
    )


@cli.command()
@_file_option("--samples-tsv")
@_file_option("--ref-fasta")
@_file_option("--glnexus-image")
@_file_option("--pgx-image")
@_file_option("--snpeff-config")
@click.option(
    "--gvcf-list", type=click.Path(exists=True, dir_okay=False, path_type=Path)
)
@click.option(
    "--gvcf-dir", type=click.Path(exists=True, file_okay=False, path_type=Path)
)
@click.option(
    "--glnexus-config", required=True, help="GLnexus preset name or path to a YAML."
)
@click.option(
    "--output-dir", required=True, type=click.Path(file_okay=False, path_type=Path)
)
@click.option(
    "--scratch-dir",
    required=True,
    type=click.Path(exists=True, file_okay=False, path_type=Path),
)
@click.option(
    "--snpeff-data",
    required=True,
    type=click.Path(exists=True, file_okay=False, path_type=Path),
)
@click.option("--genome", required=True, help="Installed SnpEff genome database name.")
@click.option("--snpeff", default="snpEff", show_default=True)
@click.option("--bcftools", default="bcftools", show_default=True)
@click.option("--prefix", required=True, help="Release prefix used in all outputs.")
@click.option(
    "--chromosome",
    "chromosomes",
    multiple=True,
    help="Repeat to select specific canonical contigs. Default: chr1–chr22.",
)
@click.option(
    "--chunk-size", default=10_000_000, type=click.IntRange(min=1), show_default=True
)
@click.option(
    "--padding", default=10_000, type=click.IntRange(min=0), show_default=True
)
@click.option("--concurrency", default=8, type=click.IntRange(min=1), show_default=True)
@click.option("--cpus", default=8, type=click.IntRange(min=1), show_default=True)
@click.option("--memory", default="64G", show_default=True)
@click.option("--time", default="24:00:00", show_default=True)
@click.option(
    "--glnexus-memory-gib", default=48, type=click.IntRange(min=1), show_default=True
)
@click.option(
    "--annotation-concurrency", default=8, type=click.IntRange(min=1), show_default=True
)
@click.option(
    "--annotation-cpus", default=2, type=click.IntRange(min=1), show_default=True
)
@click.option("--annotation-memory", default="12G", show_default=True)
@click.option("--annotation-time", default="04:00:00", show_default=True)
@click.option("--java-heap", default="8g", show_default=True)
@click.option("--concat-cpus", default=8, type=click.IntRange(min=1), show_default=True)
@click.option("--concat-time", default="04:00:00", show_default=True)
def prepare(
    samples_tsv,
    ref_fasta,
    glnexus_image,
    pgx_image,
    snpeff_config,
    gvcf_list,
    gvcf_dir,
    glnexus_config,
    output_dir,
    scratch_dir,
    snpeff_data,
    genome,
    snpeff,
    bcftools,
    prefix,
    chromosomes,
    chunk_size,
    padding,
    annotation_concurrency,
    annotation_cpus,
    annotation_memory,
    annotation_time,
    java_heap,
    concat_cpus,
    concat_time,
    **resources,
) -> None:
    """Build the BED and write a reproducible plan before submitting jobs."""
    if (gvcf_list is None) == (gvcf_dir is None):
        raise click.UsageError("Provide exactly one of --gvcf-list or --gvcf-dir")
    if (
        not annotation.SAFE_NAME.fullmatch(genome)
        or not (snpeff_data / genome / "snpEffectPredictor.bin").is_file()
    ):
        raise click.ClickException(f"SnpEff database is missing: {genome}")
    for value in (
        resources["memory"],
        resources["time"],
        annotation_memory,
        annotation_time,
        java_heap,
        concat_time,
    ):
        if not re.fullmatch(r"[0-9][0-9:A-Za-z-]*", value):
            raise click.UsageError(f"Invalid resource setting: {value}")
    yaml_path = Path(glnexus_config).expanduser()
    if yaml_path.suffix.lower() in (".yaml", ".yml") or "/" in glnexus_config:
        if not yaml_path.is_file():
            raise click.UsageError("The GLnexus configuration YAML does not exist")
        glnexus_config = str(yaml_path.resolve())
    try:
        intervals = make_intervals(
            Path(f"{ref_fasta}.fai"), chromosomes or AUTOSOMES, chunk_size, padding
        )
        if any(
            not pgx.is_safe_release_id(f"{prefix}_{chunk.name}") for chunk in intervals
        ):
            raise ValueError(
                "The prefix must form a valid PGx release ID with each chunk name"
            )
        samples = pgx.parse_samples_tsv(samples_tsv)
        cohort = (
            pgx.resolve_gvcfs_from_list(gvcf_list, samples)
            if gvcf_list is not None
            else pgx.resolve_gvcfs_from_dir(gvcf_dir, samples)
        )
        annotation_plan = {
            "scratch": str(scratch_dir.resolve()),
            "genome": genome,
            "snpeff_config": str(snpeff_config.resolve()),
            "snpeff_data": str(snpeff_data.resolve()),
            "snpeff": str(Path(snpeff).expanduser().absolute())
            if "/" in snpeff
            else snpeff,
            "bcftools": str(Path(bcftools).expanduser().absolute())
            if "/" in bcftools
            else bcftools,
            "concurrency": annotation_concurrency,
            "cpus": annotation_cpus,
            "memory": annotation_memory,
            "time": annotation_time,
            "java_heap": java_heap,
            "concat_cpus": concat_cpus,
            "concat_time": concat_time,
        }
        prepare_workspace(
            output_dir.resolve(),
            {
                "schema_version": 1,
                "prefix": prefix,
                "reference": str(ref_fasta.absolute()),
                "glnexus_image": str(glnexus_image.resolve()),
                "pgx_image": str(pgx_image.resolve()),
                "glnexus_config": glnexus_config,
                "samples": [_sample_dict(sample) for sample in cohort],
                "intervals": [asdict(interval) for interval in intervals],
                "annotation": annotation_plan,
                **resources,
            },
        )
    except (OSError, ValueError, pgx.ValidationError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(
        f"WGS plan ready: {len(intervals)} intervals, {len(cohort)} samples per interval"
    )


def _dependency(job: str | None) -> list[str]:
    return [f"--dependency=afterok:{job}", "--kill-on-invalid-dep=yes"] if job else []


@cli.command()
@click.argument(
    "workspace", type=click.Path(exists=True, file_okay=False, path_type=Path)
)
@click.option("--partition", help="Slurm partition for all stages.")
def submit(workspace: Path, partition: str | None) -> None:
    """Submit the dependency chain and resume incomplete stages."""
    workspace = workspace.resolve()
    try:
        plan = _plan(workspace)
        resources = [f"--partition={partition}"] if partition else []
        with annotation._lock(workspace, "submit"):
            annotation._check_active_jobs(workspace)
            annotation_work = workspace / "annotation"
            if annotation._artifact(
                annotation_work / "combined", "sites.pass.annotated.vcf.gz"
            ):
                click.echo("WGS output already verified")
                return

            needed = [
                str(i)
                for i, row in enumerate(plan["intervals"], 1)
                if not _chunk_ready(workspace, plan, row)
            ]
            job = None
            if needed:
                if (annotation_work / "plan.json").exists():
                    raise ValueError(
                        "A PGx output disappeared after annotation preparation"
                    )
                if not _reference_ready(workspace):
                    job = annotation._submit(workspace, "reference", resources)
                array = f"{','.join(needed)}%{plan['concurrency']}"
                job = annotation._submit(
                    workspace,
                    "preprocess",
                    [*resources, *_dependency(job), f"--array={array}"],
                )

            if (annotation_work / "plan.json").is_file():
                chunks = annotation._load_plan(annotation_work)["chunks"]
                pending = [
                    str(i)
                    for i, chunk in enumerate(chunks, 1)
                    if annotation._chunk_result(annotation_work, chunk) is None
                ]
            else:
                job = annotation._submit(
                    workspace, "prepare_annotation", [*resources, *_dependency(job)]
                )
                pending = [f"1-{len(plan['intervals'])}"]
            if pending:
                array = f"{','.join(pending)}%{plan['annotation']['concurrency']}"
                job = annotation._submit(
                    workspace,
                    "annotate",
                    [*resources, *_dependency(job), f"--array={array}"],
                )
            annotation._submit(workspace, "concat", [*resources, *_dependency(job)])
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        raise click.ClickException(str(exc)) from exc


@cli.command()
@click.argument(
    "workspace", type=click.Path(exists=True, file_okay=False, path_type=Path)
)
def status(workspace: Path) -> None:
    """Report published GLnexus/PGx and annotation outputs."""
    try:
        plan = _plan(workspace)
        done = sum(_chunk_ready(workspace, plan, row) for row in plan["intervals"])
        click.echo(f"GLnexus/PGx chunks: {done}/{len(plan['intervals'])}")
        if (workspace / "annotation" / "plan.json").exists():
            annotation.report_status(workspace / "annotation")
    except (OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc


@cli.command("_run", hidden=True)
@click.argument(
    "stage",
    type=click.Choice(
        ["reference", "preprocess", "prepare_annotation", "annotate", "concat"]
    ),
)
@click.argument("workspace", type=click.Path(path_type=Path))
def _run(stage: str, workspace: Path) -> None:
    if stage == "reference":
        prepare_reference(workspace)
    elif stage == "preprocess":
        preprocess_chunk(workspace, int(os.environ["SLURM_ARRAY_TASK_ID"]))
    elif stage == "prepare_annotation":
        prepare_annotation(workspace)
    elif stage == "annotate":
        annotation.annotate_chunk(
            workspace / "annotation", int(os.environ["SLURM_ARRAY_TASK_ID"])
        )
    else:
        annotation.gather(workspace / "annotation")


if __name__ == "__main__":
    cli()
