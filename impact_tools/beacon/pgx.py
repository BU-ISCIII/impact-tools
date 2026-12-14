"""The two pgx_pilot workflows on Slurm from GLnexus joint VCFs, BU-ISCIII lablog style.

`beacon pgx prepare` (setup_service) lays out the service: ANALYSIS/samples.tsv,
ANALYSIS/lablog_pgx (mv ANALYSIS02_PGX <DATE>_ANALYSIS02_PGX) and
ANALYSIS/ANALYSIS02_PGX/lablog. `bash lablog` inside the dated folder runs
`beacon pgx scripts` (write_scripts), which validates the patched pgx_pilot
checkout and its micromamba environment and writes::

    samples.tsv (link to ../samples.tsv)  samples_id.txt  pgx_metrics.json  pgx_report.html
    pgx_af.sbatch  pypgx.sbatch
    _00_test_pgx.sh  _01_pgx.sh  _02_status_pgx.sh  _03_report_pgx.sh
    logs/
    af/chunks.tsv  af/resources_shared/  af/chunks/<chunk>/{config.yaml, results/, done}
    pypgx/{config.yaml, resources/, scripts, input/genes.bed, results/pgx/, done}

Workflow A (AF/QC, pgx_pilot Snakefile) runs as an array with one task per input
VCF. Workflow B (PyPGx, Snakefile.pypgx) runs once on the target gene regions
extracted from the input VCFs. Both start from the genotyped VCFs and do not
depend on each other.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path

from impact_tools import __version__
from impact_tools.beacon.glnexus import SERVICE_FOLDERS, GlnexusError, link_reference

log = logging.getLogger(__name__)

PGX_PILOT_VERSION = "v0.2.2"
PATCHED_SCRIPTS = ("generate_groups.py", "extract_pgx_samples.py", "generate_sex_map.py")
PYPGX_OUTPUTS = (
    "merged_alleles",
    "merged_genotypes",
    "merged_phenotypes",
    "merged_sample_alleles",
    "merged_sample_genotypes",
    "merged_sample_phenotypes",
)
AF_OUTPUTS = ("sites.pass", "sites.all", "full_sample_data")
METRICS_FILE = "pgx_metrics.json"
REPORT_FILE = "pgx_report.html"

_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_SEX_VALUES = {"M", "F"}
_TIME_RE = re.compile(r"^[0-9][0-9:-]*$")


class PgxError(ValueError):
    """Invalid input or settings for the PGx analysis."""


@dataclass(frozen=True)
class Sample:
    sample_id: str
    sex: str
    country_code: str


@dataclass(frozen=True)
class InputVcf:
    name: str
    path: Path


@dataclass(frozen=True)
class SlurmResources:
    partition: str
    time: str
    cpus: int
    mem_gb: int
    max_parallel: int = 1


@dataclass(frozen=True)
class PgxSettings:
    pgx_pilot_dir: Path
    pgx_env: str
    pypgx_bundle: Path | None
    af: SlurmResources
    pypgx: SlurmResources
    read_thread: int = 2
    write_thread: int = 2


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------


def _natural_key(name: str) -> list:
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", name)]


def _vcf_index(path: Path) -> Path | None:
    for suffix in (".tbi", ".csi"):
        index = Path(f"{path}{suffix}")
        if index.is_file() and index.stat().st_size:
            return index
    return None


def find_input_vcfs(input_path: Path) -> tuple[list[InputVcf], Path | None]:
    """Return the input VCFs in order, plus the chunk BED when there is one.

    Accepts a `beacon glnexus` analysis folder (chunks.bed + chunks/), any folder
    with *.vcf.gz, or a single VCF. A glnexus folder may still be running: its
    chunks are checked by each task when it runs (beacon wgs prepares every step
    before GLnexus starts).
    """
    bed = None
    if input_path.is_dir() and (input_path / "chunks.bed").is_file():
        bed = input_path / "chunks.bed"
        names = [line.split("\t")[3] for line in bed.read_text().splitlines() if line.strip()]
        unfinished = [
            name for name in names if not (input_path / "chunks" / f"{name}.done").is_file()
        ]
        if unfinished:
            log.warning(
                "%d GLnexus chunk(s) not finished yet: each task checks its chunk when it runs",
                len(unfinished),
            )
        vcfs = [InputVcf(name, input_path / "chunks" / f"{name}.vcf.gz") for name in names]
        return [InputVcf(v.name, v.path.absolute()) for v in vcfs], bed
    elif input_path.is_dir() and (input_path / "lablog").is_file():
        raise PgxError(f"{input_path} has no chunks.bed yet: run bash lablog there first")
    elif input_path.is_dir():
        paths = sorted(input_path.glob("*.vcf.gz"), key=lambda p: _natural_key(p.name))
        if not paths:
            raise PgxError(f"No *.vcf.gz files in {input_path}")
        vcfs = [InputVcf(p.name[: -len(".vcf.gz")], p) for p in paths]
    elif input_path.is_file() and input_path.name.endswith(".vcf.gz"):
        vcfs = [InputVcf(input_path.name[: -len(".vcf.gz")], input_path)]
    else:
        raise PgxError(f"Input must be a folder or a .vcf.gz file: {input_path}")

    errors = []
    for vcf in vcfs:
        if not _SAFE_NAME_RE.match(vcf.name):
            errors.append(f"unsafe name {vcf.name!r}")
        elif not vcf.path.is_file():
            errors.append(f"{vcf.path} not found")
        elif _vcf_index(vcf.path) is None:
            errors.append(f"index missing for {vcf.path.name}")
    if errors:
        raise PgxError(f"{len(errors)} input problem(s): " + "; ".join(errors[:20]))
    return [InputVcf(v.name, v.path.resolve()) for v in vcfs], bed


def _sheet_text(samples: list[Sample]) -> str:
    return "sample_id\tsex\tcountry_code\n" + "".join(
        f"{s.sample_id}\t{s.sex}\t{s.country_code}\n" for s in samples
    )


def parse_samples_tsv(path: Path) -> list[Sample]:
    """sample_id <TAB> sex (M/F) <TAB> country_code; header optional."""
    samples: list[Sample] = []
    seen: set[str] = set()
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        fields = line.split("\t")
        if number == 1 and fields[0].strip().lower() == "sample_id":
            continue
        if len(fields) != 3:
            raise PgxError(f"{path}:{number}: expected 3 tab-separated columns")
        sample_id, sex, country = (field.strip() for field in fields)
        if not _SAFE_NAME_RE.match(sample_id):
            raise PgxError(f"{path}:{number}: unsafe sample ID {sample_id!r}")
        if sex not in _SEX_VALUES:
            raise PgxError(f"{path}:{number}: sex must be M or F, got {sex!r}")
        if sample_id in seen:
            raise PgxError(f"{path}:{number}: duplicated sample {sample_id}")
        seen.add(sample_id)
        samples.append(Sample(sample_id, sex, country))
    if not samples:
        raise PgxError(f"No samples in {path}")
    return samples


# ---------------------------------------------------------------------------
# pgx_pilot checkout and environment
# ---------------------------------------------------------------------------


def resolve_env(pgx_env: str) -> Path:
    """A micromamba environment given as a path or as a name."""
    if "/" in pgx_env:
        env = Path(pgx_env).expanduser()
    else:
        if shutil.which("micromamba") is None:
            raise PgxError("micromamba not in PATH: give pgx_env as a path")
        listing = subprocess.run(
            ["micromamba", "env", "list"], check=True, capture_output=True, text=True
        ).stdout
        matches = [
            line.split()[-1]
            for line in listing.splitlines()
            if line.split() and line.split()[0] == pgx_env
        ]
        if not matches:
            raise PgxError(f"micromamba environment not found: {pgx_env}")
        env = Path(matches[0])
    if not env.is_dir():
        raise PgxError(f"Environment folder not found: {env}")
    return env.resolve()


def check_checkout(pgx_dir: Path, run_af: bool, run_pypgx: bool) -> list[str]:
    """Raise if the checkout cannot run; return warnings."""
    required = ["config.yaml", "resources/ploidy_rules.txt", "resources/target_genes.txt"]
    if run_af:
        required.append("Snakefile")
    if run_pypgx:
        required.append("Snakefile.pypgx")
    missing = [name for name in required if not (pgx_dir / name).is_file()]
    if missing:
        raise PgxError(f"pgx_pilot checkout {pgx_dir} lacks: {', '.join(missing)}")

    # Sample IDs with leading zeros: every pd.read_csv of the sample sheet must read text.
    unpatched = []
    for script in PATCHED_SCRIPTS:
        for number, line in enumerate((pgx_dir / "scripts" / script).read_text().splitlines(), 1):
            if "pd.read_csv(" in line and "dtype=str" not in line:
                unpatched.append(f"scripts/{script}:{number}")
    if unpatched:
        raise PgxError(
            "pgx_pilot checkout without the dtype=str patch (sample IDs with leading "
            "zeros would break): " + ", ".join(unpatched)
        )

    warnings = []
    version = checkout_version(pgx_dir)
    if version is None:
        warnings.append(f"Could not read the git version of {pgx_dir}")
    elif not version.startswith(PGX_PILOT_VERSION):
        warnings.append(f"pgx_pilot checkout is {version}, validated version is {PGX_PILOT_VERSION}")
    return warnings


def checkout_version(pgx_dir: Path) -> str | None:
    """git describe of the checkout (e.g. v0.2.2, or v0.2.2-1-g<hash> with a local commit)."""
    try:
        return subprocess.run(
            ["git", "-C", str(pgx_dir), "describe", "--tags", "--dirty"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def pypgx_version(pgx_dir: Path) -> str:
    match = re.search(
        r'^PYPGX_VERSION = "([^"]+)"', (pgx_dir / "Snakefile.pypgx").read_text(), re.M
    )
    if not match:
        raise PgxError("PYPGX_VERSION not found in Snakefile.pypgx")
    return match.group(1)


def bundle_command(version: str, bundle: Path) -> str:
    return (
        f"mkdir -p {shlex.quote(str(bundle))} && curl -L --retry 3 "
        f"https://github.com/sbslee/pypgx-bundle/archive/refs/tags/{version}.tar.gz "
        f"| tar -xz -C {shlex.quote(str(bundle))} --strip-components=1"
    )


def vcf_samples(bcftools: Path, vcf: Path) -> list[str]:
    output = subprocess.run(
        [str(bcftools), "query", "-l", str(vcf)], check=True, capture_output=True, text=True
    ).stdout
    return [line for line in output.splitlines() if line]


def gene_regions(env: Path, bundle: Path, genes_file: Path) -> list[tuple[str, int, int, str]]:
    """BED of the target genes, as rule create_target_bed of Snakefile.pypgx builds it."""
    genes = [line.strip() for line in genes_file.read_text().splitlines() if line.strip()]
    output = subprocess.run(
        [str(env / "bin" / "pypgx"), "create-regions-bed", "--assembly", "GRCh38",
         "--genes", *genes, "--add-chr-prefix"],
        check=True, capture_output=True, text=True,
        env={**os.environ, "PYPGX_BUNDLE": str(bundle)},
    ).stdout
    regions = []
    for line in output.splitlines():
        if not line.strip() or line.startswith(("#", "track", "browser")):
            continue
        chrom, start, end, *rest = line.split("\t")
        regions.append((chrom, int(start), int(end), rest[0] if rest else ""))
    if not regions:
        raise PgxError("pypgx create-regions-bed returned no regions")
    return sorted(regions, key=lambda r: (_natural_key(r[0]), r[1]))


def vcfs_with_genes(
    vcfs: list[InputVcf], bed: Path | None, regions: list[tuple[str, int, int, str]]
) -> list[InputVcf]:
    """Input VCFs whose chunk overlaps a gene; all of them when there is no BED."""
    if bed is None:
        return vcfs
    overlapping = set()
    for line in bed.read_text().splitlines():
        if not line.strip():
            continue
        chrom, start, end, name = line.split("\t")[:4]
        if any(
            g_chrom == chrom and g_start < int(end) and g_end > int(start)
            for g_chrom, g_start, g_end, _ in regions
        ):
            overlapping.add(name)
    selected = [vcf for vcf in vcfs if vcf.name in overlapping]
    if not selected:
        raise PgxError("No input chunk overlaps the target gene regions")
    return selected


# ---------------------------------------------------------------------------
# Analysis folder
# ---------------------------------------------------------------------------


def pgx_config_text(base: str, values: dict[str, str], extra: str = "") -> str:
    """pgx_pilot config.yaml as released, with some top-level keys replaced."""
    pending = dict(values)
    lines = []
    for line in base.splitlines():
        key = line.split(":", 1)[0]
        if key in pending and not line.startswith((" ", "#")):
            lines.append(f"{key}: {json.dumps(pending.pop(key))}")
        else:
            lines.append(line)
    lines.extend(f"{key}: {json.dumps(value)}" for key, value in pending.items())
    text = "\n".join(lines) + "\n"
    if extra:
        text += f"\n# --- Added by impact-tools beacon pgx ---\n{extra}"
    return text


def render_template(name: str, values: dict[str, str]) -> str:
    text = files("impact_tools.beacon.resources").joinpath("templates", name).read_text(
        encoding="utf-8"
    )
    for key, value in values.items():
        text = text.replace("{{" + key + "}}", value)
    leftover = re.findall(r"\{\{[A-Z_]+\}\}", text)
    if leftover:
        raise PgxError(f"Unfilled template fields in {name}: {sorted(set(leftover))}")
    return text


def _check_resources(label: str, resources: SlurmResources) -> None:
    if not _TIME_RE.match(resources.time):
        raise PgxError(f"Invalid Slurm time for {label}: {resources.time}")
    if min(resources.cpus, resources.mem_gb, resources.max_parallel) < 1:
        raise PgxError(f"cpus, mem_gb and max_parallel of {label} must be >= 1")


def write_scripts(
    *,
    analysis_dir: Path,
    input_path: Path,
    samples_tsv: Path,
    ref_fasta: Path,
    prefix: str,
    run_af: bool,
    run_pypgx: bool,
    settings: PgxSettings,
) -> Path:
    """`beacon pgx scripts` (run by the lablog): work folders and Slurm scripts.

    Writes into analysis_dir, the dated PGx folder. Submits nothing. With a beacon
    glnexus folder as input, the samples are checked against ../samples_id.txt (the ones it genotyped).
    """
    if not (run_af or run_pypgx):
        raise PgxError("--no-af and --no-pypgx together leave nothing to run")
    analysis = analysis_dir.resolve()
    leftovers = [n for n in ("_01_pgx.sh", "af", "pypgx", METRICS_FILE) if (analysis / n).exists()]
    if leftovers:
        raise PgxError(
            f"{analysis} already has {', '.join(leftovers)}. To resume run _01_pgx.sh; "
            "to generate the scripts again remove them first."
        )
    if re.search(r"\s", str(analysis)):
        raise PgxError(f"The analysis path must not contain spaces: {analysis}")
    if not _SAFE_NAME_RE.match(prefix):
        raise PgxError(f"Invalid --prefix: {prefix}")
    _check_resources("af", settings.af)
    _check_resources("pypgx", settings.pypgx)

    pgx_dir = settings.pgx_pilot_dir.expanduser().resolve()
    warnings = check_checkout(pgx_dir, run_af, run_pypgx)
    env = resolve_env(settings.pgx_env)
    tools = ["bcftools", "snakemake"] + (["pypgx"] if run_pypgx else [])
    absent = [tool for tool in tools if not os.access(env / "bin" / tool, os.X_OK)]
    if absent:
        raise PgxError(f"Environment {env} lacks: {', '.join(absent)}")
    bcftools = env / "bin" / "bcftools"

    bundle = None
    if run_pypgx:
        version = pypgx_version(pgx_dir)
        if settings.pypgx_bundle is None:
            raise PgxError("Missing pypgx_bundle (option --pypgx-bundle or beacon.pgx.pypgx_bundle)")
        bundle = settings.pypgx_bundle.expanduser().resolve()
        if not (bundle / "1kgp").is_dir():
            raise PgxError(
                f"PyPGx bundle {version} not found or incomplete in {bundle}. Download it "
                f"once from a node with internet:\n  {bundle_command(version, bundle)}"
            )

    ref_fasta = ref_fasta.expanduser().resolve()
    fai = Path(f"{ref_fasta}.fai")
    if run_af and not (ref_fasta.is_file() and fai.is_file()):
        raise PgxError(f"Reference or .fai not found: {ref_fasta}")

    vcfs, chunk_bed = find_input_vcfs(input_path)
    samples = parse_samples_tsv(samples_tsv)
    if chunk_bed is not None:
        # beacon glnexus genotypes the samples of ANALYSIS/samples_id.txt
        source = input_path.parent / "samples_id.txt"
        if not source.is_file():
            raise PgxError(f"{source} not found: the samples genotyped by {input_path.name}")
        in_vcf = [line for line in source.read_text().splitlines() if line]
    else:
        source = vcfs[0].path
        in_vcf = vcf_samples(bcftools, source)
    extra = [s.sample_id for s in samples if s.sample_id not in set(in_vcf)]
    if extra:
        raise PgxError(
            f"{len(extra)} sample(s) of {samples_tsv} are not in {source.name}: "
            + ", ".join(extra[:20])
        )
    subset = len(samples) < len(in_vcf)
    if subset:
        warnings.append(
            f"{len(in_vcf) - len(samples)} VCF sample(s) not in {samples_tsv.name} are "
            "removed before both workflows"
        )

    match = re.match(r"^(\d{8})_", analysis.name)
    date = match.group(1) if match else dt.date.today().strftime("%Y%m%d")
    (analysis / "logs").mkdir(exist_ok=True)

    # pgx_pilot sample_info: the lablog links ../samples.tsv here; another sheet is copied
    sheet = analysis / "samples.tsv"
    if not (sheet.exists() and sheet.samefile(samples_tsv)):
        if sheet.is_symlink():
            sheet.unlink()  # never write through a link into the service sheet
        sheet.write_text(_sheet_text(samples), encoding="utf-8")
    (analysis / "samples_id.txt").write_text(
        "".join(f"{s.sample_id}\n" for s in samples), encoding="utf-8"
    )
    base_config = (pgx_dir / "config.yaml").read_text(encoding="utf-8")
    samples_abs = str(analysis / "samples.tsv")

    if run_af:
        af = analysis / "af"
        shared = af / "resources_shared"
        shared.mkdir(parents=True)
        # Linked reference: prepare_reference finds hg38.fa(.fai) and does not run per chunk.
        (shared / "hg38.fa").symlink_to(ref_fasta)
        (shared / "hg38.fa.fai").symlink_to(fai.resolve())
        for name in ("ploidy_rules.txt", "target_genes.txt"):
            shutil.copy2(pgx_dir / "resources" / name, shared / name)
        (af / "chunks.tsv").write_text(
            "".join(f"{v.name}\t{v.path}\n" for v in vcfs), encoding="utf-8"
        )
        extra_config = (
            f"local_resources:\n  ref_fasta: {json.dumps(str(ref_fasta))}\n"
            f"read_thread: {settings.read_thread}\nwrite_thread: {settings.write_thread}\n"
        )
        for vcf in vcfs:
            work = af / "chunks" / vcf.name
            work.mkdir(parents=True)
            (work / "resources").symlink_to(Path("../../resources_shared"))
            source = work / "input.vcf.gz" if subset else vcf.path
            (work / "config.yaml").write_text(
                pgx_config_text(
                    base_config,
                    {
                        "input_vcf": str(source),
                        "sample_info": samples_abs,
                        "output_prefix": f"{prefix}_{vcf.name}",
                    },
                    extra_config,
                ),
                encoding="utf-8",
            )

    n_genes = 0
    if run_pypgx:
        work = analysis / "pypgx"
        (work / "resources").mkdir(parents=True)
        (work / "input").mkdir()
        shutil.copy2(pgx_dir / "resources" / "target_genes.txt", work / "resources")
        (work / "resources" / "pypgx-bundle").symlink_to(bundle)
        (work / "scripts").symlink_to(pgx_dir / "scripts")
        regions = gene_regions(env, bundle, work / "resources" / "target_genes.txt")
        n_genes = len(regions)
        (work / "input" / "genes.bed").write_text(
            "".join(f"{c}\t{s}\t{e}\t{g}\n" for c, s, e, g in regions), encoding="utf-8"
        )
        selected = vcfs_with_genes(vcfs, chunk_bed, regions)
        (work / "input" / "vcfs_with_genes.tsv").write_text(
            "".join(f"{v.name}\t{v.path}\n" for v in selected), encoding="utf-8"
        )
        (work / "config.yaml").write_text(
            pgx_config_text(
                base_config,
                {
                    "input_vcf": str(work / "input" / f"genes_{len(samples)}.vcf.gz"),
                    "sample_info": samples_abs,
                    "target_genes": "resources/target_genes.txt",
                },
            ),
            encoding="utf-8",
        )

    values = {
        "DATE": date,
        "VERSION": __version__,
        "GENERATED": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "ANALYSIS_DIR": str(analysis),
        "PGX_DIR": shlex.quote(str(pgx_dir)),
        "PGX_ENV": shlex.quote(str(env)),
        "PREFIX": prefix,
        "SUBSET": "yes" if subset else "no",
        "RUN_AF": "yes" if run_af else "no",
        "RUN_PYPGX": "yes" if run_pypgx else "no",
        "N_GENES": str(n_genes),
        "AF_PARTITION": settings.af.partition,
        "AF_TIME": settings.af.time,
        "AF_CPUS": str(settings.af.cpus),
        "AF_MEM_GB": str(settings.af.mem_gb),
        "AF_MAX_PARALLEL": str(settings.af.max_parallel),
        "PYPGX_PARTITION": settings.pypgx.partition,
        "PYPGX_TIME": settings.pypgx.time,
        "PYPGX_CPUS": str(settings.pypgx.cpus),
        "PYPGX_MEM_GB": str(settings.pypgx.mem_gb),
        "PYPGX_INPUT": f"genes_{len(samples)}.vcf.gz",
    }
    scripts = [
        ("pgx_submit.sh", "_01_pgx.sh"),
        ("pgx_status.sh", "_02_status_pgx.sh"),
        ("pgx_report.sh", "_03_report_pgx.sh"),
    ]
    if run_af:
        scripts += [("pgx_af.sbatch", "pgx_af.sbatch"), ("pgx_test.sh", "_00_test_pgx.sh")]
    if run_pypgx:
        scripts.append(("pypgx.sbatch", "pypgx.sbatch"))
    for template, target in scripts:
        path = analysis / target
        path.write_text(render_template(template, values), encoding="utf-8")
        path.chmod(0o750)

    metrics = {
        "status": "planned",
        "analysis_dir": str(analysis),
        "generated_at": values["GENERATED"],
        "impact_tools_version": __version__,
        "command": "impact-tools beacon pgx",
        "config": {
            "input": str(input_path.resolve()),
            "input_bed": str(chunk_bed.resolve()) if chunk_bed else None,
            "samples_tsv": str(samples_tsv.resolve()),
            "ref_fasta": str(ref_fasta),
            "prefix": prefix,
            "run_af": run_af,
            "run_pypgx": run_pypgx,
            "pgx_pilot_dir": str(pgx_dir),
            "pgx_pilot_version": checkout_version(pgx_dir),
            "pgx_env": str(env),
            "pypgx_bundle": str(bundle) if bundle else None,
            "af_resources": settings.af.__dict__,
            "pypgx_resources": settings.pypgx.__dict__,
        },
        "samples": [s.__dict__ for s in samples],
        "vcf_samples": len(in_vcf),
        "chunks": [v.name for v in vcfs],
        "n_genes": n_genes,
        "warnings": warnings,
    }
    (analysis / METRICS_FILE).write_text(json.dumps(metrics, indent=2) + "\n", encoding="utf-8")
    write_report(analysis)

    for warning in warnings:
        log.warning(warning)
    log.info("Samples: %d (of %d in the VCF)", len(samples), len(in_vcf))
    log.info("Input VCFs: %d%s", len(vcfs), f" from {chunk_bed}" if chunk_bed else "")
    if run_af:
        log.info(
            "AF/QC: %d tasks, %d CPUs / %dG, %d at once, partition %s",
            len(vcfs), settings.af.cpus, settings.af.mem_gb,
            settings.af.max_parallel, settings.af.partition,
        )
    if run_pypgx:
        log.info("PyPGx: %d gene regions in %d input VCF(s)", n_genes, len(selected))
    log.info(
        "Scripts ready in %s: %sbash _01_pgx.sh", analysis,
        "bash _00_test_pgx.sh (dry run, needs the first GLnexus chunk), then " if run_af else "",
    )
    return analysis


ANALYSIS_TEMPLATE = "ANALYSIS02_PGX"
RESULTS_LABLOG = "lablog_pgx_results"
GLNEXUS_GLOB = "../*_ANALYSIS01_GLNEXUS"


def _results_lablog(service_dir: Path) -> None:
    """RESULTS/lablog_pgx_results: delivery lablog of this step alone (beacon wgs writes its own)."""
    path = service_dir.resolve() / "RESULTS" / RESULTS_LABLOG
    if path.exists():
        log.info("Kept the existing %s", path)
    else:
        path.write_text(render_template(RESULTS_LABLOG, {}), encoding="utf-8")


def setup_service(
    *,
    service_dir: Path,
    input_path: Path | None,
    samples_tsv: Path,
    ref_fasta: Path | None,
    prefix: str,
    run_af: bool,
    run_pypgx: bool,
    results_lablog: bool = True,
) -> Path:
    """`beacon pgx prepare`: BU-ISCIII service layout with the PGx lablogs.

    Copies the sample sheet to ANALYSIS/samples.tsv and writes ANALYSIS/lablog_pgx (mv
    ANALYSIS02_PGX to its dated name) and ANALYSIS/ANALYSIS02_PGX/lablog. Without
    input_path (beacon wgs) the lablog takes the dated GLnexus folder of the same
    ANALYSIS (../*_ANALYSIS01_GLNEXUS). Returns the template folder.
    """
    if not (run_af or run_pypgx):
        raise PgxError("--no-af and --no-pypgx together leave nothing to run")
    if not _SAFE_NAME_RE.match(prefix):
        raise PgxError(f"Invalid --prefix: {prefix}")
    samples = parse_samples_tsv(samples_tsv)
    if input_path is not None and not input_path.exists():
        raise PgxError(f"Input not found: {input_path}")

    analysis = service_dir.resolve() / "ANALYSIS"
    template = analysis / ANALYSIS_TEMPLATE
    if template.exists() or (analysis / "lablog_pgx").exists():
        raise PgxError(f"{analysis} already has the PGx lablogs: run bash lablog_pgx there")
    for folder in SERVICE_FOLDERS:
        (service_dir / folder).mkdir(parents=True, exist_ok=True)
    sheet = analysis / "samples.tsv"
    if sheet.exists() and parse_samples_tsv(sheet) != samples:
        raise PgxError(f"{sheet} already exists with other samples")
    sheet.write_text(_sheet_text(samples), encoding="utf-8")  # same samples, written as pgx_pilot reads them
    template.mkdir()

    if input_path is None:
        input_lines = (
            f"glnexus=({GLNEXUS_GLOB})\n"
            '[ ${#glnexus[@]} -eq 1 ] && [ -d "${glnexus[0]}" ] || '
            f'{{ echo "ERROR: expected one {GLNEXUS_GLOB} folder" >&2; exit 1; }}\n'
        )
        input_arg = '"${glnexus[0]}"'
    else:
        input_lines = ""
        input_arg = shlex.quote(str(input_path.resolve()))
    options = []
    if ref_fasta is not None:
        try:
            options.append(f"--ref-fasta {shlex.quote(link_reference(service_dir, ref_fasta))}")
        except GlnexusError as exc:
            raise PgxError(str(exc)) from exc
    options.append(f"--prefix {prefix}")
    if not run_af:
        options.append("--no-af")
    if not run_pypgx:
        options.append("--no-pypgx")
    values = {
        "VERSION": __version__,
        "ENV": sys.prefix,
        "INPUT_LINES": input_lines,
        "INPUT": input_arg,
        "OPTIONS": " \\\n    ".join(options),
    }
    (analysis / "lablog_pgx").write_text(render_template("lablog_pgx", values), encoding="utf-8")
    (template / "lablog").write_text(render_template("pgx_lablog", values), encoding="utf-8")
    if results_lablog:
        _results_lablog(service_dir)
    log.info("PGx: %d samples in %s, lablogs in %s", len(samples), sheet, analysis)
    return template


# ---------------------------------------------------------------------------
# Results and report
# ---------------------------------------------------------------------------


def collect_results(analysis: Path) -> dict:
    """Update pgx_metrics.json with what the jobs have produced so far."""
    metrics_path = analysis / METRICS_FILE
    if not metrics_path.is_file():
        raise PgxError(f"{metrics_path} not found: not a beacon pgx analysis folder")
    metrics = json.loads(metrics_path.read_text(encoding="utf-8"))
    config = metrics["config"]
    prefix = config["prefix"]
    done_parts, total_parts = 0, 0

    if config["run_af"]:
        rows = []
        for name in metrics["chunks"]:
            done = analysis / "af" / "chunks" / name / "done"
            fields = done.read_text().split() if done.is_file() else []
            row = {"chunk": name, "done": len(fields) == 4}
            if row["done"]:
                row.update(seconds=int(fields[1]), sites_all=int(fields[2]), sites_pass=int(fields[3]))
            rows.append(row)
        finished = [row for row in rows if row["done"]]
        metrics["af"] = {
            "chunks_total": len(rows),
            "chunks_done": len(finished),
            "missing": [row["chunk"] for row in rows if not row["done"]],
            "sites_all": sum(row["sites_all"] for row in finished),
            "sites_pass": sum(row["sites_pass"] for row in finished),
            "task_seconds": sum(row["seconds"] for row in finished),
            "longest_seconds": max((row["seconds"] for row in finished), default=0),
            "chunks": rows,
            "results_root": str(analysis / "af" / "chunks"),
            "file_pattern": f"<chunk>/results/{prefix}_<chunk>.{{{','.join(AF_OUTPUTS)}}}.vcf.gz",
        }
        total_parts += len(rows)
        done_parts += len(finished)

    if config["run_pypgx"]:
        work = analysis / "pypgx"
        done = work / "done"
        outputs = {name: work / "results" / "pgx" / f"{name}.csv" for name in PYPGX_OUTPUTS}
        metrics["pypgx"] = {
            "done": done.is_file(),
            "seconds": int(done.read_text().split()[1]) if done.is_file() else None,
            "genes_total": metrics.get("n_genes"),
            "genes_with_results": len(list((work / "results" / "pgx").glob("*/results.zip"))),
            "outputs": {name: str(path) for name, path in outputs.items() if path.is_file()},
        }
        total_parts += 1
        done_parts += int(done.is_file())

    if done_parts == total_parts:
        metrics["status"] = "completed"
    elif done_parts:
        metrics["status"] = "partial"
    else:
        metrics["status"] = "planned"
    metrics["updated_at"] = dt.datetime.now().astimezone().isoformat(timespec="seconds")
    metrics_path.write_text(json.dumps(metrics, indent=2) + "\n", encoding="utf-8")
    return metrics


