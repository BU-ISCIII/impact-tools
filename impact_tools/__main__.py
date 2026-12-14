"""Command line interface for impact-tools."""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import click
from rich.console import Console
from rich.logging import RichHandler
from rich.traceback import install as install_rich_traceback

from impact_tools import __version__

from impact_tools.beacon import annotate_sites as beacon_annotate_sites
from impact_tools.beacon import glnexus as beacon_glnexus
from impact_tools.beacon import ingest as beacon_ingest
from impact_tools.beacon import liftover as beacon_liftover
from impact_tools.beacon import metadata as beacon_metadata
from impact_tools.beacon import pgx as beacon_pgx
from impact_tools.beacon import wgs as beacon_wgs
from impact_tools.beacon.config import build_beacon_deployment_config

from impact_tools.config import (
    EXTRA_CONFIG_PATH,
    get_config_value,
    include_extra_config,
    install_submission_profile,
    load_configuration,
    remove_extra_config,
)
from impact_tools.ega.benchmark import compare_runs
from impact_tools.ega.encrypt import EncryptionConfig, run_encryption
from impact_tools.ega.registry import DEFAULT_REGISTRY_PATH, EgaRegistry
from impact_tools.ega.slurm_report import aggregate_slurm_encryption
from impact_tools.ega.slurm import (
    SlurmEncryptionPlanConfig,
    submit_slurm_job,
    write_slurm_encryption_plan,
)
from impact_tools.ega.submission import (
    PrepareSubmissionConfig,
    SubmitSubmissionConfig,
    prepare_submission,
    submit_submission,
)
from impact_tools.ega.upload_inbox import InboxUploadConfig, run_inbox_upload
from impact_tools.ega.workflow import EncryptUploadConfig, run_encrypt_upload

from impact_tools.utils import rich_force_colors

log = logging.getLogger(__name__)


def print_banner(console: Console) -> None:
    """Print the IMPaCT Cohorte ASCII banner."""
    console.print(
        r"[blue]                o   o   o",
        highlight=False,
    )
    console.print(
        r"[blue]                 ___   _    _   ___           ___    ___ ",
        highlight=False,
    )
    console.print(
        r"[blue]   \    |-[grey39]-|  [blue]    |   | \  / | |   \         |        |  ",
        highlight=False,
    )
    console.print(
        r"[blue]    \   \  [grey39]/ [blue]     |   |  \/  | |___/   ___   |        |  ",
        highlight=False,
    )
    console.print(
        r"[blue]    /  [grey39] / [blue] \      |   |      | |       ___|  |        |  ",
        highlight=False,
    )
    console.print(
        r"[blue]   /   [grey39] |-[blue]-|     _|_  |      | |      |___|  |___     |  ",
        highlight=False,
    )
    console.print(
        f"[grey39]    impact-tools version {__version__}",
        highlight=False,
    )


def _configured_path(
    configuration: dict,
    path: str,
) -> Path | None:
    """Return an expanded Path from configuration when a value is set."""
    value = get_config_value(configuration, path)
    return Path(value).expanduser() if value else None


def slurm_config_value(slurm_conf: dict, key: str, override, default=None):
    """Return CLI override when present, otherwise the configured value."""
    if override is not None:
        return override
    return slurm_conf.get(key, default)


def configure_logging(verbose: bool, log_file: Path | None) -> None:
    """Configure root logging for console and optional file output."""
    level = logging.DEBUG if verbose else logging.INFO
    console_handler = RichHandler(
        console=Console(stderr=True),
        rich_tracebacks=True,
        show_path=verbose,
        markup=True,
    )
    console_handler.setFormatter(logging.Formatter("%(message)s"))
    handlers: list[logging.Handler] = [
        console_handler
    ]
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(log_file, encoding="utf-8")
        file_handler.setFormatter(
            logging.Formatter(
                "[%(asctime)s] %(name)-28s [%(levelname)-8s] %(message)s"
            )
        )
        handlers.append(file_handler)

    logging.basicConfig(level=level, handlers=handlers, force=True)


def configure_module_logging(ctx: click.Context, module_name: str) -> Path | None:
    """Add a module-specific log file unless --log-file was provided."""
    if ctx.obj["log_file"] is not None:
        return ctx.obj["log_file"]

    logs_config = get_config_value(ctx.obj["configuration"], "logs", {}) or {}
    modules_outpath = logs_config.get("modules_outpath", {})
    log_directory = modules_outpath.get(module_name)
    if not log_directory:
        default_outpath = logs_config.get("default_outpath")
        if not default_outpath:
            return None
        log_directory = Path(default_outpath).expanduser() / module_name

    timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
    log_file = (
        Path(log_directory).expanduser()
        / f"{module_name}_{timestamp}.log"
    )
    log_file.parent.mkdir(parents=True, exist_ok=True)
    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    file_handler.setFormatter(
        logging.Formatter(
            "[%(asctime)s] %(name)-28s [%(levelname)-8s] %(message)s"
        )
    )
    logging.getLogger().addHandler(file_handler)
    ctx.obj["log_file"] = log_file
    log.debug("Module log: %s", log_file)
    return log_file


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(__version__)
@click.option("-v", "--verbose", is_flag=True, help="Show debug log messages.")
@click.option(
    "--log-file",
    type=click.Path(path_type=Path, dir_okay=False),
    help="Write a detailed execution log to this file.",
)
@click.option(
    "--config-file",
    type=click.Path(path_type=Path, dir_okay=False, exists=True),
    help=(
        "Additional JSON/YAML configuration for this execution. User defaults "
        "from ~/.impact_tools/extra_config.json are loaded automatically."
    ),
)
@click.pass_context
def cli(
    ctx: click.Context,
    verbose: bool,
    log_file: Path | None,
    config_file: Path | None,
) -> None:
    """Utilities for Go-IMPaCT Beacon and EGA workflows."""
    install_rich_traceback(width=200, word_wrap=True, extra_lines=1)
    configuration = load_configuration(config_file)
    configure_logging(verbose=verbose, log_file=log_file)
    ctx.obj = {
        "verbose": verbose,
        "log_file": log_file,
        "configuration": configuration,
    }


