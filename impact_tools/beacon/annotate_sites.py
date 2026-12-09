"""Plan, annotate and gather indexed PGx PASS-site VCFs on Slurm."""

from __future__ import annotations

import fcntl
import getpass
import gzip
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from itertools import zip_longest
from pathlib import Path
from tempfile import TemporaryDirectory

import click

ANN_HEADER = "##INFO=<ID=ANN,"
COLUMNS = "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


def read_pgx_chunks(bed: Path, root: Path, prefix: str) -> list[dict]:
    """Pair the BED core intervals with PGx's four-column completion records."""
    if not SAFE_NAME.fullmatch(prefix):
        raise ValueError(f"Invalid PGx prefix: {prefix}")
    chunks = []
    names = set()
    seen_chromosomes = set()
    previous_chrom, previous_end = None, 0
    for line in bed.read_text().splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        fields = line.split()
        if len(fields) < 4:
            raise ValueError(f"Expected BED columns CHROM START END CHUNK: {line}")
        chrom, start, end, name = fields[:4]
        start, end = int(start), int(end)
        if not SAFE_NAME.fullmatch(name) or name in names:
            raise ValueError(f"Invalid or duplicate BED chunk: {name}")
        if chrom != previous_chrom:
            if chrom in seen_chromosomes:
                raise ValueError(f"BED chromosome {chrom} is not contiguous")
            previous_chrom, previous_end = chrom, 0
            seen_chromosomes.add(chrom)
        if start < previous_end or end <= start:
            raise ValueError(f"Overlapping or invalid BED core interval: {name}")
        names.add(name)
        previous_end = end

        directory = root / name
        done = (directory / "done").read_text().split()
        if len(done) != 4 or done[0] != name:
            raise ValueError(f"Invalid PGx done marker for {name}")
        all_count, expected = map(int, done[2:])
        if not 0 <= expected <= all_count:
            raise ValueError(f"Invalid PGx PASS count for {name}")
        vcf = (directory / "results" / f"{prefix}_{name}.sites.pass.vcf.gz").resolve(
            strict=True
        )
        info = vcf.stat()
        if (
            not stat.S_ISREG(info.st_mode)
            or not info.st_size
            or not any(
                idx.is_file() and idx.stat().st_size
                for idx in (Path(f"{vcf}.tbi"), Path(f"{vcf}.csi"))
            )
        ):
            raise ValueError(f"Missing VCF or index for {name}: {vcf}")
        chunks.append(
            {
                "chrom": chrom,
                "start": start,
                "end": end,
                "name": name,
                "records": expected,
                "vcf": str(vcf),
                "size": info.st_size,
                "mtime_ns": info.st_mtime_ns,
            }
        )
    if not chunks:
        raise ValueError("No intervals in the BED")
    return chunks


def _write_json(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, indent=2) + "\n")


def _load_plan(workspace: Path) -> dict:
    plan = json.loads((workspace / "plan.json").read_text())
    if plan.get("schema_version") != 1:
        raise ValueError("Unrecognised annotation plan version")
    return plan


def _slurm_script(
    stage: str, cpus: int, memory: str, time_limit: str, workspace: Path
) -> str:
    command = shlex.join(
        [
            sys.executable,
            "-m",
            "impact_tools.beacon.annotate_sites",
            stage,
            str(workspace),
        ]
    )
    job_name = "pgx_ann" if stage == "_annotate" else "pgx_concat"
    log_name = "annotate_%A_%a.log" if stage == "_annotate" else "concat_%j.log"
    return (
        "#!/bin/bash\n"
        f"#SBATCH --job-name={job_name}\n"
        "#SBATCH --ntasks=1\n"
        f"#SBATCH --cpus-per-task={cpus}\n"
        f"#SBATCH --mem={memory}\n"
        f"#SBATCH --time={time_limit}\n"
        f"#SBATCH --output=logs/{log_name}\n"
        "set -euo pipefail\n"
        f"exec {command}\n"
    )