def write_report(analysis: Path) -> Path:
    """Refresh pgx_metrics.json from the result files and write pgx_report.html."""
    from impact_tools.beacon.html_report import write_pgx_report  # avoid import cycle

    metrics = collect_results(analysis)
    report = analysis / REPORT_FILE
    write_pgx_report(report, {**metrics, "metrics_file": str(analysis / METRICS_FILE),
                              "report_file": str(report)})
    return report


def _resources(values: dict, defaults: SlurmResources) -> SlurmResources:
    values = values or {}
    return SlurmResources(
        partition=str(values.get("partition", defaults.partition)),
        time=str(values.get("time", defaults.time)),
        cpus=int(values.get("cpus", defaults.cpus)),
        mem_gb=int(values.get("mem_gb", defaults.mem_gb)),
        max_parallel=int(values.get("max_parallel", defaults.max_parallel)),
    )


def settings_from_values(values: dict) -> PgxSettings:
    """Build settings from resolved CLI/config values, reporting what is missing."""
    missing = [key for key in ("pgx_pilot_dir", "pgx_env") if not values.get(key)]
    if missing:
        raise PgxError(
            "Missing settings (pass them as options or set them under beacon.pgx in "
            "the configuration): " + ", ".join(missing)
        )
    af = _resources(values.get("af"), SlurmResources("middle_idx", "2-00:00:00", 4, 16, 15))
    return PgxSettings(
        pgx_pilot_dir=Path(values["pgx_pilot_dir"]),
        pgx_env=str(values["pgx_env"]),
        pypgx_bundle=Path(values["pypgx_bundle"]) if values.get("pypgx_bundle") else None,
        af=af,
        pypgx=_resources(values.get("pypgx"), SlurmResources("middle_idx", "2-00:00:00", 8, 32)),
        read_thread=int((values.get("af") or {}).get("read_thread", 2)),
        write_thread=int((values.get("af") or {}).get("write_thread", 2)),
    )
