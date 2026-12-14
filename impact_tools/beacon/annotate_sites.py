"""SnpEff annotation of sites-only VCFs on Slurm, BU-ISCIII lablog style.

`beacon annotate-sites prepare` (setup_service) writes ANALYSIS/lablog_annotation
(mv ANALYSIS03_ANNOTATION <DATE>_ANALYSIS03_ANNOTATION) and
ANALYSIS/ANALYSIS03_ANNOTATION/lablog. `bash lablog` inside the dated folder runs
`beacon annotate-sites scripts` (write_scripts), which validates SnpEff and writes::

    chunks.tsv  annotate_merge.py
    annotate.sbatch  annotate_concat.sbatch (with --concat)
    _01_annotation.sh  _02_status_annotation.sh
    logs/
    chunks/<chunk>/{<chunk>.annotated.vcf.gz(.tbi), summary.tsv, snpeff.stderr, COMPLETED}
    concat/<prefix>.<kind>.annotated.vcf.gz(.csi)   (with --concat)

The input is a `beacon pgx` analysis folder (its AF/QC chunks, in order; the
records expected per chunk are read from the PGx done markers when the task
runs, so the scripts can be written before PGx finishes), a folder with sites
VCFs, or a single sites VCF.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
import shlex
import shutil
import sys
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path

from impact_tools import __version__
from impact_tools.beacon.glnexus import SERVICE_FOLDERS

log = logging.getLogger(__name__)

KINDS = ("sites.pass", "sites.all")
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_TIME_RE = re.compile(r"^[0-9][0-9:-]*$")


class AnnotateError(ValueError):
    """Invalid input or settings for the annotation."""


@dataclass(frozen=True)
class AnnotateInput:
    name: str
    vcf: Path
    done: Path | None  # PGx done marker with the expected record counts


@dataclass(frozen=True)
class AnnotateSettings:
    snpeff_env: Path
    snpeff_config: Path | None
    snpeff_data: Path
    genome: str
    java_heap: str
    bcftools_image: Path
    partition: str
    time: str
    cpus: int
    mem_gb: int
    max_parallel: int
    concat_partition: str
    concat_time: str
    concat_cpus: int
    concat_mem_gb: int
    module_load: str | None = None


def _natural_key(name: str) -> list:
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", name)]


def find_inputs(input_path: Path, kind: str) -> tuple[list[AnnotateInput], str, bool]:
    """Return (inputs in order, default output prefix, whether they come from PGx)."""
    if kind not in KINDS:
        raise AnnotateError(f"--kind must be one of {', '.join(KINDS)}")
    metrics = input_path / "pgx_metrics.json"
    if input_path.is_dir() and not metrics.is_file() and (input_path / "lablog").is_file():
        raise AnnotateError(f"{input_path} has no pgx_metrics.json yet: run bash lablog there first")
    if input_path.is_dir() and metrics.is_file():
        info = json.loads(metrics.read_text(encoding="utf-8"))
        config = info.get("config") or {}
        if not config.get("run_af"):
            raise AnnotateError(f"{input_path} was prepared with --no-af: no sites to annotate")
        prefix = config["prefix"]
        root = input_path / "af" / "chunks"
        inputs = [
            AnnotateInput(
                name,
                root / name / "results" / f"{prefix}_{name}.{kind}.vcf.gz",
                root / name / "done",
            )
            for name in info["chunks"]
        ]
        unfinished = [item.name for item in inputs if not item.done.is_file()]
        if unfinished:
            log.warning(
                "%d PGx chunk(s) not finished yet: the tasks check them when they run",
                len(unfinished),
            )
        return [
            AnnotateInput(i.name, i.vcf.absolute(), i.done.absolute()) for i in inputs
        ], f"{prefix}.{kind}", True

    if input_path.is_dir():
        paths = sorted(input_path.glob("*.vcf.gz"), key=lambda p: _natural_key(p.name))
        if not paths:
            raise AnnotateError(f"No *.vcf.gz files in {input_path}")
        prefix = input_path.name
    elif input_path.is_file() and input_path.name.endswith(".vcf.gz"):
        paths = [input_path]
        prefix = input_path.name[: -len(".vcf.gz")]
    else:
        raise AnnotateError(f"Input must be a folder or a .vcf.gz file: {input_path}")

    inputs, errors = [], []
    for path in paths:
        name = path.name[: -len(".vcf.gz")]
        if not _SAFE_NAME_RE.match(name):
            errors.append(f"unsafe name {name!r}")
        elif not any(Path(f"{path}{s}").is_file() for s in (".tbi", ".csi")):
            errors.append(f"index missing for {path.name}")
        inputs.append(AnnotateInput(name, path.resolve(), None))
    if errors:
        raise AnnotateError(f"{len(errors)} input problem(s): " + "; ".join(errors[:20]))
    return inputs, prefix, False


def snpeff_config_path(settings: AnnotateSettings) -> Path:
    """snpEff.config given in the settings, or the one shipped in the environment."""
    if settings.snpeff_config:
        return settings.snpeff_config.expanduser().resolve()
    found = sorted(settings.snpeff_env.glob("share/snpeff-*/snpEff.config"))
    if len(found) != 1:
        raise AnnotateError(
            f"Set snpeff_config: {len(found)} snpEff.config found under {settings.snpeff_env}/share"
        )
    return found[0].resolve()


def check_settings(settings: AnnotateSettings) -> Path:
    for label, value in (("time", settings.time), ("concat time", settings.concat_time)):
        if not _TIME_RE.match(value):
            raise AnnotateError(f"Invalid Slurm {label}: {value}")
    if not re.fullmatch(r"[0-9]+[gGmM]", settings.java_heap):
        raise AnnotateError(f"Invalid java_heap (e.g. 8g): {settings.java_heap}")
    snpeff = settings.snpeff_env / "bin" / "snpEff"
    if not snpeff.is_file():
        raise AnnotateError(f"snpEff not found: {snpeff}")
    config = snpeff_config_path(settings)
    if not config.is_file():
        raise AnnotateError(f"snpEff.config not found: {config}")
    database = settings.snpeff_data / settings.genome / "snpEffectPredictor.bin"
    if not database.is_file():
        raise AnnotateError(f"SnpEff database not found: {database}")
    if not settings.bcftools_image.is_file():
        raise AnnotateError(f"bcftools image not found: {settings.bcftools_image}")
    return config


def _bind_args(paths: list[Path]) -> str:
    unique = sorted({path.resolve() for path in paths}, key=lambda p: len(p.parts))
    kept: list[Path] = []
    for path in unique:
        if not any(path == parent or parent in path.parents for parent in kept):
            kept.append(path)
    return " ".join(f"--bind {shlex.quote(str(path))}" for path in sorted(kept))


def render_template(name: str, values: dict[str, str]) -> str:
    text = files("impact_tools.beacon.resources").joinpath("templates", name).read_text(
        encoding="utf-8"
    )
    for key, value in values.items():
        text = text.replace("{{" + key + "}}", value)
    leftover = re.findall(r"\{\{[A-Z_]+\}\}", text)
    if leftover:
        raise AnnotateError(f"Unfilled template fields in {name}: {sorted(set(leftover))}")
    return text


def write_scripts(
    *,
    analysis_dir: Path,
    input_path: Path,
    kind: str,
    concat: bool,
    settings: AnnotateSettings,
) -> Path:
    """`beacon annotate-sites scripts` (run by the lablog): chunks.tsv and Slurm scripts.

    Writes into analysis_dir, the dated annotation folder. Submits nothing.
    """
    analysis = analysis_dir.resolve()
    if (analysis / "_01_annotation.sh").exists():
        raise AnnotateError(
            f"{analysis} already has its scripts. To resume run _01_annotation.sh; "
            "to generate them again remove them first."
        )
    if re.search(r"\s", str(analysis)):
        raise AnnotateError(f"The analysis path must not contain spaces: {analysis}")
    snpeff_config = check_settings(settings)
    inputs, prefix, from_pgx = find_inputs(input_path, kind)

    match = re.match(r"^(\d{8})_", analysis.name)
    date = match.group(1) if match else dt.date.today().strftime("%Y%m%d")
    (analysis / "chunks").mkdir(exist_ok=True)
    (analysis / "logs").mkdir(exist_ok=True)

    (analysis / "chunks.tsv").write_text(
        "".join(f"{i.name}\t{i.vcf}\t{i.done or '-'}\n" for i in inputs), encoding="utf-8"
    )
    shutil.copy2(
        files("impact_tools.beacon.resources").joinpath("templates", "annotate_merge.py"),
        analysis / "annotate_merge.py",
    )

    bind_paths = [analysis] + [i.vcf.parent.resolve() for i in inputs]
    if from_pgx:
        bind_paths = [analysis, input_path.resolve() / "af" / "chunks"]
    values = {
        "DATE": date,
        "VERSION": __version__,
        "GENERATED": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "MODULE_LOAD": f"module load {settings.module_load}" if settings.module_load else "",
        "ANALYSIS_DIR": str(analysis),
        "SNPEFF_ENV": shlex.quote(str(settings.snpeff_env.resolve())),
        "SNPEFF_CONFIG": shlex.quote(str(snpeff_config)),
        "SNPEFF_DATA": shlex.quote(str(settings.snpeff_data.resolve())),
        "GENOME": shlex.quote(settings.genome),
        "JAVA_HEAP": settings.java_heap,
        "BCFTOOLS_IMAGE": shlex.quote(str(settings.bcftools_image.resolve())),
        "BINDS": _bind_args(bind_paths),
        "KIND": kind,
        "CONCAT": "yes" if concat else "no",
        "CONCAT_NAME": f"{prefix}.annotated.vcf.gz",
        "PARTITION": settings.partition,
        "TIME": settings.time,
        "CPUS": str(settings.cpus),
        "MEM_GB": str(settings.mem_gb),
        "MAX_PARALLEL": str(settings.max_parallel),
        "CONCAT_PARTITION": settings.concat_partition,
        "CONCAT_TIME": settings.concat_time,
        "CONCAT_CPUS": str(settings.concat_cpus),
        "CONCAT_MEM_GB": str(settings.concat_mem_gb),
    }
    scripts = [
        ("annotate.sbatch", "annotate.sbatch"),
        ("annotate_submit.sh", "_01_annotation.sh"),
        ("annotate_status.sh", "_02_status_annotation.sh"),
    ]
    if concat:
        scripts.append(("annotate_concat.sbatch", "annotate_concat.sbatch"))
    for template, target in scripts:
        path = analysis / target
        path.write_text(render_template(template, values), encoding="utf-8")
        path.chmod(0o750)

    log.info("Inputs: %d %s VCF(s)%s", len(inputs), kind if from_pgx else "sites",
             f" from {input_path}" if from_pgx else "")
    log.info(
        "Per task: %d CPUs, %dG (java %s), %d at once, partition %s; SnpEff genome %s",
        settings.cpus, settings.mem_gb, settings.java_heap, settings.max_parallel,
        settings.partition, settings.genome,
    )
    if concat:
        log.info("Concat: %s", analysis / "concat" / values["CONCAT_NAME"])
    log.info("Scripts ready in %s: bash _01_annotation.sh", analysis)
    return analysis


ANALYSIS_TEMPLATE = "ANALYSIS03_ANNOTATION"
RESULTS_LABLOG = "lablog_annotation_results"
PGX_GLOB = "../*_ANALYSIS02_PGX"


def _results_lablog(service_dir: Path) -> None:
    """RESULTS/lablog_annotation_results: delivery lablog of this step alone (beacon wgs writes its own)."""
    path = service_dir.resolve() / "RESULTS" / RESULTS_LABLOG
    if path.exists():
        log.info("Kept the existing %s", path)
    else:
        path.write_text(render_template(RESULTS_LABLOG, {}), encoding="utf-8")


def setup_service(
    *, service_dir: Path, input_path: Path | None, kind: str, concat: bool,
    results_lablog: bool = True,
) -> Path:
    """`beacon annotate-sites prepare`: BU-ISCIII service layout with the lablogs.

    Writes ANALYSIS/lablog_annotation (mv ANALYSIS03_ANNOTATION to its dated name)
    and ANALYSIS/ANALYSIS03_ANNOTATION/lablog. Without input_path (beacon wgs) the
    lablog takes the dated PGx folder of the same ANALYSIS (../*_ANALYSIS02_PGX).
    Returns the template folder.
    """
    if kind not in KINDS:
        raise AnnotateError(f"--kind must be one of {', '.join(KINDS)}")
    if input_path is not None and not input_path.exists():
        raise AnnotateError(f"Input not found: {input_path}")
    analysis = service_dir.resolve() / "ANALYSIS"
    template = analysis / ANALYSIS_TEMPLATE
    if template.exists() or (analysis / "lablog_annotation").exists():
        raise AnnotateError(
            f"{analysis} already has the annotation lablogs: run bash lablog_annotation there"
        )
    for folder in SERVICE_FOLDERS:
        (service_dir / folder).mkdir(parents=True, exist_ok=True)
    template.mkdir()

    if input_path is None:
        input_lines = (
            f"pgx=({PGX_GLOB})\n"
            '[ ${#pgx[@]} -eq 1 ] && [ -d "${pgx[0]}" ] || '
            f'{{ echo "ERROR: expected one {PGX_GLOB} folder" >&2; exit 1; }}\n'
        )
        input_arg = '"${pgx[0]}"'
    else:
        input_lines = ""
        input_arg = shlex.quote(str(input_path.resolve()))
    values = {
        "VERSION": __version__,
        "ENV": sys.prefix,
        "INPUT_LINES": input_lines,
        "INPUT": input_arg,
        "OPTIONS": f"--kind {kind}" + (" \\\n    --concat" if concat else ""),
    }
    (analysis / "lablog_annotation").write_text(
        render_template("lablog_annotation", values), encoding="utf-8"
    )
    (template / "lablog").write_text(render_template("annotate_lablog", values), encoding="utf-8")
    if results_lablog:
        _results_lablog(service_dir)
    log.info("Annotation: lablogs in %s", analysis)
    return template


def settings_from_values(values: dict) -> AnnotateSettings:
    """Build settings from resolved CLI/config values, reporting what is missing."""
    missing = [
        key for key in ("snpeff_env", "snpeff_data", "genome", "bcftools_image")
        if not values.get(key)
    ]
    if missing:
        raise AnnotateError(
            "Missing settings (pass them as options or set them under beacon.annotate "
            "in the configuration): " + ", ".join(missing)
        )
    concat = values.get("concat") or {}
    return AnnotateSettings(
        snpeff_env=Path(values["snpeff_env"]).expanduser(),
        snpeff_config=Path(values["snpeff_config"]) if values.get("snpeff_config") else None,
        snpeff_data=Path(values["snpeff_data"]).expanduser(),
        genome=str(values["genome"]),
        java_heap=str(values.get("java_heap") or "8g"),
        bcftools_image=Path(values["bcftools_image"]).expanduser(),
        partition=str(values.get("partition") or "short_idx"),
        time=str(values.get("time") or "04:00:00"),
        cpus=int(values.get("cpus") or 2),
        mem_gb=int(values.get("mem_gb") or 12),
        max_parallel=int(values.get("max_parallel") or 30),
        concat_partition=str(concat.get("partition") or "short_idx"),
        concat_time=str(concat.get("time") or "04:00:00"),
        concat_cpus=int(concat.get("cpus") or 8),
        concat_mem_gb=int(concat.get("mem_gb") or 12),
        module_load=values.get("module_load") or None,
    )