@cli.command("add-extra-config")
@click.option(
    "-f",
    "--config-file",
    type=click.Path(path_type=Path, dir_okay=False, exists=True),
    help="JSON or YAML file to save as persistent user configuration.",
)
@click.option(
    "-n",
    "--config-name",
    help="Store the input file under this top-level configuration section.",
)
@click.option(
    "--force",
    is_flag=True,
    help="Replace or merge configuration sections that already exist.",
)
@click.option(
    "--ega-submission-profile",
    help="Install a bundled editable EGA submission profile under ~/.impact_tools.",
)
@click.option(
    "--submission-profile-name",
    help="Install --config-file as this editable EGA submission profile name.",
)
@click.option(
    "--remove-config",
    is_flag=True,
    help="Remove --config-name, or the complete file when used with --force.",
)
def add_extra_config_cmd(
    config_file: Path | None,
    config_name: str | None,
    force: bool,
    ega_submission_profile: str | None,
    submission_profile_name: str | None,
    remove_config: bool,
) -> None:
    """Create/update extra config or install editable EGA submission profiles."""
    try:
        if remove_config:
            if config_file is not None or ega_submission_profile or submission_profile_name:
                raise click.UsageError(
                    "--remove-config cannot be combined with config/profile install options."
                )
            removed = remove_extra_config(config_name, force=force)
            if not removed:
                raise click.ClickException(
                    f"Configuration not found: {config_name or EXTRA_CONFIG_PATH}"
                )
            click.echo(f"Removed configuration from {EXTRA_CONFIG_PATH}")
            return

        if ega_submission_profile:
            if config_file is not None or submission_profile_name:
                raise click.UsageError(
                    "--ega-submission-profile cannot be combined with --config-file "
                    "or --submission-profile-name."
                )
            path = install_submission_profile(ega_submission_profile, force=force)
            click.echo(f"EGA submission profile written to {path}")
            return

        if submission_profile_name:
            if config_file is None:
                raise click.UsageError("--config-file is required with --submission-profile-name.")
            path = install_submission_profile(
                submission_profile_name,
                source_file=config_file,
                force=force,
            )
            click.echo(f"EGA submission profile written to {path}")
            return

        if config_file is None:
            raise click.UsageError("--config-file is required.")
        path = include_extra_config(
            config_file,
            config_name=config_name,
            force=force,
        )
        click.echo(f"Extra configuration written to {path}")
    except (OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc


@cli.group()
def ega() -> None:
    """Tools for Affiliated EGA workflows."""


@ega.command("prepare-submission")
@click.option(
    "--provider",
    default="cnio",
    show_default=True,
    help="Provider extraction profile to use.",
)
@click.option(
    "-i",
    "--input-dir",
    type=click.Path(path_type=Path, file_okay=False, exists=True),
    required=True,
    help="Directory containing provider delivery files for one sample.",
)
@click.option(
    "-o",
    "--output-dir",
    type=click.Path(path_type=Path, file_okay=False),
    required=True,
    help="Directory where draft submission and evidence files are written.",
)
@click.option(
    "--sample-id",
    help="Sample identifier. Defaults to the input directory name.",
)
@click.option(
    "--sample-list",
    type=click.Path(path_type=Path, dir_okay=False, exists=True),
    help=(
        "Text file of sample identifiers; prepares one shared dataset "
        "containing every sample's CRAM run and VCF analysis."
    ),
)
@click.option(
    "--metadata-file",
    type=click.Path(path_type=Path, dir_okay=False, exists=True),
    help="Optional provider/cohort metadata CSV, TSV or JSON file.",
)
@click.option(
    "--profile-file",
    type=click.Path(path_type=Path, dir_okay=False, exists=True),
    help="Optional submission profile YAML/JSON file with official default values.",
)
@click.option(
    "--include-examples",
    is_flag=True,
    help="Fill missing fields with EXAMPLE testing values from the submission profile.",
)
@click.pass_context
def prepare_submission_cmd(
    ctx: click.Context,
    provider: str,
    input_dir: Path,
    output_dir: Path,
    sample_id: str | None,
    sample_list: Path | None,
    metadata_file: Path | None,
    profile_file: Path | None,
    include_examples: bool,
) -> None:
    """Prepare an EGA submitter-portal draft from local provider files."""
    configure_module_logging(ctx, "ega_prepare_submission")
    try:
        result = prepare_submission(
            PrepareSubmissionConfig(
                provider=provider,
                input_dir=input_dir,
                output_dir=output_dir,
                sample_id=sample_id,
                sample_list=sample_list,
                metadata_file=metadata_file,
                profile_file=profile_file,
                include_examples=include_examples,
            )
        )
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Evidence report: {result.evidence_file}")
    click.echo(f"Evidence JSON: {result.evidence_json}")
    click.echo(f"Draft submission: {result.draft_file}")
    click.echo(f"Missing fields: {result.missing_file}")
    click.echo(f"File inventory: {result.inventory_file}")


@ega.command("submit-submission")
@click.option(
    "--draft-file",
    type=click.Path(path_type=Path, dir_okay=False, exists=True),
    required=True,
    help="Prepared draft_submission.yaml/json file to submit.",
)
@click.option(
    "-o",
    "--output-dir",
    type=click.Path(path_type=Path, file_okay=False),
    required=True,
    help="Directory where payloads, responses and state are written.",
)
@click.option(
    "--api-base",
    help="Submitter Portal API base URL. Required with --execute.",
)
@click.option(
    "--token",
    help="Bearer access token. Prefer --token-file to avoid shell history.",
)
@click.option(
    "--token-file",
    type=click.Path(path_type=Path, dir_okay=False, exists=True),
    help="File containing a raw bearer token or JSON with access_token.",
)
@click.option(
    "--resume-state-file",
    type=click.Path(path_type=Path, dir_okay=False, exists=True),
    help="Previous submission_state.json to continue without recreating completed entities.",
)
@click.option(
    "--submission-id",
    help="Existing submission provisional_id to continue from instead of creating a new submission.",
)
@click.option(
    "--execute/--dry-run",
    default=False,
    show_default=True,
    help="Execute API calls. Default dry-run only writes payloads and plan.",
)
@click.option(
    "--timeout-seconds",
    default=60.0,
    show_default=True,
    type=float,
    help="HTTP timeout in seconds for --execute.",
)
@click.option(
    "--no-verify-tls",
    is_flag=True,
    help="Disable TLS certificate verification for --execute.",
)
@click.pass_context
def submit_submission_cmd(
    ctx: click.Context,
    draft_file: Path,
    output_dir: Path,
    api_base: str | None,
    token: str | None,
    token_file: Path | None,
    resume_state_file: Path | None,
    submission_id: str | None,
    execute: bool,
    timeout_seconds: float,
    no_verify_tls: bool,
) -> None:
    """Prepare payloads and optionally submit EGA metadata to the API."""
    configure_module_logging(ctx, "ega_submit_submission")
    try:
        result = submit_submission(
            SubmitSubmissionConfig(
                draft_file=draft_file,
                output_dir=output_dir,
                api_base=api_base,
                token=token,
                token_file=token_file,
                resume_state_file=resume_state_file,
                submission_id=submission_id,
                execute=execute,
                timeout_seconds=timeout_seconds,
                verify_tls=not no_verify_tls,
            )
        )
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Submission plan: {result.plan_file}")
    click.echo(f"Payloads: {result.payload_dir}")
    click.echo(f"Responses: {result.response_dir}")
    click.echo(f"State: {result.state_file}")


@ega.command("encrypt")
@click.option(
    "-i",
    "--input-dir",
    type=click.Path(path_type=Path, file_okay=False, exists=True),
    help=(
        "Directory containing sample folders or files to encrypt. Also used as "
        "the base directory for relative paths in --input-list."
    ),
)
@click.option(
    "-o",
    "--output-dir",
    type=click.Path(path_type=Path, file_okay=False),
    help="Directory for encrypted files, HTML report, metrics and logs.",
)
@click.option(
    "-k",
    "--recipient-pubkey",
    type=click.Path(path_type=Path, dir_okay=False, exists=True),
    help="Crypt4GH recipient public key, usually LocalEGA service.key.pub.",
)
@click.option(
    "--crypt4gh-bin",
    type=click.Path(path_type=Path, dir_okay=False),
    help="crypt4gh executable to use. Default: first crypt4gh found in PATH.",
)
@click.option(
    "--input-list",
    type=click.Path(path_type=Path, dir_okay=False, exists=True),
    help=(
        "Text file with one input file path per line. Empty lines and lines "
        "starting with # are ignored. Relative paths are resolved from input-dir."
    ),
)
@click.option(
    "--sample-list",
    type=click.Path(path_type=Path, dir_okay=False, exists=True),
    help=(
        "Text file with one sample identifier per line. For each sample, "
        "discover exactly one CRAM and one VCF under input-dir. Mutually "
        "exclusive with --input-list and --sample-id."
    ),
)
@click.option(
    "--pattern",
    default="*.fastq.gz",
    show_default=True,
    help="Input file glob pattern.",
)
@click.option(
    "--sample-id",
    help="Sample identifier to use when input files are directly under input-dir.",
)
@click.option(
    "--force",
    is_flag=True,
    help="Re-encrypt files even if the output .c4gh already exists.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Discover files and write a plan without running crypt4gh.",
)
@click.option(
    "--no-checksums",
    is_flag=True,
    help=(
        "Omit checksums from reports. The processing registry still requires "
        "SHA256 when enabled."
    ),
)
@click.option(
    "--no-plots",
    is_flag=True,
    help="Do not generate the legacy directory of PNG plots.",
)
@click.option(
    "--no-charts",
    is_flag=True,
    help="Omit embedded charts from the HTML report.",
)
@click.option(
    "--fail-fast",
    is_flag=True,
    help="Stop at the first failed file instead of continuing with the batch.",
)
@click.option(
    "--registry-file",
    type=click.Path(path_type=Path, dir_okay=False),
    help="SQLite registry used to track encrypted content across batches.",
)
@click.option(
    "--no-registry",
    is_flag=True,
    help="Disable persistent content tracking for this encryption run.",
)
@click.option(
    "--run-profile",
    type=click.Choice(["local", "ws", "hpc"]),
    help="Execution environment label recorded in metrics and manifests.",
)
@click.pass_context
def encrypt_cmd(
    ctx: click.Context,
    input_dir: Path | None,
    output_dir: Path | None,
    recipient_pubkey: Path | None,
    crypt4gh_bin: Path | None,
    input_list: Path | None,
    sample_list: Path | None,
    pattern: str,
    sample_id: str | None,
    force: bool,
    dry_run: bool,
    no_checksums: bool,
    no_plots: bool,
    no_charts: bool,
    fail_fast: bool,
    registry_file: Path | None,
    no_registry: bool,
    run_profile: str | None,
) -> None:
    """Encrypt sequencing files with Crypt4GH and generate metrics."""
    configure_module_logging(ctx, "ega_encrypt")
    configuration = ctx.obj["configuration"]
    input_dir = input_dir or _configured_path(configuration, "ega.encryption.input_dir")
    output_dir = output_dir or _configured_path(
        configuration, "ega.encryption.output_dir"
    )
    recipient_pubkey = recipient_pubkey or _configured_path(
        configuration, "ega.encryption.recipient_pubkey"
    )
    crypt4gh_bin = crypt4gh_bin or _configured_path(
        configuration, "ega.encryption.crypt4gh_bin"
    )
    registry_file = registry_file or _configured_path(
        configuration, "ega.registry_file"
    )
    if no_registry:
        registry_file = None
    run_profile = run_profile or get_config_value(
        configuration, "ega.execution.profile", "local"
    )
    if input_dir is None:
        raise click.UsageError(
            "--input-dir is required or must be set as ega.encryption.input_dir."
        )
    if recipient_pubkey is None:
        raise click.UsageError(
            "--recipient-pubkey is required or must be set as "
            "ega.encryption.recipient_pubkey."
        )
    config = EncryptionConfig(
        input_dir=input_dir,
        output_dir=output_dir,
        recipient_pubkey=recipient_pubkey,
        crypt4gh_bin=crypt4gh_bin,
        input_list=input_list,
        sample_list=sample_list,
        pattern=pattern,
        sample_id=sample_id,
        force=force,
        dry_run=dry_run,
        compute_checksums=not no_checksums,
        generate_plots=not no_plots,
        generate_report_charts=not no_charts,
        fail_fast=fail_fast,
        registry_file=registry_file,
        run_profile=run_profile,
    )
    try:
        result = run_encryption(config)
    except Exception as exc:  # noqa: BLE001 - CLI boundary converts to clean error
        raise click.ClickException(str(exc)) from exc
    click.echo(f"HTML report: {result.report_file}")
    if result.failed > 0:
        raise click.ClickException(
            f"Encryption finished with {result.failed} failed file(s). "
            f"See log: {result.log_file}"
        )


@ega.command("upload-inbox")
@click.option(
    "-i",
    "--input-dir",
    type=click.Path(path_type=Path, file_okay=False, exists=True),
    help=(
        "Directory containing encrypted files to upload. Also used as the base "
        "directory for relative paths in --input-list."
    ),
)
@click.option(
    "-o",
    "--output-dir",
    type=click.Path(path_type=Path, file_okay=False),
    help="Directory for the HTML report, upload metrics, logs and manifests.",
)
@click.option("--host", help="Inbox SFTP host.")
@click.option("--port", type=int, help="Inbox SFTP port.")
@click.option("-u", "--username", help="Inbox username.")
@click.option(
    "--remote-dir",
    help="Remote inbox directory where files are uploaded.",
)
@click.option(
    "--remote-layout",
    type=click.Choice(["flat", "relative"]),
    help=(
        "Upload files directly into remote-dir (flat) or preserve paths relative "
        "to input-dir (relative)."
    ),
)
@click.option(
    "--input-list",
    type=click.Path(path_type=Path, dir_okay=False, exists=True),
    help=(
        "Text file with one encrypted file path per line. Empty lines and lines "
        "starting with # are ignored. Relative paths are resolved from input-dir."
    ),
)
@click.option(
    "--pattern",
    default="*.c4gh",
    show_default=True,
    help="Encrypted input file glob pattern.",
)
@click.option(
    "--identity-file",
    type=click.Path(path_type=Path, dir_okay=False),
    help="SSH private key for SFTP authentication.",
)
@click.option(
    "--ask-password",
    is_flag=True,
    help="Prompt interactively for the EGA password.",
)
@click.option(
    "--host-key-policy",
    type=click.Choice(["auto-add", "reject"]),
    help="How to handle unknown SFTP host keys.",
)
@click.option("--force", is_flag=True, help="Overwrite remote files if they exist.")
@click.option("--dry-run", is_flag=True, help="Plan uploads without connecting.")
@click.option(
    "--no-checksums",
    is_flag=True,
    help=(
        "Omit checksums from reports. The processing registry still requires "
        "SHA256 when enabled."
    ),
)
@click.option(
    "--no-charts",
    is_flag=True,
    help="Omit embedded charts from the HTML report.",
)
@click.option(
    "--fail-fast",
    is_flag=True,
    help="Stop at the first failed upload instead of continuing with the batch.",
)
@click.option(
    "--connect-timeout",
    type=int,
    help="SFTP connection timeout in seconds.",
)
@click.option(
    "--registry-file",
    type=click.Path(path_type=Path, dir_okay=False),
    help=(
        "SQLite registry used to avoid uploading content already submitted in "
        "previous batches."
    ),
)
@click.option(
    "--no-registry",
    is_flag=True,
    help="Disable persistent content tracking for this upload.",
)
@click.option(
    "--run-profile",
    type=click.Choice(["local", "ws", "hpc"]),
    help="Execution environment label recorded in metrics and manifests.",
)
@click.pass_context
def upload_inbox_cmd(
    ctx: click.Context,
    input_dir: Path | None,
    output_dir: Path | None,
    host: str | None,
    port: int | None,
    username: str | None,
    remote_dir: str | None,
    remote_layout: str | None,
    input_list: Path | None,
    pattern: str,
    identity_file: Path | None,
    ask_password: bool,
    host_key_policy: str | None,
    force: bool,
    dry_run: bool,
    no_checksums: bool,
    no_charts: bool,
    fail_fast: bool,
    connect_timeout: int | None,
    registry_file: Path | None,
    no_registry: bool,
    run_profile: str | None,
) -> None:
    """Upload encrypted .c4gh files to a LocalEGA inbox over SFTP."""
    configure_module_logging(ctx, "ega_upload_inbox")
    configuration = ctx.obj["configuration"]
    input_dir = input_dir or _configured_path(configuration, "ega.inbox.input_dir")
    output_dir = output_dir or _configured_path(configuration, "ega.inbox.output_dir")
    host = host or get_config_value(configuration, "ega.inbox.host")
    port = port or int(get_config_value(configuration, "ega.inbox.port", 2222))
    username = username or get_config_value(configuration, "ega.inbox.username")
    remote_dir = remote_dir or get_config_value(
        configuration, "ega.inbox.remote_dir", "/"
    )
    remote_layout = remote_layout or get_config_value(
        configuration, "ega.inbox.remote_layout", "flat"
    )
    identity_file = identity_file or _configured_path(
        configuration, "ega.inbox.identity_file"
    )
    host_key_policy = host_key_policy or get_config_value(
        configuration, "ega.inbox.host_key_policy", "auto-add"
    )
    connect_timeout = connect_timeout or int(
        get_config_value(configuration, "ega.inbox.connect_timeout", 30)
    )
    registry_file = registry_file or _configured_path(
        configuration, "ega.registry_file"
    )
    if no_registry:
        registry_file = None
    run_profile = run_profile or get_config_value(
        configuration, "ega.execution.profile", "local"
    )
    if input_dir is None:
        raise click.UsageError(
            "--input-dir is required or must be set as ega.inbox.input_dir."
        )
    if not host:
        raise click.UsageError("--host is required or must be set as ega.inbox.host.")
    if not username:
        raise click.UsageError(
            "--username is required or must be set as ega.inbox.username."
        )
    config = InboxUploadConfig(
        input_dir=input_dir,
        output_dir=output_dir,
        input_list=input_list,
        pattern=pattern,
        host=host,
        port=port,
        username=username,
        remote_dir=remote_dir,
        remote_layout=remote_layout,
        identity_file=identity_file,
        ask_password=ask_password,
        host_key_policy=host_key_policy,
        force=force,
        dry_run=dry_run,
        compute_checksums=not no_checksums,
        generate_report_charts=not no_charts,
        fail_fast=fail_fast,
        connect_timeout=connect_timeout,
        registry_file=registry_file,
        run_profile=run_profile,
    )
    try:
        result = run_inbox_upload(config)
    except Exception as exc:  # noqa: BLE001 - CLI boundary converts to clean error
        raise click.ClickException(str(exc)) from exc
    click.echo(f"HTML report: {result.report_file}")
    if result.failed > 0:
        raise click.ClickException(
            f"Inbox upload finished with {result.failed} failed file(s). "
            f"See log: {result.log_file}"
        )


@ega.command("encrypt-upload")
@click.option(
    "-i",
    "--input-dir",
    type=click.Path(path_type=Path, file_okay=False, exists=True),
    help="Directory containing the raw files or sample directories.",
)
@click.option(
    "--encrypted-dir",
    type=click.Path(path_type=Path, file_okay=False),
    help="Directory where encrypted .c4gh files are written.",
)
@click.option(
    "-o",
    "--output-dir",
    type=click.Path(path_type=Path, file_okay=False),
    help="Directory for the combined workflow report and upload reports.",
)
@click.option(
    "-k",
    "--recipient-pubkey",
    type=click.Path(path_type=Path, dir_okay=False, exists=True),
    help="LocalEGA Crypt4GH recipient public key.",
)
@click.option(
    "--crypt4gh-bin",
    type=click.Path(path_type=Path, dir_okay=False),
    help="crypt4gh executable. Defaults to configuration or PATH.",
)
@click.option(
    "--sample-list",
    type=click.Path(path_type=Path, dir_okay=False, exists=True),
    help=(
        "Text file with one sample identifier per line. Encrypt and upload "
        "exactly one CRAM and one VCF discovered for every sample."
    ),
)
@click.option("--pattern", default="*.fastq.gz", show_default=True)
@click.option("--host", help="Inbox SFTP host.")
@click.option("--port", type=int, help="Inbox SFTP port.")
@click.option("-u", "--username", help="Inbox username.")
@click.option("--remote-dir", help="Remote Inbox directory.")
@click.option(
    "--remote-layout",
    type=click.Choice(["flat", "relative"]),
    help="Upload all files together or preserve their relative directories.",
)
@click.option(
    "--identity-file",
    type=click.Path(path_type=Path, dir_okay=False),
    help="SSH private key for Inbox authentication.",
)
@click.option("--ask-password", is_flag=True, help="Prompt for the EGA password.")
@click.option(
    "--run-profile",
    type=click.Choice(["local", "ws", "hpc"]),
    help="Execution environment label stored with the metrics.",
)
@click.option(
    "--registry-file",
    type=click.Path(path_type=Path, dir_okay=False),
    help="SQLite registry shared by encryption and upload.",
)
@click.option("--force", is_flag=True, help="Replace existing outputs.")
@click.option("--no-checksums", is_flag=True)
@click.option(
    "--no-charts",
    "--no-plots",
    is_flag=True,
    help="Omit charts from the HTML report.",
)
@click.option("--no-registry", is_flag=True)
@click.pass_context
def encrypt_upload_cmd(
    ctx: click.Context,
    input_dir: Path | None,
    encrypted_dir: Path | None,
    output_dir: Path | None,
    recipient_pubkey: Path | None,
    crypt4gh_bin: Path | None,
    sample_list: Path | None,
    pattern: str,
    host: str | None,
    port: int | None,
    username: str | None,
    remote_dir: str | None,
    remote_layout: str | None,
    identity_file: Path | None,
    ask_password: bool,
    run_profile: str | None,
    registry_file: Path | None,
    force: bool,
    no_checksums: bool,
    no_charts: bool,
    no_registry: bool,
) -> None:
    """Encrypt a batch and upload exactly the resulting files."""
    configure_module_logging(ctx, "ega_encrypt_upload")
    configuration = ctx.obj["configuration"]
    input_dir = input_dir or _configured_path(configuration, "ega.encryption.input_dir")
    encrypted_dir = encrypted_dir or _configured_path(
        configuration, "ega.encryption.output_dir"
    )
    recipient_pubkey = recipient_pubkey or _configured_path(
        configuration, "ega.encryption.recipient_pubkey"
    )
    crypt4gh_bin = crypt4gh_bin or _configured_path(
        configuration, "ega.encryption.crypt4gh_bin"
    )
    output_dir = output_dir or _configured_path(
        configuration, "ega.workflow.output_dir"
    )
    host = host or get_config_value(configuration, "ega.inbox.host")
    port = port or int(get_config_value(configuration, "ega.inbox.port", 2222))
    username = username or get_config_value(configuration, "ega.inbox.username")
    remote_dir = remote_dir or get_config_value(
        configuration, "ega.inbox.remote_dir", "/"
    )
    remote_layout = remote_layout or get_config_value(
        configuration, "ega.inbox.remote_layout", "flat"
    )
    identity_file = identity_file or _configured_path(
        configuration, "ega.inbox.identity_file"
    )
    run_profile = run_profile or get_config_value(
        configuration, "ega.execution.profile", "local"
    )
    if no_registry:
        registry_file = None
    else:
        registry_file = registry_file or _configured_path(
            configuration, "ega.registry_file"
        )

    if input_dir is None:
        raise click.UsageError("--input-dir is required or must be configured.")
    if recipient_pubkey is None:
        raise click.UsageError(
            "--recipient-pubkey is required or must be configured."
        )
    if not host or not username:
        raise click.UsageError("Inbox --host and --username are required.")
    encrypted_dir = encrypted_dir or input_dir / "encrypted_c4gh"
    output_dir = output_dir or encrypted_dir / "workflow_reports"

    workflow_config = EncryptUploadConfig(
        run_profile=run_profile,
        output_dir=output_dir,
        generate_report_charts=not no_charts,
        encryption=EncryptionConfig(
            input_dir=input_dir,
            output_dir=encrypted_dir,
            recipient_pubkey=recipient_pubkey,
            crypt4gh_bin=crypt4gh_bin,
            sample_list=sample_list,
            pattern=pattern,
            force=force,
            compute_checksums=not no_checksums,
            generate_plots=False,
            generate_report_charts=False,
            fail_fast=True,
            registry_file=registry_file,
            run_profile=run_profile,
        ),
        upload=InboxUploadConfig(
            input_dir=encrypted_dir,
            output_dir=output_dir / "upload",
            host=host,
            port=port,
            username=username,
            remote_dir=remote_dir,
            remote_layout=remote_layout,
            identity_file=identity_file,
            ask_password=ask_password,
            host_key_policy=get_config_value(
                configuration, "ega.inbox.host_key_policy", "auto-add"
            ),
            force=force,
            compute_checksums=not no_checksums,
            fail_fast=True,
            connect_timeout=int(
                get_config_value(configuration, "ega.inbox.connect_timeout", 30)
            ),
            registry_file=registry_file,
            run_profile=run_profile,
        ),
    )
    try:
        result = run_encrypt_upload(workflow_config)
    except Exception as exc:  # noqa: BLE001
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Workflow manifest: {result.manifest_file}")
    click.echo(f"HTML report: {result.report_file}")
    if result.upload.failed:
        raise click.ClickException(
            f"Inbox upload finished with {result.upload.failed} failed file(s). "
            f"See log: {result.upload.log_file}"
        )


@ega.command("compare-runs")
@click.argument(
    "manifests",
    nargs=-1,
    required=True,
    type=click.Path(path_type=Path, dir_okay=False, exists=True),
)
@click.option(
    "-o",
    "--output-dir",
    type=click.Path(path_type=Path, file_okay=False),
    default=Path("ega_run_comparison"),
    show_default=True,
)
@click.option(
    "--no-charts",
    "--no-plots",
    is_flag=True,
    help="Omit charts from the HTML comparison report.",
)
def compare_runs_cmd(
    manifests: tuple[Path, ...],
    output_dir: Path,
    no_charts: bool,
) -> None:
    """Compare encryption, Inbox upload and end-to-end run manifests."""
    try:
        result = compare_runs(
            manifests,
            output_dir,
            generate_charts=not no_charts,
        )
    except Exception as exc:  # noqa: BLE001
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Compared runs: {result.runs}")
    click.echo(f"Metrics: {result.metrics_file}")
    click.echo(f"HTML report: {result.report_file}")


@ega.command("aggregate-encryption-array")
@click.option(
    "--manifest-dir",
    required=True,
    type=click.Path(path_type=Path, file_okay=False, exists=True),
    help="Directory containing per-task encryption manifests.",
)
@click.option(
    "--output-dir",
    required=True,
    type=click.Path(path_type=Path, file_okay=False),
    help="Directory for the aggregate manifest, metrics and HTML report.",
)
@click.option(
    "--array-job-id",
    "array_job_ids",
    multiple=True,
    required=True,
    help="SLURM array job identifier. Repeat when one logical run used several submissions.",
)
@click.option(
    "--expected-tasks",
    required=True,
    type=click.IntRange(min=1),
    help="Number of tasks expected in the array.",
)
@click.option("--no-charts", is_flag=True, help="Omit charts from the aggregate HTML report.")
@click.pass_context
def aggregate_encryption_array_cmd(
    ctx: click.Context,
    manifest_dir: Path,
    output_dir: Path,
    array_job_ids: tuple[str, ...],
    expected_tasks: int,
    no_charts: bool,
) -> None:
    """Aggregate one SLURM encryption array into a single logical run report."""
    configure_module_logging(ctx, "ega_encrypt_slurm")
    try:
        result = aggregate_slurm_encryption(
            manifest_dir=manifest_dir,
            output_dir=output_dir,
            array_job_ids=array_job_ids,
            expected_tasks=expected_tasks,
            include_charts=not no_charts,
        )
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Array task manifests: {result.task_manifests}/{result.expected_tasks}")
    click.echo(f"Files: {result.files}")
    click.echo(f"Failed or missing: {result.failed}")
    click.echo(f"Manifest: {result.manifest_file}")
    click.echo(f"Metrics: {result.metrics_file}")
    click.echo(f"HTML report: {result.report_file}")


@ega.command("processing-history")
@click.option(
    "--registry-file",
    type=click.Path(path_type=Path, dir_okay=False),
    help="SQLite EGA processing registry to inspect.",
)
@click.option(
    "--stage",
    type=click.Choice(["all", "encrypted", "uploaded"]),
    default="all",
    show_default=True,
    help="Processing stage to display.",
)
@click.option(
    "--limit",
    type=click.IntRange(min=1),
    default=100,
    show_default=True,
    help="Maximum number of recent successful processing events to show.",
)
@click.pass_context
def processing_history_cmd(
    ctx: click.Context,
    registry_file: Path | None,
    stage: str,
    limit: int,
) -> None:
    """Show successful encryption and upload events across EGA batches."""
    configuration = ctx.obj["configuration"]
    registry_file = registry_file or _configured_path(
        configuration, "ega.registry_file"
    ) or DEFAULT_REGISTRY_PATH
    if not registry_file.expanduser().exists():
        raise click.ClickException(
            f"Processing registry does not exist: {registry_file}"
        )

    with EgaRegistry(registry_file) as registry:
        rows: list[tuple[str, str, str, str, str, str]] = []
        if stage in {"all", "encrypted"}:
            rows.extend(
                (
                    record.completed_at,
                    "encrypted",
                    record.sample_id,
                    record.output_path,
                    record.source_sha256,
                    record.input_path,
                )
                for record in registry.list_encryptions(limit=limit)
            )
        if stage in {"all", "uploaded"}:
            rows.extend(
                (
                    record.completed_at,
                    "uploaded",
                    record.sample_id,
                    f"{record.endpoint}{record.remote_path}",
                    record.sha256,
                    record.local_path,
                )
                for record in registry.list_uploads(limit=limit)
            )

    rows.sort(key=lambda row: row[0], reverse=True)
    click.echo("completed_at\tstage\tsample_id\tdestination\tsha256\tsource")
    for row in rows[:limit]:
        click.echo("\t".join(row))


@cli.group()
def beacon() -> None:
    """Tools for Beacon workflows."""


@beacon.command("liftover")
@click.option(
    "-b",
    "--base-dir",
    type=click.Path(path_type=Path, file_okay=False, exists=True),
    default=Path("."),
    show_default="current working directory",
    help="Base working directory. Defaults to the current directory.",
)
@click.option(
    "--chain",
    type=click.Path(path_type=Path, dir_okay=False),
    help=(
        "Chain file for liftover. "
        "Defaults to <base-dir>/liftover/resources/hg19ToHg38.over.chain.gz."
    ),
)
@click.option(
    "--fasta",
    type=click.Path(path_type=Path, dir_okay=False),
    help=(
        "Reference FASTA for target build. "
        "Defaults to <base-dir>/liftover/resources/GRCh38_full_analysis_set_plus_decoy_hla.fa."
    ),
)
@click.option(
    "--bcftools-image",
    default=beacon_liftover.BCFTOOLS_IMAGE,
    show_default=True,
    help="Docker image for bcftools.",
)
@click.option(
    "--crossmap-image",
    default=beacon_liftover.CROSSMAP_IMAGE,
    show_default=True,
    help="Docker image for CrossMap.",
)
@click.option(
    "--cleanup",
    is_flag=True,
    help="Remove intermediate files after the pipeline completes.",
)
@click.option(
    "-w",
    "--workers",
    default=4,
    show_default=True,
    help="Parallel worker threads for processing multiple samples.",
)
@click.option(
    "-o",
    "--output-dir",
    type=click.Path(path_type=Path, file_okay=False),
    default=None,
    help="Directory for metrics and logs (default: <base-dir>/logs/).",
)
@click.option(
    "--run-profile",
    type=click.Choice(["local", "ws", "hpc"]),
    default=None,
    help="Execution environment label recorded in metrics.",
)
@click.option(
    "--check",
    "check_only",
    is_flag=True,
    help="Only check inputs and detected genome builds; do not run liftover.",
)
@click.option(
    "--force",
    is_flag=True,
    help="Skip interactive confirmation prompts.",
)
@click.option(
    "--no-report",
    is_flag=True,
    help="Skip HTML report generation. Metrics JSON is always written.",
)
@click.pass_context
def liftover_cmd(
    ctx: click.Context,
    base_dir: Path,
    chain: Path | None,
    fasta: Path | None,
    bcftools_image: str,
    crossmap_image: str,
    cleanup: bool,
    workers: int,
    output_dir: Path | None,
    run_profile: str | None,
    check_only: bool,
    force: bool,
    no_report: bool,
) -> None:
    """Run Beacon liftover workflow (GRCh37 -> GRCh38) using CrossMap via Docker.

    The command first validates input VCFs and detects their genome build.
    If all inputs are already GRCh38, liftover is skipped.
    """
    configure_module_logging(ctx, "beacon_liftover")
    base_dir = base_dir.resolve()

    if check_only:
        try:
            beacon_liftover.validate_liftover_layout(base_dir)
        except ValueError as exc:
            raise click.ClickException(
                f"{exc}\n"
                "Please create the required directory layout by running:\n"
                f"  impact-tools beacon liftover --base-dir {base_dir}"
            ) from exc
    else:
        try:
            beacon_liftover.validate_liftover_layout(base_dir)
        except ValueError:
            log.warning("Liftover directories not found. Creating workspace layout...")
            beacon_liftover.create_liftover_layout(base_dir)

    try:
        check_results = beacon_liftover.check_liftover_inputs(base_dir)
    except Exception as exc:  # noqa: BLE001 - CLI boundary converts to clean error
        raise click.ClickException(str(exc)) from exc

    log.info("==========================================")
    log.info("Beacon liftover")
    log.info("==========================================")
    log.info("Base directory: %s", base_dir)
    log.info("Target build:   GRCh38")
    log.info("==========================================")

    detected_builds: set[str] = set()

    for vcf, build, contig_style, chr1_length in check_results:
        detected_builds.add(build)
        log.info(
            "  %s: build=%s, contig_style=%s, chr1_length=%s",
            vcf.name,
            build,
            contig_style,
            chr1_length if chr1_length is not None else "N/A",
        )

    log.info("==========================================")

    sample_ids = [
        vcf.name.removesuffix(".vcf.gz").removesuffix(".clean").removesuffix(".GRCh38")
        for vcf, _, _, _ in check_results
    ]

    already_lifted = any(
        (base_dir / "liftover" / f"{sample_id}.GRCh38.clean.vcf.gz").exists()
        for sample_id in sample_ids
    )

    if cleanup and already_lifted:
        intermediates = beacon_liftover.list_intermediates(
            base_dir / "liftover", sample_ids
        )
        if not intermediates:
            log.info("No intermediate files found for cleanup.")
            return
        log.info("Intermediate files found for cleanup: (%d)", len(intermediates))
        for p in intermediates:
            log.info("  %s", p.name)
        if force or click.confirm("Delete these intermediate files?", default=False):
            beacon_liftover.cleanup_intermediates(
                base_dir / "liftover", sample_ids
            )
        else:
            log.info("Cleanup cancelled.")
        return

    if "unknown" in detected_builds:
        log.warning("At least one VCF build could not be detected.")

    if len(detected_builds) > 1:
        log.warning(
            "Mixed or uncertain builds detected: %s",
            ", ".join(sorted(detected_builds)),
        )

    if detected_builds == {"GRCh38"}:
        log.info("Status: input already matches GRCh38. Liftover not required.")
        if check_only:
            log.info("Check completed.")
        return
    elif detected_builds == {"GRCh37"}:
        log.info("Status: liftover GRCh37 -> GRCh38 is required.")
    else:
        log.warning("Status: manual review recommended before running liftover.")

    if check_only:
        log.info("Check completed. Liftover was not executed because --check was used.")
        return

    if not force:
        if not click.confirm("Continue with liftover execution?", default=False):
            log.info("Cancelled.")
            return

    configuration = ctx.obj["configuration"]
    effective_run_profile = run_profile or get_config_value(
        configuration, "beacon.execution.profile", "local"
    )

    config = beacon_liftover.LiftoverConfig(
        base_dir=base_dir,
        chain=chain,
        fasta=fasta,
        bcftools_image=bcftools_image,
        crossmap_image=crossmap_image,
        workers=workers,
        output_dir=output_dir.resolve() if output_dir is not None else None,
        run_profile=effective_run_profile,
    )

    started_at = datetime.now().astimezone().isoformat()
    started_perf = time.perf_counter()
    status = "success"
    error_message: str | None = None
    result = None

    try:
        result = beacon_liftover.run_liftover(config)
    except Exception as exc:  # noqa: BLE001 - CLI boundary converts to clean error
        status = "failed"
        error_message = str(exc)
        raise click.ClickException(str(exc)) from exc
    finally:
        ended_at = datetime.now().astimezone().isoformat()
        duration_seconds = time.perf_counter() - started_perf
        try:
            metrics_file = beacon_liftover.write_liftover_metrics(
                config=config,
                result=result,
                started_at=started_at,
                ended_at=ended_at,
                duration_seconds=duration_seconds,
                status=status,
                error=error_message,
            )
            log.info("Liftover metrics written: %s", metrics_file)
            if not no_report:
                beacon_liftover.write_liftover_html_report(metrics_file=metrics_file)
                log.info(
                    "Liftover HTML report written: %s",
                    metrics_file.with_name(
                        metrics_file.name.removesuffix(".metrics.json") + ".report.html"
                    ),
                )
        except Exception as metrics_exc:  # noqa: BLE001
            log.warning("Could not write liftover metrics: %s", metrics_exc)

    if result is None:
        return

    log.info("==========================================")
    log.info("Liftover summary")
    log.info("==========================================")
    log.info("  Samples OK:       %d", len(result.results) - result.failed - result.warned)
    log.info("  Samples warnings: %d", result.warned)
    log.info("  Samples failed:   %d", result.failed)

    if result.failed > 0:
        raise click.ClickException(
            f"Liftover finished with {result.failed} failed sample(s). "
            f"Check logs in {config.logs_dir} for details."
        )

    intermediates = beacon_liftover.list_intermediates(
        base_dir / "liftover", sample_ids
    )
    if intermediates:
        log.info("Intermediate files generated (%d):", len(intermediates))
        for p in intermediates:
            log.info("  %s", p.name)
        if cleanup or force or click.confirm("Remove intermediate files?", default=True):
            beacon_liftover.cleanup_intermediates(
                base_dir / "liftover", sample_ids
            )

SERVICE_CONFIG = "impact_tools_beacon.json"


def _write_service_config(service_dir: Path, configuration: dict, sections: tuple[str, ...]) -> None:
    """DOC/impact_tools_beacon.json: tool paths and Slurm resources read by the lablogs.

    Written from the effective configuration; an existing file is kept and only
    the missing sections are added, so edits made there are never overwritten.
    """
    path = service_dir.resolve() / "DOC" / SERVICE_CONFIG
    current = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    beacon_current = current.setdefault("beacon", {})
    beacon_config = get_config_value(configuration, "beacon", {}) or {}
    added = [name for name in sections if name not in beacon_current]
    for name in added:
        beacon_current[name] = beacon_config.get(name, {})
    if added:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(current, indent=2, default=str) + "\n", encoding="utf-8")
        log.info("Settings read by the lablogs (%s): %s", ", ".join(added), path)
    else:
        log.info("Kept %s (the lablogs read it)", path)


