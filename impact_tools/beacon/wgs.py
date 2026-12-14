"""The whole Beacon WGS chain, BU-ISCIII lablog style: GLnexus -> PGx -> SnpEff annotation.

`beacon wgs prepare` lays out the service with the lablogs of the three steps::

    <service>/DOC/impact_tools_beacon.json   RESULTS/lablog_beacon_results  TMP/
    <service>/RAW/<sample>.hard-filtered.gvcf.gz(.tbi)  REFERENCES/<fasta>(.fai)   (links)
    <service>/ANALYSIS/samples_id.txt  samples.tsv (linked by the GLnexus and PGx lablogs)
        lablog_wgs  lablog_glnexus  lablog_pgx  lablog_annotation
        ANALYSIS01_GLNEXUS/lablog  ANALYSIS02_PGX/lablog  ANALYSIS03_ANNOTATION/lablog

`bash lablog_wgs` in ANALYSIS moves the three folders to their dated names and
writes _01_wgs.sh and _02_status_wgs.sh. _01_wgs.sh runs the lablog of each step
that has no scripts yet and submits the chain with Slurm dependencies; each step
can also be run by hand (bash lablog, then bash _01_*.sh in its dated folder).
"""

from __future__ import annotations

import logging
import re
import shlex
import subprocess
import sys
import tempfile
from importlib.resources import files
from pathlib import Path

from impact_tools import __version__
from impact_tools.beacon import annotate_sites, glnexus, pgx

log = logging.getLogger(__name__)

SUBMIT_SCRIPT = "_01_wgs.sh"
STATUS_SCRIPT = "_02_status_wgs.sh"
WGS_LABLOG = "lablog_wgs"
RESULTS_LABLOG = "lablog_beacon_results"
STEPS = {
    "GLNEXUS": "ANALYSIS01_GLNEXUS",
    "PGX": "ANALYSIS02_PGX",
    "ANNOTATION": "ANALYSIS03_ANNOTATION",
}


class WgsError(ValueError):
    """Invalid input or settings for the WGS chain."""


def _render(name: str, values: dict[str, str]) -> str:
    text = files("impact_tools.beacon.resources").joinpath("templates", name).read_text(
        encoding="utf-8"
    )
    for key, value in values.items():
        text = text.replace("{{" + key + "}}", value)
    if re.search(r"\{\{[A-Z_]+\}\}", text):
        raise WgsError(f"Unfilled template fields in {name}")
    return text


def prepare(
    *,
    service_dir: Path,
    gvcf_dir: Path,
    samples_tsv: Path,
    ref_fasta: Path,
    chromosomes: str,
    chunk_mb: int,
    padding: int,
    prefix: str,
    run_pypgx: bool,
    concat: bool,
) -> Path:
    """Write the service layout and the lablogs of the three steps. Returns ANALYSIS."""
    service_dir = service_dir.resolve()
    analysis = service_dir / "ANALYSIS"
    existing = [
        name for name in (WGS_LABLOG, "lablog_glnexus", "lablog_pgx", "lablog_annotation",
                          *STEPS.values())
        if (analysis / name).exists()
    ]
    if existing:
        raise WgsError(f"{analysis} already has {', '.join(existing)}: this service is prepared")
    samples = pgx.parse_samples_tsv(samples_tsv)

    with tempfile.TemporaryDirectory() as tmp:
        sample_ids = Path(tmp) / "samples_id.txt"
        sample_ids.write_text("".join(f"{s.sample_id}\n" for s in samples))
        # GLnexus genotypes exactly the samples of the sheet
        glnexus.setup_service(
            service_dir=service_dir, input_path=gvcf_dir, samples_file=sample_ids,
            ref_fasta=ref_fasta, chromosomes=chromosomes, chunk_mb=chunk_mb, padding=padding,
            samples_tsv=samples_tsv, results_lablog=False,
        )
    pgx.setup_service(
        service_dir=service_dir, input_path=None, samples_tsv=samples_tsv, ref_fasta=ref_fasta,
        prefix=prefix, run_af=True, run_pypgx=run_pypgx, results_lablog=False,
    )
    annotate_sites.setup_service(
        service_dir=service_dir, input_path=None, kind="sites.pass", concat=concat,
        results_lablog=False,
    )

    values = {"VERSION": __version__, "ENV": sys.prefix}
    lablog = _render(WGS_LABLOG, {
        **values,
        "SUBMIT": _render("wgs_submit.sh", values),
        "STATUS": _render("wgs_status.sh", values),
    })
    (analysis / WGS_LABLOG).write_text(lablog, encoding="utf-8")

    # The delivery is built by a lablog in the service RESULTS folder
    results_lablog = service_dir / "RESULTS" / RESULTS_LABLOG
    if results_lablog.exists():
        log.info("Kept the existing %s", results_lablog)
    else:
        results_lablog.write_text(
            _render(RESULTS_LABLOG, {"ANALYSIS_NAME": analysis.name}), encoding="utf-8"
        )

    log.info("Service ready: %s (ANALYSIS, DOC, RAW, REFERENCES, RESULTS, TMP)", service_dir)
    log.info("Next: cd %s && bash %s", analysis, WGS_LABLOG)
    return analysis