def prepare_workspace(workspace: Path, plan: dict) -> None:
    workspace.mkdir(parents=True, exist_ok=True)
    with _lock(workspace, "submit"):
        target = workspace / "plan.json"
        if target.exists() and _load_plan(workspace) != plan:
            raise ValueError(
                "This workspace already has a different plan. Use another output directory."
            )
        (workspace / "logs").mkdir(exist_ok=True)
        script = _slurm_script(
            "_annotate", plan["cpus"], plan["memory"], plan["time"], workspace
        )
        (workspace / "annotate.sbatch").write_text(script)
        script = _slurm_script(
            "_gather",
            plan["concat_cpus"],
            plan["memory"],
            plan["concat_time"],
            workspace,
        )
        (workspace / "concat.sbatch").write_text(script)
        if not target.exists():
            _write_json(target.with_suffix(".tmp"), plan)
            target.with_suffix(".tmp").replace(target)


@contextmanager
def _lock(workspace: Path, name: str):
    directory = workspace / ".locks"
    directory.mkdir(exist_ok=True)
    with (directory / name).open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _header(handle):
    meta = []
    for line in handle:
        if line.startswith("##"):
            meta.append(line)
        elif line == COLUMNS:
            return meta, line
        else:
            break
    raise ValueError("Expected an eight-column, sites-only VCF header")


def _info(field: str) -> dict[str, str]:
    if field == ".":
        return {}
    tags = {}
    for item in field.split(";"):
        key, _, value = item.partition("=")
        if not key or key in tags:
            raise ValueError(f"Invalid or duplicate INFO key: {key!r}")
        tags[key] = value
    return tags


def merge_annotations(original, annotated, output, chunk: dict) -> dict:
    """Keep the original record text and append only SnpEff's ANN value."""
    original_meta, columns = _header(original)
    if any(line.startswith(ANN_HEADER) for line in original_meta):
        raise ValueError("PGx input already declares INFO/ANN")
    output.writelines(original_meta)
    if annotated is not None:
        annotated_meta, _ = _header(annotated)
        ann_meta = [line for line in annotated_meta if line.startswith(ANN_HEADER)]
        if len(ann_meta) != 1:
            raise ValueError("SnpEff output must declare INFO/ANN once")
        output.write(ann_meta[0])
    output.write(columns)

    total = outside = 0
    first_pos = last_pos = None
    first_alleles: set[tuple[str, str]] = set()
    last_alleles: set[tuple[str, str]] = set()
    for before, after in zip_longest(
        original, annotated if annotated is not None else ()
    ):
        if before is None or after is None:
            raise ValueError("Input and SnpEff output have different record counts")
        old, new = (line.rstrip("\n").split("\t") for line in (before, after))
        if len(old) != 8 or len(new) != 8 or old[:5] != new[:5]:
            raise ValueError(f"SnpEff changed record identity at {old[:2]}")
        chrom, position = old[:2]
        pos = int(position)
        if (
            chrom != chunk["chrom"]
            or pos < 1
            or (last_pos is not None and pos < last_pos)
        ):
            raise ValueError(
                f"Unexpected chromosome or position order at {chrom}:{pos}"
            )
        if pos != last_pos:
            last_alleles = set()
        allele = (old[3], old[4])
        if allele in last_alleles:
            raise ValueError(f"Duplicate record at {chrom}:{pos} {allele}")
        last_alleles.add(allele)
        last_pos = pos
        if first_pos is None:
            first_pos = pos
            first_alleles = last_alleles
        outside += not (chunk["start"] < pos <= chunk["end"])

        original_info = _info(old[7])
        ann = _info(new[7]).get("ANN")
        if original_info.get("QC_STATUS") != "PASS" or "ANN" in original_info:
            raise ValueError(
                f"Expected QC_STATUS=PASS and unannotated INFO at {chrom}:{pos}"
            )
        if ann in (None, "", "."):
            raise ValueError(f"SnpEff did not return ANN at {chrom}:{pos}")
        output.write(before.rstrip("\n") + ";ANN=" + ann + "\n")
        total += 1

    if total != chunk["records"]:
        raise ValueError(
            f"{chunk['name']}: expected {chunk['records']} records, found {total}"
        )
    return {
        "records": total,
        "with_ANN": total,
        "outside_core": outside,
        "first_pos": first_pos,
        "first_alleles": sorted(first_alleles),
        "last_pos": last_pos,
        "last_alleles": sorted(last_alleles),
    }