def _pick(conf: dict, cli_value, key: str):
    return cli_value if cli_value is not None else conf.get(key)


_SERVICE_OPTION = click.option(
    "-o", "--output-dir", "service_dir",
    type=click.Path(path_type=Path, file_okay=False),
    default=None,
    help="Service folder where ANALYSIS, DOC, RAW, REFERENCES, RESULTS and TMP are laid out. "
         "Default: current folder.",
)


# --- beacon glnexus -----------------------------------------------------------


@beacon.group("glnexus")
def beacon_glnexus_group() -> None:
    """Chunked GLnexus joint genotyping on Slurm (BU-ISCIII lablogs)."""


def _glnexus_inputs(function):
    for option in reversed([
        click.option("-i", "--input", "input_path", type=click.Path(path_type=Path, exists=True),
                     required=True,
                     help="Folder with <sample>.hard-filtered.gvcf.gz (+ .tbi), or a single gVCF."),
        click.option("--samples", "samples_file",
                     type=click.Path(path_type=Path, exists=True, dir_okay=False), default=None,
                     help="Text file with one sample ID per line: genotype only these gVCFs."),
        click.option("--samples-tsv", type=click.Path(path_type=Path, exists=True, dir_okay=False),
                     default=None,
                     help="Sample sheet (sample_id <TAB> sex M/F <TAB> ...). Needed with chrX/chrY: "
                          "the haploid calls of males are written as N/N."),
        click.option("--ref-fasta", type=click.Path(path_type=Path, dir_okay=False), default=None,
                     help="Reference the gVCFs were called against (its .fai defines the chunks)."),
        click.option("--chromosomes", default=None,
                     help="Comma-separated chromosomes or ranges, e.g. 'chr1-chr22,chrX,chrY' "
                          "(default), 'chr20-chr22' or 'chr17,chrX'."),
        click.option("--chunk-mb", type=click.IntRange(min=1), default=None, help="Chunk size in Mb."),
        click.option("--padding", type=click.IntRange(min=0), default=None,
                     help="bp genotyped on each side of a chunk."),
    ]):
        function = option(function)
    return function


