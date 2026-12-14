"""Chunked GLnexus joint genotyping of DRAGEN gVCFs on Slurm, BU-ISCIII lablog style.

`beacon glnexus prepare` (setup_service) lays out the service and its lablogs::

    <service>/ANALYSIS/samples_id.txt
    <service>/ANALYSIS/lablog_glnexus            mv ANALYSIS01_GLNEXUS <DATE>_ANALYSIS01_GLNEXUS
    <service>/ANALYSIS/ANALYSIS01_GLNEXUS/lablog <service>/DOC  TMP
    <service>/RESULTS/lablog_glnexus_results     (not with beacon wgs, it has its own)

`bash lablog` inside the dated folder runs `beacon glnexus scripts` (write_scripts)::

    chunks.bed  glnexus_config.yml  glnexus_config_chrXY.yml   (samples: ../samples_id.txt)
    glnexus.sbatch  _01_glnexus.sh  _02_status_glnexus.sh
    logs/  chunks/<chunk>.vcf.gz(.tbi)  chunks/<chunk>.timing.tsv  chunks/<chunk>.done

Each array task genotypes the padded chunk and keeps the records whose POS falls
inside the core chunk, so the chunk VCFs never overlap and need no merging.
On chrX/chrY (glnexus_config_chrXY.yml, see PLOIDY_FIELDS) the haploid calls of the males
of the sample sheet, which GLnexus writes as ./N, are written as N/N.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path

from impact_tools import __version__

log = logging.getLogger(__name__)

DEFAULT_CHROMOSOMES = "chr1-chr22,chrX,chrY"
ALLOWED_CHROMOSOMES = tuple(f"chr{i}" for i in range(1, 23)) + ("chrX", "chrY")
GVCF_SUFFIXES = (".hard-filtered.gvcf.gz", ".g.vcf.gz", ".gvcf.gz")
DIR_SUFFIX = ".hard-filtered.gvcf.gz"
DEFAULT_GLNEXUS_CONFIG = "goe_dragen_unfiltered_allfields.yml"
# DRAGEN calls males haploid on chrX/chrY outside the PARs, and then writes these FORMAT
# fields with the haploid number of values; GLnexus expects the diploid one and stops.
PLOIDY_FIELDS = ("GP", "PL", "PRI", "SPL")
XY_CONFIG = "glnexus_config_chrXY.yml"
# GLnexus writes those haploid calls as ./N; glnexus.sbatch writes them as N/N for the males
# of the sample sheet (sample_id <TAB> sex <TAB> ...), so it is needed with chrX or chrY.
SEX_CHROMOSOMES = ("chrX", "chrY")
TMP_SAFETY = 0.70  # use at most this fraction of the free TMP space

_SAMPLE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_RESOURCE_RE = re.compile(r"^[0-9][0-9:A-Za-z-]*$")
_RANGE_RE = re.compile(r"^chr(\d+)-chr(\d+)$")


class GlnexusError(ValueError):
    """Invalid input or settings for the GLnexus analysis."""


@dataclass(frozen=True)
class Chunk:
    chrom: str
    start: int
    end: int
    name: str
    pad_start: int
    pad_end: int

    def bed_line(self) -> str:
        return (
            f"{self.chrom}\t{self.start}\t{self.end}\t{self.name}\t"
            f"{self.pad_start}\t{self.pad_end}\n"
        )


@dataclass(frozen=True)
class GlnexusSettings:
    glnexus_image: Path
    bcftools_image: Path
    glnexus_config: str
    tmp_dir: Path
    partition: str
    time: str
    cpus: int
    mem_gb: int
    glnexus_mem_gb: int
    max_parallel: int
    gb_per_mb_per_sample: float
    module_load: str | None = None


# ---------------------------------------------------------------------------
# Chromosomes and chunks
# ---------------------------------------------------------------------------


def parse_chromosomes(spec: str) -> tuple[str, ...]:
    """Expand 'chr1-chr22,chrX,chrY' style lists, keeping the given order."""
    selected: list[str] = []
    for item in (part.strip() for part in spec.split(",")):
        if not item:
            continue
        match = _RANGE_RE.match(item)
        if match:
            first, last = int(match.group(1)), int(match.group(2))
            if not 1 <= first <= last <= 22:
                raise GlnexusError(f"Invalid chromosome range: {item}")
            names = [f"chr{i}" for i in range(first, last + 1)]
        elif item in ALLOWED_CHROMOSOMES:
            names = [item]
        else:
            raise GlnexusError(
                f"Unsupported chromosome {item!r}. Use chr1-chr22, chrX and chrY, "
                "e.g. 'chr1-chr22,chrX,chrY', 'chr20-chr22' or 'chr17,chrX'."
            )
        for name in names:
            if name in selected:
                raise GlnexusError(f"Chromosome listed twice: {name}")
            selected.append(name)
    if not selected:
        raise GlnexusError("No chromosomes selected")
    return tuple(selected)


def read_fai(fai: Path) -> dict[str, int]:
    lengths: dict[str, int] = {}
    for line in fai.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        chrom, length, *_ = line.split("\t")
        lengths[chrom] = int(length)
    return lengths


def make_chunks(
    lengths: dict[str, int],
    chromosomes: tuple[str, ...],
    chunk_mb: int,
    padding: int,
) -> list[Chunk]:
    """Tile the chromosomes in reference order.

    A last piece shorter than half a chunk is merged into the previous one, and
    the padding is clipped to the chromosome bounds (same rule as the validated
    lablog_833_wgs_chunks: 287 chunks for chr1-chr22 of hg38 at 10 Mb).
    """
    if chunk_mb < 1 or padding < 0:
        raise GlnexusError("--chunk-mb must be >= 1 and --padding >= 0")
    missing = [chrom for chrom in chromosomes if chrom not in lengths]
    if missing:
        raise GlnexusError(f"Chromosomes not in the reference .fai: {', '.join(missing)}")

    width = chunk_mb * 1_000_000
    chunks: list[Chunk] = []
    for chrom, length in lengths.items():
        if chrom not in chromosomes:
            continue
        pieces = [[start, min(start + width, length)] for start in range(0, length, width)]
        if len(pieces) > 1 and pieces[-1][1] - pieces[-1][0] < width / 2:
            last = pieces.pop()
            pieces[-1][1] = last[1]
        for number, (start, end) in enumerate(pieces, 1):
            chunks.append(
                Chunk(
                    chrom=chrom,
                    start=start,
                    end=end,
                    name=f"{chrom}_{number:03d}",
                    pad_start=max(0, start - padding),
                    pad_end=min(length, end + padding),
                )
            )
    return chunks


# ---------------------------------------------------------------------------
# gVCF inputs
# ---------------------------------------------------------------------------


def _suffix(path: Path) -> str:
    for suffix in GVCF_SUFFIXES:
        if path.name.endswith(suffix) and len(path.name) > len(suffix):
            return suffix
    raise GlnexusError(
        f"Not a gVCF name ({', '.join(GVCF_SUFFIXES)}): {path}"
    )


def read_sample_ids(path: Path) -> list[str]:
    ids: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        sample_id = line.strip()
        if not sample_id or sample_id.startswith("#"):
            continue
        if sample_id in ids:
            raise GlnexusError(f"Sample listed twice in {path}: {sample_id}")
        ids.append(sample_id)
    if not ids:
        raise GlnexusError(f"No sample IDs in {path}")
    return ids


def find_gvcfs(
    input_path: Path, samples_file: Path | None = None
) -> tuple[Path, str, list[str]]:
    """Return (gVCF folder, file suffix, sample IDs) for a folder or a single gVCF.

    A folder is searched (not recursively) for *.hard-filtered.gvcf.gz. With
    samples_file, only those sample IDs are used and all of them must exist.
    """
    if input_path.is_dir():
        gvcf_dir, suffix = input_path, DIR_SUFFIX
        found = sorted(
            path.name[: -len(suffix)]
            for path in gvcf_dir.glob(f"*{suffix}")
            if path.is_file()
        )
        if not found:
            raise GlnexusError(f"No *{suffix} files in {gvcf_dir}")
        if samples_file is not None:
            wanted = read_sample_ids(samples_file)
            absent = [sample for sample in wanted if sample not in found]
            if absent:
                raise GlnexusError(
                    f"{len(absent)} sample(s) of {samples_file} have no gVCF in "
                    f"{gvcf_dir}: {', '.join(absent[:20])}"
                )
            found = wanted
    elif input_path.is_file():
        if samples_file is not None:
            raise GlnexusError("--samples only applies when --input is a folder")
        gvcf_dir, suffix = input_path.parent, _suffix(input_path)
        found = [input_path.name[: -len(suffix)]]
    else:
        raise GlnexusError(f"Input not found: {input_path}")

    errors = []
    for sample_id in found:
        if not _SAMPLE_ID_RE.match(sample_id):
            errors.append(f"unsafe sample ID {sample_id!r}")
            continue
        index = gvcf_dir / f"{sample_id}{suffix}.tbi"
        if not index.is_file() or not index.stat().st_size:
            errors.append(f".tbi missing for {sample_id}")
    if errors:
        raise GlnexusError(
            f"{len(errors)} gVCF problem(s) in {gvcf_dir}: " + "; ".join(errors[:20])
        )
    return gvcf_dir.resolve(), suffix, found


# ---------------------------------------------------------------------------
# Checks against the cluster
# ---------------------------------------------------------------------------


def node_capacity(partition: str) -> tuple[int, int] | None:
    """Smallest (CPUs, memory GB) of the nodes in a Slurm partition, if known."""
    if shutil.which("sinfo") is None:
        return None
    output = subprocess.run(
        ["sinfo", "-h", "-p", partition, "-o", "%c %m"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    nodes = [
        (int(cpus.rstrip("+")), int(mem.rstrip("+")) // 1024)
        for cpus, mem in (line.split() for line in output.splitlines() if line.strip())
    ]
    if not nodes:
        raise GlnexusError(f"Slurm partition not found: {partition}")
    return min(cpu for cpu, _ in nodes), min(mem for _, mem in nodes)


def tmp_needed_gb(
    settings: GlnexusSettings, chunk_mb: int, padding: int, n_samples: int, n_chunks: int
) -> float:
    """TMP used at once: gVCF slices + GLnexus DB of every running chunk."""
    running = min(settings.max_parallel, n_chunks)
    region_mb = chunk_mb + 2 * padding / 1e6
    return running * region_mb * settings.gb_per_mb_per_sample * n_samples


def check_resources(
    settings: GlnexusSettings, chunk_mb: int, padding: int, n_samples: int, n_chunks: int
) -> list[str]:
    """Raise on settings that cannot work; return informative lines for the user."""
    if not _RESOURCE_RE.match(settings.time):
        raise GlnexusError(f"Invalid Slurm time: {settings.time}")
    if settings.glnexus_mem_gb >= settings.mem_gb:
        raise GlnexusError(
            f"glnexus_mem_gb ({settings.glnexus_mem_gb}) must be lower than "
            f"mem_gb ({settings.mem_gb})"
        )
    notes = []
    capacity = node_capacity(settings.partition)
    if capacity is None:
        notes.append("sinfo not available: node capacity not checked")
    else:
        node_cpus, node_mem = capacity
        if settings.cpus > node_cpus or settings.mem_gb > node_mem:
            raise GlnexusError(
                f"Requested {settings.cpus} CPUs / {settings.mem_gb}G per task; a "
                f"{settings.partition} node has {node_cpus} CPUs / {node_mem}G"
            )
        per_node = min(node_cpus // settings.cpus, node_mem // settings.mem_gb)
        nodes = -(-min(settings.max_parallel, n_chunks) // per_node)
        notes.append(
            f"{settings.partition} node: {node_cpus} CPUs, {node_mem}G -> "
            f"{per_node} task(s) per node, ~{nodes} node(s) at once"
        )

    need = tmp_needed_gb(settings, chunk_mb, padding, n_samples, n_chunks)
    free = shutil.disk_usage(settings.tmp_dir).free / 1024**3
    if need > free * TMP_SAFETY:
        raise GlnexusError(
            f"~{need:.0f}G of TMP needed ({min(settings.max_parallel, n_chunks)} "
            f"chunks at once) but only {free:.0f}G free in {settings.tmp_dir}; "
            "lower beacon.glnexus.max_parallel or --chunk-mb"
        )
    notes.append(f"TMP needed ~{need:.0f}G, free {free:.0f}G in {settings.tmp_dir}")
    return notes


# ---------------------------------------------------------------------------
# Analysis folder
# ---------------------------------------------------------------------------


def _bind_args(paths: list[Path]) -> str:
    """Singularity --bind options for the folders the tasks read or write.

    Symlinked gVCFs (e.g. RAW links to the sequencing area) also need their
    targets mounted, so the resolved parents are included. Folders nested in
    another bound folder are dropped.
    """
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
        raise GlnexusError(f"Unfilled template fields in {name}: {sorted(set(leftover))}")
    return text


def read_sexes(path: Path) -> dict[str, str]:
    """Sample sheet: sample_id <TAB> sex (M/F) [<TAB> ...]; header optional."""
    sexes: dict[str, str] = {}
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        fields = [field.strip() for field in line.split("\t")]
        if not fields[0] or (number == 1 and fields[0].lower() == "sample_id"):
            continue
        if len(fields) < 2 or fields[1] not in ("M", "F"):
            raise GlnexusError(f"{path}:{number}: expected sample_id <TAB> sex (M or F)")
        sexes[fields[0]] = fields[1]
    return sexes


def check_sexes(chromosomes: tuple[str, ...], samples_tsv: Path | None,
                sample_ids: list[str]) -> Path | None:
    """With chrX/chrY every genotyped sample needs its sex in the sample sheet."""
    if not set(chromosomes) & set(SEX_CHROMOSOMES):
        return None
    if samples_tsv is None:
        raise GlnexusError(
            "chrX/chrY need the sex of each sample: --samples-tsv (sample_id <TAB> sex <TAB> ...)"
        )
    sexes = read_sexes(samples_tsv)
    missing = [sample for sample in sample_ids if sample not in sexes]
    if missing:
        raise GlnexusError(
            f"{len(missing)} sample(s) without sex in {samples_tsv}: {', '.join(missing[:10])}"
        )
    return samples_tsv.resolve()


def without_ploidy_fields(text: str) -> str:
    """GLnexus YAML without the liftover fields of PLOIDY_FIELDS (for chrX and chrY)."""
    entry = re.compile(r"^(\s*)- orig_names:\s*\[([^\]]*)\]")
    kept, skip, indent = [], False, 0
    for line in text.splitlines(keepends=True):
        match = entry.match(line)
        if match:
            names = {name.strip() for name in match.group(2).split(",")}
            skip = bool(names & set(PLOIDY_FIELDS))
            indent = len(match.group(1))
        elif skip and line.strip() and len(line) - len(line.lstrip()) <= indent:
            skip = False  # back at the list level or above: the entry is over
        if not skip:
            kept.append(line)
    return "".join(kept)


def _glnexus_config(value: str | None, analysis_dir: Path) -> tuple[str, str, Path | None]:
    """Copy the YAML into the analysis folder, plus its chrX/chrY version without the
    PLOIDY_FIELDS. A GLnexus preset name (e.g. "gatk") is used for every chromosome."""
    if value and not value.endswith((".yml", ".yaml")) and "/" not in value:
        return value, value, None
    if value:
        source = Path(value).expanduser()
        if not source.is_file():
            raise GlnexusError(f"GLnexus config not found: {source}")
        text = source.read_text(encoding="utf-8")
    else:
        text = files("impact_tools.beacon.resources").joinpath(
            "glnexus", DEFAULT_GLNEXUS_CONFIG
        ).read_text(encoding="utf-8")
    target = analysis_dir / "glnexus_config.yml"
    target.write_text(text, encoding="utf-8")
    xy_target = analysis_dir / XY_CONFIG
    xy_target.write_text(without_ploidy_fields(text), encoding="utf-8")
    return str(target), str(xy_target), target


ANALYSIS_TEMPLATE = "ANALYSIS01_GLNEXUS"
SERVICE_FOLDERS = ("ANALYSIS", "DOC", "RAW", "REFERENCES", "RESULTS", "TMP")


def link_into(folder: Path, source: Path) -> Path:
    """Link source into a service folder (RAW, REFERENCES); keep a link already there."""
    target = folder / source.name
    real = source.resolve()
    if not real.is_file():
        raise GlnexusError(f"Not found: {source}")
    if target.is_symlink() or target.exists():
        if target.resolve() != real:
            raise GlnexusError(f"{target} already exists and is not {real}")
        return target
    target.symlink_to(real)
    return target


def link_reference(service_dir: Path, ref_fasta: Path) -> str:
    """REFERENCES/<fasta> and its .fai; returns the path the lablogs use."""
    refs = service_dir.resolve() / "REFERENCES"
    link = link_into(refs, ref_fasta)
    link_into(refs, Path(f"{ref_fasta}.fai"))
    return f"../../REFERENCES/{link.name}"


def link_gvcfs(service_dir: Path, input_path: Path, gvcf_dir: Path,
               sample_ids: list[str]) -> str:
    """RAW/<sample>.hard-filtered.gvcf.gz(.tbi); returns the --input the lablog uses."""
    raw = service_dir.resolve() / "RAW"
    if input_path.is_file():
        link = link_into(raw, input_path)
        link_into(raw, Path(f"{input_path}.tbi"))
        return f"../../RAW/{link.name}"
    if gvcf_dir.resolve() != raw:
        for sample in sample_ids:
            for suffix in ("", ".tbi"):
                link_into(raw, gvcf_dir / f"{sample}{DIR_SUFFIX}{suffix}")
    return "../../RAW"
RESULTS_LABLOG = "lablog_glnexus_results"


def _folder_date(folder: Path) -> str:
    """YYYYMMDD prefix of a dated analysis folder (today if it has none)."""
    match = re.match(r"^(\d{8})_", folder.name)
    return match.group(1) if match else dt.date.today().strftime("%Y%m%d")


def _write_once(path: Path, text: str) -> None:
    """Write a file of the service; keep it if it already has this content."""
    if path.exists():
        if path.read_text(encoding="utf-8") != text:
            raise GlnexusError(f"{path} already exists with other content")
        return
    path.write_text(text, encoding="utf-8")


def _results_lablog(service_dir: Path) -> None:
    """RESULTS/lablog_glnexus_results: delivery lablog of this step alone (beacon wgs writes its own)."""
    path = service_dir.resolve() / "RESULTS" / RESULTS_LABLOG
    if path.exists():
        log.info("Kept the existing %s", path)
    else:
        path.write_text(render_template(RESULTS_LABLOG, {}), encoding="utf-8")


def setup_service(
    *,
    service_dir: Path,
    input_path: Path,
    samples_file: Path | None,
    ref_fasta: Path,
    chromosomes: str,
    chunk_mb: int,
    padding: int,
    sample_ids: list[str] | None = None,
    samples_tsv: Path | None = None,
    results_lablog: bool = True,
) -> Path:
    """`beacon glnexus prepare`: BU-ISCIII service layout with the GLnexus lablogs.

    Links the gVCFs into RAW and the reference into REFERENCES (the lablogs read
    them from there), and writes ANALYSIS/samples_id.txt (and ANALYSIS/samples.tsv
    with chrX/chrY), ANALYSIS/lablog_glnexus (mv ANALYSIS01_GLNEXUS to its dated name) and
    ANALYSIS/ANALYSIS01_GLNEXUS/lablog, which writes the Slurm scripts when it is run
    inside the dated folder. Returns the template folder.
    """
    fai = Path(f"{ref_fasta}.fai")
    if not fai.is_file():
        raise GlnexusError(f"Reference index not found: {fai}")
    chroms = parse_chromosomes(chromosomes)
    make_chunks(read_fai(fai), chroms, chunk_mb, padding)
    gvcf_dir, _, found = find_gvcfs(input_path, samples_file)
    sample_ids = sample_ids or found
    sheet = check_sexes(chroms, samples_tsv, sample_ids)

    analysis = service_dir.resolve() / "ANALYSIS"
    template = analysis / ANALYSIS_TEMPLATE
    if template.exists() or (analysis / "lablog_glnexus").exists():
        raise GlnexusError(
            f"{analysis} already has the GLnexus lablogs: run bash lablog_glnexus there"
        )
    for folder in SERVICE_FOLDERS:
        (service_dir / folder).mkdir(parents=True, exist_ok=True)
    raw_input = link_gvcfs(service_dir, input_path, gvcf_dir, sample_ids)
    ref_link = link_reference(service_dir, ref_fasta)
    _write_once(analysis / "samples_id.txt", "".join(f"{s}\n" for s in sample_ids))
    if sheet is not None:
        # The service sample sheet; the lablog links it into the dated folder
        service_sheet = analysis / "samples.tsv"
        if not service_sheet.exists():
            shutil.copyfile(sheet, service_sheet)
        elif read_sexes(service_sheet) != read_sexes(sheet):
            raise GlnexusError(f"{service_sheet} already exists with other samples")
    template.mkdir()
    values = {
        "VERSION": __version__,
        "ENV": sys.prefix,
        "INPUT": shlex.quote(raw_input),
        "REF_FASTA": shlex.quote(ref_link),
        "CHROMOSOMES": shlex.quote(chromosomes),
        "CHUNK_MB": str(chunk_mb),
        "PADDING": str(padding),
        "SAMPLES_TSV_LINK": "ln -sf ../samples.tsv samples.tsv\n" if sheet else "",
        "SAMPLES_TSV_LINE": "    --samples-tsv samples.tsv \\\n" if sheet else "",
    }
    (analysis / "lablog_glnexus").write_text(
        render_template("lablog_glnexus", values), encoding="utf-8"
    )
    (template / "lablog").write_text(render_template("glnexus_lablog", values), encoding="utf-8")
    if results_lablog:
        _results_lablog(service_dir)
    log.info("GLnexus: %d samples, lablogs in %s", len(sample_ids), analysis)
    return template


def write_scripts(
    *,
    analysis_dir: Path,
    input_path: Path,
    samples_file: Path | None,
    ref_fasta: Path,
    chromosomes: str,
    chunk_mb: int,
    padding: int,
    settings: GlnexusSettings,
    samples_tsv: Path | None = None,
) -> Path:
    """`beacon glnexus scripts` (run by the lablog): chunks.bed and the Slurm scripts.

    Writes into analysis_dir, the dated GLnexus folder. Submits nothing.
    """
    analysis_dir = analysis_dir.resolve()
    if (analysis_dir / "_01_glnexus.sh").exists():
        raise GlnexusError(
            f"{analysis_dir} already has its scripts. To resume run _01_glnexus.sh; "
            "to generate them again remove them first."
        )
    if re.search(r"\s", str(analysis_dir)):
        raise GlnexusError(f"The analysis path must not contain spaces: {analysis_dir}")
    for label, path in (
        ("GLnexus image", settings.glnexus_image),
        ("bcftools image", settings.bcftools_image),
    ):
        if not path.is_file():
            raise GlnexusError(f"{label} not found: {path}")
    if not settings.tmp_dir.is_dir():
        raise GlnexusError(f"TMP folder not found: {settings.tmp_dir}")
    fai = Path(f"{ref_fasta}.fai")
    if not fai.is_file():
        raise GlnexusError(f"Reference index not found: {fai}")
    if samples_file is None:
        raise GlnexusError("Missing --samples (the lablog passes ../samples_id.txt)")

    chroms = parse_chromosomes(chromosomes)
    chunks = make_chunks(read_fai(fai), chroms, chunk_mb, padding)
    gvcf_dir, suffix, sample_ids = find_gvcfs(input_path, samples_file)
    sheet = check_sexes(chroms, samples_tsv, sample_ids)
    if len(sample_ids) == 1:
        log.warning("Only one gVCF: the joint VCF will have a single sample")
    notes = check_resources(settings, chunk_mb, padding, len(sample_ids), len(chunks))

    date = _folder_date(analysis_dir)
    (analysis_dir / "chunks").mkdir(exist_ok=True)
    (analysis_dir / "logs").mkdir(exist_ok=True)
    (analysis_dir / "chunks.bed").write_text(
        "".join(chunk.bed_line() for chunk in chunks), encoding="utf-8"
    )
    glnexus_config, glnexus_config_xy, config_file = _glnexus_config(
        settings.glnexus_config, analysis_dir
    )

    bind_paths = [analysis_dir, settings.tmp_dir, gvcf_dir]
    for sample in sample_ids:
        for name in (f"{sample}{suffix}", f"{sample}{suffix}.tbi"):
            bind_paths.append((gvcf_dir / name).resolve().parent)
    if config_file is None and "/" in glnexus_config:
        bind_paths.append(Path(glnexus_config).parent)

    values = {
        "JOB_NAME": f"glnexus_{date}",
        "DATE": date,
        "VERSION": __version__,
        "GENERATED": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "MODULE_LOAD": f"module load {settings.module_load}" if settings.module_load else "",
        "ANALYSIS_DIR": str(analysis_dir),
        "SAMPLES": shlex.quote(str(samples_file.resolve())),
        "SAMPLES_TSV": shlex.quote(str(sheet)) if sheet else "''",
        "GVCF_DIR": shlex.quote(str(gvcf_dir)),
        "GVCF_SUFFIX": shlex.quote(suffix),
        "TMP_DIR": shlex.quote(str(settings.tmp_dir.resolve())),
        "GLNEXUS_IMAGE": shlex.quote(str(settings.glnexus_image.resolve())),
        "GLNEXUS_CONFIG": shlex.quote(glnexus_config),
        "GLNEXUS_CONFIG_XY": shlex.quote(glnexus_config_xy),
        "BCFTOOLS_IMAGE": shlex.quote(str(settings.bcftools_image.resolve())),
        "BINDS": _bind_args(bind_paths),
        "PARTITION": settings.partition,
        "TIME": settings.time,
        "CPUS": str(settings.cpus),
        "MEM_GB": str(settings.mem_gb),
        "GLNEXUS_MEM_GB": str(settings.glnexus_mem_gb),
        "MAX_PARALLEL": str(settings.max_parallel),
    }
    for template, target in (
        ("glnexus.sbatch", "glnexus.sbatch"),
        ("glnexus_submit.sh", "_01_glnexus.sh"),
        ("glnexus_status.sh", "_02_status_glnexus.sh"),
    ):
        path = analysis_dir / target
        path.write_text(render_template(template, values), encoding="utf-8")
        path.chmod(0o750)

    n_chrom = len({chunk.chrom for chunk in chunks})
    log.info(
        "Chunks: %d of %d Mb (+%d bp padding) over %d chromosome(s)",
        len(chunks), chunk_mb, padding, n_chrom,
    )
    log.info(
        "Per task: %d CPUs, %dG (GLnexus --mem-gbytes %d), %d at once, partition %s",
        settings.cpus, settings.mem_gb, settings.glnexus_mem_gb,
        settings.max_parallel, settings.partition,
    )
    for note in notes:
        log.info(note)
    log.info("Samples: %d gVCFs from %s", len(sample_ids), gvcf_dir)
    log.info("Scripts ready in %s: bash _01_glnexus.sh", analysis_dir)
    return analysis_dir


def settings_from_values(values: dict) -> GlnexusSettings:
    """Build settings from resolved CLI/config values, reporting what is missing."""
    missing = [
        key for key in ("glnexus_image", "bcftools_image", "tmp_dir") if not values.get(key)
    ]
    if missing:
        raise GlnexusError(
            "Missing settings (pass them as options or set them under beacon.glnexus "
            "in the configuration): " + ", ".join(missing)
        )
    return GlnexusSettings(
        glnexus_image=Path(values["glnexus_image"]).expanduser(),
        bcftools_image=Path(values["bcftools_image"]).expanduser(),
        glnexus_config=values.get("glnexus_config"),
        tmp_dir=Path(values["tmp_dir"]).expanduser(),
        partition=str(values["partition"]),
        time=str(values["time"]),
        cpus=int(values["cpus"]),
        mem_gb=int(values["mem_gb"]),
        glnexus_mem_gb=int(values["glnexus_mem_gb"]),
        max_parallel=int(values["max_parallel"]),
        gb_per_mb_per_sample=float(values["gb_per_mb_per_sample"]),
        module_load=values.get("module_load") or None,
    )


__all__ = [
    "Chunk",
    "GlnexusError",
    "GlnexusSettings",
    "find_gvcfs",
    "make_chunks",
    "parse_chromosomes",
    "setup_service",
    "write_scripts",
    "settings_from_values",
]