# ---------------------------------------------------------------------------
# finish
# ---------------------------------------------------------------------------


def _script_variable(script: Path, name: str) -> str:
    match = re.search(rf"^{name}=(.+)$", script.read_text(encoding="utf-8"), re.M)
    if not match:
        raise WgsError(f"{name} not found in {script}")
    return shlex.split(match.group(1))[0]


def read_steps(analysis_dir: Path) -> dict[str, Path]:
    """The dated folder of each step in ANALYSIS (exactly one each)."""
    steps = {}
    for key, name in STEPS.items():
        found = [p for p in analysis_dir.glob(f"*_{name}") if p.is_dir()]
        if len(found) != 1:
            raise WgsError(f"Expected one *_{name} folder in {analysis_dir}, found {len(found)}")
        steps[key] = found[0]
    return steps


def _lines(path: Path) -> list[str]:
    return [line for line in path.read_text().splitlines() if line.strip()]


def unfinished(steps: dict[str, Path]) -> list[str]:
    """What has not finished yet, one line per step (empty when everything is done)."""
    problems = []
    gl = steps["GLNEXUS"]
    names = [line.split("\t")[3] for line in _lines(gl / "chunks.bed")]
    missing = [n for n in names if not (gl / "chunks" / f"{n}.done").is_file()]
    if missing:
        problems.append(f"GLnexus: {len(missing)} chunk(s) without .done")

    px = steps["PGX"]
    missing = [
        line.split("\t")[0] for line in _lines(px / "af" / "chunks.tsv")
        if not (px / "af" / "chunks" / line.split("\t")[0] / "done").is_file()
    ]
    if missing:
        problems.append(f"PGx AF/QC: {len(missing)} chunk(s) without done")
    if (px / "pypgx.sbatch").is_file() and not (px / "pypgx" / "done").is_file():
        problems.append("PyPGx: not finished")

    an = steps["ANNOTATION"]
    missing = [
        line.split("\t")[0] for line in _lines(an / "chunks.tsv")
        if not (an / "chunks" / line.split("\t")[0] / "COMPLETED").is_file()
    ]
    if missing:
        problems.append(f"Annotation: {len(missing)} chunk(s) without COMPLETED")
    if (an / "annotate_concat.sbatch").is_file() and not (an / "concat" / "COMPLETED").is_file():
        problems.append("Annotation concat: not finished")
    return problems


def temporaries(steps: dict[str, Path]) -> list[Path]:
    """Work files no step needs once the run is complete. Results are never listed."""
    found: list[Path] = []
    gl = steps["GLNEXUS"]
    tmp_dir = Path(_script_variable(gl / "glnexus.sbatch", "TMP_DIR"))
    jobs = _lines(gl / "jobs.txt") if (gl / "jobs.txt").is_file() else []
    for name in (line.split("\t")[3] for line in _lines(gl / "chunks.bed")):
        for job in jobs:  # only work folders of this analysis' own jobs
            found.append(tmp_dir / f"glnexus_{name}_{job}")

    px = steps["PGX"]
    found += sorted((px / "af" / "chunks").glob("*/results/temp"))
    found += sorted((px / "af" / "chunks").glob("*/.snakemake"))
    found += [px / "pypgx" / ".snakemake", px / "pypgx" / "results" / "temp",
              px / "pypgx" / "input" / "pieces"]
    return [path for path in found if path.exists()]


def _size(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file() and not p.is_symlink())


def latest_delivery(analysis_dir: Path) -> Path:
    deliveries = sorted((analysis_dir.parent / "RESULTS").glob("*_entrega*"))
    deliveries = [path for path in deliveries if path.is_dir()]
    if not deliveries:
        raise WgsError(
            f"No delivery folder in {analysis_dir.parent / 'RESULTS'}: run "
            f"bash {RESULTS_LABLOG} there first"
        )
    return deliveries[-1]


def rsync_command(delivery: Path, target: str) -> list[str]:
    """Copy the delivery (following its links) to <target>/<delivery name>/."""
    return ["rsync", "-aL", "--partial", "--info=progress2",
            f"{delivery}/", f"{target.rstrip('/')}/{delivery.name}/"]


def refresh_reports(steps: dict[str, Path]) -> None:
    """Final PGx report and GLnexus timing table (linked by the RESULTS lablog)."""
    gl = steps["GLNEXUS"]
    rows = []
    for path in sorted((gl / "chunks").glob("*.timing.tsv")):
        rows += _lines(path)
    (gl / "timing_glnexus.tsv").write_text(
        "region\tn_samples\tstep\tseconds\tn_records\n" + "".join(f"{r}\n" for r in rows)
    )
    pgx.write_report(steps["PGX"])


def run_transfer(delivery: Path, target: str) -> None:
    command = rsync_command(delivery, target)
    log.info("Transfer: %s", shlex.join(command))
    subprocess.run(command, check=True)