@beacon_glnexus_group.command("prepare")
@_glnexus_inputs
@_SERVICE_OPTION
@click.pass_context
def beacon_glnexus_prepare_cmd(ctx, input_path, samples_file, samples_tsv, ref_fasta,
                               chromosomes, chunk_mb, padding, service_dir) -> None:
    """Lay out the service with the GLnexus lablogs (ANALYSIS/lablog_glnexus)."""
    configure_module_logging(ctx, "beacon_glnexus")
    conf = get_config_value(ctx.obj["configuration"], "beacon.glnexus", {}) or {}
    service_dir = (service_dir or Path.cwd()).expanduser().resolve()
    try:
        ref = _pick(conf, ref_fasta, "ref_fasta")
        if ref is None:
            raise beacon_glnexus.GlnexusError("Missing --ref-fasta (or beacon.glnexus.ref_fasta)")
        beacon_glnexus.setup_service(
            service_dir=service_dir,
            input_path=input_path.expanduser().resolve(),
            samples_file=samples_file,
            samples_tsv=samples_tsv,
            ref_fasta=Path(ref).expanduser(),
            chromosomes=_pick(conf, chromosomes, "chromosomes"),
            chunk_mb=int(_pick(conf, chunk_mb, "chunk_mb")),
            padding=int(_pick(conf, padding, "padding")),
        )
        _write_service_config(service_dir, ctx.obj["configuration"], ("glnexus",))
    except (beacon_glnexus.GlnexusError, OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    log.info("Next: cd %s && bash lablog_glnexus", service_dir / "ANALYSIS")


@beacon_glnexus_group.command("scripts")
@_glnexus_inputs
@click.pass_context
def beacon_glnexus_scripts_cmd(ctx, input_path, samples_file, samples_tsv, ref_fasta,
                               chromosomes, chunk_mb, padding) -> None:
    """Write chunks.bed and the Slurm scripts in the current dated folder (run by its lablog)."""
    configure_module_logging(ctx, "beacon_glnexus")
    conf = get_config_value(ctx.obj["configuration"], "beacon.glnexus", {}) or {}
    analysis_dir = Path.cwd().resolve()
    try:
        ref = _pick(conf, ref_fasta, "ref_fasta")
        if ref is None:
            raise beacon_glnexus.GlnexusError("Missing --ref-fasta (or beacon.glnexus.ref_fasta)")
        beacon_glnexus.write_scripts(
            analysis_dir=analysis_dir,
            input_path=input_path.expanduser().resolve(),
            samples_file=samples_file,
            samples_tsv=samples_tsv,
            ref_fasta=Path(ref).expanduser().resolve(),
            chromosomes=_pick(conf, chromosomes, "chromosomes"),
            chunk_mb=int(_pick(conf, chunk_mb, "chunk_mb")),
            padding=int(_pick(conf, padding, "padding")),
            settings=beacon_glnexus.settings_from_values(
                {**conf, "tmp_dir": conf.get("tmp_dir") or analysis_dir.parent.parent / "TMP"}
            ),
        )
    except (beacon_glnexus.GlnexusError, OSError, subprocess.CalledProcessError) as exc:
        raise click.ClickException(str(exc)) from exc


# --- beacon pgx -----------------------------------------------------------------


@beacon.group("pgx")
def beacon_pgx_group() -> None:
    """pgx_pilot v0.2.2 AF/QC and PyPGx workflows on Slurm (BU-ISCIII lablogs)."""


def _pgx_inputs(input_required: bool):
    def decorate(function):
        for option in reversed([
            click.option("-i", "--input", "input_path", type=click.Path(path_type=Path, exists=True),
                         required=input_required,
                         help="beacon glnexus analysis folder, a folder with *.vcf.gz (+ index), "
                              "or a single joint VCF."),
            click.option("--samples-tsv", type=click.Path(path_type=Path, exists=True, dir_okay=False),
                         required=True,
                         help="sample_id <TAB> sex (M/F) <TAB> country_code, header optional. "
                              "May list fewer samples than the VCF: the rest are removed."),
            click.option("--ref-fasta", type=click.Path(path_type=Path, dir_okay=False), default=None,
                         help="Reference the gVCFs were called against (bcftools norm --check-ref)."),
            click.option("--prefix", default="pgx", show_default=True,
                         help="Prefix of the AF/QC outputs: <prefix>_<chunk>.sites.pass.vcf.gz."),
            click.option("--no-af", is_flag=True, help="Do not run the AF/QC workflow (Snakefile)."),
            click.option("--no-pypgx", is_flag=True,
                         help="Do not run the PyPGx workflow (Snakefile.pypgx)."),
        ]):
            function = option(function)
        return function
    return decorate


@beacon_pgx_group.command("prepare")
@_pgx_inputs(input_required=True)
@_SERVICE_OPTION
@click.pass_context
def beacon_pgx_prepare_cmd(ctx, input_path, samples_tsv, ref_fasta, prefix, no_af, no_pypgx,
                           service_dir) -> None:
    """Lay out the service with the PGx lablogs (ANALYSIS/lablog_pgx)."""
    configure_module_logging(ctx, "beacon_pgx")
    conf = get_config_value(ctx.obj["configuration"], "beacon.pgx", {}) or {}
    service_dir = (service_dir or Path.cwd()).expanduser().resolve()
    ref = _pick(conf, ref_fasta, "ref_fasta")
    try:
        beacon_pgx.setup_service(
            service_dir=service_dir,
            input_path=input_path.expanduser().resolve(),
            samples_tsv=samples_tsv.expanduser().resolve(),
            ref_fasta=Path(ref).expanduser() if ref else None,
            prefix=prefix,
            run_af=not no_af,
            run_pypgx=not no_pypgx,
        )
        _write_service_config(service_dir, ctx.obj["configuration"], ("pgx",))
    except (beacon_pgx.PgxError, OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    log.info("Next: cd %s && bash lablog_pgx", service_dir / "ANALYSIS")


@beacon_pgx_group.command("scripts")
@_pgx_inputs(input_required=True)
@click.pass_context
def beacon_pgx_scripts_cmd(ctx, input_path, samples_tsv, ref_fasta, prefix, no_af,
                           no_pypgx) -> None:
    """Write the pgx_pilot work folders and Slurm scripts in the current dated folder (run by its lablog)."""
    configure_module_logging(ctx, "beacon_pgx")
    conf = get_config_value(ctx.obj["configuration"], "beacon.pgx", {}) or {}
    ref = _pick(conf, ref_fasta, "ref_fasta")
    try:
        if ref is None and not no_af:
            raise beacon_pgx.PgxError("Missing --ref-fasta (or beacon.pgx.ref_fasta)")
        beacon_pgx.write_scripts(
            analysis_dir=Path.cwd(),
            input_path=input_path.expanduser().absolute(),
            samples_tsv=samples_tsv.expanduser().resolve(),
            ref_fasta=Path(ref or "").expanduser(),
            prefix=prefix,
            run_af=not no_af,
            run_pypgx=not no_pypgx,
            settings=beacon_pgx.settings_from_values(conf),
        )
    except (beacon_pgx.PgxError, OSError, subprocess.CalledProcessError) as exc:
        raise click.ClickException(str(exc)) from exc


@beacon_pgx_group.command("report")
@click.argument("analysis_dir", type=click.Path(path_type=Path, exists=True, file_okay=False))
def beacon_pgx_report_cmd(analysis_dir: Path) -> None:
    """Refresh pgx_metrics.json and pgx_report.html of a dated PGx folder."""
    try:
        report = beacon_pgx.write_report(analysis_dir.expanduser().resolve())
    except (beacon_pgx.PgxError, OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    log.info("HTML report: %s", report)


# --- beacon annotate-sites --------------------------------------------------------


@beacon.group("annotate-sites")
def beacon_annotate_group() -> None:
    """SnpEff annotation of sites-only VCFs on Slurm (BU-ISCIII lablogs)."""


def _annotate_inputs(function):
    for option in reversed([
        click.option("-i", "--input", "input_path", type=click.Path(path_type=Path, exists=True),
                     required=True,
                     help="beacon pgx analysis folder, a folder with sites-only *.vcf.gz "
                          "(+ index), or a single sites-only VCF."),
        click.option("--kind", type=click.Choice(beacon_annotate_sites.KINDS),
                     default="sites.pass", show_default=True,
                     help="Which PGx output to annotate (beacon pgx input only)."),
        click.option("--concat", is_flag=True,
                     help="Also join the annotated chunks into one VCF (the Beacon can ingest the chunks)."),
    ]):
        function = option(function)
    return function


@beacon_annotate_group.command("prepare")
@_annotate_inputs
@_SERVICE_OPTION
@click.pass_context
def beacon_annotate_prepare_cmd(ctx, input_path, kind, concat, service_dir) -> None:
    """Lay out the service with the annotation lablogs (ANALYSIS/lablog_annotation)."""
    configure_module_logging(ctx, "beacon_annotate_sites")
    service_dir = (service_dir or Path.cwd()).expanduser().resolve()
    try:
        beacon_annotate_sites.setup_service(
            service_dir=service_dir, input_path=input_path.expanduser().resolve(),
            kind=kind, concat=concat,
        )
        _write_service_config(service_dir, ctx.obj["configuration"], ("annotate",))
    except (beacon_annotate_sites.AnnotateError, OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    log.info("Next: cd %s && bash lablog_annotation", service_dir / "ANALYSIS")


@beacon_annotate_group.command("scripts")
@_annotate_inputs
@click.pass_context
def beacon_annotate_scripts_cmd(ctx, input_path, kind, concat) -> None:
    """Write chunks.tsv and the Slurm scripts in the current dated folder (run by its lablog)."""
    configure_module_logging(ctx, "beacon_annotate_sites")
    conf = get_config_value(ctx.obj["configuration"], "beacon.annotate", {}) or {}
    try:
        beacon_annotate_sites.write_scripts(
            analysis_dir=Path.cwd(),
            input_path=input_path.expanduser().absolute(),
            kind=kind,
            concat=concat,
            settings=beacon_annotate_sites.settings_from_values(conf),
        )
    except (beacon_annotate_sites.AnnotateError, OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc


# --- beacon wgs -------------------------------------------------------------------


@beacon.group("wgs")
def beacon_wgs_group() -> None:
    """Whole WGS chain: GLnexus -> PGx (AF/QC + PyPGx) -> SnpEff annotation (BU-ISCIII lablogs)."""


@beacon_wgs_group.command("prepare")
@click.option("-i", "--input", "input_path",
              type=click.Path(path_type=Path, exists=True, file_okay=False), required=True,
              help="Folder with <sample>.hard-filtered.gvcf.gz (+ .tbi).")
@click.option("--samples-tsv", type=click.Path(path_type=Path, exists=True, dir_okay=False),
              required=True,
              help="sample_id <TAB> sex (M/F) <TAB> country_code: the samples genotyped and analysed.")
@click.option("--ref-fasta", type=click.Path(path_type=Path, dir_okay=False), default=None,
              help="Reference the gVCFs were called against. Default: beacon.glnexus.ref_fasta.")
@click.option("--chromosomes", default=None, help="As in beacon glnexus, e.g. 'chr1-chr22,chrX,chrY'.")
@click.option("--chunk-mb", type=click.IntRange(min=1), default=None, help="Chunk size in Mb.")
@click.option("--padding", type=click.IntRange(min=0), default=None, help="bp genotyped on each side of a chunk.")
@click.option("--prefix", default="pgx", show_default=True, help="Prefix of the PGx outputs.")
@click.option("--no-pypgx", is_flag=True, help="Do not run the PyPGx workflow.")
@click.option("--concat", is_flag=True, help="Also join the annotated chunks into one VCF.")
@_SERVICE_OPTION
@click.pass_context
def beacon_wgs_prepare_cmd(ctx, input_path, samples_tsv, ref_fasta, chromosomes, chunk_mb,
                           padding, prefix, no_pypgx, concat, service_dir) -> None:
    """Lay out the service with the lablogs of the three steps (ANALYSIS/lablog_wgs)."""
    configure_module_logging(ctx, "beacon_wgs")
    configuration = ctx.obj["configuration"]
    gl_conf = get_config_value(configuration, "beacon.glnexus", {}) or {}
    pgx_conf = get_config_value(configuration, "beacon.pgx", {}) or {}
    service_dir = (service_dir or Path.cwd()).expanduser().resolve()
    ref = ref_fasta or gl_conf.get("ref_fasta") or pgx_conf.get("ref_fasta")
    try:
        if ref is None:
            raise beacon_wgs.WgsError("Missing --ref-fasta (or beacon.glnexus.ref_fasta)")
        beacon_wgs.prepare(
            service_dir=service_dir,
            gvcf_dir=input_path.expanduser().resolve(),
            samples_tsv=samples_tsv.expanduser().resolve(),
            ref_fasta=Path(ref).expanduser(),
            chromosomes=chromosomes or gl_conf.get("chromosomes"),
            chunk_mb=int(chunk_mb if chunk_mb is not None else gl_conf.get("chunk_mb")),
            padding=int(padding if padding is not None else gl_conf.get("padding")),
            prefix=prefix,
            run_pypgx=not no_pypgx,
            concat=concat,
        )
        _write_service_config(service_dir, configuration, ("glnexus", "pgx", "annotate"))
    except (
        beacon_wgs.WgsError,
        beacon_glnexus.GlnexusError,
        beacon_pgx.PgxError,
        beacon_annotate_sites.AnnotateError,
        OSError,
        ValueError,
    ) as exc:
        raise click.ClickException(str(exc)) from exc


@beacon_wgs_group.command("finish")
@click.argument("analysis_dir", type=click.Path(path_type=Path, exists=True, file_okay=False))
@click.option(
    "--transfer", "transfer_target", default=None, metavar="USER@HOST:/PATH",
    help="Also rsync the latest RESULTS/*_entrega* (following its links) to this target.",
)
@click.option("--yes", is_flag=True, help="Delete the temporary files without asking.")
@click.pass_context
def beacon_wgs_finish_cmd(
    ctx: click.Context, analysis_dir: Path, transfer_target: str | None, yes: bool
) -> None:
    """Close a finished wgs run: delete temporary work files and, optionally, transfer the delivery."""
    configure_module_logging(ctx, "beacon_wgs")
    analysis_dir = analysis_dir.expanduser().resolve()
    try:
        steps = beacon_wgs.read_steps(analysis_dir)
        problems = beacon_wgs.unfinished(steps)
        if problems:
            raise beacon_wgs.WgsError(
                "The run is not finished, nothing was deleted:\n  " + "\n  ".join(problems)
            )
        delivery = beacon_wgs.latest_delivery(analysis_dir) if transfer_target else None
        beacon_wgs.refresh_reports(steps)

        temporaries = beacon_wgs.temporaries(steps)
        if temporaries:
            total = sum(beacon_wgs._size(path) for path in temporaries)
            for path in temporaries[:20]:
                click.echo(f"  {path}")
            if len(temporaries) > 20:
                click.echo(f"  ... and {len(temporaries) - 20} more")
            if yes or click.confirm(
                f"Delete these {len(temporaries)} temporary item(s) ({total / 1024**3:.1f} GiB)?"
            ):
                for path in temporaries:
                    if path.is_dir() and not path.is_symlink():
                        shutil.rmtree(path)
                    else:
                        path.unlink()
                log.info("Deleted %d temporary item(s), %.1f GiB", len(temporaries), total / 1024**3)
            else:
                log.info("Temporary files kept")
        else:
            log.info("No temporary files to delete")

        if delivery is not None:
            beacon_wgs.run_transfer(delivery, transfer_target)
            log.info("Transferred %s to %s", delivery.name, transfer_target)
    except (beacon_wgs.WgsError, beacon_pgx.PgxError, OSError, subprocess.CalledProcessError) as exc:
        raise click.ClickException(str(exc)) from exc




@beacon.command("prepare-metadata")
@click.option(
    "-i",
    "--input-dir",
    type=click.Path(path_type=Path, file_okay=False, exists=True),
    required=True,
    help="Directory containing one DRAGEN output folder per sample (<input-dir>/<sample_id>/).",
)
@click.option(
    "--sample-list",
    type=click.Path(path_type=Path, dir_okay=False, exists=True),
    required=True,
    help="Text file of sample identifiers, one per line.",
)
@click.option(
    "-o",
    "--output-dir",
    type=click.Path(path_type=Path, file_okay=False),
    required=True,
    help="Directory where individuals/biosamples/runs/analyses CSVs are written.",
)
@click.pass_context
def beacon_prepare_metadata_cmd(
    ctx: click.Context,
    input_dir: Path,
    sample_list: Path,
    output_dir: Path,
) -> None:
    """Build RI-tools metadata CSVs from DRAGEN germline output folders."""
    configure_module_logging(ctx, "beacon_prepare_metadata")
    try:
        result = beacon_metadata.prepare_metadata(
            beacon_metadata.PrepareMetadataConfig(
                input_dir=input_dir,
                sample_list=sample_list,
                output_dir=output_dir,
            )
        )
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Samples: {result.sample_count}")
    click.echo(f"Datasets: {result.datasets}")
    click.echo(f"Cohorts: {result.cohorts}")
    click.echo(f"Individuals: {result.individuals}")
    click.echo(f"Biosamples: {result.biosamples}")
    click.echo(f"Runs: {result.runs}")
    click.echo(f"Analyses: {result.analyses}")


@beacon.group("ingest")
@click.option(
    "--run-profile",
    type=click.Choice(["local", "ws", "hpc"]),
    help="Execution environment label recorded in metrics and manifests.",
)
@click.pass_context
def beacon_ingest_group(
    ctx: click.Context,
    run_profile: str | None,
) -> None:
    """Beacon ingestion workflows."""
    configuration = ctx.obj["configuration"]

    ctx.obj["beacon_ingest_run_profile"] = run_profile or get_config_value(
        configuration,
        "beacon.execution.profile",
        "local",
    )

@beacon_ingest_group.command("dataset")
@click.option("--dataset-id", required=False, help="Beacon dataset identifier.")
@click.option("--name", required=False, help="Dataset display name.")
@click.option(
    "--description",
    default=None,
    show_default=True,
    help="Dataset description. If omitted, you will be prompted.",
)
@click.option(
    "--duo-code",
    "duo_codes",
    multiple=True,
    help="Data Use Ontology code for dataUseConditions, e.g. DUO:0000042. "
         "Optional. Combined with any DUO terms in the datasets.csv.",
)
@click.option(
    "--ref-genome",
    "reference_genome",
    type=click.Choice(["GRCh37", "GRCh38"]),
    default=None,
    show_default=True,
    help="Reference genome used by the dataset. If omitted, you will be prompted.",
)
@click.option(
    "--set-permissions",
    "permissions_level",
    type=click.Choice(["public", "registered", "controlled"]),
    default=None,
    help=(
        "Dataset permissions level. New datasets default to public; "
        "existing permissions are kept unless this option is given."
    ),
)
@click.option(
    "--set-email",
    "permissions_email",
    default=None,
    help="Initial controlled user e-mail. Only used with --set-permissions controlled.",
)
@click.option(
    "--is-test",
    type=click.Choice(["y", "n"], case_sensitive=False),
    default=None,
    help=(
        "Whether this dataset is a test dataset: y/n. New datasets default "
        "to n; existing datasets keep their value unless this is given."
    ),
)
@click.option(
    "--is-synthetic",
    is_flag=True,
    default=None,
    help=(
        "Mark this dataset as synthetic. If omitted, an existing dataset "
        "keeps its value."
    ),
)
@click.option(
    "-b",
    "--base-dir",
    type=click.Path(path_type=Path, file_okay=False),
    default=Path("."),
    show_default="current working directory",
    help="Base Beacon operational directory. Defaults to the current directory.",
)
@click.option(
    "--granularity",
    type=click.Choice(["boolean", "count", "record"]),
    default="record",
    show_default=True,
    help="Default public entry type granularity.",
)
@click.option(
    "-o",
    "--output-dir",
    type=click.Path(path_type=Path, file_okay=False),
    default=None,
    help="Directory for metrics and logs (default: <base-dir>/logs/).",
)
@click.option(
    "--metadata-dir",
    type=click.Path(path_type=Path, file_okay=False, exists=True),
    default=None,
    help=(
        "Directory with individuals/runs/analyses CSVs for the dataset."
    ),
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Discover artifacts without writing files.",
)
@click.option(
    "--no-report",
    is_flag=True,
    help="Skip HTML report generation. Metrics JSON is always written.",
)
@click.pass_context
def ingest_dataset_cmd(
    ctx: click.Context,
    dataset_id: str | None,
    name: str | None,
    description: str | None,
    duo_codes: tuple[str, ...],
    reference_genome: str | None,
    permissions_level: str | None,
    permissions_email: str | None,
    is_test: str | None,
    is_synthetic: bool | None,
    base_dir: Path,
    granularity: str,
    output_dir: Path | None,
    metadata_dir: Path | None,
    dry_run: bool,
    no_report: bool,
) -> None:
    """Prepare Beacon dataset registration artifacts."""
    configure_module_logging(ctx, "beacon_ingest_dataset")

    if dataset_id is None:
        dataset_id = click.prompt("Dataset ID")

    if name is None:
        name = click.prompt("Dataset name")

    if description is None:
        add_description = click.confirm(
            "Do you want to add any description?",
            default=False,
        )
        if add_description:
            description = click.prompt("Please write a description")
        else:
            description = ""

    duo_codes = tuple(code.strip().upper() for code in duo_codes)
    for code in duo_codes:
        if code not in beacon_ingest.DUO_LABELS:
            raise click.UsageError(
                f"Unrecognized DUO code: {code}. "
                "See https://github.com/EBISPOT/DUO for valid codes."
            )

    if reference_genome is None:
        reference_genome = click.prompt(
            "Please, select your dataset genome build",
            type=click.Choice(["GRCh37", "GRCh38"]),
            default="GRCh38",
            show_choices=True,
            show_default=True,
        )

    if permissions_email is not None and permissions_level != "controlled":
        raise click.UsageError(
            "--set-email is only valid with --set-permissions controlled."
        )

    if permissions_level == "controlled" and permissions_email is None:
        if click.get_text_stream("stdin").isatty():
            permissions_email = click.prompt("Controlled user e-mail")
        else:
            raise click.UsageError(
                "--set-email is required with --set-permissions controlled "
                "when stdin is not interactive."
            )

    test = None if is_test is None else is_test.lower() == "y"
    synthetic = is_synthetic

    base_dir = base_dir.resolve()

    cfg = beacon_ingest.DatasetIngestConfig(
        dataset_id=dataset_id,
        name=name,
        description=description,
        reference_genome=reference_genome,
        is_test=test,
        is_synthetic=synthetic,
        base_dir=base_dir,
        granularity=granularity,
        permissions_level=permissions_level,
        permissions_email=permissions_email,
        output_dir=output_dir.resolve() if output_dir is not None else None,
        dry_run=dry_run,
        generate_report=(not no_report and not dry_run),
        metadata_dir=metadata_dir.resolve() if metadata_dir is not None else None,
        duo_codes=duo_codes,
    )

    try:
        deployment = (
            None
            if dry_run
            else build_beacon_deployment_config(
                ctx.obj["configuration"],
            )
        )

        result = beacon_ingest.ingest_dataset(
            cfg,
            deployment=deployment,
        )
    except Exception as exc:  # noqa: BLE001
        raise click.ClickException(str(exc)) from exc

    log.info("==========================================")
    log.info("Beacon dataset ingest")
    log.info("==========================================")
    log.info("Dataset ID: %s", result.dataset_id)
    log.info("Base dir:   %s", result.paths.base_dir)
    log.info("Mode:       %s", "dry-run" if dry_run else "write")
    log.info("Generated artifacts:")
    for path in result.generated_files:
        log.info("  - %s", path)

    if result.metrics_file is not None:
        log.info("Metrics file:")
        log.info("  - %s", result.metrics_file)


@beacon_ingest_group.command("variants")
@click.option(
    "--dataset-id",
    required=True,
    help="Beacon dataset identifier (must already exist in MongoDB).",
)
@click.option(
    "--vcf",
    type=click.Path(
        path_type=Path,
        exists=True,
        dir_okay=False,
    ),
    required=False,
    help="Single VCF or VCF.GZ file to ingest.",
)
@click.option(
    "--vcf-dir",
    type=click.Path(
        path_type=Path,
        exists=True,
        file_okay=False,
    ),
    required=False,
    help="Directory containing VCF or VCF.GZ files for the same dataset.",
)
@click.option(
    "--ref-genome",
    "reference_genome",
    type=click.Choice(["GRCh37", "GRCh38"]),
    default="GRCh38",
    show_default=True,
    help="Reference genome used by the VCF.",
)
@click.option(
    "-o",
    "--output-dir",
    type=click.Path(path_type=Path, file_okay=False),
    default=None,
    help="Directory for metrics and logs (default: current directory/logs/).",
)
@click.option(
    "--cleanup-old",
    is_flag=True,
    help=(
        "After a successful swap, immediately delete the _old_<run_id> "
        "variants from MongoDB. Off by default for safer rollback."
    ),
)
@click.option(
    "--no-report",
    is_flag=True,
    help="Skip HTML report generation. Metrics JSON is always written.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help=(
        "Run ri-tools against the staging dataset and STOP before the swap. "
        "Useful for validating that the VCF ingests cleanly."
    ),
)
@click.pass_context
def ingest_variants_cmd(
    ctx: click.Context,
    dataset_id: str,
    vcf: Path | None,
    vcf_dir: Path | None,
    reference_genome: str,
    output_dir: Path | None,
    cleanup_old: bool,
    no_report: bool,
    dry_run: bool,
) -> None:
    """Ingest variants into an existing Beacon dataset (stage→swap→cleanup)."""
    configure_module_logging(ctx, "beacon_ingest_variants")

    if vcf is None and vcf_dir is None:
        raise click.UsageError(
            "Provide --vcf (single file) or --vcf-dir (directory)."
        )

    run_profile = ctx.obj["beacon_ingest_run_profile"]

    cfg = beacon_ingest.VariantsIngestConfig(
        dataset_id=dataset_id,
        vcf=vcf.resolve() if vcf is not None else None,
        vcf_dir=vcf_dir.resolve() if vcf_dir is not None else None,
        reference_genome=reference_genome,
        output_dir=output_dir.resolve() if output_dir is not None else None,
        cleanup_old=cleanup_old,
        dry_run=dry_run,
        run_profile=run_profile,
        generate_report=(not no_report and not dry_run),
    )

    try:
        deployment = build_beacon_deployment_config(
            ctx.obj["configuration"],
        )

        result = beacon_ingest.apply_variants_to_remote(
            cfg,
            deployment,
        )
    except Exception as exc:  # noqa: BLE001
        raise click.ClickException(str(exc)) from exc

    log.info("==========================================")
    log.info("Beacon variant ingest")
    log.info("==========================================")
    log.info("Dataset ID:           %s", result.dataset_id)
    log.info("Staging ID (Mongo):   %s", result.staging_id)
    log.info("Old ID (Mongo):       %s", result.old_id)
    log.info("Mode:                 %s", "dry-run" if dry_run else "swap")
    log.info("VCF variants count:   %s", result.vcf_count)
    if result.mongo_count is not None:
        log.info("Mongo variants count: %s", result.mongo_count)
    if result.api_visible is not None:
        log.info("API visible:          %s", result.api_visible)
    if result.api_count_valid is not None:
        log.info("API count valid:      %s", result.api_count_valid)
    if result.deleted_old_variants is not None:
        log.info("Old variants purged:  %s", result.deleted_old_variants)

    if result.manifest_file is not None:
        log.info("Manifest file:        %s", result.manifest_file)

    if result.report_file is not None:
        log.info("HTML report:          %s", result.report_file)

    if result.process is not None:
        log.info("Stage wall seconds:   %.3f", result.process.wall_seconds)
        log.info("Max RSS MiB:          %.3f", result.process.max_rss_mib)

    if not cleanup_old and not dry_run:
        try:
            deleted_backups = beacon_ingest.offer_old_variant_backups_cleanup(
                dataset_id=dataset_id,
                deployment=deployment,
                older_than_days=7,
            )
        except click.Abort:
            raise
        except Exception as exc:  # noqa: BLE001
            raise click.ClickException(str(exc)) from exc

        if deleted_backups:
            log.info("Old variant backups cleanup summary:")
            for backup_id, deleted_count in deleted_backups.items():
                log.info("  %s: %d variants deleted", backup_id, deleted_count)


@beacon.group("delete")
def beacon_delete_group() -> None:
    """Beacon deletion workflows."""


@beacon_delete_group.command("dataset")
@click.option("--dataset-id", required=True, help="Beacon dataset identifier.")
@click.option(
    "--dry-run",
    is_flag=True,
    help="Show what would be deleted without deleting anything.",
)
@click.option(
    "-y",
    "--yes",
    is_flag=True,
    help="Do not ask for confirmation (required when stdin is not interactive).",
)
@click.pass_context
def delete_dataset_cmd(
    ctx: click.Context,
    dataset_id: str,
    dry_run: bool,
    yes: bool,
) -> None:
    """Delete a dataset and all its documents from MongoDB."""
    configure_module_logging(ctx, "beacon_delete_dataset")

    from impact_tools.beacon.mongo import managed_mongo, mongo_dataset_footprint

    try:
        deployment = build_beacon_deployment_config(ctx.obj["configuration"])

        with managed_mongo(deployment.mongo) as database:
            footprint = mongo_dataset_footprint(database, dataset_id)
    except Exception as exc:  # noqa: BLE001
        raise click.ClickException(str(exc)) from exc

    if not any(footprint.values()):
        raise click.ClickException(
            f"Nothing found for dataset '{dataset_id}' in MongoDB."
        )

    click.echo(f"Documents to delete for dataset '{dataset_id}':")
    for collection, count in footprint.items():
        if count:
            click.echo(f"  {collection:<22} {count}")
    click.echo("DUO terms in filtering_terms are shared and will be kept.")

    if dry_run:
        click.echo("Dry run: nothing deleted.")
        return

    if not yes:
        if not click.get_text_stream("stdin").isatty():
            raise click.UsageError(
                "Use --yes to delete when stdin is not interactive."
            )

        typed = click.prompt(
            "This cannot be undone. Type the dataset ID to confirm",
            default="",
            show_default=False,
        )
        if typed != dataset_id:
            raise click.ClickException("Confirmation did not match. Nothing deleted.")

    try:
        deleted, still_visible = beacon_ingest.delete_dataset(
            dataset_id,
            deployment,
        )
    except Exception as exc:  # noqa: BLE001
        raise click.ClickException(str(exc)) from exc

    for collection, count in deleted.items():
        if count:
            log.info("Deleted %d document(s) from %s", count, collection)

    if still_visible:
        log.warning(
            "Dataset '%s' is still listed by the Beacon API. "
            "Check the API logs or restart beaconprod if it caches datasets.",
            dataset_id,
        )
    else:
        log.info("Dataset '%s' deleted and no longer listed by the API.", dataset_id)


@ega.command("encrypt-slurm")
@click.option(
    "--config-file",
    type=click.Path(path_type=Path, dir_okay=False, exists=True),
    help="Additional JSON/YAML configuration for this SLURM plan.",
)
@click.option(
    "-i",
    "--input-dir",
    type=click.Path(path_type=Path, file_okay=False, exists=True),
    help=(
        "Directory containing raw files. Also used as the base directory for "
        "relative paths in --input-list."
    ),
)
@click.option(
    "-o",
    "--output-dir",
    type=click.Path(path_type=Path, file_okay=False),
    help="Directory where encrypted .c4gh files will be written by SLURM jobs.",
)
@click.option(
    "--plan-dir",
    type=click.Path(path_type=Path, file_okay=False),
    help="Directory where SLURM chunks, manifests and sbatch file are written.",
)
@click.option(
    "-k",
    "--recipient-pubkey",
    type=click.Path(path_type=Path, dir_okay=False, exists=True),
    help="Crypt4GH recipient public key, usually LocalEGA service.key.pub.",
)
@click.option(
    "--crypt4gh-bin",
    type=click.Path(path_type=Path, dir_okay=False),
    help="crypt4gh executable to use inside each SLURM task.",
)
@click.option(
    "--input-list",
    type=click.Path(path_type=Path, dir_okay=False, exists=True),
    help=(
        "Optional text file with one input file path per line. Relative paths "
        "are resolved from input-dir."
    ),
)
@click.option(
    "--pattern",
    help="Input file glob pattern. Defaults to configuration value.",
)
@click.option(
    "--task-layout",
    type=click.Choice(["sample", "file"]),
    help="Create SLURM tasks by sample directory or by individual file.",
)
@click.option(
    "--items-per-task",
    type=int,
    help="Number of samples or files grouped into each SLURM array task.",
)
@click.option("--job-name", help="SLURM job name.")
@click.option(
    "--partition",
    help="SLURM partition to include in the sbatch file.",
)
@click.option("--account", help="SLURM account to include in the sbatch file.")
@click.option(
    "--chdir",
    type=click.Path(path_type=Path, file_okay=False),
    help="Working directory for the SLURM job. Written as #SBATCH --chdir.",
)
@click.option("--ntasks", type=int, help="SLURM ntasks value.")
@click.option("--cpus-per-task", type=int, help="SLURM CPUs per task.")
@click.option("--mem", help="SLURM memory request.")
@click.option(
    "--time-limit",
    help="SLURM time limit.",
)
@click.option(
    "--setup-command",
    multiple=True,
    help=(
        "Command inserted before encryption in the sbatch file. Can be used "
        "multiple times to load modules or activate environments."
    ),
)
@click.option(
    "--no-checksums",
    is_flag=True,
    help="Pass --no-checksums to each encryption task.",
)
@click.option(
    "--with-plots",
    is_flag=True,
    help="Allow each encryption task to generate plots.",
)
@click.option(
    "--force",
    is_flag=True,
    help="Pass --force to each encryption task.",
)
@click.option(
    "--continue-on-error",
    is_flag=True,
    help="Do not pass --fail-fast to each encryption task.",
)
@click.option(
    "--registry-file",
    type=click.Path(path_type=Path, dir_okay=False),
    help="Shared SQLite processing registry passed to each array task.",
)
@click.option(
    "--no-registry",
    is_flag=True,
    help="Disable persistent content tracking in generated array tasks.",
)
@click.option(
    "--submit",
    is_flag=True,
    help="Submit the generated sbatch file with sbatch.",
)
@click.pass_context
def encrypt_slurm_cmd(
    ctx: click.Context,
    config_file: Path | None,
    input_dir: Path | None,
    output_dir: Path | None,
    plan_dir: Path | None,
    recipient_pubkey: Path | None,
    crypt4gh_bin: Path | None,
    input_list: Path | None,
    pattern: str,
    task_layout: str,
    items_per_task: int,
    job_name: str,
    partition: str | None,
    account: str | None,
    chdir: Path | None,
    ntasks: int,
    cpus_per_task: int,
    mem: str,
    time_limit: str,
    setup_command: tuple[str, ...],
    no_checksums: bool,
    with_plots: bool,
    force: bool,
    continue_on_error: bool,
    registry_file: Path | None,
    no_registry: bool,
    submit: bool,
) -> None:
    """Generate and optionally submit SLURM array jobs for Crypt4GH encryption."""
    configure_module_logging(ctx, "ega_encrypt_slurm")
    configuration = (
        load_configuration(config_file)
        if config_file is not None
        else ctx.obj["configuration"]
    )
    slurm_conf = configuration.get("ega", {}).get("slurm_encryption", {})
    input_dir = input_dir or _configured_path(
        configuration, "ega.slurm_encryption.input_dir"
    ) or _configured_path(configuration, "ega.encryption.input_dir")
    output_dir = output_dir or _configured_path(
        configuration, "ega.slurm_encryption.output_dir"
    ) or _configured_path(configuration, "ega.encryption.output_dir")
    recipient_pubkey = recipient_pubkey or _configured_path(
        configuration, "ega.slurm_encryption.recipient_pubkey"
    ) or _configured_path(configuration, "ega.encryption.recipient_pubkey")
    crypt4gh_bin = crypt4gh_bin or _configured_path(
        configuration, "ega.slurm_encryption.crypt4gh_bin"
    ) or _configured_path(configuration, "ega.encryption.crypt4gh_bin")
    registry_file = registry_file or _configured_path(
        configuration, "ega.registry_file"
    )
    if no_registry:
        registry_file = None
    if input_dir is None:
        raise click.UsageError(
            "--input-dir is required or must be set in the EGA encryption "
            "configuration."
        )
    if recipient_pubkey is None:
        raise click.UsageError(
            "--recipient-pubkey is required or must be set in the EGA "
            "encryption configuration."
        )
    configured_chdir = slurm_config_value(slurm_conf, "chdir", chdir)
    if isinstance(configured_chdir, str):
        configured_chdir = Path(configured_chdir)
    configured_setup_commands = (
        setup_command
        if setup_command
        else tuple(slurm_conf.get("setup_commands") or ())
    )
    configured_fail_fast = bool(slurm_conf.get("fail_fast", True))
    if continue_on_error:
        configured_fail_fast = False

    config = SlurmEncryptionPlanConfig(
        input_dir=input_dir,
        output_dir=output_dir,
        plan_dir=plan_dir,
        recipient_pubkey=recipient_pubkey,
        crypt4gh_bin=crypt4gh_bin,
        input_list=input_list,
        pattern=slurm_config_value(slurm_conf, "pattern", pattern, "*.fastq.gz"),
        task_layout=slurm_config_value(slurm_conf, "task_layout", task_layout, "sample"),
        items_per_task=int(
            slurm_config_value(slurm_conf, "items_per_task", items_per_task, 1)
        ),
        job_name=slurm_config_value(slurm_conf, "job_name", job_name, "localega_encrypt"),
        partition=slurm_config_value(slurm_conf, "partition", partition, "middle_idx"),
        account=slurm_config_value(slurm_conf, "account", account),
        chdir=configured_chdir,
        ntasks=int(slurm_config_value(slurm_conf, "ntasks", ntasks, 1)),
        cpus_per_task=int(slurm_config_value(slurm_conf, "cpus_per_task", cpus_per_task, 2)),
        mem=slurm_config_value(slurm_conf, "mem", mem, "8G"),
        time_limit=slurm_config_value(slurm_conf, "time_limit", time_limit, "24:00:00"),
        setup_commands=configured_setup_commands,
        no_checksums=no_checksums or bool(slurm_conf.get("no_checksums", False)),
        no_plots=not (with_plots or bool(slurm_conf.get("generate_plots", False))),
        force=force or bool(slurm_conf.get("force", False)),
        fail_fast=configured_fail_fast,
        registry_file=registry_file,
    )
    try:
        result = write_slurm_encryption_plan(config)
        if submit:
            result = submit_slurm_job(result)
    except Exception as exc:  # noqa: BLE001 - CLI boundary converts to clean error
        raise click.ClickException(str(exc)) from exc

    click.echo(f"Plan directory : {result.plan_dir}")
    click.echo(f"Tasks          : {result.task_count}")
    click.echo(f"Files          : {result.file_count}")
    click.echo(f"Total GiB      : {result.total_size_bytes / (1024**3):.3f}")
    click.echo(f"Task plan      : {result.task_plan_file}")
    click.echo(f"File plan      : {result.file_plan_file}")
    click.echo(f"Chunk index    : {result.chunk_index_file}")
    click.echo(f"SBATCH file    : {result.sbatch_file}")
    click.echo(f"Report SBATCH  : {result.report_sbatch_file}")
    click.echo(f"Run helper     : {result.run_file}")
    if submit:
        if result.submitted:
            click.echo(f"Submitted      : {result.submit_stdout}")
        else:
            raise click.ClickException(
                f"sbatch submission failed: {result.submit_stderr or result.submit_stdout}"
            )
    else:
        click.echo(f"Submit with    : bash {result.run_file}")


ega.add_command(encrypt_slurm_cmd, "plan-encryption-slurm")


def main() -> None:
    """Console entry point."""
    print_banner(Console(stderr=True, force_terminal=rich_force_colors()))
    cli()


if __name__ == "__main__":
    main()