def _artifact(directory: Path, filename: str) -> dict | None:
    if not directory.exists():
        return None
    paths = [
        directory / filename,
        directory / f"{filename}.csi",
        directory / "summary.json",
    ]
    if not (directory / "COMPLETED").is_file() or any(
        not path.is_file() or not path.stat().st_size for path in paths
    ):
        raise ValueError(f"Incomplete published output: {directory}")
    return json.loads(paths[-1].read_text())


def _chunk_result(workspace: Path, chunk: dict) -> dict | None:
    summary = _artifact(
        workspace / "chunks" / chunk["name"], "sites.pass.annotated.vcf.gz"
    )
    if summary is not None and (
        summary.get("chunk") != chunk["name"]
        or summary.get("records") != chunk["records"]
        or summary.get("with_ANN") != chunk["records"]
    ):
        raise ValueError(
            f"Published output does not match the plan for {chunk['name']}"
        )
    return summary


def _stop(processes) -> None:
    for process in reversed(processes):
        for stream in (process.stdin, process.stdout):
            if stream is not None and not stream.closed:
                try:
                    stream.close()
                except BrokenPipeError:
                    pass
        if process.poll() is None:
            process.kill()
        process.wait()


def _annotate_vcf(plan: dict, staged: Path, output: Path, chunk: dict) -> dict:
    processes = []
    try:
        indexer = subprocess.Popen(
            [
                plan["bcftools"],
                "view",
                "--no-version",
                "--threads",
                str(plan["cpus"] - 1),
                "-Oz",
                "--write-index=csi",
                "-o",
                str(output),
                "-",
            ],
            stdin=subprocess.PIPE,
            text=True,
        )
        processes.append(indexer)
        annotation = None
        if chunk["records"]:
            decompressor = subprocess.Popen(
                ["gzip", "-dc", "--", str(staged)], stdout=subprocess.PIPE
            )
            processes.append(decompressor)
            snpeff = subprocess.Popen(
                [
                    plan["snpeff"],
                    f"-Xmx{plan['java_heap']}",
                    "ann",
                    "-c",
                    plan["snpeff_config"],
                    "-dataDir",
                    plan["snpeff_data"],
                    "-noDownload",
                    "-noStats",
                    "-noLog",
                    plan["genome"],
                ],
                stdin=decompressor.stdout,
                stdout=subprocess.PIPE,
                text=True,
            )
            processes.append(snpeff)
            decompressor.stdout.close()
            annotation = snpeff.stdout
        with gzip.open(staged, "rt") as original:
            summary = merge_annotations(original, annotation, indexer.stdin, chunk)
        indexer.stdin.close()
        for process in reversed(processes):
            if process.wait():
                raise subprocess.CalledProcessError(process.returncode, process.args)
        return summary
    finally:
        _stop(processes)


def _records(bcftools: str, vcf: Path) -> int:
    return int(subprocess.check_output([bcftools, "index", "-n", str(vcf)], text=True))


