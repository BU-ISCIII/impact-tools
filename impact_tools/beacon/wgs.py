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
import shutil
import tempfile
from importlib.resources import files
from pathlib import Path

from impact_tools import __version__
from impact_tools.beacon import annotate_sites, glnexus, pgx

log = logging.getLogger(__name__)

SUBMIT_SCRIPT = "_01_wgs.sh"
STATUS_SCRIPT = "_02_status_wgs.sh"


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

    log.info("WGS chain ready: %s", ", ".join(folder.name for folder in created))
    log.info("Next: bash %s (submits everything with dependencies)", output_dir / SUBMIT_SCRIPT)
    log.info("Progress: bash %s", output_dir / STATUS_SCRIPT)
    return created
