"""Prepare the whole Beacon WGS chain at once: GLnexus -> PGx -> SnpEff annotation.

`beacon wgs prepare` runs on the login node and prepares the three analysis
folders with the same code as `beacon glnexus`, `beacon pgx` and
`beacon annotate-sites`, before any of them has run::

    <output-dir>/
        <DATE>_ANALYSIS01_GLNEXUS/     (beacon glnexus)
        <DATE>_ANALYSIS02_PGX/         (beacon pgx, AF/QC + PyPGx)
        <DATE>_ANALYSIS03_ANNOTATION/  (beacon annotate-sites)
        _01_wgs.sh  _02_status_wgs.sh

_01_wgs.sh calls the _01 script of each step in order, so every step submits
what is not finished and waits (afterok) for the jobs of the previous step.
One sample sheet drives everything: GLnexus genotypes exactly its samples.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
import shlex
import shutil
import subprocess
import tempfile
from importlib.resources import files
from pathlib import Path

from impact_tools import __version__
from impact_tools.beacon import annotate_sites, glnexus, pgx

log = logging.getLogger(__name__)

SUBMIT_SCRIPT = "_01_wgs.sh"
STATUS_SCRIPT = "_02_status_wgs.sh"
RESULTS_LABLOG = "lablog_beacon_results"


class WgsError(ValueError):
    """Invalid input or settings for the WGS chain."""


def _render(name: str, values: dict[str, str]) -> str:
    text = files("impact_tools.beacon.resources").joinpath("templates", name).read_text(
        encoding="utf-8"
    )
    for key, value in values.items():
        text = text.replace("{{" + key + "}}", value)
    if "{{" in text:
        raise WgsError(f"Unfilled template fields in {name}")
    return text


def prepare(
    *,
    gvcf_dir: Path,
    samples_tsv: Path,
    ref_fasta: Path,
    chromosomes: str,
    chunk_mb: int,
    padding: int,
    prefix: str,
    run_pypgx: bool,
    concat: bool,
    output_dir: Path,
    glnexus_settings: glnexus.GlnexusSettings,
    pgx_settings: pgx.PgxSettings,
    annotate_settings: annotate_sites.AnnotateSettings,
    today: dt.date | None = None,
) -> list[Path]:
    """Prepare the three steps; if one fails, remove the folders created here."""
    output_dir = output_dir.resolve()
    for name in (SUBMIT_SCRIPT, STATUS_SCRIPT):
        if (output_dir / name).exists():
            raise WgsError(
                f"{output_dir / name} already exists: this folder already has a wgs run. "
                f"To resume it run {SUBMIT_SCRIPT}."
            )
    # Cheap checks of the later steps first, so a wrong setting fails before any folder exists.
    samples = pgx.parse_samples_tsv(samples_tsv)
    annotate_sites.check_settings(annotate_settings)
    pgx.check_checkout(pgx_settings.pgx_pilot_dir.expanduser().resolve(), True, run_pypgx)

    created: list[Path] = []
    try:
        with tempfile.TemporaryDirectory() as tmp:
            sample_ids = Path(tmp) / "samples_id.txt"
            sample_ids.write_text("".join(f"{s.sample_id}\n" for s in samples))
            created.append(
                glnexus.prepare_analysis(
                    input_path=gvcf_dir,
                    samples_file=sample_ids,
                    ref_fasta=ref_fasta,
                    chromosomes=chromosomes,
                    chunk_mb=chunk_mb,
                    padding=padding,
                    output_dir=output_dir,
                    settings=glnexus_settings,
                    today=today,
                )
            )
        created.append(
            pgx.prepare_analysis(
                input_path=created[0],
                samples_tsv=samples_tsv,
                ref_fasta=ref_fasta,
                prefix=prefix,
                run_af=True,
                run_pypgx=run_pypgx,
                output_dir=output_dir,
                settings=pgx_settings,
                today=today,
                pending_input=True,
            )
        )
        created.append(
            annotate_sites.prepare_analysis(
                input_path=created[1],
                kind="sites.pass",
                concat=concat,
                output_dir=output_dir,
                settings=annotate_settings,
                today=today,
            )
        )
    except Exception:
        for folder in created:
            shutil.rmtree(folder, ignore_errors=True)
        raise

    values = {
        "VERSION": __version__,
        "GENERATED": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "GLNEXUS_DIR": str(created[0]),
        "PGX_DIR": str(created[1]),
        "ANNOTATION_DIR": str(created[2]),
        "STATUS_SCRIPT": str(output_dir / STATUS_SCRIPT),
    }
    for template, target in (("wgs_submit.sh", SUBMIT_SCRIPT), ("wgs_status.sh", STATUS_SCRIPT)):
        path = output_dir / target
        path.write_text(_render(template, values), encoding="utf-8")
        path.chmod(0o750)

    # BU-ISCIII layout: the delivery is built by a lablog in the service RESULTS folder
    results = output_dir.parent / "RESULTS"
    results.mkdir(exist_ok=True)
    lablog = results / RESULTS_LABLOG
    if lablog.exists():
        log.info("Kept the existing %s", lablog)
    else:
        lablog.write_text(
            _render(RESULTS_LABLOG, {"ANALYSIS_NAME": output_dir.name}), encoding="utf-8"
        )
        log.info("Delivery lablog: %s", lablog)

    log.info("WGS chain ready: %s", ", ".join(folder.name for folder in created))
    log.info("Next: bash %s (submits everything with dependencies)", output_dir / SUBMIT_SCRIPT)
    log.info("Progress: bash %s", output_dir / STATUS_SCRIPT)
    return created


# ---------------------------------------------------------------------------
# finish
# ---------------------------------------------------------------------------


def _script_variable(script: Path, name: str) -> str:
    match = re.search(rf"^{name}=(.+)$", script.read_text(encoding="utf-8"), re.M)
    if not match:
        raise WgsError(f"{name} not found in {script}")
    return shlex.split(match.group(1))[0]


def read_steps(analysis_dir: Path) -> dict[str, Path]:
    """The three step folders of a wgs run, as written in its _01_wgs.sh."""
    script = analysis_dir / SUBMIT_SCRIPT
    if not script.is_file():
        raise WgsError(f"{script} not found: not an ANALYSIS folder prepared by beacon wgs")
    return {
        step: Path(_script_variable(script, step))
        for step in ("GLNEXUS", "PGX", "ANNOTATION")
    }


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