def annotate_chunk(workspace: Path, task: int) -> None:
    plan = _load_plan(workspace)
    if not 1 <= task <= len(plan["chunks"]):
        raise ValueError(f"Task index outside the plan: {task}")
    chunk = plan["chunks"][task - 1]
    name = chunk["name"]
    parent = workspace / "chunks"
    parent.mkdir(exist_ok=True)
    with _lock(workspace, f"chunk-{name}"):
        if _chunk_result(workspace, chunk) is not None:
            click.echo(f"{name}: already verified")
            return
        started = time.monotonic()
        vcf = Path(chunk["vcf"])
        info = vcf.stat()
        if (info.st_size, info.st_mtime_ns) != (chunk["size"], chunk["mtime_ns"]):
            raise ValueError(f"Input has changed since planning: {vcf}")
        with (
            TemporaryDirectory(dir=plan["scratch"], prefix="impact-sites-") as scratch,
            TemporaryDirectory(dir=parent, prefix=f".{name}-") as staging,
        ):
            local_input = Path(scratch) / "input.vcf.gz"
            shutil.copyfile(vcf, local_input)
            info = vcf.stat()
            if (info.st_size, info.st_mtime_ns) != (chunk["size"], chunk["mtime_ns"]):
                raise ValueError(f"Input changed during staging: {vcf}")
            staged_at = time.monotonic()
            output = Path(staging) / "sites.pass.annotated.vcf.gz"
            summary = _annotate_vcf(plan, local_input, output, chunk)
            if _records(plan["bcftools"], output) != chunk["records"]:
                raise ValueError(f"Index reports an incorrect record count for {name}")
            summary.update(
                chunk=name,
                input_bytes=chunk["size"],
                staging_s=round(staged_at - started, 3),
                total_s=round(time.monotonic() - started, 3),
            )
            _write_json(Path(staging) / "summary.json", summary)
            (Path(staging) / "COMPLETED").touch()
            Path(staging).rename(parent / name)
        click.echo(f"{name}: {summary['records']} records")


def gather(workspace: Path) -> None:
    plan = _load_plan(workspace)
    filename = "sites.pass.annotated.vcf.gz"
    expected = sum(chunk["records"] for chunk in plan["chunks"])
    with _lock(workspace, "gather"):
        existing = _artifact(workspace / "combined", filename)
        if existing is not None:
            if existing.get("records") != expected:
                raise ValueError("Combined output does not match the plan")
            click.echo("Combined VCF already verified")
            return

        inputs = []
        previous = None
        outside = 0
        for chunk in plan["chunks"]:
            metrics = _chunk_result(workspace, chunk)
            if metrics is None:
                raise ValueError(f"Missing completed chunk: {chunk['name']}")
            outside += metrics["outside_core"]
            if not metrics["records"]:
                continue
            if previous is not None and previous[0] == chunk["chrom"]:
                _, end, alleles = previous
                start = metrics["first_pos"]
                first = {tuple(allele) for allele in metrics["first_alleles"]}
                if start < end or (start == end and alleles & first):
                    raise ValueError(
                        f"Overlapping order or duplicate allele across boundary: {chunk['name']}"
                    )
            previous = (
                chunk["chrom"],
                metrics["last_pos"],
                {tuple(allele) for allele in metrics["last_alleles"]},
            )
            inputs.append(workspace / "chunks" / chunk["name"] / filename)

        started = time.monotonic()
        with TemporaryDirectory(dir=workspace, prefix=".combined-") as staging:
            destination = Path(staging)
            output = destination / filename
            file_list = destination / "inputs.list"
            # Retain a valid header and index for a release with zero PASS records.
            file_list.write_text("".join(f"{path}\n" for path in inputs))
            if len(inputs) > 1:
                threads = str(plan["concat_cpus"] - 1)
                subprocess.run(
                    [
                        plan["bcftools"],
                        "concat",
                        "--threads",
                        threads,
                        "-Oz",
                        "-f",
                        str(file_list),
                        "-o",
                        str(output),
                    ],
                    check=True,
                )
                # The inline CSI from concat can lack the metadata used by index -n.
                subprocess.run(
                    [plan["bcftools"], "index", "--threads", threads, str(output)],
                    check=True,
                )
            else:
                origin = (
                    inputs[0]
                    if inputs
                    else workspace / "chunks" / plan["chunks"][0]["name"] / filename
                )
                shutil.copyfile(origin, output)
                shutil.copyfile(f"{origin}.csi", f"{output}.csi")

            if _records(plan["bcftools"], output) != expected:
                raise ValueError("Combined index does not match the expected count")
            _write_json(
                destination / "summary.json",
                {
                    "chunks": len(plan["chunks"]),
                    "records": expected,
                    "with_ANN": expected,
                    "outside_core": outside,
                    "total_s": round(time.monotonic() - started, 3),
                },
            )
            (destination / "COMPLETED").touch()
            destination.rename(workspace / "combined")
        click.echo(str(workspace / "combined" / filename))


def _submit(workspace: Path, stage: str, args: list[str]) -> str:
    output = subprocess.check_output(
        [
            "sbatch",
            "--parsable",
            "--chdir",
            str(workspace),
            *args,
            str(workspace / f"{stage}.sbatch"),
        ],
        text=True,
    ).strip()
    job = output.split(";", 1)[0]
    if not job.isdecimal():
        raise ValueError(f"Unexpected sbatch response: {output!r}")
    with (workspace / "jobs.tsv").open("a") as log:
        log.write(f"{stage}\t{job}\n")
    click.echo(f"{stage}: {job}")
    return job


@click.group("annotate-sites")
def cli() -> None:
    """Annotate already-generated PGx sites.pass chunks and concatenate them."""


@cli.command()
@click.option(
    "--bed", required=True, type=click.Path(exists=True, dir_okay=False, path_type=Path)
)
@click.option(
    "--pgx-chunks",
    required=True,
    type=click.Path(exists=True, file_okay=False, path_type=Path),
)
@click.option("--prefix", required=True, help="PGx output prefix, e.g. glnexus_833.")
@click.option(
    "--output-dir", required=True, type=click.Path(file_okay=False, path_type=Path)
)
@click.option(
    "--scratch-dir",
    required=True,
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    help="Disk-backed directory accessible from compute nodes.",
)
@click.option("--genome", required=True, help="Installed SnpEff genome database name.")
@click.option(
    "--snpeff-config",
    required=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
)
@click.option(
    "--snpeff-data",
    required=True,
    type=click.Path(exists=True, file_okay=False, path_type=Path),
)
@click.option("--snpeff", default="snpEff", show_default=True)
@click.option("--bcftools", default="bcftools", show_default=True)
@click.option("--concurrency", default=8, type=click.IntRange(min=1), show_default=True)
@click.option("--cpus", default=2, type=click.IntRange(min=1), show_default=True)
@click.option("--concat-cpus", default=8, type=click.IntRange(min=1), show_default=True)
@click.option("--memory", default="12G", show_default=True)
@click.option("--java-heap", default="8g", show_default=True)
@click.option("--time", default="04:00:00", show_default=True)
@click.option("--concat-time", default="04:00:00", show_default=True)
def prepare(
    bed,
    pgx_chunks,
    prefix,
    output_dir,
    scratch_dir,
    genome,
    snpeff_config,
    snpeff_data,
    **settings,
) -> None:
    """Validate the PGx manifests and write a reproducible Slurm plan."""
    if (
        not SAFE_NAME.fullmatch(genome)
        or not (snpeff_data / genome / "snpEffectPredictor.bin").is_file()
    ):
        raise click.ClickException(f"SnpEff database is missing: {genome}")
    for key in ("memory", "java_heap", "time", "concat_time"):
        if not re.fullmatch(r"[0-9][0-9:A-Za-z-]*", settings[key]):
            raise click.BadParameter(
                f"Invalid resource setting: {settings[key]}", param_hint=key
            )
    for key in ("snpeff", "bcftools"):
        if "/" in settings[key]:
            settings[key] = str(Path(settings[key]).expanduser().absolute())
    try:
        chunks = read_pgx_chunks(bed, pgx_chunks, prefix)
        workspace = output_dir.resolve()
        plan = dict(
            schema_version=1,
            bed=str(bed.resolve()),
            pgx_prefix=prefix,
            chunks=chunks,
            scratch=str(scratch_dir.resolve()),
            genome=genome,
            snpeff_config=str(snpeff_config.resolve()),
            snpeff_data=str(snpeff_data.resolve()),
            **settings,
        )
        prepare_workspace(workspace, plan)
    except (OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(
        f"Plan ready: {len(chunks)} chunks, {sum(c['records'] for c in chunks)} PASS records"
    )


def _check_active_jobs(workspace: Path) -> None:
    history = workspace / "jobs.tsv"
    if history.exists():
        jobs = {line.split()[1] for line in history.read_text().splitlines()}
        queue = subprocess.check_output(
            ["squeue", "-h", "-u", getpass.getuser(), "-o", "%i"], text=True
        )
        active = {line.split("_", 1)[0] for line in queue.splitlines()}
        if jobs & active:
            raise ValueError("This workspace already has active Slurm jobs")


@cli.command()
@click.argument(
    "workspace", type=click.Path(exists=True, file_okay=False, path_type=Path)
)
@click.option("--partition", help="Slurm partition for annotation and concatenation.")
def submit(workspace: Path, partition: str | None) -> None:
    """Submit missing chunks and schedule concatenation after their success."""
    workspace = workspace.resolve()
    try:
        plan = _load_plan(workspace)
        with _lock(workspace, "submit"):
            if (
                _artifact(workspace / "combined", "sites.pass.annotated.vcf.gz")
                is not None
            ):
                click.echo("Combined VCF already verified")
                return
            _check_active_jobs(workspace)
            pending = [
                str(i)
                for i, chunk in enumerate(plan["chunks"], 1)
                if _chunk_result(workspace, chunk) is None
            ]
            resources = [f"--partition={partition}"] if partition else []
            dependency = []
            if pending:
                array = f"{','.join(pending)}%{plan['concurrency']}"
                job = _submit(workspace, "annotate", [*resources, f"--array={array}"])
                dependency = [
                    f"--dependency=afterok:{job}",
                    "--kill-on-invalid-dep=yes",
                ]
            _submit(workspace, "concat", [*resources, *dependency])
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        raise click.ClickException(str(exc)) from exc


def report_status(workspace: Path) -> None:
    plan = _load_plan(workspace)
    metrics = [_chunk_result(workspace, chunk) for chunk in plan["chunks"]]
    verified = sum(result is not None for result in metrics)
    click.echo(f"Verified chunks: {verified}/{len(metrics)}")
    click.echo(
        f"Records with ANN: {sum(result['with_ANN'] for result in metrics if result)}"
    )
    combined = _artifact(workspace / "combined", "sites.pass.annotated.vcf.gz")
    if combined is not None:
        click.echo(f"Combined VCF: {combined['records']} records")


@cli.command()
@click.argument(
    "workspace", type=click.Path(exists=True, file_okay=False, path_type=Path)
)
def status(workspace: Path) -> None:
    """Report published and missing chunks using the saved plan."""
    try:
        report_status(workspace)
    except (OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc


@cli.command("_annotate", hidden=True)
@click.argument("workspace", type=click.Path(path_type=Path))
def _worker(workspace: Path) -> None:
    annotate_chunk(workspace, int(os.environ["SLURM_ARRAY_TASK_ID"]))


@cli.command("_gather", hidden=True)
@click.argument("workspace", type=click.Path(path_type=Path))
def _gather_worker(workspace: Path) -> None:
    gather(workspace)


if __name__ == "__main__":
    cli()
