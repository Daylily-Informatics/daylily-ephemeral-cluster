"""CLI entry point for dyec built on cli-core-yo v2."""

from __future__ import annotations

import getpass

import base64
import binascii
import contextlib
import csv
import functools
import hashlib
import inspect
import io
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from time import monotonic as _monotonic
from typing import Any, Callable, List, Mapping, Optional, Union

import click
import typer
import yaml
from cli_core_yo import app as cli_core_app
from cli_core_yo import output
from cli_core_yo.app import _CliCoreRootGroup, create_app
from cli_core_yo.errors import CliCoreYoError
from cli_core_yo.runtime import _reset as _reset_cli_core_runtime
from cli_core_yo.runtime import get_context
from cli_core_yo.spec import (
    BackendDetectSpec,
    BackendValidationSpec,
    CliSpec,
    EnvSpec,
    ExecutionBackendSpec,
    PluginSpec,
    PolicySpec,
    PrereqSpec,
    RuntimeSpec,
    XdgSpec,
)

from daylily_ec import versioning
from daylily_ec._registry_v2 import (
    DAYLILY_EC_RUNTIME_TAG,
    EXEMPT,
    EXEMPT_JSON,
    REQUIRED_JSON,
    REQUIRED_LONG_RUNNING,
    REQUIRED_MUTATING_INTERACTIVE,
    REQUIRED_MUTATING_LONG_RUNNING,
    alphabetize_registry,
    register_group_commands,
    register_root_command,
    required_policy,
)
from daylily_ec.aws.spot_pricing import (
    DEFAULT_GLOBAL_SPOT_MAX_COST,
    DEFAULT_SPOT_COST_LIMIT_PCT,
    DEFAULT_WRITE_SPOT_PRICING_WARN_THRESHOLD,
    MAX_GLOBAL_SPOT_MAX_COST,
    MAX_SPOT_COST_LIMIT_PCT,
    MIN_SPOT_COST_LIMIT_PCT,
    validate_spot_pricing_limits,
)
from daylily_ec.cli_context import (
    CONTEXT_FIELDS,
    clear_local_context,
    context_option,
    load_local_context,
    update_local_context,
)

EXPORT_TRIGGERS = {"none", "on-success", "on-fail", "all"}
BENCHMARK_GENOME_BUILDS = {"hg38", "hg38_broad", "b37"}
DEFAULT_CREATE_REGION_AZ = "us-west-2d"
DEFAULT_CREATE_CLUSTER_TYPE = "intel"
WORKFLOW_BENCHMARK_RECEIPT_SCHEMA = "dyec.workflow.collect_benchmarks.v1"
MAX_COLLECTED_BENCHMARK_BYTES = 4 * 1024 * 1024
MAX_COLLECTED_BENCHMARK_ROWS = 10_000
_IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$")
ANALYSIS_INPUTS_SNAPSHOT_SCHEMA = "dyec.analysis_inputs_snapshot.v1"
MAX_ANALYSIS_INPUTS_SNAPSHOT_BYTES = 4 * 1024 * 1024

logger = logging.getLogger(__name__)


def _format_create_runtime(seconds: float) -> str:
    """Return a compact wall-clock duration for the final create line."""

    total_seconds = max(0, int(seconds))
    hours, remainder = divmod(total_seconds, 3600)
    minutes, remaining_seconds = divmod(remainder, 60)
    if hours:
        return f"{hours}h {minutes}m {remaining_seconds}s"
    if minutes:
        return f"{minutes}m {remaining_seconds}s"
    return f"{remaining_seconds}s"


def _report_create_runtime(callback):
    """Print and INFO-log total create wall time on every callback exit."""

    @functools.wraps(callback)
    def wrapped(*args, **kwargs):
        started_at = _monotonic()
        try:
            return callback(*args, **kwargs)
        finally:
            elapsed_seconds = max(0.0, _monotonic() - started_at)
            message = (
                "Total DYEC create runtime: "
                f"{_format_create_runtime(elapsed_seconds)} ({elapsed_seconds:.1f}s)"
            )
            logger.info(message)
            typer.echo(message)

    return wrapped


def _validate_analysis_launch_options(
    *,
    analysis_id: str,
    executing_entity: str,
    cluster: Optional[str],
    export_destination_s3_uri: Optional[str],
    export_trigger: str,
    delete_on_export_success: bool,
) -> Optional[str]:
    from daylily_ec.analysis_identity import validate_analysis_segment

    try:
        validate_analysis_segment(
            analysis_id,
            field_name="analysis_id",
        )
        validate_analysis_segment(
            executing_entity,
            field_name="executing_entity",
        )
        if export_trigger not in EXPORT_TRIGGERS:
            raise ValueError("export_trigger must be one of: " + ", ".join(sorted(EXPORT_TRIGGERS)))
        if export_destination_s3_uri or export_trigger != "none" or delete_on_export_success:
            raise ValueError(
                "workflow launch does not embed export in the DayOA controller; after a "
                "successful controller exit, run the catalog DYEC export visit and DRA commands"
            )
        return None
    except (RuntimeError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from exc


def _resolve_executing_entity_option(
    *,
    executing_entity: Optional[str],
    cluster: Optional[str],
) -> str:
    from daylily_ec.analysis_identity import validate_analysis_segment

    candidate = (executing_entity or "").strip() or (cluster or "").strip()
    if not candidate:
        raise typer.BadParameter("--executing-entity is required when --cluster is omitted")
    try:
        return validate_analysis_segment(candidate, field_name="executing_entity")
    except (RuntimeError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from exc


def _resolve_cost_center_option(cost_center: Optional[str]) -> Optional[str]:
    """Validate an explicit Slurm cost-center value without inferring one."""

    if cost_center is None:
        return None
    try:
        from daylily_ec.aws.cost_centers import CostCenterError, validate_cost_center_name

        return validate_cost_center_name(cost_center)
    except CostCenterError as exc:
        raise typer.BadParameter(str(exc), param_hint="--cost-center") from exc


def _resolve_cli_cost_context(
    *,
    cluster: Optional[str],
    cluster_budget_name: Optional[str],
    project: Optional[str],
    cost_center: Optional[str],
):
    """Resolve canonical controller cost identities and warn on the one legacy flag."""

    from daylily_ec.aws.cost_centers import CostCenterError
    from daylily_ec.cost_context import resolve_cost_context

    try:
        context = resolve_cost_context(
            cluster=cluster,
            cluster_budget_name=cluster_budget_name,
            legacy_project=project,
            cost_center=cost_center,
        )
    except (CostCenterError, ValueError) as exc:
        raise typer.BadParameter(str(exc), param_hint="--cluster-budget-name") from exc
    if context.legacy_project_used:
        click.echo(
            "Deprecated: --project is an alias for --cluster-budget-name; "
            "use the canonical option.",
            err=True,
        )
    return context


def _dayec_info_hook() -> list[tuple[str, str]]:
    from daylily_ec.repositories import load_repository_catalog

    catalog = load_repository_catalog()
    dayoa = catalog.repositories["daylily-omics-analysis"]
    return [
        ("Pinned DayOA Version", dayoa.default_ref),
        ("Project Root", str(Path(__file__).resolve().parents[1])),
    ]


def _install_dayec_version_provider() -> None:
    original_get_dist_version = cli_core_app._get_dist_version

    def _get_dist_version(dist_name: str) -> str:
        if dist_name == versioning.DIST_NAME:
            return versioning.get_version()
        return original_get_dist_version(dist_name)

    cli_core_app._get_dist_version = _get_dist_version


_install_dayec_version_provider()


def _show_dayec_version(value: bool) -> bool:
    if value:
        typer.echo(f"Daylily Ephemeral Cluster {versioning.get_version()}")
        raise typer.Exit()
    return value


def _show_dayec_verbose(value: bool) -> bool:
    """Emit project-local DYEC invocation details before the subcommand."""

    if not value:
        return value
    context = load_local_context()
    project_path = Path(__file__).resolve().parents[1]
    executable = Path(sys.argv[0]).resolve()
    click.echo("DYEC verbose:", err=True)
    click.echo(f"  PWD: {Path.cwd()}", err=True)
    click.echo(f"  Project path: {project_path}", err=True)
    click.echo(f"  Executable: {executable}", err=True)
    click.echo(f"  Version: {versioning.get_version()}", err=True)
    click.echo(
        f"  Local context: {context.path} ({'present' if context.present else 'absent'})",
        err=True,
    )
    for field in CONTEXT_FIELDS:
        click.echo(f"  {field}: {context.value(field) or 'unset'}", err=True)
    return value


def _set_billing_read_policy(ctx: typer.Context, value: Optional[str]) -> Optional[str]:
    if value is not None:
        from daylily_ec.aws.billing_read_guard import BillingReadPolicy, POLICY_ENV
        BillingReadPolicy.load(value)
        previous = os.environ.get(POLICY_ENV)
        os.environ[POLICY_ENV] = value
        def restore_policy():
            if previous is None:
                os.environ.pop(POLICY_ENV, None)
            else:
                os.environ[POLICY_ENV] = previous
        ctx.call_on_close(restore_policy)
    return value


def billing_cache_initialize(policy: Path = typer.Option(..., "--policy")) -> None:
    """Explicitly initialize new shared billing state; never reset existing state."""
    from daylily_ec.aws.billing_read_guard import BillingReadGuard, BillingReadPolicy
    guard = BillingReadGuard(BillingReadPolicy.load(policy))
    guard.initialize()
    payload = guard.status()
    _emit_payload(payload, json.dumps(payload, indent=2))


def billing_cache_status(policy: Path = typer.Option(..., "--policy")) -> None:
    """Read shared request usage without making an AWS request."""
    from daylily_ec.aws.billing_read_guard import BillingReadGuard, BillingReadPolicy
    payload = BillingReadGuard(BillingReadPolicy.load(policy)).status()
    _emit_payload(payload, json.dumps(payload, indent=2))


def _install_dayec_version_option(target_app: typer.Typer) -> None:
    root_callback = target_app.registered_callback.callback
    if root_callback is None:
        raise RuntimeError("DYEC root callback is not registered")

    signature = inspect.signature(root_callback)
    version_parameter = inspect.Parameter(
        "version",
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        annotation=bool,
        default=typer.Option(
            False,
            "--version",
            help="Show version and exit.",
            is_eager=True,
            callback=_show_dayec_version,
        ),
    )
    verbose_parameter = inspect.Parameter(
        "verbose",
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        annotation=bool,
        default=typer.Option(
            False,
            "--verbose",
            "-v",
            help="Print DYEC project-local context before running the subcommand.",
            is_eager=True,
            callback=_show_dayec_verbose,
        ),
    )
    billing_parameter = inspect.Parameter(
        "billing_read_policy", inspect.Parameter.POSITIONAL_OR_KEYWORD,
        annotation=Optional[str], default=typer.Option(
            None, "--billing-read-policy", is_eager=True,
            help="Explicit persistent Cost Explorer cache and shared paid-call policy.",
            callback=_set_billing_read_policy,
        ),
    )
    strict_parameter = inspect.Parameter(
        "dyec_strict", inspect.Parameter.POSITIONAL_OR_KEYWORD,
        annotation=bool, default=typer.Option(
            False, "--dyec-strict", is_eager=True,
            envvar="DYEC_STRICT_VERSION_CHECKS",
            help="Fail on DYEC version mismatches instead of warning and continuing.",
            callback=_set_dyec_strict,
        ),
    )
    root_callback.__signature__ = signature.replace(parameters=[
        *signature.parameters.values(), version_parameter, verbose_parameter, billing_parameter, strict_parameter,
    ])


def _set_dyec_strict(value: bool) -> None:
    from daylily_ec.version_policy import set_strict_version_checks
    set_strict_version_checks(value)


spec = CliSpec(
    prog_name="dyec",
    app_display_name="Daylily Ephemeral Cluster",
    dist_name="daylily-ephemeral-cluster",
    root_help=(
        "Create and manage ephemeral AWS ParallelCluster environments for bioinformatics workloads."
    ),
    xdg=XdgSpec(app_dir_name="daylily"),
    policy=PolicySpec(),
    env=EnvSpec(
        active_env_var="DAYLILY_EC_ACTIVE",
        project_root_env_var="DAYLILY_EC_REPO_ROOT",
        activate_script_name="source ./activate",
        deactivate_script_name="conda deactivate",
        preferred_backend="day-ec-conda",
    ),
    runtime=RuntimeSpec(
        supported_backends=[
            ExecutionBackendSpec(
                name="day-ec-conda",
                kind="conda",
                entry_guidance="source ./activate",
                detect=BackendDetectSpec(env_vars=("CONDA_PREFIX",)),
                validation=BackendValidationSpec(env_vars=("CONDA_PREFIX",)),
            )
        ],
        default_backend="day-ec-conda",
        guard_mode="advisory",
        prereqs=[
            PrereqSpec(
                key="day-ec-conda-active-env",
                kind="env_var",
                value="CONDA_DEFAULT_ENV",
                help="Activate DAY-EC with source ./activate.",
                severity="warn",
                applies_to_backends={"day-ec-conda"},
                tags={DAYLILY_EC_RUNTIME_TAG},
                success_message="DAY-EC conda environment is active.",
                failure_message=(
                    "DAY-EC conda environment is not active. "
                    "Continuing anyway; the supported path is `source ./activate`."
                ),
            ),
            PrereqSpec(
                key="day-ec-conda-env-name",
                kind="command_probe",
                value=(
                    sys.executable,
                    "-c",
                    "import os, sys; sys.exit(0 if os.environ.get('CONDA_DEFAULT_ENV', '').strip() == 'DAY-EC' else 1)",
                ),
                help="Use the DAY-EC conda environment from source ./activate.",
                severity="warn",
                applies_to_backends={"day-ec-conda"},
                tags={DAYLILY_EC_RUNTIME_TAG},
                success_message="DAY-EC conda environment name is valid.",
                failure_message=(
                    "Active conda environment is not DAY-EC. "
                    "Continuing anyway; the supported path is `source ./activate`."
                ),
            ),
        ],
    ),
    plugins=PluginSpec(explicit=["daylily_ec.cli.register"]),
    info_hooks=[_dayec_info_hook],
)


def _json_mode() -> bool:
    try:
        return bool(get_context().json_mode)
    except Exception:
        return False


def _emit_payload(payload: dict[str, object], text: str) -> None:
    from daylily_ec.version_policy import version_warnings
    warnings = version_warnings()
    if warnings:
        payload = {**payload, "dyec_version_warnings": warnings}
    if _json_mode():
        output.emit_json(payload)
        return
    output.print_text(text)


def _dayec_env_warning_message() -> str | None:
    active_env = os.environ.get("CONDA_DEFAULT_ENV", "").strip()
    conda_prefix = os.environ.get("CONDA_PREFIX", "").strip()
    if active_env == "DAY-EC":
        return None
    if active_env:
        return (
            f"Active conda environment is '{active_env}', not DAY-EC. "
            "Continuing anyway; the supported path is `source ./activate`."
        )
    if conda_prefix:
        return (
            "A conda environment is active but CONDA_DEFAULT_ENV is not DAY-EC. "
            "Continuing anyway; the supported path is `source ./activate`."
        )
    return (
        "DAY-EC conda environment is not active. "
        "Continuing anyway; the supported path is `source ./activate`."
    )


def _warn_if_dayec_env_inactive() -> None:
    if _json_mode():
        return
    message = _dayec_env_warning_message()
    if message:
        output.warning(message)


def _resolved_aws_profile(profile: Optional[str]) -> str:
    from daylily_ec.scripts.common import CommandError

    resolved_profile = profile or os.environ.get("AWS_PROFILE", "")
    if not resolved_profile:
        raise CommandError("AWS profile is required. Set AWS_PROFILE or use --profile.")
    return resolved_profile


def _aws_env(*, profile: Optional[str], region: Optional[str] = None) -> dict[str, str]:
    env = dict(os.environ)
    if profile:
        env["AWS_PROFILE"] = profile
    if region:
        env["AWS_REGION"] = region
        env.setdefault("AWS_DEFAULT_REGION", region)
    return env


def _command_failure_detail(proc: subprocess.CompletedProcess[str]) -> str:
    stdout = proc.stdout.strip()
    stderr = proc.stderr.strip()
    details: list[str] = []
    if stdout:
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError:
            details.append(stdout)
        else:
            if isinstance(payload, dict) and payload.get("message"):
                details.append(str(payload["message"]))
            else:
                details.append(stdout)
    if stderr:
        details.append(stderr)
    return "\n".join(details) or "unknown error"


def _run_pcluster_json(
    command: list[str],
    *,
    profile: str,
    region: str,
) -> dict[str, Any]:
    from daylily_ec.scripts.common import CommandError

    try:
        proc = subprocess.run(
            command,
            capture_output=True,
            text=True,
            env=_aws_env(profile=profile, region=region),
        )
    except FileNotFoundError as exc:
        raise CommandError("pcluster CLI not found on PATH.") from exc

    if proc.returncode != 0:
        raise CommandError(f"pcluster command failed: {_command_failure_detail(proc)}")

    try:
        payload = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise CommandError("Failed to parse pcluster JSON output.") from exc
    if not isinstance(payload, dict):
        raise CommandError("pcluster returned non-object JSON.")
    return payload


def agent_guidance() -> None:
    """Print operational guidance for agents using DYEC and DayOA safely."""

    guidance = {
        "summary": "Use DYEC as the supported control plane; do not bypass it with raw Snakemake.",
        "local_setup": [
            "cd <dyec-checkout>",
            "source ./activate",
            "dyec --help",
        ],
        "headnode_access": [
            "dyec headnode connect --profile <profile> --region <region> --cluster <cluster>",
            "Use the interactive ubuntu bash login shell.",
            "For DayOA controllers, use a named one-pane tmux session.",
        ],
        "dayoa_controller_contract": [
            "Inside tmux, run setup as separate commands: source dyoainit; dy-a <profile> <genome>; dy-r <targets> <flags>.",
            "Never invoke raw snakemake for DayOA workflow execution.",
            "Use explicit DayOA tags for new clones: day-clone -t <tag> -d <analysis-id>.",
            "For direct workflow launch, --dry-run adds -n to the effective command even with --dy-command; remove only --dry-run for live and retain any --rerun-triggers selection.",
            "A successful dry controller validates the live command in the same analysis ID/root/checkout, staged inputs, and runtime config; remove only -n from the effective dy-r command for live.",
            "The -dry and -live labels may name controller sessions, never separate analysis directories. A changed command, pin, inputs, or config requires a deliberate new analysis and dry run.",
        ],
        "analysis_root_safety": [
            "Record visits before reading or touching /fsx/analysis_results/**.",
            "Acquire an analysis write lock before workflow writes, deletes, unlocks, or restarts.",
            "Never take over another owner silently; use the token takeover flow and require explicit approval.",
        ],
        "slurm_submission_contract": [
            "DYEC clusters use CPU-only Slurm placement; explicit memory scheduling is disabled.",
            "Never pass --mem, --mem-per-cpu, --mem-per-gpu, --mem-per-tres, or API memory fields; the wrapper and server-side policy reject them.",
            "Select capacity with the exact partition, optional compute-resource constraint, and CPU/thread count; mem192nvme-style names are resource labels, not memory requests.",
        ],
        "headnode_file_transfer": [
            "Upload: dyec headnode upload [-r] <local> <remote> --staging-s3-uri s3://bucket/prefix --profile <profile> --region <region> --cluster <cluster>",
            "Download: dyec headnode download [-r] <remote> <local> --staging-s3-uri s3://bucket/prefix --profile <profile> --region <region> --cluster <cluster>",
            "The S3 relay prefix is retained and printed for audit; DYEC never deletes S3 objects.",
        ],
        "runtime_cache_export_contract": [
            "Never copy Conda, container, Apptainer, Singularity, or Nextflow cache trees with aws s3 cp, aws s3 sync, aws s3 mv, or SDK object-copy loops.",
            "--no-follow-symlinks is not a cache-preserving alternative: it omits links instead of preserving their type and target.",
            "Use dyec runtime-cache export; it stages complete real entries with cp -a in a fresh /fsx/analysis_results/<executing-entity>/<cache-export-id>/ root and exports only through FSx DRA attach/export/detach.",
            "An existing root, active cache builder, incomplete entry, non-empty or overlapping S3 destination, or unavailable DRA must fail closed; there is no S3 CLI fallback.",
        ],
        "sequencing_inputs": [
            "New clusters use a ParallelCluster-owned import-only DRA at /fsx/sequencing_run_data/; set --sequencing-data-s3-uri or sequencing_data_s3_uri in the create configuration.",
            "Preserve the complete configured-prefix-relative key in capsules. The startup root needs no per-run MOUNT_ID; explicit ad hoc mounts still require their identity.",
            "Metadata availability does not hydrate contents or prove run completion. Verify completion and process exact manifest paths without whole-root scans.",
            "Head and compute nodes enforce read-only input access. Never write or export inputs; write results beneath /fsx/analysis_results/.",
            "After the last consumer, dyec mounts release-cache PATH explicitly evicts cached contents of all regular file types through the verified privileged view. Accepted requests are not measured reclaimed bytes.",
        ],
        "controller_stop": [
            "workflow stop sends Ctrl-C and waits up to 90 seconds for its exact native terminal attempt receipt; Bash names are insufficient. Timeout preserves tmux; --force-kill-session is an explicit kill.",
            "headnode dayoa-controller-action stop/restart send SIGSTOP/SIGCONT to the confirmed PID; they suspend/resume rather than terminate/relaunch.",
            "workflow stop requires exact root/current caller lock ownership and checks tmux/job root identity before mutation. Legacy headnode Slurm actions still require an external owning-shell guard.",
            "Lock release retains caller identity; it cannot impersonate a UUID-qualified controller owner. Use approved supported takeover for another owner's lock.",
        ],
        "monitoring": [
            "Start with dyec analysis status full --analysis-root <root> --tail-lines <n> when available.",
            "Use squeue -o '%i  %P  %C  %t  %N  %c  %T  %m  %M  %D  %j' for Slurm queue truth.",
            "Queue emptiness is not success; terminal artifacts and controller rc matter.",
        ],
    }
    if _json_mode():
        output.emit_json(guidance)
        return

    output.print_text("DYEC agent guidance")
    output.print_text("===================")
    output.print_text(str(guidance["summary"]))
    for title, values in guidance.items():
        if title == "summary":
            continue
        output.print_text("")
        output.print_text(title.replace("_", " ").title())
        for item in values:
            output.print_text(f"- {item}")


def _cluster_row_from_details(name: str, details: dict[str, Any]) -> dict[str, Any]:
    head_node = details.get("headNode") if isinstance(details.get("headNode"), dict) else {}
    scheduler = details.get("scheduler") if isinstance(details.get("scheduler"), dict) else {}

    def bounded(value: Any, *, maximum: int = 256) -> str | None:
        text = str(value or "").strip()
        if not text or len(text) > maximum or any(char in text for char in "\r\n\x00"):
            return None
        return text

    safe_tags: list[dict[str, str]] = []
    raw_tags = details.get("tags")
    if isinstance(raw_tags, list):
        for raw_tag in raw_tags[:64]:
            if not isinstance(raw_tag, dict):
                continue
            key = bounded(raw_tag.get("key") or raw_tag.get("Key"), maximum=128)
            value = bounded(raw_tag.get("value") or raw_tag.get("Value"))
            if key is None or value is None:
                continue
            if any(token in key.lower() for token in ("secret", "token", "password", "credential")):
                continue
            safe_tags.append({"key": key, "value": value})
    safe_details = {
        "clusterName": name,
        "clusterStatus": bounded(details.get("clusterStatus")) or "UNKNOWN",
        "computeFleetStatus": bounded(details.get("computeFleetStatus")) or "UNKNOWN",
        "creationTime": bounded(details.get("creationTime")),
        "lastUpdatedTime": bounded(details.get("lastUpdatedTime")),
        "version": bounded(details.get("version")),
        "availabilityZone": bounded(details.get("availabilityZone")),
        "scheduler": {"type": bounded(scheduler.get("type")) or "slurm"},
        "tags": sorted(safe_tags, key=lambda item: (item["key"], item["value"])),
        "headNode": {
            "instanceType": bounded(head_node.get("instanceType")),
            "publicIpAddress": bounded(head_node.get("publicIpAddress")),
            "privateIpAddress": bounded(head_node.get("privateIpAddress")),
            "state": bounded(head_node.get("state")) or "unknown",
            "instanceId": bounded(head_node.get("instanceId")),
            "availabilityZone": bounded(head_node.get("availabilityZone")),
            "launchTime": bounded(head_node.get("launchTime")),
        },
    }
    return {
        "name": name,
        "status": safe_details["clusterStatus"],
        "created_at": safe_details["creationTime"] or "N/A",
        "updated_at": safe_details["lastUpdatedTime"] or "N/A",
        "headnode_launched_at": safe_details["headNode"]["launchTime"] or "N/A",
        "ip": safe_details["headNode"]["publicIpAddress"] or "N/A",
        "instance_id": safe_details["headNode"]["instanceId"] or "",
        "details": safe_details,
    }


def _cluster_headnode_config_status(
    row: dict[str, Any],
    *,
    profile: str,
    region: str,
) -> None:
    instance_id = str(row.get("instance_id") or "").strip()
    if not instance_id:
        row["headnode_configured"] = None
        row["headnode_configured_text"] = "N/A"
        row["headnode_config_error"] = "headnode instance id is unavailable"
        return

    from daylily_ec.aws.ssm import SsmCommandFailedError, SsmError, run_shell

    script = "\n".join(
        [
            "set -euo pipefail",
            'case "$(whoami)" in ubuntu|ec2-user) ;; *) exit 1 ;; esac',
            'test "${CONDA_DEFAULT_ENV:-}" = "DAY-EC"',
            "command -v dyec >/dev/null",
            "command -v day-clone >/dev/null",
            "day-clone --list >/dev/null",
        ]
    )
    try:
        run_shell(
            instance_id,
            region,
            script,
            profile=profile,
            as_user="auto",
            timeout=60,
            comment=f"Check headnode configuration for {row['name']}",
        )
    except SsmCommandFailedError:
        row["headnode_configured"] = False
        row["headnode_configured_text"] = "NO"
        row["headnode_config_error"] = "headnode readiness command failed"
        return
    except (SsmError, TimeoutError, RuntimeError):
        row["headnode_configured"] = False
        row["headnode_configured_text"] = "NO"
        row["headnode_config_error"] = "headnode readiness is unavailable"
        return

    row["headnode_configured"] = True
    row["headnode_configured_text"] = "YES"
    row["headnode_config_error"] = ""


def _cluster_activity_status(
    row: dict[str, Any], *, profile: str, region: str,
) -> None:
    """Collect live controller and cluster-wide queue counts via one SSM visit."""

    from daylily_ec.aws.ssm import run_shell
    from daylily_ec.headnode_control import (
        build_controller_inventory_script,
        parse_controller_inventory_output,
    )
    from daylily_ec.scripts.common import CommandError
    from daylily_ec.workflow.compute_fleet import (
        build_cluster_queue_probe_script,
        parse_cluster_queue_probe_output,
    )

    instance_id = row.get("instance_id")
    if not instance_id:
        raise CommandError(f"Cannot inspect activity for cluster '{row['name']}': no headnode instance ID.")
    try:
        # Limit detail rows, not the complete live-process counts. The separate
        # queue probe includes all users, unlike the controller inventory queue.
        result = run_shell(
            instance_id,
            region,
            build_controller_inventory_script(
                max_controllers=1, max_tmux_panes=1, max_slurm_jobs=1,
            ) + "\n" + build_cluster_queue_probe_script(),
            profile=profile,
            as_user="ubuntu",
            timeout=120,
            comment=f"Inspect cluster-list activity for {row['name']}",
        )
        controllers = parse_controller_inventory_output(result.stdout)
        queue = parse_cluster_queue_probe_output(result.stdout)
        if not controllers["ok"] or not controllers["controller_count_authoritative"]:
            raise CommandError("Live controller count is unavailable or incomplete.")
        if not queue["ok"]:
            raise CommandError("Cluster-wide Slurm job count is unavailable.")
    except Exception as exc:  # noqa: BLE001 - preserve cluster context on observation failures
        raise CommandError(
            f"Could not inspect activity for cluster '{row['name']}': {exc}"
        ) from exc

    row["slurm_job_count"] = queue["job_count"]
    row["controller_count"] = controllers["controller_count"]
    row["controllers_running"] = controllers["controller_count"] > 0
    row["controllers_observed_at"] = controllers["observed_at"]
    row["slurm_observed_at"] = queue["observed_at"]


def _cluster_rows_from_list(
    payload: dict[str, Any],
    *,
    profile: str,
    region: str,
    details: bool,
    verbose: bool,
) -> list[dict[str, Any]]:
    clusters = payload.get("clusters", [])
    if not isinstance(clusters, list):
        return []

    rows: list[dict[str, Any]] = []
    for item in clusters:
        if not isinstance(item, dict):
            continue
        name = str(item.get("clusterName") or "")
        if not name:
            continue
        row = _cluster_row_from_details(
            name,
            _describe_cluster_payload(profile=profile, region=region, cluster=name),
        )
        row["region"] = region
        if verbose or details:
            _cluster_headnode_config_status(row, profile=profile, region=region)
            _cluster_activity_status(row, profile=profile, region=region)
        else:
            row = {
                "name": row["name"],
                "region": row["region"],
                "ip": row["ip"],
            }
        if verbose and not details:
            row.pop("details", None)
        rows.append(row)
    return rows


def _summarize_squeue_jobs(
    *,
    instance_id: str,
    cluster: str,
    profile: str,
    region: str,
    remote_user: str,
) -> dict[str, Any]:
    """Return a compact, machine-readable Slurm state count for one headnode."""

    from daylily_ec.aws.ssm import (
        SsmCommandFailedError,
        SsmError,
        run_shell,
        wait_for_ssm_online,
    )
    from daylily_ec.scripts.common import CommandError

    begin_marker = "__DYEC_CLUSTER_JOBS_BEGIN__"
    end_marker = "__DYEC_CLUSTER_JOBS_END__"
    try:
        wait_for_ssm_online(
            instance_id,
            region,
            profile=profile,
            timeout=120,
        )
        result = run_shell(
            instance_id,
            region,
            "\n".join(
                [
                    "set -euo pipefail",
                    "printf '%s\\n' " + shlex.quote(begin_marker),
                    "squeue --noheader -o " + shlex.quote("%i|%t"),
                    "printf '%s\\n' " + shlex.quote(end_marker),
                ]
            ),
            profile=profile,
            as_user=remote_user,
            timeout=120,
            comment=f"Summarize Slurm jobs for {cluster}",
        )
    except SsmCommandFailedError as exc:
        detail = exc.result.stderr.strip() or exc.result.stdout.strip() or str(exc)
        raise CommandError(
            f"Could not inspect Slurm jobs for cluster '{cluster}': {detail}"
        ) from exc
    except (SsmError, TimeoutError) as exc:
        raise CommandError(f"Could not inspect Slurm jobs for cluster '{cluster}': {exc}") from exc

    states: dict[str, int] = {}
    seen_begin = False
    seen_end = False
    for raw_line in result.stdout.splitlines():
        line = raw_line.strip()
        if line == begin_marker:
            if seen_begin or seen_end:
                raise CommandError(
                    f"Unexpected duplicate squeue summary marker for cluster '{cluster}'."
                )
            seen_begin = True
            continue
        if line == end_marker:
            if not seen_begin or seen_end:
                raise CommandError(
                    f"Unexpected squeue summary marker order for cluster '{cluster}'."
                )
            seen_end = True
            continue
        if not seen_begin or seen_end:
            continue
        if not line:
            continue
        fields = line.split("|", maxsplit=1)
        if len(fields) != 2 or not fields[0].strip() or not fields[1].strip():
            raise CommandError(
                f"Unexpected squeue summary output for cluster '{cluster}': {raw_line!r}"
            )
        state = fields[1].strip()
        states[state] = states.get(state, 0) + 1

    if not seen_begin or not seen_end:
        raise CommandError(f"Missing squeue summary markers for cluster '{cluster}'.")

    total = sum(states.values())
    running = states.get("R", 0)
    pending = states.get("PD", 0)
    return {
        "job_query_status": "SUCCESS",
        "total_jobs": total,
        "running_jobs": running,
        "pending_jobs": pending,
        "other_jobs": total - running - pending,
        "jobs_by_state": dict(sorted(states.items())),
    }


def _emit_cluster_jobs_table(regions: list[str], rows: list[dict[str, Any]]) -> None:
    region_label = ", ".join(regions)
    if not rows:
        output.print_text(f"No clusters found in {region_label}.")
        return

    output.heading("Cluster job snapshot in %s" % region_label)
    header = "%-30s %-15s %-20s %-16s %-7s %-9s %-9s %-7s" % (
        "CLUSTER_NAME",
        "REGION",
        "STATUS",
        "JOB_QUERY",
        "TOTAL",
        "RUNNING",
        "PENDING",
        "OTHER",
    )
    sep = "%s %s %s %s %s %s %s %s" % (
        "─" * 30,
        "─" * 15,
        "─" * 20,
        "─" * 16,
        "─" * 7,
        "─" * 9,
        "─" * 9,
        "─" * 7,
    )
    output.print_text(header)
    output.print_text(sep)
    for row in rows:
        values = [
            row["total_jobs"],
            row["running_jobs"],
            row["pending_jobs"],
            row["other_jobs"],
        ]
        text_values = ["N/A" if value is None else str(value) for value in values]
        output.print_text(
            "%-30s %-15s %-20s %-16s %-7s %-9s %-9s %-7s"
            % (
                row["name"],
                row["region"],
                row["status"],
                row["job_query_status"],
                *text_values,
            )
        )


def cluster_jobs(
    regions: Optional[List[str]] = context_option(
        "aws_region",
        None,
        "--region",
        help="AWS region to query. Repeat --region once per requested region.",
        required=True,
    ),
    profile: Optional[str] = typer.Option(
        None,
        "--profile",
        help="AWS CLI profile. Defaults to AWS_PROFILE env var.",
    ),
    remote_user: str = typer.Option(
        "auto",
        "--remote-user",
        help="Remote login user for read-only SSM job queries: auto, ubuntu, or ec2-user.",
    ),
) -> None:
    """Summarize Slurm job counts for every ready cluster in the given regions."""

    from daylily_ec.scripts.common import CommandError

    _warn_if_dayec_env_inactive()
    try:
        resolved_profile = _resolved_aws_profile(profile)
        requested_regions = _normalize_cluster_list_regions(regions)
        rows: list[dict[str, Any]] = []
        ready_rows: list[tuple[dict[str, Any], str, str]] = []
        for region in requested_regions:
            payload = _run_pcluster_json(
                ["pcluster", "list-clusters", "--region", region],
                profile=resolved_profile,
                region=region,
            )
            clusters = payload.get("clusters", [])
            if not isinstance(clusters, list):
                raise CommandError("pcluster list-clusters returned a non-list clusters value.")
            for item in clusters:
                if not isinstance(item, dict):
                    raise CommandError(
                        "pcluster list-clusters returned a non-object cluster entry."
                    )
                name = str(item.get("clusterName") or "").strip()
                if not name:
                    raise CommandError(
                        "pcluster list-clusters returned a cluster entry without clusterName."
                    )
                details = _describe_cluster_payload(
                    profile=resolved_profile,
                    region=region,
                    cluster=name,
                )
                base_row = _cluster_row_from_details(name, details)
                status = str(base_row["status"])
                row: dict[str, Any] = {
                    "name": name,
                    "region": region,
                    "status": status,
                    "instance_id": base_row["instance_id"] or None,
                }
                if status not in {"CREATE_COMPLETE", "UPDATE_COMPLETE"}:
                    row.update(
                        {
                            "job_query_status": "CLUSTER_NOT_READY",
                            "total_jobs": None,
                            "running_jobs": None,
                            "pending_jobs": None,
                            "other_jobs": None,
                            "jobs_by_state": {},
                        }
                    )
                else:
                    instance_id = str(base_row["instance_id"] or "").strip()
                    if not instance_id:
                        raise CommandError(
                            f"Cluster '{name}' is {status} but has no headnode instance id."
                        )
                    ready_rows.append((row, instance_id, region))
                rows.append(row)
        with ThreadPoolExecutor(max_workers=len(ready_rows) or 1) as executor:
            futures = [
                (
                    row,
                    executor.submit(
                        _summarize_squeue_jobs,
                        instance_id=instance_id,
                        cluster=str(row["name"]),
                        profile=resolved_profile,
                        region=region,
                        remote_user=remote_user,
                    ),
                )
                for row, instance_id, region in ready_rows
            ]
            for row, future in futures:
                row.update(future.result())
    except CommandError as exc:
        _exit_headnode_error(exc)

    result = {
        "schema_version": "dyec.cluster.list.v1",
        "ok": True,
        "dyec_version": versioning.get_version(),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "profile": resolved_profile,
        "regions": requested_regions,
        "clusters": rows,
    }
    if _json_mode():
        output.emit_json(result)
        return
    _emit_cluster_jobs_table(requested_regions, rows)


def _monitor_clusters_in_region(*, profile: str, region: str, requested: Optional[List[str]]) -> list[str]:
    from daylily_ec.scripts.common import CommandError

    payload = _run_pcluster_json(
        ["pcluster", "list-clusters", "--region", region], profile=profile, region=region
    )
    discovered = sorted(
        {
            str(item.get("clusterName") or "").strip()
            for item in payload.get("clusters", [])
            if isinstance(item, dict) and str(item.get("clusterName") or "").strip()
        }
    )
    if requested:
        requested_names = [name.strip() for name in requested if name and name.strip()]
        if not requested_names:
            raise CommandError("--clusters must contain at least one cluster name")
        return list(dict.fromkeys(requested_names))
    if not sys.stdin.isatty():
        raise CommandError("--clusters is required when standard input is not interactive")
    typer.echo("Clusters available in %s:" % region)
    for name in discovered:
        typer.echo("- " + name)
    if not typer.confirm("Monitor all listed clusters?", default=False):
        raise CommandError("No clusters selected")
    return discovered


def _monitor_headnode_payload(*, profile: str, region: str, cluster: str) -> dict[str, Any]:
    from daylily_ec.headnode_observability import (
        build_fsx_usage_script,
        build_system_info_script,
        parse_fsx_usage_output,
        parse_system_info_output,
    )

    system = _run_headnode_semantic_script(
        profile=profile, region=region, cluster=cluster,
        script=build_system_info_script(), parser=parse_system_info_output,
        comment="DYEC multi-cluster monitor headnode", timeout=120,
    )
    fsx = _run_headnode_semantic_script(
        profile=profile, region=region, cluster=cluster,
        script=build_fsx_usage_script(), parser=parse_fsx_usage_output,
        comment="DYEC multi-cluster monitor FSx", timeout=120,
    )
    return {
        "summary": {
            "hostname": system["host"]["hostname"], "uptime_seconds": system["host"]["uptime_seconds"],
            "cpu_count": system["host"]["cpu_count"], "dyec_version": system["host"]["dyec_version"],
            "day_clone_available": system["host"]["day_clone_available"],
            "fsx_use_percent": fsx["filesystem"]["use_percent"],
        },
        "system": system, "fsx": fsx,
    }


def _monitor_controller_payload(*, profile: str, region: str, cluster: str, activity: str, start, end) -> dict[str, Any]:
    from daylily_ec.cluster_monitor import build_au_inventory_script, parse_au_inventory
    from daylily_ec.headnode_control import (
        build_controller_inventory_script,
        parse_controller_inventory_output,
    )

    inventory = _run_headnode_semantic_script(
        profile=profile, region=region, cluster=cluster,
        script=lambda remote_user: build_controller_inventory_script(remote_user=remote_user),
        parser=parse_controller_inventory_output,
        comment="DYEC multi-cluster monitor controllers", timeout=180,
    )
    active_roots = [item.get("analysis_root") for item in inventory.get("controllers", []) if isinstance(item, dict)]
    au = _run_headnode_semantic_script(
        profile=profile, region=region, cluster=cluster,
        script=build_au_inventory_script(active_roots=active_roots, activity=activity, start=start, end=end),
        parser=parse_au_inventory, comment="DYEC multi-cluster monitor controller receipts", timeout=180,
    )
    roots = sorted({row["analysis_root"] for row in au["rows"]})
    return {
        "summary": {
            "live_controller_count": inventory["controller_count"],
            "receipted_live_controller_count": inventory["receipted_live_controller_count"],
            "slurm_state_counts": inventory["slurm_state_counts"],
            "matching_analysis_roots": len(roots),
        },
        "inventory": inventory, "matching_analysis_roots": roots, "au_receipt": au,
    }


def _monitor_jobs_payload(
    *,
    profile: str,
    region: str,
    cluster: str,
    activity: str,
    start,
    end,
) -> dict[str, Any]:
    from daylily_ec.cluster_monitor import (
        build_jobs_inventory_script,
        parse_jobs_inventory,
        summarize_states,
    )

    payload = _run_headnode_semantic_script(
        profile=profile, region=region, cluster=cluster,
        script=build_jobs_inventory_script(activity=activity, start=start, end=end),
        parser=parse_jobs_inventory, comment="DYEC multi-cluster monitor jobs", timeout=180,
    )
    payload["summary"] = {
        "job_count": len(payload["jobs"]),
        "jobs_by_state": summarize_states(payload["jobs"]),
        "node_states": summarize_states(payload["nodes"]),
        "accounting_available": payload["accounting_available"],
    }
    return payload


def _monitor_au_payload(*, profile: str, region: str, cluster: str, activity: str, start, end) -> dict[str, Any]:
    from daylily_ec.cluster_monitor import build_au_inventory_script, parse_au_inventory
    from daylily_ec.headnode_control import (
        build_controller_inventory_script,
        parse_controller_inventory_output,
    )

    inventory = _run_headnode_semantic_script(
        profile=profile, region=region, cluster=cluster,
        script=lambda remote_user: build_controller_inventory_script(remote_user=remote_user),
        parser=parse_controller_inventory_output,
        comment="DYEC multi-cluster monitor AU controllers", timeout=180,
    )
    active_roots = [item.get("analysis_root") for item in inventory.get("controllers", []) if isinstance(item, dict)]
    payload = _run_headnode_semantic_script(
        profile=profile, region=region, cluster=cluster,
        script=build_au_inventory_script(active_roots=active_roots, activity=activity, start=start, end=end),
        parser=parse_au_inventory, comment="DYEC multi-cluster monitor AU inventory", timeout=180,
    )
    payload["summary"] = {
        "analysis_unit_count": len(payload["rows"]),
        "active_analysis_unit_count": sum(1 for row in payload["rows"] if row["active"]),
        "analysis_error_count": len(payload["errors"]),
    }
    return payload


def _collect_monitor_cluster(
    *,
    profile: str,
    region: str,
    cluster: str,
    monitor_type: str,
    activity: str,
    start,
    end,
) -> dict[str, Any]:
    try:
        details = _describe_cluster_payload(profile=profile, region=region, cluster=cluster)
        row = _cluster_row_from_details(cluster, details)
        base = row["details"]
        if monitor_type == "cluster":
            return {"cluster": cluster, "status": "OK", "payload": {"summary": row, "details": base}}
        if row["status"] not in {"CREATE_COMPLETE", "UPDATE_COMPLETE"}:
            raise RuntimeError("cluster is not ready for headnode observation: " + str(row["status"]))
        if monitor_type == "headnode":
            payload = _monitor_headnode_payload(profile=profile, region=region, cluster=cluster)
        elif monitor_type == "controller":
            payload = _monitor_controller_payload(profile=profile, region=region, cluster=cluster, activity=activity, start=start, end=end)
        elif monitor_type == "jobs":
            payload = _monitor_jobs_payload(
                profile=profile,
                region=region,
                cluster=cluster,
                activity=activity,
                start=start,
                end=end,
            )
        else:
            payload = _monitor_au_payload(profile=profile, region=region, cluster=cluster, activity=activity, start=start, end=end)
        return {"cluster": cluster, "status": "OK", "payload": payload}
    except Exception as exc:  # report every selected cluster, rather than fail fast
        return {"cluster": cluster, "status": "ERROR", "error": str(exc), "payload": None}


def _collect_monitor_frame(
    *,
    profile: str,
    region: str,
    clusters: list[str],
    monitor_type: str,
    activity: str,
    start_datetime: str | None,
    end_datetime: str | None,
) -> dict[str, Any]:
    from daylily_ec.cluster_monitor import resolve_window

    started, ended = resolve_window(start_datetime, end_datetime, now=datetime.now(timezone.utc))
    with ThreadPoolExecutor(max_workers=min(8, max(1, len(clusters)))) as executor:
        futures = [
            executor.submit(
                _collect_monitor_cluster,
                profile=profile,
                region=region,
                cluster=cluster,
                monitor_type=monitor_type,
                activity=activity,
                start=started,
                end=ended,
            )
            for cluster in clusters
        ]
        rows = [future.result() for future in futures]
    return {
        "schema_version": "dyec.cluster.monitor.v1",
        "ok": all(row["status"] == "OK" for row in rows),
        "observed_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "profile": profile,
        "region": region,
        "monitor_type": monitor_type,
        "activity": activity,
        "window": {
            "start": started.isoformat().replace("+00:00", "Z"),
            "end": ended.isoformat().replace("+00:00", "Z"),
        },
        "clusters": rows,
    }


def _write_monitor_frame(*, rendered: str, output_target: str, tail: bool, clear_screen: bool) -> None:
    if output_target == "STDOUT":
        if clear_screen:
            sys.stdout.write("\033[H\033[2J")
        sys.stdout.write(rendered)
        sys.stdout.flush()
        return
    path = Path(output_target)
    if tail:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(rendered)
            handle.write("\n")
        return
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(rendered, encoding="utf-8")
    os.replace(temporary, path)


def cluster_monitor(
    region: str = context_option("aws_region", None, "--region", help="One AWS region to monitor.", required=True),
    clusters: Optional[List[str]] = typer.Option(None, "--clusters", help="Exact cluster name; repeat for multiple clusters."),
    monitor_type: str = typer.Option(..., "--monitor-type", help="cluster, headnode, controller, jobs, or au."),
    activity: str = typer.Option("active", "--activity", help="active, inactive, or all (controller/jobs/au only)."),
    start_datetime: Optional[str] = typer.Option(None, "--start-datetime", help="Timezone-aware ISO-8601 start."),
    end_datetime: Optional[str] = typer.Option(None, "--end-datetime", help="Timezone-aware ISO-8601 end."),
    tail: bool = typer.Option(False, "--tail", help="Continuously refresh until interrupted."),
    frequency: str = typer.Option("510s", "--frequency", help="Refresh cadence: 510s, 5m, or 1h."),
    output_target: str = typer.Option("STDOUT", "--output", help="STDOUT or a named logfile."),
    output_mode: str = typer.Option(
        "ascii",
        "--output-mode",
        help="ascii, ansi, table, json, fancy, or html-server.",
    ),
    server_port: Optional[int] = typer.Option(
        None,
        "--server-port",
        help="Required non-root localhost port for --output-mode html-server.",
    ),
    detail_level: str = typer.Option("summary", "--detail-level", help="summary or high."),
    profile: Optional[str] = typer.Option(None, "--profile", help="AWS CLI profile."),
) -> None:
    """Monitor one typed state across selected clusters without changing them."""
    from daylily_ec.cluster_monitor import (
        ClusterMonitorError,
        parse_frequency,
        render_frame,
        serve_monitor_html_dashboard,
        validate_request,
    )
    from daylily_ec.scripts.common import CommandError

    _warn_if_dayec_env_inactive()
    if detail_level not in {"summary", "high"}:
        raise typer.BadParameter("--detail-level must be summary or high")
    try:
        resolved_profile = _resolved_aws_profile(profile)
        cadence = parse_frequency(frequency)
        resolved_output_mode = validate_request(
            monitor_type=monitor_type,
            activity=activity,
            start=start_datetime,
            end=end_datetime,
            output_mode=output_mode,
            output_target=output_target,
            json_mode=_json_mode(),
            server_port=server_port,
        )
        selected = _monitor_clusters_in_region(profile=resolved_profile, region=region, requested=clusters)

        def collect_frame() -> dict[str, Any]:
            return _collect_monitor_frame(
                profile=resolved_profile,
                region=region,
                clusters=selected,
                monitor_type=monitor_type,
                activity=activity,
                start_datetime=start_datetime,
                end_datetime=end_datetime,
            )

        if resolved_output_mode == "html-server":
            assert server_port is not None
            serve_monitor_html_dashboard(
                initial_frame=collect_frame(),
                refresh_frame=collect_frame,
                frequency_seconds=cadence,
                port=server_port,
                announce=typer.echo,
            )
            return

        while True:
            frame = collect_frame()
            _write_monitor_frame(
                rendered=render_frame(
                    frame,
                    detail_level=detail_level,
                    output_mode=resolved_output_mode,
                ),
                output_target=output_target,
                tail=tail,
                clear_screen=tail and resolved_output_mode in {"ansi", "fancy"},
            )
            if not tail:
                if not frame["ok"]:
                    raise typer.Exit(1)
                return
            time.sleep(cadence)
    except (ClusterMonitorError, CommandError, ValueError) as exc:
        _exit_headnode_error(exc)


def _describe_cluster_payload(
    *,
    profile: str,
    region: str,
    cluster: str,
) -> dict[str, Any]:
    return _run_pcluster_json(
        [
            "pcluster",
            "describe-cluster",
            "--cluster-name",
            cluster,
            "--region",
            region,
        ],
        profile=profile,
        region=region,
    )


def _emit_cluster_table(
    regions: list[str],
    rows: list[dict[str, Any]],
    *,
    verbose: bool,
    include_instance: bool,
) -> None:
    region_label = ", ".join(regions)
    if not rows:
        output.print_text(f"No clusters found in {region_label}.")
        return
    output.heading("Clusters in %s" % region_label)
    if not verbose and not include_instance:
        header = "%-30s %-15s %-15s" % (
            "CLUSTER_NAME",
            "REGION",
            "PUBLIC_IP",
        )
        sep = "%s %s %s" % (
            "\u2500" * 30,
            "\u2500" * 15,
            "\u2500" * 15,
        )
        output.print_text(header)
        output.print_text(sep)
        for row in rows:
            output.print_text(
                "%-30s %-15s %-15s"
                % (
                    row["name"],
                    row["region"],
                    row["ip"],
                )
            )
        return

    columns = [
        ("CLUSTER_NAME", "name", 30),
        ("REGION", "region", 15),
        ("PUBLIC_IP", "ip", 15),
        ("SLURM_JOBS", "slurm_job_count", 10),
        ("CONTROLLERS_RUNNING", "controllers_running_text", 19),
        ("STATUS", "status", 20),
        ("HEADNODE_CONFIGURED", "headnode_configured_text", 19),
        ("CREATED_AT", "created_at", 28),
        ("UPDATED_AT", "updated_at", 28),
        ("HEADNODE_LAUNCHED_AT", "headnode_launched_at", 28),
    ]
    if include_instance:
        columns.append(("INSTANCE_ID", "instance_id", 20))
    output.print_text(" ".join(f"{title:<{width}}" for title, _, width in columns))
    output.print_text(" ".join("\u2500" * width for _, _, width in columns))
    for row in rows:
        display = {
            **row,
            "controllers_running_text": (
                f"YES ({row['controller_count']})" if row["controllers_running"] else "NO"
            ),
        }
        output.print_text(" ".join(f"{str(display[key]):<{width}}" for _, key, width in columns))


@_report_create_runtime
def create(
    region_az: Optional[str] = context_option(
        "aws_region_az",
        None,
        "--region-az",
        help=f"AWS region + availability zone. Defaults to {DEFAULT_CREATE_REGION_AZ}.",
        fallback=DEFAULT_CREATE_REGION_AZ,
    ),
    cluster_type: str = typer.Option(
        DEFAULT_CREATE_CLUSTER_TYPE,
        "--cluster-type",
        help=(
            "Cluster template family to autoselect when config does not set "
            "cluster_template_yaml. One of: dragen, intel, rhel, sentieon-single."
        ),
    ),
    profile: Optional[str] = typer.Option(
        None,
        "--profile",
        help="AWS CLI profile. Defaults to AWS_PROFILE env var.",
    ),
    regional_cluster_cap: Optional[int] = typer.Option(
        None,
        "--regional-cluster-cap",
        help=(
            "Maximum projected non-deleted ParallelCluster records in the target region. "
            "Hard ceiling/default: 4, including held native pending reservations. Values1..4 only."
        ),
    ),
    acknowledge_regional_cap_increase: bool = typer.Option(
        False,
        "--acknowledge-regional-cap-increase",
        help="Retained flag; cannot override the hard regional cluster ceiling of4.",
    ),
    acknowledge_regional_cap_risk: bool = typer.Option(
        False,
        "--acknowledge-regional-cap-risk",
        help="Retained flag; cannot override the hard regional cluster ceiling of4.",
    ),
    fsx_node_health_mode: str = typer.Option(
        "observe", "--fsx-node-health-mode",
        click_type=click.Choice(["observe", "recover", "disabled"]),
        help="Native five-minute FSx health policy on this cluster and replacement nodes. Recovery can interrupt jobs.",
    ),
    acknowledge_fsx_node_replacement: bool = typer.Option(
        False, "--acknowledge-fsx-node-replacement",
        help="Authorize automatic compute replacement, job interruption and loss of unpublished scratch; FSx and controller locks are preserved.",
    ),
    analysis_results_sync_mode: Optional[str] = typer.Option(
        None, "--analysis-results-sync-mode", help="Results DRA mode: bidirectional (default) or export-only.",
    ),
    allow_nonempty_analysis_results_prefix: bool = typer.Option(
        False, "--allow-nonempty-analysis-results-prefix",
        help="Admit existing data under this cluster's exact results prefix. Applies to this invocation only.",
    ),
    sequencing_data_s3_uri: Optional[str] = typer.Option(
        None, "--sequencing-data-s3-uri", help="Sequencing S3 root. Required unless the create configuration supplies it.",
    ),
    config: Optional[str] = typer.Option(
        None,
        "--config",
        help=(
            "Path to daylily config YAML. Default: config/daylily_ephemeral_cluster_template.yaml"
        ),
    ),
    controller_source_ref: Optional[str] = typer.Option(
        None, "--controller-source-ref", help="Exact DYEC release to install on the cluster head.",
    ),
    controller_source_commit: Optional[str] = typer.Option(
        None, "--controller-source-commit", help="Exact commit of the selected head controller release.",
    ),
    pass_on_warn: bool = typer.Option(
        False,
        "--pass-on-warn",
        help="Continue on preflight warnings instead of failing.",
    ),
    debug: bool = typer.Option(
        False,
        "--debug",
        help="Enable debug output (print commands as executed).",
    ),
    repo_override: Optional[List[str]] = typer.Option(
        None,
        "--repo-override",
        help=(
            "Override default_ref for a repository: <repo-key>:<git-ref>. "
            "Can be specified multiple times."
        ),
    ),
    non_interactive: bool = typer.Option(
        False,
        "--non-interactive",
        help="Disable interactive prompts; use config defaults or fail.",
    ),
    slurm_accounting: str = typer.Option(
        "on",
        "--slurm-accounting",
        click_type=click.Choice(["on", "off"], case_sensitive=True),
        help=(
            "Enable or disable the post-create Slurm accounting stage. "
            "Defaults to 'on'. The initial cluster build has no accounting; "
            "accounting is added after headnode configuration, post-create work, "
            "and the durable state snapshot. Requested accounting failure makes "
            "create fail while preserving the base cluster and recovery receipt."
        ),
    ),
    heartbeat: str = typer.Option(
        "on", "--heartbeat",
        click_type=click.Choice(["on", "off"], case_sensitive=True),
        help="Create the recurring AWS heartbeat (default on); off skips scheduler-role discovery and heartbeat resources.",
    ),
    create_slurm_accounting_if_missing: bool = typer.Option(
        False,
        "--create-slurm-accounting-if-missing",
        help=(
            "Approve creating the first regional Slurm accounting service when "
            "none exists. Requires --acknowledge-slurm-accounting-create-cost."
        ),
    ),
    acknowledge_slurm_accounting_create_cost: bool = typer.Option(
        False,
        "--acknowledge-slurm-accounting-create-cost",
        help=(
            "Acknowledge the cost of creating the first regional Slurm accounting "
            "service. Requires --create-slurm-accounting-if-missing."
        ),
    ),
    disable_budget_enforcement: bool = typer.Option(
        False,
        "--disable-budget-enforcement",
        help="Skip cluster AWS Budget enforcement; sbatch cost-center validation remains required.",
    ),
    budget_project: Optional[str] = typer.Option(
        None,
        "--budget-project",
        help="Retired. Cluster budgets are named by cluster name.",
    ),
    existing_cost_center_sha256: str = typer.Option(
        "", "--existing-cost-center-sha256",
        help="Explicit inspect-active digest: verify/reuse an existing cost center without edits.",
    ),
    admin_email: Optional[str] = typer.Option(
        None,
        "--admin-email",
        help="Override the AWS Budget notification email for this create only.",
    ),
    global_spot_max_cost: float = typer.Option(
        DEFAULT_GLOBAL_SPOT_MAX_COST,
        "--global-spot-max-cost",
        help=(
            "Global maximum PCluster SpotPrice bid per compute resource. "
            f"Defaults to {DEFAULT_GLOBAL_SPOT_MAX_COST:.2f}; hard limit "
            f"0 < value <= {MAX_GLOBAL_SPOT_MAX_COST:.2f}."
        ),
    ),
    spot_cost_limit_pct: float = typer.Option(
        DEFAULT_SPOT_COST_LIMIT_PCT,
        "--spot-cost-limit-pct",
        help=(
            "Multiplier applied to each reference median spot price before the global cap. "
            f"Defaults to {DEFAULT_SPOT_COST_LIMIT_PCT:.2f}; hard limit "
            f"{MIN_SPOT_COST_LIMIT_PCT:.1f} <= value <= {MAX_SPOT_COST_LIMIT_PCT:.1f}."
        ),
    ),
    write_spot_pricing_warn_threshold: float = typer.Option(
        DEFAULT_WRITE_SPOT_PRICING_WARN_THRESHOLD,
        "--write-spot-pricing-warn-threshold",
        help=(
            "Runtime observed spot price threshold that writes "
            "spot_price_warn_exception_messages.log rows. "
            f"Defaults to {DEFAULT_WRITE_SPOT_PRICING_WARN_THRESHOLD:.2f}."
        ),
    ),
) -> None:
    """Create an ephemeral AWS ParallelCluster environment."""

    from daylily_ec.workflow.create_cluster import (
        normalize_create_cluster_type,
        parse_create_repo_overrides,
        run_create_workflow,
        validate_create_cluster_type_region,
        validate_regional_cluster_cap_options,
    )

    _warn_if_dayec_env_inactive()
    try:
        cluster_type = normalize_create_cluster_type(cluster_type)
        validate_create_cluster_type_region(cluster_type, region_az)
        repo_overrides = parse_create_repo_overrides(repo_override)
        validate_regional_cluster_cap_options(
            regional_cluster_cap,
            acknowledge_regional_cap_increase=acknowledge_regional_cap_increase,
            acknowledge_regional_cap_risk=acknowledge_regional_cap_risk,
        )
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    if budget_project:
        raise typer.BadParameter(
            "--budget-project is retired; cluster budgets are named by cluster name."
        )
    if create_slurm_accounting_if_missing != acknowledge_slurm_accounting_create_cost:
        missing_flag = (
            "--acknowledge-slurm-accounting-create-cost"
            if create_slurm_accounting_if_missing
            else "--create-slurm-accounting-if-missing"
        )
        raise typer.BadParameter(
            "--create-slurm-accounting-if-missing and "
            "--acknowledge-slurm-accounting-create-cost must be supplied together; "
            f"missing {missing_flag}."
        )
    try:
        (
            global_spot_max_cost,
            spot_cost_limit_pct,
            write_spot_pricing_warn_threshold,
        ) = validate_spot_pricing_limits(
            global_spot_max_cost=global_spot_max_cost,
            spot_cost_limit_pct=spot_cost_limit_pct,
            write_spot_pricing_warn_threshold=write_spot_pricing_warn_threshold,
        )
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    if debug:
        logging.basicConfig(level=logging.DEBUG)

    local_context = load_local_context()
    output.action("Creating cluster in %s ..." % region_az)
    rc = run_create_workflow(
        region_az,
        profile=profile,
        config_path=config,
        analysis_results_sync_mode=analysis_results_sync_mode,
        allow_nonempty_analysis_results_prefix=allow_nonempty_analysis_results_prefix,
        sequencing_data_s3_uri=sequencing_data_s3_uri,
        fsx_node_health_mode=fsx_node_health_mode,
        acknowledge_fsx_node_replacement=acknowledge_fsx_node_replacement,
        cluster_type=cluster_type,
        pass_on_warn=pass_on_warn,
        debug=debug,
        non_interactive=non_interactive,
        disable_budget_enforcement=disable_budget_enforcement,
        budget_project=budget_project,
        global_spot_max_cost=global_spot_max_cost,
        spot_cost_limit_pct=spot_cost_limit_pct,
        write_spot_pricing_warn_threshold=write_spot_pricing_warn_threshold,
        repo_overrides=repo_overrides or None,
        controller_source_ref=controller_source_ref,
        controller_source_commit=controller_source_commit,
        regional_cluster_cap=regional_cluster_cap,
        acknowledge_regional_cap_increase=acknowledge_regional_cap_increase,
        acknowledge_regional_cap_risk=acknowledge_regional_cap_risk,
        slurm_accounting=slurm_accounting,
        heartbeat=heartbeat,
        create_slurm_accounting_if_missing=create_slurm_accounting_if_missing,
        acknowledge_slurm_accounting_create_cost=(acknowledge_slurm_accounting_create_cost),
        existing_cost_center_sha256=existing_cost_center_sha256,
        budget_email_override=(admin_email or "").strip() or None,
        budget_email_fallback=local_context.cluster_admin_email,
    )
    raise SystemExit(rc)


def create_request_render(
    analysis_results_sync_mode: Optional[str] = typer.Option(None, "--analysis-results-sync-mode"),
    allow_nonempty_analysis_results_prefix: bool = typer.Option(False, "--allow-nonempty-analysis-results-prefix"),
    source_config: str = typer.Option(
        ..., "--source-config", help="Exact source request resource."
    ),
    expected_source_config_sha256: str = typer.Option(
        ...,
        "--expected-source-config-sha256",
        help="Expected source request SHA-256.",
    ),
    source_template: str = typer.Option(
        ...,
        "--source-template",
        help="Exact packaged ParallelCluster template resource path.",
    ),
    expected_source_template_sha256: str = typer.Option(
        ...,
        "--expected-source-template-sha256",
        help="Expected source template SHA-256.",
    ),
    overrides_json: str = typer.Option(
        ...,
        "--overrides-json",
        help="Protected dyec.create_request_overrides.v1 JSON path.",
    ),
    region_az: str = typer.Option(..., "--region-az", help="Exact AWS availability zone."),
    output_path: str = typer.Option(
        ...,
        "--output",
        help="Absolute protected output request YAML path.",
    ),
) -> None:
    """Render one strict, explicit, current-schema create request."""

    from daylily_ec.workflow.create_request import (
        CREATE_REQUEST_SCHEMA,
        CreateRequestError,
        render_create_request,
    )

    try:
        payload = render_create_request(
            analysis_results_sync_mode=analysis_results_sync_mode,
            allow_nonempty_analysis_results_prefix=allow_nonempty_analysis_results_prefix,
            source_config=source_config,
            expected_source_config_sha256=expected_source_config_sha256,
            source_template=source_template,
            expected_source_template_sha256=expected_source_template_sha256,
            overrides_json=overrides_json,
            region_az=region_az,
            output_path=output_path,
        )
    except (CreateRequestError, OSError, ValueError) as exc:
        click.echo(str(exc), err=True)
        _exit_versioned_contract_error(
            schema_version=CREATE_REQUEST_SCHEMA,
            error_code="create_request_render_failed",
            message="The exact create request could not be rendered.",
        )
    _emit_payload(payload, json.dumps(payload, indent=2, sort_keys=True))


def create_request_prepare(
    request_config: str = typer.Option(
        ...,
        "--request-config",
        help="Protected dyec.create_request.v1 YAML path.",
    ),
    expected_request_sha256: str = typer.Option(
        ...,
        "--expected-request-sha256",
        help="Expected rendered request SHA-256.",
    ),
    source_template: str = typer.Option(
        ...,
        "--source-template",
        help="Exact source ParallelCluster template path or packaged resource.",
    ),
    expected_source_template_sha256: str = typer.Option(
        ...,
        "--expected-source-template-sha256",
        help="Expected source template SHA-256.",
    ),
    profile: str = typer.Option(..., "--profile", help="Exact AWS CLI profile."),
    region_az: str = typer.Option(..., "--region-az", help="Exact AWS availability zone."),
    spot_price_policy: str = typer.Option(
        ...,
        "--spot-price-policy",
        help="Must be exactly CALCULATE_MAX_SPOT_PRICE.",
    ),
    output_dir: str = typer.Option(
        ...,
        "--output-dir",
        help="Absolute protected output directory for deterministic evidence.",
    ),
    global_spot_max_cost: float = typer.Option(
        DEFAULT_GLOBAL_SPOT_MAX_COST,
        "--global-spot-max-cost",
    ),
    spot_cost_limit_pct: float = typer.Option(
        DEFAULT_SPOT_COST_LIMIT_PCT,
        "--spot-cost-limit-pct",
    ),
    write_spot_pricing_warn_threshold: float = typer.Option(
        DEFAULT_WRITE_SPOT_PRICING_WARN_THRESHOLD,
        "--write-spot-pricing-warn-threshold",
    ),
) -> None:
    """Generate read-only live-pricing admission evidence without creating resources."""

    from daylily_ec.workflow.create_request import (
        CREATE_PREPARATION_SCHEMA,
        CreateRequestError,
        prepare_create_request,
    )

    try:
        payload = prepare_create_request(
            request_config=request_config,
            expected_request_sha256=expected_request_sha256,
            source_template=source_template,
            expected_source_template_sha256=expected_source_template_sha256,
            profile=profile,
            region_az=region_az,
            spot_price_policy=spot_price_policy,
            output_dir=output_dir,
            global_spot_max_cost=global_spot_max_cost,
            spot_cost_limit_pct=spot_cost_limit_pct,
            write_spot_pricing_warn_threshold=write_spot_pricing_warn_threshold,
        )
    except (CreateRequestError, OSError, RuntimeError, ValueError) as exc:
        click.echo(str(exc), err=True)
        _exit_versioned_contract_error(
            schema_version=CREATE_PREPARATION_SCHEMA,
            error_code="create_request_preparation_failed",
            message="The read-only create admission preparation failed.",
        )
    _emit_payload(payload, json.dumps(payload, indent=2, sort_keys=True))


def slurm_accounting_inspect(
    region_az: Optional[str] = context_option(
        "aws_region_az",
        None,
        "--region-az",
        help="Exact AWS region + availability zone to inspect.",
        required=True,
    ),
    profile: str = typer.Option(
        ...,
        "--profile",
        help="Exact AWS CLI profile for the read-only inspection.",
    ),
    stack_name: str = typer.Option(
        "",
        "--stack-name",
        help="Optional exact expected regional accounting provider stack.",
    ),
    privatelink_stack_name: str = typer.Option(
        "",
        "--privatelink-stack-name",
        help="Optional exact existing PrivateLink bridge stack to inspect.",
    ),
) -> None:
    """Inspect bounded provider/bridge identity without mutating AWS."""

    from daylily_ec.workflow.inspect_slurm_accounting import (
        SLURM_ACCOUNTING_INSPECTION_SCHEMA,
        SlurmAccountingInspectionError,
        inspect_slurm_accounting,
    )

    _warn_if_dayec_env_inactive()
    try:
        result = inspect_slurm_accounting(
            profile=profile,
            region_az=region_az,
            expected_accounting_stack_name=stack_name,
            expected_privatelink_stack_name=privatelink_stack_name,
        )
    except SlurmAccountingInspectionError as exc:
        if _json_mode():
            _exit_versioned_contract_error(
                schema_version=SLURM_ACCOUNTING_INSPECTION_SCHEMA,
                error_code="slurm_accounting_inspection_failed",
                message=str(exc),
            )
        _exit_headnode_error(exc)

    payload = result.to_payload()
    if _json_mode():
        output.emit_json(payload)
        return

    output.heading("Slurm accounting inspection (read-only)")
    output.print_text(f"Region/AZ: {payload['region_az']}")
    output.print_text(f"Regional providers: {payload['regional_provider_count']}")
    for provider in payload["regional_providers"]:
        output.print_text(
            "Provider: "
            f"{provider['stack_name']} {provider['status']} "
            f"VPC={provider['vpc_id']} healthy={provider['contract_healthy']}"
        )
    if payload["expected_privatelink_stack_name"] is not None:
        output.print_text(
            "Exact bridge resolved: "
            f"{payload['exact_bridge_resolved']} "
            f"({payload['expected_privatelink_stack_name']})"
        )


def slurm_accounting_ensure(
    region_az: Optional[str] = context_option(
        "aws_region_az",
        None,
        "--region-az",
        help="AWS region + availability zone (e.g. us-west-2b).",
        required=True,
    ),
    profile: Optional[str] = typer.Option(
        None,
        "--profile",
        help="AWS CLI profile. Defaults to AWS_PROFILE env var.",
    ),
    stack_name: str = typer.Option(
        "",
        "--stack-name",
        help="Explicit regional DayEC Slurm accounting stack name.",
    ),
    database_name: str = typer.Option(
        "dayec_slurm_acct",
        "--database-name",
        help="Slurm accounting database name.",
    ),
    db_username: str = typer.Option(
        "slurm_acct",
        "--db-username",
        help="Slurm accounting database user name.",
    ),
    instance_type: str = typer.Option(
        "t4g.micro",
        "--instance-type",
        help="EC2 instance type for a newly created MariaDB host.",
    ),
) -> None:
    """Ensure the single DayEC Slurm accounting MariaDB stack for a region."""

    from daylily_ec.aws.cloudformation import ensure_pcluster_env_stack
    from daylily_ec.aws.context import AWSContext
    from daylily_ec.aws.slurm_accounting import (
        SlurmAccountingError,
        ensure_slurm_accounting_db,
    )

    _warn_if_dayec_env_inactive()
    try:
        aws_ctx = AWSContext.build(region_az, profile=profile)
        cfn_outputs = ensure_pcluster_env_stack(aws_ctx, region_az)
        if not cfn_outputs.vpc_id or not cfn_outputs.private_subnet_id:
            raise SlurmAccountingError("Baseline stack is missing VPC or private subnet outputs.")
        db = ensure_slurm_accounting_db(
            aws_ctx,
            region_az=region_az,
            vpc_id=cfn_outputs.vpc_id,
            private_subnet_id=cfn_outputs.private_subnet_id,
            create_if_missing=True,
            stack_name=stack_name,
            database_name=database_name,
            username=db_username,
            instance_type=instance_type,
            warning_callback=output.warning,
        )
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)

    payload = {
        "stack_name": db.stack_name,
        "status": db.status,
        "database_name": db.database_name,
        "username": db.username,
        "client_security_group_id": db.client_security_group_id,
        "instance_id": db.instance_id,
    }
    if _json_mode():
        output.emit_json(payload)
        return

    output.heading("Slurm accounting DB")
    output.print_text(f"Stack:     {db.stack_name}")
    output.print_text(f"Status:    {db.status}")
    output.print_text(f"Database:  {db.database_name}")
    output.print_text(f"User:      {db.username}")
    output.print_text(f"Client SG: {db.client_security_group_id}")
    if db.instance_id:
        output.print_text(f"Instance:  {db.instance_id}")


def slurm_accounting_resize(
    profile: str = typer.Option(..., "--profile", help="Exact AWS profile."),
    region: str = typer.Option(..., "--region", help="Exact AWS region."),
    stack_name: str = typer.Option(..., "--stack-name", help="Existing accounting provider stack."),
    instance_id: str = typer.Option(..., "--instance-id", help="Exact retained accounting instance."),
    old_type: str = typer.Option(..., "--old-type", help="Expected current instance type."),
    new_type: str = typer.Option(..., "--new-type", help="Requested compatible instance type."),
    receipt: Path = typer.Option(..., "--receipt", help="Durable preview/execution JSON receipt."),
    apply: bool = typer.Option(False, "--apply", help="Snapshot storage and execute the exact reviewed resize."),
) -> None:
    """Resize an existing, already-down accounting DB without replacing its instance or disk."""
    from daylily_ec.aws.resize_slurm_accounting import resize_accounting
    _warn_if_dayec_env_inactive()
    try:
        payload = resize_accounting(profile=profile, region=region, stack_name=stack_name,
            instance_id=instance_id, old_type=old_type, new_type=new_type, receipt=receipt, apply=apply)
    except Exception as exc:
        _exit_headnode_error(exc)
    _emit_payload(payload, json.dumps(payload, indent=2, sort_keys=True))


def slurm_accounting_attach(
    cluster: str = typer.Option(
        ...,
        "--cluster",
        help="Existing ParallelCluster name.",
    ),
    region: Optional[str] = context_option(
        "aws_region",
        None,
        "--region",
        help="AWS region containing the existing cluster.",
        required=True,
    ),
    profile: Optional[str] = typer.Option(
        None,
        "--profile",
        help="AWS CLI profile. Defaults to AWS_PROFILE.",
    ),
    cluster_configuration: Path = typer.Option(
        ...,
        "--cluster-configuration",
        help="Exact persisted pre-accounting ParallelCluster YAML; required, never discovered.",
    ),
    stack_name: str = typer.Option(
        "",
        "--stack-name",
        help="Explicit existing regional DayEC Slurm accounting stack name.",
    ),
    privatelink_stack_name: str = typer.Option(
        "",
        "--privatelink-stack-name",
        help="Explicit healthy DayEC accounting PrivateLink bridge stack.",
    ),
    database_name: str = typer.Option(
        "dayec_slurm_acct",
        "--database-name",
        help="Slurm accounting database name.",
    ),
    db_username: str = typer.Option(
        "slurm_acct",
        "--db-username",
        help="Slurm accounting database user name.",
    ),
    wait: bool = typer.Option(False, "--wait", help="Wait for terminal update and verify sacct."),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Validate and write the update config without submitting the real update.",
    ),
) -> None:
    """Attach existing Slurm accounting to a healthy cluster after creation."""
    from daylily_ec.workflow.attach_slurm_accounting import (
        attach_slurm_accounting,
    )

    _warn_if_dayec_env_inactive()
    try:
        result = attach_slurm_accounting(
            cluster_name=cluster,
            region=region,
            profile=profile,
            cluster_configuration=cluster_configuration,
            stack_name=stack_name,
            privatelink_stack_name=privatelink_stack_name,
            database_name=database_name,
            db_username=db_username,
            dry_run_only=dry_run,
        )
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)

    payload = {
        "cluster_name": result.cluster_name,
        "region": result.region,
        "accounting_stack_name": result.accounting_stack_name,
        "update_config_path": result.update_config_path,
        "dry_run_only": result.dry_run_only,
        "update_submitted": result.update_submitted,
    }
    if wait and not dry_run:
        from daylily_ec.operations_management import wait_accounting_attachment
        payload.update(wait_accounting_attachment(profile=profile, region=region, cluster=cluster))
    if _json_mode():
        output.emit_json(payload)
        return

    output.heading("Slurm accounting attachment")
    output.print_text(f"Cluster:       {result.cluster_name}")
    output.print_text(f"Region:        {result.region}")
    output.print_text(f"Stack:         {result.accounting_stack_name}")
    output.print_text(f"Update config: {result.update_config_path}")
    if result.dry_run_only:
        output.success("ParallelCluster update dry-run succeeded; no update was submitted.")
    else:
        output.success("ParallelCluster accounting update submitted.")


def slurm_accounting_recover(
    cluster: str = typer.Option(
        ...,
        "--cluster",
        help="Exact existing ParallelCluster name.",
    ),
    region: Optional[str] = context_option(
        "aws_region",
        None,
        "--region",
        help="AWS region containing the exact recovery cluster.",
        required=True,
    ),
    region_az: Optional[str] = context_option(
        "aws_region_az",
        None,
        "--region-az",
        help="Exact AWS region + availability zone (for example us-west-2d).",
        required=True,
    ),
    profile: str = typer.Option(
        ...,
        "--profile",
        help="Exact AWS CLI profile for every recovery operation.",
    ),
    cluster_configuration: Path = typer.Option(
        ...,
        "--cluster-configuration",
        help="Exact persisted pre-accounting ParallelCluster YAML.",
    ),
    output_dir: Path = typer.Option(
        ...,
        "--output-dir",
        help="Stable directory for deterministic update config and recovery receipt files.",
    ),
    first_attachment_state: Optional[Path] = typer.Option(
        None, "--first-attachment-state",
        help="Original failed DYEC create state for a reviewed first-accounting identity mismatch.",
    ),
    bootstrap_cluster_id: Optional[int] = typer.Option(
        None, "--bootstrap-cluster-id", min=1, help="Local Slurm ID from that original head.",
    ),
    accounting_cluster_id: Optional[int] = typer.Option(
        None, "--accounting-cluster-id", min=1, help="ID Slurm reports from that accounting database.",
    ),
    stack_name: str = typer.Option(
        ...,
        "--stack-name",
        help="Exact regional DayEC Slurm accounting stack name.",
    ),
    privatelink_stack_name: str = typer.Option(
        "",
        "--privatelink-stack-name",
        help=(
            "Exact existing PrivateLink bridge stack. Empty means direct same-VPC "
            "attachment only; no bridge is discovered or created."
        ),
    ),
    pcluster_backport_manifest: Optional[Path] = typer.Option(
        None, "--pcluster-backport-manifest",
        help="Exact qualified ParallelCluster manifest; required for AlmaLinux 8 recovery.",
    ),
    database_name: str = typer.Option(
        ...,
        "--database-name",
        help="Exact Slurm accounting database name.",
    ),
    db_username: str = typer.Option(
        ...,
        "--db-username",
        help="Exact Slurm accounting database user name.",
    ),
    instance_type: str = typer.Option(
        ...,
        "--instance-type",
        help="Exact accounting instance type used only if singleton creation is approved.",
    ),
    create_slurm_accounting_if_missing: bool = typer.Option(
        False,
        "--create-slurm-accounting-if-missing",
        help="Allow creation of the missing regional accounting singleton.",
    ),
    acknowledge_slurm_accounting_create_cost: bool = typer.Option(
        False,
        "--acknowledge-slurm-accounting-create-cost",
        help="Acknowledge the ongoing AWS cost of creating the accounting singleton.",
    ),
    timeout_seconds: int = typer.Option(
        5400,
        "--timeout-seconds",
        min=1,
        help="Maximum seconds for the complete recovery.",
    ),
    poll_interval_seconds: int = typer.Option(
        30,
        "--poll-interval-seconds",
        min=1,
        help="Seconds between bounded provider-state polls.",
    ),
) -> None:
    """Recover one partial accounting attach and verify working ``sacct``."""

    from daylily_ec.workflow.recover_slurm_accounting import (
        SLURM_ACCOUNTING_RECOVERY_SCHEMA,
        SlurmAccountingRecoveryError,
        recover_slurm_accounting,
    )

    _warn_if_dayec_env_inactive()
    try:
        recovery_config = yaml.safe_load(cluster_configuration.read_text())
        pcluster_executable = "pcluster"
        if pcluster_backport_manifest is not None:
            from daylily_ec.pcluster.backport import load_operational_backport
            backport = load_operational_backport(pcluster_backport_manifest)
            if (recovery_config.get("Image", {}).get("Os") != "almalinux8"
                    or recovery_config.get("Region") != backport.image_region
                    or recovery_config.get("Image", {}).get("CustomAmi") != backport.image_ami_id
                    or recovery_config.get("DevSettings", {}).get("Cookbook", {}).get("ChefCookbook")
                    != backport.cookbook_bundle_uri):
                raise ValueError("Accounting configuration differs from the exact qualified backport")
            pcluster_executable = str(backport.cli_executable)
        elif recovery_config.get("Image", {}).get("Os") == "almalinux8":
            raise ValueError("AlmaLinux accounting recovery requires --pcluster-backport-manifest")
        result = recover_slurm_accounting(
            cluster_name=cluster,
            region=region,
            region_az=region_az,
            profile=profile,
            pcluster_executable=pcluster_executable,
            cluster_configuration=cluster_configuration,
            output_dir=output_dir,
            first_attachment_state=first_attachment_state,
            bootstrap_cluster_id=bootstrap_cluster_id,
            accounting_cluster_id=accounting_cluster_id,
            stack_name=stack_name,
            privatelink_stack_name=privatelink_stack_name,
            database_name=database_name,
            db_username=db_username,
            instance_type=instance_type,
            create_slurm_accounting_if_missing=create_slurm_accounting_if_missing,
            acknowledge_slurm_accounting_create_cost=(acknowledge_slurm_accounting_create_cost),
            timeout_seconds=timeout_seconds,
            poll_interval_seconds=poll_interval_seconds,
        )
    except SlurmAccountingRecoveryError as exc:
        _exit_versioned_contract_error(
            schema_version=SLURM_ACCOUNTING_RECOVERY_SCHEMA,
            error_code="slurm_accounting_recovery_failed",
            message=str(exc),
            stage=exc.stage,
            reason_code=exc.reason_code,
        )
    except (ValueError, OSError) as exc:
        _exit_versioned_contract_error(
            schema_version=SLURM_ACCOUNTING_RECOVERY_SCHEMA,
            error_code="invalid_recovery_configuration",
            message=str(exc),
        )
    except Exception:  # noqa: BLE001
        _exit_versioned_contract_error(
            schema_version=SLURM_ACCOUNTING_RECOVERY_SCHEMA,
            error_code="internal_error",
            message="Unexpected DYEC Slurm-accounting recovery failure.",
        )

    payload = result.to_payload()
    if _json_mode():
        output.emit_json(payload)
        return

    output.heading("Slurm accounting recovery")
    output.print_text(f"Cluster:     {payload['cluster']}")
    output.print_text(f"Region/AZ:   {payload['region_az']}")
    output.print_text(f"Stack:       {payload['accounting_stack_name']}")
    output.print_text(f"Stack state: {payload['final_cluster_state']}")
    output.print_text(f"Fleet:       {payload['final_fleet_state']}")
    output.print_text(f"Config SHA:  {payload['cluster_configuration_sha256']}")
    output.print_text(f"Receipt:     {payload['recovery_receipt_path']}")
    output.success("Slurm accounting recovered and sacct verified.")


def slurm_accounting_privatelink_reconcile(
    region: str = typer.Option(..., "--region"),
    profile: str = typer.Option(..., "--profile"),
    provider_accounting_stack: str = typer.Option(..., "--provider-accounting-stack"),
    consumer_vpc_id: str = typer.Option(..., "--consumer-vpc-id"),
    stack_name: str = typer.Option(..., "--stack-name"),
) -> None:
    """Repair one existing bridge using its persisted network parameters; never create one."""
    from daylily_ec.aws.context import AWSContext
    from daylily_ec.aws.slurm_accounting_privatelink import (
        derive_privatelink_stack_name,
        reconcile_existing_slurm_accounting_privatelink_bridge_for_consumer,
    )

    try:
        if stack_name != derive_privatelink_stack_name(consumer_vpc_id):
            raise ValueError("The explicit stack must be the exact managed consumer bridge.")
        bridge = reconcile_existing_slurm_accounting_privatelink_bridge_for_consumer(
            AWSContext.build_region(region, profile=profile),
            consumer_vpc_id=consumer_vpc_id,
            provider_accounting_stack_name=provider_accounting_stack,
        )
    except Exception as exc:
        _exit_headnode_error(exc)
    payload = {"schema_version": "dyec.slurm_accounting_bridge_reconcile.v1", "ok": True,
               "stack_name": bridge.stack_name, "status": bridge.status,
               "provider_accounting_stack_name": bridge.provider_accounting_stack_name,
               "consumer_vpc_id": bridge.consumer_vpc_id, "endpoint_id": bridge.endpoint_id,
               "accounting_instance_id": bridge.accounting_instance_id}
    _emit_payload(payload, json.dumps(payload, indent=2, sort_keys=True))


def slurm_accounting_privatelink_ensure(
    region: Optional[str] = context_option(
        "aws_region",
        None,
        "--region",
        help="AWS region containing the provider and consumer VPCs.",
        required=True,
    ),
    profile: Optional[str] = typer.Option(
        None,
        "--profile",
        help="AWS CLI profile. Defaults to AWS_PROFILE.",
    ),
    provider_accounting_stack: str = typer.Option(
        ...,
        "--provider-accounting-stack",
        help="Explicit existing DayEC MariaDB accounting stack.",
    ),
    consumer_vpc_id: str = typer.Option(
        ...,
        "--consumer-vpc-id",
        help="VPC whose ParallelCluster headnodes will use the bridge.",
    ),
    consumer_endpoint_subnet_cidr: str = typer.Option(
        ...,
        "--consumer-endpoint-subnet-cidr",
        help="Unused canonical IPv4 /28 for the consumer endpoint subnet.",
    ),
    stack_name: str = typer.Option(
        "",
        "--stack-name",
        help="Explicit bridge stack name; otherwise derived from the consumer VPC ID.",
    ),
) -> None:
    """Ensure an account-restricted TCP/3306 PrivateLink accounting bridge."""
    from daylily_ec.aws.context import AWSContext
    from daylily_ec.aws.slurm_accounting_privatelink import (
        ensure_slurm_accounting_privatelink_bridge,
    )

    _warn_if_dayec_env_inactive()
    try:
        aws_ctx = AWSContext.build_region(region, profile=profile)
        bridge = ensure_slurm_accounting_privatelink_bridge(
            aws_ctx,
            provider_accounting_stack_name=provider_accounting_stack,
            consumer_vpc_id=consumer_vpc_id,
            consumer_endpoint_subnet_cidr=consumer_endpoint_subnet_cidr,
            stack_name=stack_name,
        )
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)

    payload = {
        "stack_name": bridge.stack_name,
        "status": bridge.status,
        "provider_accounting_stack_name": bridge.provider_accounting_stack_name,
        "provider_vpc_id": bridge.provider_vpc_id,
        "consumer_vpc_id": bridge.consumer_vpc_id,
        "endpoint_id": bridge.endpoint_id,
        "endpoint_service_id": bridge.endpoint_service_id,
        "endpoint_subnet_id": bridge.endpoint_subnet_id,
        "client_security_group_id": bridge.client_security_group_id,
        "accounting_instance_id": bridge.accounting_instance_id,
    }
    if _json_mode():
        output.emit_json(payload)
        return

    output.heading("Slurm accounting PrivateLink bridge")
    output.print_text(f"Stack:        {bridge.stack_name}")
    output.print_text(f"Status:       {bridge.status}")
    output.print_text(f"Provider DB:  {bridge.provider_accounting_stack_name}")
    output.print_text(f"Provider VPC: {bridge.provider_vpc_id}")
    output.print_text(f"Consumer VPC: {bridge.consumer_vpc_id}")
    output.print_text(f"Endpoint:     {bridge.endpoint_id}")
    output.print_text(f"Client SG:    {bridge.client_security_group_id}")
    output.success("PrivateLink database target is healthy on TCP 3306.")


def _cost_center_context(profile: Optional[str], home_region: str):
    from daylily_ec.aws.context import AWSContext

    aws_ctx = AWSContext.build_region(home_region, profile=profile)
    return aws_ctx, aws_ctx.client("dynamodb")


def cost_centers_ensure_registry(
    profile: Optional[str] = typer.Option(None, "--profile", help="AWS CLI profile."),
    home_region: str = typer.Option("us-west-2", "--home-region", help="Cost-center home region."),
    table_name: str = typer.Option(
        "dayec-cost-centers", "--table-name", help="Registry table name."
    ),
    usage_table_name: str = typer.Option(
        "dayec-cost-center-usage",
        "--usage-table-name",
        help="Usage summary table name.",
    ),
) -> None:
    """Ensure global cost-center registry DynamoDB tables exist."""
    from daylily_ec.aws.cost_centers import ensure_cost_center_registry

    _warn_if_dayec_env_inactive()
    try:
        aws_ctx, dynamodb = _cost_center_context(profile, home_region)
        payload = ensure_cost_center_registry(
            dynamodb,
            table_name=table_name,
            usage_table_name=usage_table_name,
            actor_arn=aws_ctx.caller_arn,
        )
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)
    _emit_payload(payload, f"Cost-center registry ready: {payload}")


def cost_centers_create(
    name: str = typer.Argument(..., help="Cost-center name."),
    monthly_cap_usd: str = typer.Option(..., "--monthly-cap-usd", help="Monthly cap in USD."),
    max_usage_age_hours: Optional[int] = typer.Option(
        None,
        "--max-usage-age-hours",
        help="Optional telemetry freshness threshold in hours (1-2160).",
    ),
    active_until: Optional[str] = typer.Option(
        None,
        "--active-until",
        help="Optional exclusive UTC end datetime, exactly YYYY-MM-DDTHH:MM:SSZ.",
    ),
    allowed_user: Optional[List[str]] = typer.Option(None, "--allowed-user", help="Allowed user."),
    allowed_group: Optional[List[str]] = typer.Option(
        None, "--allowed-group", help="Allowed group."
    ),
    owner_email: Optional[List[str]] = typer.Option(None, "--owner-email", help="Owner email."),
    notes: str = typer.Option("", "--notes", help="Free-text notes."),
    profile: Optional[str] = typer.Option(None, "--profile", help="AWS CLI profile."),
    home_region: str = typer.Option("us-west-2", "--home-region", help="Cost-center home region."),
    table_name: str = typer.Option(
        "dayec-cost-centers", "--table-name", help="Registry table name."
    ),
) -> None:
    """Create an active cost center without synthesizing a monthly usage row."""
    from daylily_ec.aws.cost_centers import create_cost_center

    _warn_if_dayec_env_inactive()
    try:
        aws_ctx, dynamodb = _cost_center_context(profile, home_region)
        item = create_cost_center(
            dynamodb,
            name,
            monthly_cap_usd=monthly_cap_usd,
            allowed_users=allowed_user or (),
            allowed_groups=allowed_group or (),
            owner_emails=owner_email or (),
            notes=notes,
            max_usage_age_hours=max_usage_age_hours,
            active_until=active_until,
            actor_arn=aws_ctx.caller_arn,
            table_name=table_name,
        )
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)
    _emit_payload(item.to_dict(), f"Created cost center: {item.name}")


def cost_centers_ensure_active(
    name: str = typer.Argument(..., help="Exact cost-center name."),
    monthly_cap_usd: str = typer.Option(..., "--monthly-cap-usd", help="Exact monthly cap."),
    allowed_user: Optional[List[str]] = typer.Option(
        None,
        "--allowed-user",
        help="Exact allowed user; repeat for each user.",
    ),
    owner_email: Optional[List[str]] = typer.Option(
        None,
        "--owner-email",
        help="Single canonical owner email; provide exactly once.",
    ),
    profile: str = typer.Option(..., "--profile", help="Exact AWS CLI profile."),
    home_region: str = typer.Option(..., "--home-region", help="Exact registry AWS region."),
    table_name: str = typer.Option(
        "dayec-cost-centers",
        "--table-name",
        help="Existing registry table name.",
    ),
    usage_table_name: str = typer.Option(
        "dayec-cost-center-usage",
        "--usage-table-name",
        help="Existing usage table name.",
    ),
) -> None:
    """Atomically create-or-verify one exact active cost-center contract."""

    from daylily_ec.aws.cost_centers import CostCenterError, ensure_active_cost_center

    try:
        aws_ctx, dynamodb = _cost_center_context(profile, home_region)
        item, created = ensure_active_cost_center(
            dynamodb,
            name,
            monthly_cap_usd=monthly_cap_usd,
            allowed_users=allowed_user or (),
            allowed_groups=(),
            owner_emails=owner_email or (),
            notes="",
            actor_arn=aws_ctx.caller_arn,
            table_name=table_name,
            usage_table_name=usage_table_name,
        )
    except (CostCenterError, ValueError):
        click.echo("The exact active cost-center contract was not satisfied.", err=True)
        _exit_versioned_contract_error(
            schema_version="dyec.cost_center_ensure_active.v1",
            error_code="cost_center_ensure_active_failed",
            message="The exact active cost-center contract was not satisfied.",
        )
    except Exception:  # noqa: BLE001 - never surface raw provider diagnostics
        click.echo("The cost-center provider operation failed closed.", err=True)
        _exit_versioned_contract_error(
            schema_version="dyec.cost_center_ensure_active.v1",
            error_code="cost_center_provider_failed",
            message="The exact active cost-center contract was not satisfied.",
        )
    payload = {
        "schema_version": "dyec.cost_center_ensure_active.v1",
        "ok": True,
        "dyec_version": versioning.get_version(),
        "status": "complete",
        "created": created,
        "profile": aws_ctx.profile,
        "account_id": aws_ctx.account_id,
        "home_region": aws_ctx.region,
        "record": {
            "cost_center": item.name,
            "status": item.status,
            "monthly_cap_usd": str(item.monthly_cap_usd),
            "allowed_user_count": len(item.allowed_users),
            "allowed_users_sha256": hashlib.sha256(
                json.dumps(list(item.allowed_users), separators=(",", ":")).encode("utf-8")
            ).hexdigest(),
            "allowed_group_count": len(item.allowed_groups),
            "allowed_groups_sha256": hashlib.sha256(
                json.dumps(list(item.allowed_groups), separators=(",", ":")).encode("utf-8")
            ).hexdigest(),
            "owner_email_count": len(item.owner_emails),
            "owner_emails_sha256": hashlib.sha256(
                json.dumps(list(item.owner_emails), separators=(",", ":")).encode("utf-8")
            ).hexdigest(),
            "notes_empty": item.notes == "",
            "max_usage_age_hours": item.max_usage_age_hours,
            "active_until": item.active_until or None,
            "controlled_fields_sha256": hashlib.sha256(
                json.dumps(
                    {
                        "allowed_groups": list(item.allowed_groups),
                        "allowed_users": list(item.allowed_users),
                        "cost_center": item.name,
                        "monthly_cap_usd": str(item.monthly_cap_usd),
                        "notes": item.notes,
                        "owner_emails": list(item.owner_emails),
                        "status": item.status,
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest(),
        },
    }
    _emit_payload(payload, json.dumps(payload, indent=2, sort_keys=True))


def cost_centers_edit(
    name: str = typer.Argument(..., help="Cost-center name."),
    expected_updated_at: Optional[str] = typer.Option(None, "--expected-updated-at"),
    monthly_cap_usd: Optional[str] = typer.Option(
        None, "--monthly-cap-usd", help="Monthly cap in USD."
    ),
    max_usage_age_hours: Optional[int] = typer.Option(
        None,
        "--max-usage-age-hours",
        help="Replacement telemetry freshness threshold in hours (1-2160).",
    ),
    active_until: Optional[str] = typer.Option(
        None,
        "--active-until",
        help="Replacement exclusive UTC end datetime, exactly YYYY-MM-DDTHH:MM:SSZ.",
    ),
    clear_active_until: bool = typer.Option(
        False,
        "--clear-active-until",
        help="Remove the end datetime so the active cost center has no time limit.",
    ),
    allowed_user: Optional[List[str]] = typer.Option(
        None, "--allowed-user", help="Replacement allowed user list."
    ),
    allowed_group: Optional[List[str]] = typer.Option(
        None, "--allowed-group", help="Replacement allowed group list."
    ),
    owner_email: Optional[List[str]] = typer.Option(
        None, "--owner-email", help="Replacement owner email list."
    ),
    notes: Optional[str] = typer.Option(None, "--notes", help="Replacement notes."),
    status: Optional[str] = typer.Option(
        None, "--status", help="Replacement status: active or disabled."
    ),
    profile: Optional[str] = typer.Option(None, "--profile", help="AWS CLI profile."),
    home_region: str = typer.Option("us-west-2", "--home-region", help="Cost-center home region."),
    table_name: str = typer.Option(
        "dayec-cost-centers", "--table-name", help="Registry table name."
    ),
) -> None:
    """Edit provided cost-center fields."""
    from daylily_ec.aws.cost_centers import edit_cost_center

    _warn_if_dayec_env_inactive()
    try:
        aws_ctx, dynamodb = _cost_center_context(profile, home_region)
        item = edit_cost_center(
            dynamodb,
            name,
            expected_updated_at=expected_updated_at,
            monthly_cap_usd=monthly_cap_usd,
            max_usage_age_hours=max_usage_age_hours,
            active_until=active_until,
            clear_active_until=clear_active_until,
            allowed_users=allowed_user,
            allowed_groups=allowed_group,
            owner_emails=owner_email,
            notes=notes,
            status=status,
            actor_arn=aws_ctx.caller_arn,
            table_name=table_name,
        )
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)
    _emit_payload(item.to_dict(), f"Updated cost center: {item.name}")


def cost_centers_disable(
    name: str = typer.Argument(..., help="Cost-center name."),
    reason: str = typer.Option(..., "--reason", help="Disable reason."),
    profile: Optional[str] = typer.Option(None, "--profile", help="AWS CLI profile."),
    home_region: str = typer.Option("us-west-2", "--home-region", help="Cost-center home region."),
    table_name: str = typer.Option(
        "dayec-cost-centers", "--table-name", help="Registry table name."
    ),
) -> None:
    """Disable a cost center."""
    from daylily_ec.aws.cost_centers import disable_cost_center

    _warn_if_dayec_env_inactive()
    try:
        aws_ctx, dynamodb = _cost_center_context(profile, home_region)
        item = disable_cost_center(
            dynamodb,
            name,
            reason=reason,
            actor_arn=aws_ctx.caller_arn,
            table_name=table_name,
        )
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)
    _emit_payload(item.to_dict(), f"Disabled cost center: {item.name}")


def cost_centers_inspect_active(
    name: str = typer.Argument(...),
    profile: str = typer.Option(..., "--profile"),
    home_region: str = typer.Option(..., "--home-region"),
) -> None:
    """Read an existing active cost center without creating or updating any row."""
    from daylily_ec.aws.cost_centers import (
        inspect_existing_active_cost_center, existing_cost_center_digest,
    )
    try:
        ctx, client = _cost_center_context(profile, home_region)
        item = inspect_existing_active_cost_center(client, name)
    except Exception:
        _exit_versioned_contract_error(schema_version="dyec.cost_center_existing.v1",
            error_code="existing_cost_center_unavailable",
            message="Explicit existing active cost-center inspection failed closed.")
        return
    output.emit_json({"schema_version": "dyec.cost_center_existing.v1", "ok": True,
        "dyec_version": versioning.get_version(), "profile": ctx.profile,
        "account_id": ctx.account_id, "home_region": ctx.region,
        "record": {"cost_center": item.name, "status": item.status,
            "monthly_cap_usd": str(item.monthly_cap_usd), "allowed_users": list(item.allowed_users),
            "controlled_fields_sha256": existing_cost_center_digest(item),
            "max_usage_age_hours": item.max_usage_age_hours, "active_until": item.active_until or None},
        "created": False, "modified": False})


def cost_centers_show(
    name: str = typer.Argument(..., help="Cost-center name."),
    profile: Optional[str] = typer.Option(None, "--profile", help="AWS CLI profile."),
    home_region: str = typer.Option("us-west-2", "--home-region", help="Cost-center home region."),
    table_name: str = typer.Option(
        "dayec-cost-centers", "--table-name", help="Registry table name."
    ),
) -> None:
    """Show one cost center."""
    from daylily_ec.aws.cost_centers import get_cost_center

    _warn_if_dayec_env_inactive()
    try:
        _aws_ctx, dynamodb = _cost_center_context(profile, home_region)
        item = get_cost_center(dynamodb, name, table_name=table_name)
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)
    _emit_payload(item.to_dict(), json.dumps(item.to_dict(), indent=2))


def cost_centers_list(
    status: str = typer.Option("all", "--status", help="active, disabled, system, or all."),
    profile: Optional[str] = typer.Option(None, "--profile", help="AWS CLI profile."),
    home_region: str = typer.Option("us-west-2", "--home-region", help="Cost-center home region."),
    table_name: str = typer.Option(
        "dayec-cost-centers", "--table-name", help="Registry table name."
    ),
) -> None:
    """List cost centers."""
    from daylily_ec.aws.cost_centers import list_cost_centers

    _warn_if_dayec_env_inactive()
    try:
        _aws_ctx, dynamodb = _cost_center_context(profile, home_region)
        items = list_cost_centers(dynamodb, table_name=table_name, status=status)
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)
    payload = {"cost_centers": [item.to_dict() for item in items]}
    _emit_payload(payload, json.dumps(payload, indent=2))


def cost_reporting_produce(
    config_path: str = typer.Option(..., "--config", help="Absolute account reporting JSON configuration."),
    output_path: str = typer.Option(..., "--output", help="Absolute snapshot output path."),
    previous_path: Optional[str] = typer.Option(None, "--previous", help="Prior snapshot for incremental reuse."),
) -> None:
    """Collect account billing and inventory facts without changing CCenter charges."""
    from daylily_ec.aws.cost_reporting import produce
    _warn_if_dayec_env_inactive()
    try:
        payload = produce(config_path, output_path, previous_path=previous_path)
    except Exception as exc:
        _exit_headnode_error(exc)
    _emit_payload(payload, json.dumps(payload, indent=2))


def cost_reporting_sources(
    profile: str = typer.Option(..., "--profile"),
    billing_region: str = typer.Option(..., "--billing-region"),
    inventory_buckets: Optional[list[str]] = typer.Option(None, "--inventory-bucket"),
) -> None:
    """Inspect existing export and named inventory definitions for explicit configuration."""
    from daylily_ec.aws.cost_reporting import inspect_sources
    _warn_if_dayec_env_inactive()
    try:
        payload = inspect_sources(profile, billing_region, inventory_buckets or [])
    except Exception as exc:
        _exit_headnode_error(exc)
    _emit_payload(payload, json.dumps(payload, indent=2))


def cost_reporting_source_metadata(
    profile: str = typer.Option(..., "--profile"), region: str = typer.Option(..., "--region"),
    uri: str = typer.Option(..., "--uri", help="Exact source metadata object or prefix; no sequencing-data scans."),
) -> None:
    from daylily_ec.aws.cost_reporting import source_metadata
    try:
        payload = source_metadata(profile, region, uri)
    except Exception as exc:
        _exit_headnode_error(exc)
    _emit_payload(payload, json.dumps(payload, indent=2))


def cost_reporting_ensure_inventory(config_path: str = typer.Option(..., "--config")) -> None:
    from daylily_ec.aws.cost_reporting import ensure_inventory
    try:
        payload = ensure_inventory(config_path)
    except Exception as exc:
        _exit_headnode_error(exc)
    _emit_payload(payload, json.dumps(payload, indent=2))


def cost_centers_usage(
    name: Optional[str] = typer.Argument(None, help="Optional cost-center name."),
    month: str = typer.Option(..., "--month", help="Usage month YYYY-MM."),
    profile: Optional[str] = typer.Option(None, "--profile", help="AWS CLI profile."),
    home_region: str = typer.Option("us-west-2", "--home-region", help="Cost-center home region."),
    usage_table_name: str = typer.Option(
        "dayec-cost-center-usage",
        "--usage-table-name",
        help="Usage summary table name.",
    ),
) -> None:
    """Show latest monthly usage snapshot for one or all cost centers."""
    from daylily_ec.aws.cost_centers import get_cost_center_usage, list_cost_center_usage

    _warn_if_dayec_env_inactive()
    try:
        _aws_ctx, dynamodb = _cost_center_context(profile, home_region)
        if name:
            item = get_cost_center_usage(
                dynamodb,
                name,
                month=month,
                usage_table_name=usage_table_name,
                allow_missing=True,
            )
            payload: dict[str, object] = {"usage": item.to_dict() if item else None}
        else:
            payload = {
                "usage": [
                    item.to_dict()
                    for item in list_cost_center_usage(
                        dynamodb,
                        month=month,
                        usage_table_name=usage_table_name,
                    )
                ]
            }
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)
    _emit_payload(payload, json.dumps(payload, indent=2))


def cost_centers_put_usage(
    name: str = typer.Argument(..., help="Cost-center name."),
    month: str = typer.Option(..., "--month", help="Usage month YYYY-MM."),
    monthly_spend_usd: str = typer.Option(
        ...,
        "--monthly-spend-usd",
        help="Monthly spend snapshot in USD.",
    ),
    latest_processed_hour: str = typer.Option(
        ...,
        "--latest-processed-hour",
        help="Latest processed UTC hour, for example 2026-07-08T15:00:00Z.",
    ),
    profile: Optional[str] = typer.Option(None, "--profile", help="AWS CLI profile."),
    home_region: str = typer.Option("us-west-2", "--home-region", help="Cost-center home region."),
    table_name: str = typer.Option(
        "dayec-cost-centers", "--table-name", help="Registry table name."
    ),
    usage_table_name: str = typer.Option(
        "dayec-cost-center-usage",
        "--usage-table-name",
        help="Usage summary table name.",
    ),
) -> None:
    """Create or replace one monthly cost-center usage snapshot."""
    from daylily_ec.aws.cost_centers import (
        CostCenterUsage,
        get_cost_center,
        put_cost_center_usage,
        utc_now_iso,
    )

    _warn_if_dayec_env_inactive()
    try:
        _aws_ctx, dynamodb = _cost_center_context(profile, home_region)
        get_cost_center(dynamodb, name, table_name=table_name)
        item = put_cost_center_usage(
            dynamodb,
            CostCenterUsage(
                name=name,
                month=month,
                monthly_spend_usd=monthly_spend_usd,
                latest_processed_hour=latest_processed_hour,
                updated_at=utc_now_iso(),
            ),
            usage_table_name=usage_table_name,
        )
        payload: dict[str, object] = {"usage": item.to_dict()}
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)
    _emit_payload(payload, json.dumps(payload, indent=2))


def cost_centers_refresh_usage(
    name: str = typer.Argument(..., help="Dedicated cost-center name."),
    cluster: str = typer.Option(
        ...,
        "--cluster",
        help="ParallelCluster name. Must exactly equal the cost-center name.",
    ),
    month: str = typer.Option(..., "--month", help="Usage month YYYY-MM."),
    profile: Optional[str] = typer.Option(None, "--profile", help="AWS CLI profile."),
    home_region: str = typer.Option(
        "us-west-2", "--home-region", help="Cost-center DynamoDB home region."
    ),
    athena_region: str = typer.Option(
        "us-east-1", "--athena-region", help="Region containing the CUR Athena table."
    ),
    database: str = typer.Option("dayec_cur", "--database", help="CUR Glue database."),
    table: str = typer.Option("cur2_hourly", "--table", help="CUR Glue table."),
    athena_output_s3_uri: Optional[str] = typer.Option(
        None,
        "--athena-output-s3-uri",
        help=(
            "Athena query-results S3 URI. Defaults to the authenticated account's dayec-cur bucket."
        ),
    ),
    registry_table_name: str = typer.Option(
        "dayec-cost-centers", "--registry-table-name", help="Cost-center registry table."
    ),
    usage_table_name: str = typer.Option(
        "dayec-cost-center-usage", "--usage-table-name", help="Usage snapshot table."
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Query and calculate authoritative usage without writing DynamoDB.",
    ),
) -> None:
    """Refresh dedicated-cluster monthly usage from authoritative CUR rows."""
    from daylily_ec.aws.cur import CurAthenaConfig
    from daylily_ec.cost_center_refresh import refresh_dedicated_cluster_usage

    _warn_if_dayec_env_inactive()
    try:
        aws_ctx, dynamodb = _cost_center_context(profile, home_region)
        output_s3_uri = athena_output_s3_uri or (
            f"s3://dayec-cur-{aws_ctx.account_id}-us-east-1/dayec-cur/athena-results/"
        )
        result = refresh_dedicated_cluster_usage(
            athena_client=aws_ctx.session.client("athena", region_name=athena_region),
            dynamodb_client=dynamodb,
            cost_center_name=name,
            cluster_name=cluster,
            month=month,
            cur_config=CurAthenaConfig(
                database=database,
                table=table,
                output_s3_uri=output_s3_uri,
                cluster_tag_column="",
                cluster_tag_map_column="resource_tags",
                cluster_tag_key="user_parallelcluster_cluster_name",
                region_column="product_region_code",
                currency_column="line_item_currency_code",
            ),
            registry_table_name=registry_table_name,
            usage_table_name=usage_table_name,
            dry_run=dry_run,
        )
        payload = result.to_dict()
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)
    _emit_payload(payload, json.dumps(payload, indent=2))


def cost_centers_ensure_cur_export(
    profile: Optional[str] = typer.Option(None, "--profile", help="AWS CLI profile."),
    billing_region: str = typer.Option(
        "us-east-1",
        "--billing-region",
        help="BCM Data Exports home region.",
    ),
    bucket: Optional[str] = typer.Option(
        None,
        "--bucket",
        help="S3 bucket for the CUR 2.0 export. Defaults to dayec-cur-<account>-us-east-1.",
    ),
    bucket_region: str = typer.Option(
        "us-east-1",
        "--bucket-region",
        help="Region for the CUR export bucket.",
    ),
    athena_region: Optional[str] = typer.Option(
        None,
        "--athena-region",
        help="Region for Glue/Athena metadata. Defaults to --bucket-region.",
    ),
    export_name: str = typer.Option(
        "dayec-cur2-hourly",
        "--export-name",
        help="BCM Data Export name.",
    ),
    s3_prefix: str = typer.Option(
        "dayec-cur",
        "--s3-prefix",
        help="S3 prefix for delivered export data.",
    ),
    database: str = typer.Option(
        "dayec_cur",
        "--database",
        help="Glue database for Athena CUR queries.",
    ),
    table: str = typer.Option(
        "cur2_hourly",
        "--table",
        help="Glue table for Athena CUR queries.",
    ),
    athena_output_s3_uri: str = typer.Option(
        "",
        "--athena-output-s3-uri",
        help="Athena query result output URI. Defaults under the CUR bucket/prefix.",
    ),
    cluster_tag_key: str = typer.Option(
        "user_parallelcluster_cluster_name",
        "--cluster-tag-key",
        help="CUR resource_tags key used for cluster attribution.",
    ),
    update_existing_export: bool = typer.Option(
        False,
        "--update-existing-export",
        help="Explicitly update an existing same-name Data Export if its definition differs.",
    ),
    adopt_glue_table: bool = typer.Option(
        False,
        "--adopt-glue-table",
        help="Explicitly adopt an existing same-name Glue table that is not dayec-managed.",
    ),
) -> None:
    """Ensure the CUR 2.0 Data Export and Athena table used for cost-center accounting."""
    from daylily_ec.aws.context import AWSContext
    from daylily_ec.aws.cur_export import (
        CurExportConfig,
        default_cur_export_bucket,
        ensure_cur2_athena_source,
    )

    _warn_if_dayec_env_inactive()
    try:
        aws_ctx = AWSContext.build_region(billing_region, profile=profile)
        resolved_bucket = bucket or default_cur_export_bucket(aws_ctx.account_id)
        resolved_athena_region = athena_region or bucket_region
        payload = ensure_cur2_athena_source(
            s3_client=aws_ctx.session.client("s3", region_name=bucket_region),
            bcm_client=aws_ctx.client("bcm-data-exports"),
            glue_client=aws_ctx.session.client("glue", region_name=resolved_athena_region),
            config=CurExportConfig(
                account_id=aws_ctx.account_id,
                bucket=resolved_bucket,
                bucket_region=bucket_region,
                billing_region=billing_region,
                athena_region=resolved_athena_region,
                export_name=export_name,
                s3_prefix=s3_prefix,
                database=database,
                table=table,
                athena_output_s3_uri=athena_output_s3_uri,
                cluster_tag_key=cluster_tag_key,
            ),
            update_existing_export=update_existing_export,
            adopt_glue_table=adopt_glue_table,
        )
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)
    _emit_payload(payload, json.dumps(payload, indent=2, sort_keys=True))


def preflight(
    region_az: Optional[str] = context_option(
        "aws_region_az",
        None,
        "--region-az",
        help="AWS region + availability zone (e.g. us-west-2b).",
        required=True,
    ),
    profile: Optional[str] = typer.Option(
        None,
        "--profile",
        help="AWS CLI profile. Defaults to AWS_PROFILE env var.",
    ),
    analysis_results_sync_mode: Optional[str] = typer.Option(
        None, "--analysis-results-sync-mode", help="Results DRA mode: bidirectional (default) or export-only.",
    ),
    allow_nonempty_analysis_results_prefix: bool = typer.Option(
        False, "--allow-nonempty-analysis-results-prefix",
        help="Admit existing data under this cluster's exact results prefix. Applies to this invocation only.",
    ),
    sequencing_data_s3_uri: Optional[str] = typer.Option(
        None, "--sequencing-data-s3-uri", help="Sequencing S3 root. Required unless the create configuration supplies it.",
    ),
    config: Optional[str] = typer.Option(
        None,
        "--config",
        help="Path to daylily config YAML.",
    ),
    pass_on_warn: bool = typer.Option(
        False,
        "--pass-on-warn",
        help="Treat warnings as non-fatal.",
    ),
    debug: bool = typer.Option(
        False,
        "--debug",
        help="Enable debug output.",
    ),
    non_interactive: bool = typer.Option(
        False,
        "--non-interactive",
        help="Disable interactive prompts.",
    ),
) -> None:
    """Run preflight validation only (no cluster creation)."""

    from daylily_ec.workflow.create_cluster import run_preflight_only

    _warn_if_dayec_env_inactive()
    if debug:
        logging.basicConfig(level=logging.DEBUG)

    output.action("Running preflight for %s ..." % region_az)
    rc = run_preflight_only(
        region_az,
        profile=profile,
        config_path=config,
        analysis_results_sync_mode=analysis_results_sync_mode,
        allow_nonempty_analysis_results_prefix=allow_nonempty_analysis_results_prefix,
        sequencing_data_s3_uri=sequencing_data_s3_uri,
        pass_on_warn=pass_on_warn,
        debug=debug,
        non_interactive=non_interactive,
    )
    raise typer.Exit(rc)


def drift(
    state_file: str = typer.Option(
        ...,
        "--state-file",
        help="Path to a state JSON file from a previous run.",
    ),
    profile: Optional[str] = typer.Option(
        None,
        "--profile",
        help="AWS CLI profile.",
    ),
    debug: bool = typer.Option(
        False,
        "--debug",
        help="Enable debug output.",
    ),
) -> None:
    """Check for drift against a previous run's state."""

    from daylily_ec.aws.context import AWSContext
    from daylily_ec.state.drift import run_drift_check
    from daylily_ec.state.models import StateRecord
    from daylily_ec.workflow.create_cluster import (
        EXIT_AWS_FAILURE,
        EXIT_DRIFT,
        EXIT_SUCCESS,
    )

    _warn_if_dayec_env_inactive()
    if debug:
        logging.basicConfig(level=logging.DEBUG)

    state_path = Path(state_file)
    if not state_path.is_file():
        output.error("State file not found: %s" % state_file)
        raise typer.Exit(EXIT_AWS_FAILURE)

    state = StateRecord.model_validate_json(state_path.read_text(encoding="utf-8"))
    output.action("Checking drift for cluster '%s' ..." % state.cluster_name)

    region_az = state.region_az or "%sa" % state.region
    try:
        aws_ctx = AWSContext.build(region_az, profile=profile)
    except RuntimeError as exc:
        output.error("AWS context failed: %s" % exc)
        raise typer.Exit(EXIT_AWS_FAILURE) from exc

    report = run_drift_check(
        state,
        cfn_client=aws_ctx.client("cloudformation"),
        budgets_client=aws_ctx.client("budgets"),
        sns_client=aws_ctx.client("sns"),
        scheduler_client=aws_ctx.client("scheduler"),
        account_id=aws_ctx.account_id,
    )

    payload = json.loads(json.dumps(report.__dict__, default=str))
    if _json_mode():
        output.emit_json(payload)
    else:
        output.detail(json.dumps(payload, indent=2, default=str))

    if report.has_drift:
        output.warn("Drift detected.")
        raise typer.Exit(EXIT_DRIFT)

    output.success("No drift detected.")
    raise typer.Exit(EXIT_SUCCESS)


def cluster_info(
    region: Optional[str] = context_option(
        "aws_region",
        None,
        "--region",
        help="AWS region to query (e.g. us-west-2).",
        required=True,
    ),
    profile: Optional[str] = typer.Option(
        None,
        "--profile",
        help="AWS CLI profile. Defaults to AWS_PROFILE env var.",
    ),
) -> None:
    """List ParallelCluster clusters and their status."""

    _warn_if_dayec_env_inactive()
    resolved_profile = profile or os.environ.get("AWS_PROFILE", "")
    if not resolved_profile:
        output.error("AWS_PROFILE is not set. Use --profile or export AWS_PROFILE.")
        raise typer.Exit(1)

    env = dict(os.environ)
    env["AWS_PROFILE"] = resolved_profile

    try:
        proc = subprocess.run(
            ["pcluster", "list-clusters", "--region", region],
            capture_output=True,
            text=True,
            env=env,
        )
    except FileNotFoundError:
        output.error("pcluster CLI not found on PATH.")
        raise typer.Exit(1)

    if proc.returncode != 0:
        output.error("pcluster list-clusters failed: %s" % proc.stderr.strip())
        raise typer.Exit(1)

    try:
        clusters_json = json.loads(proc.stdout) if proc.stdout.strip() else {}
    except json.JSONDecodeError:
        output.error("Failed to parse list-clusters output: %s" % proc.stdout[:200])
        raise typer.Exit(1)

    cluster_names = [item["clusterName"] for item in clusters_json.get("clusters", [])]
    if not cluster_names:
        _emit_payload({"region": region, "clusters": []}, "No clusters found in %s." % region)
        raise typer.Exit(0)

    rows: list[dict[str, str]] = []
    for name in cluster_names:
        try:
            desc_proc = subprocess.run(
                ["pcluster", "describe-cluster", "--region", region, "-n", name],
                capture_output=True,
                text=True,
                env=env,
            )
        except FileNotFoundError:
            rows.append({"name": name, "status": "ERROR", "ip": "N/A"})
            continue

        if desc_proc.returncode != 0:
            rows.append({"name": name, "status": "ERROR", "ip": "N/A"})
            continue

        try:
            details = json.loads(desc_proc.stdout) if desc_proc.stdout.strip() else {}
        except json.JSONDecodeError:
            details = {}

        rows.append(
            {
                "name": name,
                "status": details.get("clusterStatus", "N/A"),
                "ip": details.get("headNode", {}).get("publicIpAddress", "N/A"),
            }
        )

    payload = {"region": region, "clusters": rows}
    if _json_mode():
        output.emit_json(payload)
        return

    output.heading("Clusters in %s" % region)
    header = "%-30s %-20s %-15s" % ("CLUSTER_NAME", "STATUS", "PUBLIC_IP")
    sep = "%s %s %s" % ("\u2500" * 30, "\u2500" * 20, "\u2500" * 15)
    output.print_text(header)
    output.print_text(sep)
    for row in rows:
        output.print_text("%-30s %-20s %-15s" % (row["name"], row["status"], row["ip"]))


def _normalize_cluster_list_regions(regions: List[str]) -> list[str]:
    normalized = [region.strip() for region in regions if region.strip()]
    if not normalized:
        output.error("At least one --region value is required.")
        raise typer.Exit(1)
    return normalized


def cluster_list(
    regions: Optional[List[str]] = context_option(
        "aws_region",
        None,
        "--region",
        help="AWS region to query. Repeat --region once per requested region.",
        required=True,
    ),
    profile: Optional[str] = typer.Option(
        None,
        "--profile",
        help="AWS CLI profile. Defaults to AWS_PROFILE env var.",
    ),
    verbose: bool = typer.Option(
        False,
        "--verbose",
        help="Include live Slurm job counts, running controllers, status, headnode configuration, and timestamps (requires headnode SSM access).",
    ),
    details: bool = typer.Option(
        False,
        "--details",
        help="Include raw pcluster describe payloads in JSON output. Implies --verbose table columns.",
    ),
) -> None:
    """List ParallelCluster clusters in one or more regions."""

    from daylily_ec.scripts.common import CommandError

    _warn_if_dayec_env_inactive()
    try:
        resolved_profile = _resolved_aws_profile(profile)
        requested_regions = _normalize_cluster_list_regions(regions)
        rows: list[dict[str, Any]] = []
        for region in requested_regions:
            payload = _run_pcluster_json(
                ["pcluster", "list-clusters", "--region", region],
                profile=resolved_profile,
                region=region,
            )
            rows.extend(
                _cluster_rows_from_list(
                    payload,
                    profile=resolved_profile,
                    region=region,
                    details=details,
                    verbose=verbose,
                )
            )
    except CommandError as exc:
        _exit_headnode_error(exc)

    result = {
        "schema_version": "dyec.cluster.list.v1",
        "ok": True,
        "dyec_version": versioning.get_version(),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "profile": resolved_profile,
        "regions": requested_regions,
        "clusters": rows,
    }
    if _json_mode():
        output.emit_json(result)
        return
    _emit_cluster_table(
        requested_regions,
        rows,
        verbose=verbose,
        include_instance=details,
    )


def cluster_describe(
    region: Optional[str] = context_option(
        "aws_region",
        None,
        "--region",
        help="AWS region to query (e.g. us-west-2).",
        required=True,
    ),
    cluster: str = typer.Option(
        ...,
        "--cluster",
        "--cluster-name",
        help="ParallelCluster name.",
    ),
    profile: Optional[str] = typer.Option(
        None,
        "--profile",
        help="AWS CLI profile. Defaults to AWS_PROFILE env var.",
    ),
) -> None:
    """Return the full pcluster describe-cluster payload."""

    from daylily_ec.scripts.common import CommandError

    _warn_if_dayec_env_inactive()
    try:
        payload = _describe_cluster_payload(
            profile=_resolved_aws_profile(profile),
            region=region,
            cluster=cluster,
        )
    except CommandError as exc:
        _exit_headnode_error(exc)

    if _json_mode():
        output.emit_json(payload)
        return
    typer.echo(json.dumps(payload, indent=2, sort_keys=False))


def cluster_inspect(
    region: Optional[str] = context_option(
        "aws_region",
        None,
        "--region",
        help="Exact AWS region for the target cluster.",
        required=True,
    ),
    cluster: str = typer.Option(..., "--cluster", "--cluster-name", help="Exact cluster name."),
    profile: Optional[str] = typer.Option(None, "--profile", help="Exact AWS CLI profile."),
    region_az: Optional[str] = typer.Option(
        None,
        "--region-az",
        help="Exact region/AZ required when an accounting topology is included.",
    ),
    accounting_stack_name: Optional[str] = typer.Option(
        None,
        "--accounting-stack-name",
        help="Exact regional accounting provider stack; never discovered.",
    ),
    accounting_privatelink_stack_name: Optional[str] = typer.Option(
        None,
        "--accounting-privatelink-stack-name",
        help="Exact existing PrivateLink bridge; omit only for direct same-VPC mode.",
    ),
) -> None:
    """Return cohesive bounded cluster, FSx, cost, health, and accounting evidence."""

    from daylily_ec.aws.context import AWSContext
    from daylily_ec.cluster_inspection import (
        CLUSTER_INSPECTION_SCHEMA,
        ClusterInspectionError,
        build_cluster_inspection,
    )
    from daylily_ec.workflow.inspect_slurm_accounting import inspect_slurm_accounting

    _warn_if_dayec_env_inactive()
    try:
        resolved_profile = _resolved_aws_profile(profile)
        details = _describe_cluster_payload(
            profile=resolved_profile,
            region=str(region),
            cluster=cluster,
        )
        topology_requested = any(
            value is not None
            for value in (region_az, accounting_stack_name, accounting_privatelink_stack_name)
        )
        accounting_payload: dict[str, Any] | None = None
        if topology_requested:
            if not region_az or not accounting_stack_name:
                raise ClusterInspectionError(
                    "accounting inspection requires exact --region-az and --accounting-stack-name"
                )
            try:
                accounting_payload = inspect_slurm_accounting(
                    profile=resolved_profile,
                    region_az=region_az,
                    expected_accounting_stack_name=accounting_stack_name,
                    expected_privatelink_stack_name=accounting_privatelink_stack_name or "",
                ).to_payload()
            except Exception as exc:  # noqa: BLE001 - never expose raw provider errors
                raise ClusterInspectionError(
                    "The exact Slurm-accounting inspection is unavailable"
                ) from exc
            accounting_payload["compute_fleet_state"] = details.get("computeFleetStatus")
            accounting_payload["sacct_verified"] = False
            accounting_payload["sacct_status"] = "FAILED"
            head_node = details.get("headNode")
            instance_id = (
                str(head_node.get("instanceId") or "").strip()
                if isinstance(head_node, Mapping)
                else ""
            )
            if not instance_id:
                accounting_payload["sacct_status"] = "HEADNODE_ID_UNAVAILABLE"
            elif str(details.get("computeFleetStatus") or "").strip() != "RUNNING":
                accounting_payload["sacct_status"] = "COMPUTE_FLEET_NOT_RUNNING"
            else:
                from daylily_ec.aws.ssm import run_shell, wait_for_ssm_online
                from daylily_ec.workflow.postcreate_slurm_accounting import (
                    ACCOUNTING_VERIFICATION_COMMAND,
                )

                try:
                    wait_for_ssm_online(
                        instance_id,
                        str(region),
                        profile=resolved_profile,
                        timeout=120,
                    )
                    run_shell(
                        instance_id,
                        str(region),
                        ACCOUNTING_VERIFICATION_COMMAND,
                        profile=resolved_profile,
                        as_user="ubuntu",
                        timeout=120,
                        comment="Inspect Slurm accounting read-only",
                    )
                except Exception:  # noqa: BLE001 - emit one bounded status only
                    accounting_payload["sacct_status"] = "FAILED"
                else:
                    accounting_payload["sacct_verified"] = True
                    accounting_payload["sacct_status"] = "VERIFIED"
        aws_ctx = AWSContext.build_region(str(region), profile=resolved_profile)
        payload = build_cluster_inspection(
            cluster_name=cluster,
            region=str(region),
            profile=resolved_profile,
            details=details,
            ec2_client=aws_ctx.client("ec2"),
            cloudformation_client=aws_ctx.client("cloudformation"),
            fsx_client=aws_ctx.client("fsx"),
            cloudwatch_client=aws_ctx.client("cloudwatch"),
            cost_explorer_client=aws_ctx.client("ce"),
            accounting=accounting_payload,
        )
    except (ClusterInspectionError, ValueError, RuntimeError) as exc:
        _exit_versioned_contract_error(
            schema_version=CLUSTER_INSPECTION_SCHEMA,
            error_code="cluster_inspection_failed",
            message=str(exc),
        )
    except Exception:  # noqa: BLE001 - no raw provider errors in this public receipt
        _exit_versioned_contract_error(
            schema_version=CLUSTER_INSPECTION_SCHEMA,
            error_code="cluster_inspection_provider_failed",
            message="The exact cluster inspection could not be constructed.",
        )
    _emit_payload(payload, json.dumps(payload, indent=2, sort_keys=True))


def cluster_wait_sequencing_inputs(
    profile: str = typer.Option(..., "--profile", help="Exact AWS profile."),
    region: str = typer.Option(..., "--region", help="Exact AWS region."),
    cluster: str = typer.Option(..., "--cluster", help="Exact existing cluster name."),
    stack_arn: str = typer.Option(..., "--stack-arn", help="Exact original CloudFormation stack ARN."),
    file_system_id: str = typer.Option(..., "--file-system-id", help="Exact existing FSx filesystem."),
    association_id: str = typer.Option(..., "--association-id", help="Exact startup sequencing DRA."),
    source_s3_uri: str = typer.Option(..., "--source-s3-uri", help="Exact configured sequencing S3 root."),
    receipt_file: Path = typer.Option(..., "--receipt-file", help="New local receipt; never an original failed receipt."),
    timeout_seconds: int = typer.Option(7200, "--timeout-seconds", min=2400),
) -> None:
    """Recheck startup sequencing readiness without changing AWS or hydrating inputs."""
    from daylily_ec.sequencing_data import wait_cluster_sequencing_inputs

    try:
        payload = wait_cluster_sequencing_inputs(
            profile=profile, region=region, cluster=cluster, stack_arn=stack_arn,
            file_system_id=file_system_id, association_id=association_id,
            source_s3_uri=source_s3_uri, receipt_path=receipt_file,
            timeout_seconds=timeout_seconds,
            status_callback=None if _json_mode() else output.print_text,
        )
    except Exception as exc:
        _exit_headnode_error(exc)
    _emit_payload(payload, json.dumps(payload, indent=2, sort_keys=True))


def cluster_wait(
    region: Optional[str] = context_option(
        "aws_region",
        None,
        "--region",
        help="AWS region to query (e.g. us-west-2).",
        required=True,
    ),
    cluster: str = typer.Option(
        ...,
        "--cluster",
        "--cluster-name",
        help="ParallelCluster name.",
    ),
    profile: Optional[str] = typer.Option(
        None,
        "--profile",
        help="AWS CLI profile. Defaults to AWS_PROFILE env var.",
    ),
    status: str = typer.Option(
        "CREATE_COMPLETE",
        "--status",
        help="Cluster status to wait for.",
    ),
    timeout: int = typer.Option(
        3600,
        "--timeout",
        help="Maximum seconds to wait.",
    ),
    poll_interval: int = typer.Option(
        30,
        "--poll-interval",
        help="Seconds between polls.",
    ),
) -> None:
    """Wait until a ParallelCluster cluster reaches a target status."""

    from daylily_ec.scripts.common import CommandError

    _warn_if_dayec_env_inactive()
    try:
        resolved_profile = _resolved_aws_profile(profile)
    except CommandError as exc:
        _exit_headnode_error(exc)
    target_status = status.strip()
    deadline = time.time() + timeout
    terminal_failure_prefixes = ("CREATE_FAILED", "DELETE_FAILED", "UPDATE_FAILED", "ROLLBACK")

    while True:
        try:
            payload = _describe_cluster_payload(
                profile=resolved_profile,
                region=region,
                cluster=cluster,
            )
        except CommandError as exc:
            _exit_headnode_error(exc)

        current_status = str(payload.get("clusterStatus") or "")
        if current_status == target_status:
            result = {
                "schema_version": "dyec.cluster.wait.v1",
                "ok": True,
                "dyec_version": versioning.get_version(),
                "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "profile": resolved_profile,
                "cluster": cluster,
                "region": region,
                "status": current_status,
                "headnode_instance_id": (
                    payload.get("headNode", {}).get("instanceId")
                    if isinstance(payload.get("headNode"), dict)
                    else None
                ),
            }
            if _json_mode():
                output.emit_json(result)
            else:
                output.success(f"Cluster '{cluster}' reached {current_status}.")
            return

        if current_status.startswith(terminal_failure_prefixes):
            output.error(
                "Cluster '%s' entered terminal status %s before %s."
                % (cluster, current_status, target_status)
            )
            raise typer.Exit(1)

        if time.time() >= deadline:
            output.error(
                "Timed out waiting for cluster '%s' to reach %s; last status was %s."
                % (cluster, target_status, current_status or "UNKNOWN")
            )
            raise typer.Exit(1)

        if not _json_mode():
            output.print_text("Status: %s" % (current_status or "UNKNOWN"))
        time.sleep(max(poll_interval, 1))


def cluster_exclude_instance_types(
    cluster: str = typer.Option(..., "--cluster", help="Exact ParallelCluster name."),
    region: str = typer.Option(..., "--region", help="Exact AWS region."),
    profile: str = typer.Option(..., "--profile", help="Exact AWS profile."),
    instance_type: List[str] = typer.Option(..., "--instance-type", help="Exact type to exclude; repeat for each type."),
    expected_source_sha256: str = typer.Option(..., "--expected-source-sha256"),
    output_dir: Path = typer.Option(..., "--output-dir", help="Absent or empty private receipt directory."),
    apply: bool = typer.Option(False, "--apply", help="Apply the reviewed update after provider validation."),
    expected_update_sha256: Optional[str] = typer.Option(None, "--expected-update-sha256"),
    timeout_seconds: int = typer.Option(5400, "--timeout-seconds", min=1),
) -> None:
    """Remove exact instance types; live updates require a stopped compute fleet."""
    from daylily_ec.workflow.cluster_instance_exclusions import (
        SCHEMA, InstanceExclusionError, run_instance_exclusions,
    )

    _warn_if_dayec_env_inactive()
    try:
        payload = run_instance_exclusions(
            cluster=cluster, region=region, profile=profile, instance_types=instance_type,
            expected_source_sha256=expected_source_sha256, output_dir=output_dir,
            apply=apply, expected_update_sha256=expected_update_sha256,
            timeout_seconds=timeout_seconds,
        )
    except InstanceExclusionError as exc:
        _exit_versioned_contract_error(
            schema_version=SCHEMA, error_code="instance_exclusion_failed", message=str(exc),
        )
    if _json_mode():
        output.emit_json(payload)
        return
    output.print_text(f"Cluster: {cluster}; affected queues: {', '.join(payload['affected_queues'])}")
    output.print_text(f"Submitted: {payload['update_submitted']}; verified: {payload['verified']}")
    output.print_text(f"Receipt: {output_dir / 'receipt.json'}")


def cluster_max_count(
    cluster: str = typer.Option(..., "--cluster", help="Exact ParallelCluster name."),
    region: Optional[str] = context_option(
        "aws_region",
        None,
        "--region",
        help="Exact AWS region containing the cluster.",
        required=True,
    ),
    profile: str = typer.Option(..., "--profile", help="Exact AWS CLI profile."),
    max_count: Optional[int] = typer.Option(
        None,
        "--max-count",
        min=1,
        help="MaxCount to set on every compute resource.",
    ),
    resource_max_count: Optional[List[str]] = typer.Option(
        None,
        "--resource-max-count",
        help="Repeat exact queue/resource=count for every compute resource instead of --max-count.",
    ),
    expected_resource_count: int = typer.Option(
        ...,
        "--expected-resource-count",
        min=1,
        help="Fail unless the live cluster has exactly this many compute resources.",
    ),
    expected_source_sha256: str = typer.Option(
        ...,
        "--expected-source-sha256",
        help="Approved SHA-256 of the exact live source configuration.",
    ),
    expected_cluster_status: str = typer.Option(
        ...,
        "--expected-cluster-status",
        click_type=click.Choice(["CREATE_COMPLETE", "UPDATE_COMPLETE"], case_sensitive=True),
        help="Exact stable source state expected before the update.",
    ),
    output_dir: Path = typer.Option(
        ...,
        "--output-dir",
        help="Explicit absent or empty directory for the update config and receipt.",
    ),
    apply: bool = typer.Option(
        False,
        "--apply",
        help=(
            "Submit after the provider dry run. Increases may run while jobs continue; "
            "decreases retain the zero-controller, zero-Slurm-job requirement."
        ),
    ),
    timeout_seconds: int = typer.Option(
        5400,
        "--timeout-seconds",
        min=1,
        help="Maximum seconds to wait for exact post-update verification.",
    ),
    poll_interval_seconds: int = typer.Option(
        30,
        "--poll-interval-seconds",
        min=1,
        help="Seconds between bounded update verification polls.",
    ),
) -> None:
    """Set every compute-resource MaxCount through one guarded cluster update."""

    from daylily_ec.workflow.cluster_max_count import (
        CLUSTER_MAX_COUNT_SCHEMA,
        ClusterMaxCountError,
        run_cluster_max_count_update,
    )

    _warn_if_dayec_env_inactive()
    try:
        counts = None
        if resource_max_count is not None:
            counts = {}
            for item in resource_max_count:
                key, separator, value = item.partition("=")
                if not separator or key.count("/") != 1 or not value.isdecimal() or key in counts:
                    raise ClusterMaxCountError("Use distinct exact queue/resource=positive-count entries.")
                counts[key] = int(value)
        result = run_cluster_max_count_update(
            cluster_name=cluster,
            region=str(region),
            profile=profile,
            max_count=max_count,
            resource_max_counts=counts,
            expected_resource_count=expected_resource_count,
            expected_source_sha256=expected_source_sha256,
            expected_cluster_status=expected_cluster_status,
            output_dir=output_dir,
            apply=apply,
            timeout_seconds=timeout_seconds,
            poll_interval_seconds=poll_interval_seconds,
        )
    except ClusterMaxCountError as exc:
        _exit_versioned_contract_error(
            schema_version=CLUSTER_MAX_COUNT_SCHEMA,
            error_code="cluster_max_count_failed",
            message=str(exc),
        )
    except Exception:  # noqa: BLE001 - never expose raw provider errors
        _exit_versioned_contract_error(
            schema_version=CLUSTER_MAX_COUNT_SCHEMA,
            error_code="internal_error",
            message="Unexpected DYEC cluster MaxCount update failure.",
        )

    payload = result.to_payload()
    if _json_mode():
        output.emit_json(payload)
        return
    output.heading("Cluster compute-resource MaxCount")
    output.print_text(f"Cluster:   {payload['cluster']}")
    output.print_text(f"Resources: {payload['expected_resource_count']}")
    output.print_text(f"MaxCount:  {payload['max_count'] if payload['max_count'] is not None else 'per resource'}")
    output.print_text(f"Dry run:   {str(payload['provider_dry_run_validated']).lower()}")
    output.print_text(f"Submitted: {str(payload['update_submitted']).lower()}")
    output.print_text(f"Status:    {payload['final_cluster_status']}")
    if payload["dry_run_only"]:
        output.success("Exact MaxCount update dry run validated; no cluster update was submitted.")
    else:
        output.success("All compute-resource MaxCount values were updated and verified.")


def cluster_update_queues(
    cluster: str = typer.Option(..., "--cluster"),
    region: str = typer.Option(..., "--region"),
    profile: str = typer.Option(..., "--profile"),
    configuration: Path = typer.Option(..., "--configuration", exists=True, dir_okay=False),
    queue: list[str] = typer.Option(..., "--queue", help="Repeat for each exact NVMe queue to add/expand."),
    template_queue: str = typer.Option(..., "--template-queue", help="Existing selected queue whose RHEL/image/IAM/network settings new queues must retain."),
    max_count: int = typer.Option(..., "--max-count", min=1),
    expected_source_sha256: str = typer.Option(..., "--expected-source-sha256"),
    expected_source_resource_count: int = typer.Option(..., "--expected-source-resource-count", min=1),
    expected_target_resource_count: int = typer.Option(..., "--expected-target-resource-count", min=1),
    availability_zone: str = typer.Option(..., "--availability-zone"),
    output_dir: Path = typer.Option(..., "--output-dir"),
    pcluster_backport_manifest: Optional[Path] = typer.Option(None, "--pcluster-backport-manifest"),
    cpu_handoff_script_uri: Optional[str] = typer.Option(None, "--cpu-nvme-handoff-script-s3-uri", help="Explicit immutable first-boot CPU NVMe prepare/verify script; other queue actions stay exact."),
    cpu_handoff_script_sha256: Optional[str] = typer.Option(None, "--cpu-nvme-handoff-script-sha256", help="SHA256 of the exact reviewed S3 handoff script."),
    cpu_handoff_drain_running_fleet: bool = typer.Option(False, "--cpu-handoff-drain-running-fleet", help="Only exact bootstrap changes in existing empty CPU queues under unchanged DRAIN; preserve unselected jobs."),
    preserved_fsx_id: Optional[str] = typer.Option(None, "--preserved-fsx-id"),
    preserved_fsx_capacity_gib: Optional[int] = typer.Option(None, "--preserved-fsx-capacity-gib", min=1),
    expected_update_sha256: Optional[str] = typer.Option(None, "--expected-update-sha256"),
    apply: bool = typer.Option(False, "--apply"),
    global_spot_max_cost: float = typer.Option(9.99, "--global-spot-max-cost"),
    spot_cost_limit_pct: float = typer.Option(1.70, "--spot-cost-limit-pct"),
    write_spot_pricing_warn_threshold: float = typer.Option(8.00, "--write-spot-pricing-warn-threshold"),
    timeout_seconds: int = typer.Option(5400, "--timeout-seconds", min=1),
) -> None:
    """Preview/apply exact CPU queues, with an explicit empty-CPU DRAIN handoff mode."""
    from daylily_ec.workflow.cluster_queue_update import (
        SCHEMA,
        ClusterQueueUpdateError,
        run_queue_update,
    )

    _warn_if_dayec_env_inactive()
    try:
        payload = run_queue_update(
            cluster=cluster, region=region, profile=profile, configuration=configuration,
            queues=queue, template_queue=template_queue, max_count=max_count, expected_source_sha256=expected_source_sha256,
            expected_source_resource_count=expected_source_resource_count,
            expected_target_resource_count=expected_target_resource_count,
            availability_zone=availability_zone, output_dir=output_dir,
            pcluster_backport_manifest=pcluster_backport_manifest,
            cpu_handoff_script_uri=cpu_handoff_script_uri,
            cpu_handoff_script_sha256=cpu_handoff_script_sha256,
            cpu_handoff_drain_running_fleet=cpu_handoff_drain_running_fleet,
            preserved_fsx_id=preserved_fsx_id,
            preserved_fsx_capacity_gib=preserved_fsx_capacity_gib,
            expected_update_sha256=expected_update_sha256, apply=apply,
            global_spot_max_cost=global_spot_max_cost, spot_cost_limit_pct=spot_cost_limit_pct,
            write_spot_pricing_warn_threshold=write_spot_pricing_warn_threshold,
            timeout_seconds=timeout_seconds,
        )
    except (ClusterQueueUpdateError, ValueError, OSError) as exc:
        _exit_versioned_contract_error(schema_version=SCHEMA, error_code="cluster_queue_update_failed",
                                       message=str(exc))
    if _json_mode():
        output.emit_json(payload)
        return
    output.print_text(f"Cluster: {cluster}; selected queues: {', '.join(queue)}")
    output.print_text(f"Submitted: {payload['update_submitted']}; verified: {payload['verified']}")
    output.print_text(f"Receipt: {output_dir / 'receipt.json'}")


def cluster_compute_fleet(
    cluster: str = typer.Option(
        ...,
        "--cluster",
        help="Exact ParallelCluster name.",
    ),
    region: Optional[str] = context_option(
        "aws_region",
        None,
        "--region",
        help="AWS region containing the exact cluster.",
        required=True,
    ),
    profile: str = typer.Option(
        ...,
        "--profile",
        help="Exact AWS CLI profile for every fleet operation.",
    ),
    status: str = typer.Option(
        ...,
        "--status",
        click_type=click.Choice(
            ["STOP_REQUESTED", "START_REQUESTED"],
            case_sensitive=True,
        ),
        help="Exact compute-fleet request state.",
    ),
    wait_for: str = typer.Option(
        ...,
        "--wait-for",
        click_type=click.Choice(["STOPPED", "RUNNING"], case_sensitive=True),
        help="Exact terminal state paired with --status.",
    ),
    drain: bool = typer.Option(
        False,
        "--drain",
        help=(
            "For STOP_REQUESTED, wait for controllers/jobs to become empty naturally; "
            "never cancel or signal work."
        ),
    ),
    timeout_seconds: int = typer.Option(
        1200,
        "--timeout-seconds",
        min=1,
        help="Maximum seconds for idle proof and terminal-state wait.",
    ),
    poll_interval_seconds: int = typer.Option(
        30,
        "--poll-interval-seconds",
        min=1,
        help="Seconds between bounded idle/state polls.",
    ),
    pcluster_backport_manifest: Optional[Path] = typer.Option(
        None, "--pcluster-backport-manifest", exists=True, dir_okay=False,
        help="Explicit qualified ParallelCluster manifest for an AlmaLinux cluster.",
    ),
) -> None:
    """Request or reclaim one guarded compute-fleet transition."""

    from daylily_ec.workflow.compute_fleet import (
        COMPUTE_FLEET_SCHEMA,
        ComputeFleetOperationError,
        run_compute_fleet_transition,
    )

    _warn_if_dayec_env_inactive()
    try:
        executable = "pcluster"
        if pcluster_backport_manifest is not None:
            from daylily_ec.pcluster.backport import load_operational_backport
            from daylily_ec.workflow.cluster_max_count import _describe, download_cluster_configuration

            backport = load_operational_backport(pcluster_backport_manifest)
            executable = str(backport.cli_executable)
            details = _describe(cluster_name=cluster, region=region, profile=profile,
                                pcluster_executable=executable)
            configuration, _, _ = download_cluster_configuration(details)
            if (region != backport.image_region
                    or configuration.get("Image", {}).get("Os") != "almalinux8"
                    or configuration["Image"].get("CustomAmi") != backport.image_ami_id
                    or configuration.get("DevSettings", {}).get("Cookbook", {}).get("ChefCookbook") != backport.cookbook_bundle_uri):
                raise ComputeFleetOperationError("Cluster differs from the explicitly qualified ParallelCluster manifest.")
        result = run_compute_fleet_transition(
            cluster_name=cluster,
            region=region,
            profile=profile,
            pcluster_executable=executable,
            request_status=status,
            wait_for_status=wait_for,
            drain=drain,
            timeout_seconds=timeout_seconds,
            poll_interval_seconds=poll_interval_seconds,
        )
    except ComputeFleetOperationError as exc:
        _exit_versioned_contract_error(
            schema_version=COMPUTE_FLEET_SCHEMA,
            error_code="compute_fleet_operation_failed",
            message=str(exc),
        )
    except Exception:  # noqa: BLE001
        _exit_versioned_contract_error(
            schema_version=COMPUTE_FLEET_SCHEMA,
            error_code="internal_error",
            message="Unexpected DYEC compute-fleet operation failure.",
        )

    payload = result.to_payload()
    if _json_mode():
        output.emit_json(payload)
        return

    output.heading("Compute fleet transition")
    output.print_text(f"Cluster:   {payload['cluster']}")
    output.print_text(f"Region:    {payload['region']}")
    output.print_text(f"Initial:   {payload['initial_status']}")
    output.print_text(f"Final:     {payload['final_status']}")
    output.print_text(f"Submitted: {str(payload['request_submitted']).lower()}")
    output.success(f"Compute fleet reached {payload['final_status']}.")


def _emit_cluster_tags_text(payload: dict[str, Any]) -> None:
    cluster = payload["cluster"]
    region = payload["region"]
    if payload["dry_run"]:
        output.heading(f"Cluster tag dry-run: {cluster} ({region})")
    elif payload["updated"]:
        output.heading(f"Cluster tags updated: {cluster} ({region})")
    else:
        output.heading(f"Cluster tags: {cluster} ({region})")
    output.print_text(f"Stack:  {payload['stack_id']}")
    output.print_text(f"Status: {payload['stack_status']}")
    if payload["set"]:
        output.print_text(
            "Set:    " + ", ".join(f"{k}={v}" for k, v in sorted(payload["set"].items()))
        )
    if payload["deleted"]:
        output.print_text("Delete: " + ", ".join(payload["deleted"]))
    if payload["updated"] and payload["waited"]:
        output.print_text("Update: complete")
    elif payload["updated"]:
        output.print_text("Update: requested")
    elif payload["dry_run"]:
        output.print_text("Update: not submitted")
    else:
        output.print_text("Update: no changes")

    output.print_text("")
    output.print_text("%-42s %s" % ("KEY", "VALUE"))
    output.print_text("%s %s" % ("-" * 42, "-" * 32))
    for key, value in sorted(payload["after"].items()):
        output.print_text("%-42s %s" % (key, value))


def cluster_tags(
    region: Optional[str] = context_option(
        "aws_region",
        None,
        "--region",
        help="AWS region to query (e.g. us-west-2).",
        required=True,
    ),
    cluster: str = typer.Option(
        ...,
        "--cluster",
        "--cluster-name",
        help="ParallelCluster name.",
    ),
    profile: Optional[str] = typer.Option(
        None,
        "--profile",
        help="AWS CLI profile. Defaults to AWS_PROFILE env var.",
    ),
    set_values: Optional[List[str]] = typer.Option(
        None,
        "--set",
        metavar="KEY=VALUE",
        help="Set or replace a cluster tag. Repeat for multiple tags.",
    ),
    delete_values: Optional[List[str]] = typer.Option(
        None,
        "--delete",
        metavar="KEY",
        help="Delete an existing cluster tag. Repeat for multiple tags.",
    ),
    wait: bool = typer.Option(
        True,
        "--wait/--no-wait",
        help="Wait for the CloudFormation tag update to complete.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Show the requested tag result without updating AWS.",
    ),
) -> None:
    """List or edit tags on the CloudFormation stack backing a cluster."""

    import boto3

    from daylily_ec.aws.cluster_tags import (
        ClusterTagError,
        parse_tag_assignments,
        parse_tag_deletions,
        stack_id_from_describe_cluster,
        update_cluster_stack_tags,
    )
    from daylily_ec.scripts.common import CommandError

    _warn_if_dayec_env_inactive()
    try:
        resolved_profile = _resolved_aws_profile(profile)
        describe_payload = _describe_cluster_payload(
            profile=resolved_profile,
            region=region,
            cluster=cluster,
        )
        stack_id = stack_id_from_describe_cluster(describe_payload)
        set_tags = parse_tag_assignments(set_values)
        delete_keys = parse_tag_deletions(delete_values)
        cfn_client = boto3.Session(
            profile_name=resolved_profile,
            region_name=region,
        ).client("cloudformation")
        result = update_cluster_stack_tags(
            cfn_client,
            stack_id=stack_id,
            set_tags=set_tags,
            delete_keys=delete_keys,
            wait=wait,
            dry_run=dry_run,
        )
    except (ClusterTagError, CommandError) as exc:
        _exit_headnode_error(exc)

    payload = {
        "schema_version": "dyec.cluster.tags.v1",
        "ok": True,
        "dyec_version": versioning.get_version(),
        "profile": resolved_profile,
        **result.to_payload(cluster=cluster, region=region),
    }
    if _json_mode():
        output.emit_json(payload)
        return
    _emit_cluster_tags_text(payload)


def cluster_repair_linked_fsx_tags(
    cluster: str = typer.Option(..., "--cluster", help="Exact existing cluster name."),
    region: str = typer.Option(..., "--region", help="Exact cluster region."),
    profile: str = typer.Option(..., "--profile", help="Explicit AWS profile."),
    file_system_id: str = typer.Option(..., "--file-system-id", help="Exact retained FSx identity."),
    plan_file: Path = typer.Option(..., "--plan-file", help="Protected local plan path."),
    template_s3_prefix: str = typer.Option("", "--template-s3-prefix", help="Explicit immutable template destination for planning."),
    set_values: Optional[List[str]] = typer.Option(None, "--set", help="Exact target KEY=VALUE tags for planning."),
    apply: bool = typer.Option(False, "--apply", help="Execute only the reviewed no-replacement change set."),
    expected_plan_sha256: str = typer.Option("", "--expected-plan-sha256", help="Required reviewed plan SHA for apply."),
    review_existing: bool = typer.Option(False, "--review-existing", help="Review the exact retained, unexecuted preview; create no duplicate change set."),
    protect_replacements: bool = typer.Option(False, "--protect-replacements", help="Require AWS stack-policy denial of every replacement/deletion before execution."),
) -> None:
    """Plan/apply removal of an inapplicable zero-backup field on S3-linked FSx."""
    from daylily_ec.workflow.linked_fsx_tags import SCHEMA, LinkedFsxTagRepairError, run_repair

    _warn_if_dayec_env_inactive()
    try:
        payload = run_repair(cluster=cluster, region=region, profile=profile,
                file_system_id=file_system_id, plan_file=plan_file,
                template_s3_prefix=template_s3_prefix, set_values=set_values,
                apply=apply, expected_plan_sha256=expected_plan_sha256,
                review_existing=review_existing, protect_replacements=protect_replacements)
    except LinkedFsxTagRepairError as exc:
        _exit_versioned_contract_error(schema_version=SCHEMA,
                error_code="linked_fsx_tag_repair_refused", message=str(exc))
    except Exception as exc:
        _exit_versioned_contract_error(schema_version=SCHEMA,
                error_code="linked_fsx_tag_repair_failed",
                message=f"{type(exc).__name__}: native repair did not complete; retain the plan and inspect provider evidence before retry")
    if _json_mode():
        output.emit_json(payload)
    else:
        output.print_text(json.dumps(payload, indent=2, default=str))


def export(
    cluster_name: Optional[str] = typer.Option(
        None,
        "--cluster-name",
        "--cluster",
        help="ParallelCluster name used to resolve the FSx file system.",
    ),
    fsx_file_system_id: Optional[str] = typer.Option(
        None,
        "--fsx-file-system-id",
        help="Explicit FSx file system id. Required when --cluster is omitted.",
    ),
    source_path: str = typer.Option(
        ...,
        "--source-path",
        help="Completed analysis directory under /fsx/analysis_results/<executing-entity>/<analysis-id>/.",
    ),
    destination_s3_uri: str = typer.Option(
        ...,
        "--destination-s3-uri",
        help="S3 URI backing the temporary export DRA.",
    ),
    region: Optional[str] = context_option(
        "aws_region",
        None,
        "--region",
        help="AWS region where the FSx filesystem lives.",
        required=True,
    ),
    output_dir: Path = typer.Option(
        ...,
        "--output-dir",
        help="Directory where fsx_export.yaml will be written.",
    ),
    profile: Optional[str] = typer.Option(
        None,
        "--profile",
        help="AWS CLI profile. Defaults to AWS_PROFILE env var.",
    ),
    verbose: bool = typer.Option(
        False,
        "--verbose",
        help="Enable verbose export logging.",
    ),
    wait: bool = typer.Option(True, "--wait/--no-wait", help="Wait for DRA/task/detach."),
    timeout_seconds: int = typer.Option(3600, "--timeout-seconds", help="Wait timeout."),
    delete_data_in_file_system: bool = typer.Option(
        False,
        "--delete-data-in-file-system",
        help=(
            "Delete the exported source data from FSx when detaching the temporary "
            "export DRA after a successful export task."
        ),
    ),
    export_kind: str = typer.Option(
        "analysis",
        "--export-kind",
        help=(
            "Payload contract: analysis, runtime-asset for one immutable "
            "runtime_assets/cached_envs entry, or shared-reference for one "
            "complete analysis root published under an explicit resource namespace."
        ),
    ),
    destination_policy: str = typer.Option(
        "new",
        "--destination-policy",
        help=(
            "Destination admission: new requires an empty exact prefix; "
            "update-existing explicitly allows existing objects for analysis exports "
            "and only adds or replaces objects for new or modified FSx files. "
            "S3 deletion is never supported."
        ),
    ),
    attempt_id: Optional[str] = typer.Option(None, "--attempt-id", help="Resume one retained native export attempt; never submit a replacement for unknown work."),
) -> None:
    """Export FSx outputs through an explicit DRA and immutable S3 receipt."""

    from daylily_ec.workflow.export_data import (
        RUNTIME_ASSET_EXPORT_KIND,
        SHARED_REFERENCE_EXPORT_KIND,
        ExportOptions,
        configure_logging,
        run_export_workflow,
    )

    _warn_if_dayec_env_inactive()
    normalized_export_kind = export_kind.strip().lower().replace("-", "_")
    if normalized_export_kind not in {
        "analysis",
        RUNTIME_ASSET_EXPORT_KIND,
        SHARED_REFERENCE_EXPORT_KIND,
    }:
        raise typer.BadParameter(
            "must be analysis, runtime-asset, or shared-reference",
            param_hint="--export-kind",
        )
    configure_logging(verbose)
    rc = run_export_workflow(
        ExportOptions(
            cluster_name=cluster_name,
            fsx_file_system_id=fsx_file_system_id,
            source_path=source_path,
            destination_s3_uri=destination_s3_uri,
            region=region,
            profile=profile,
            output_dir=output_dir.expanduser().resolve(),
            wait=wait,
            timeout_seconds=timeout_seconds,
            delete_data_in_file_system=delete_data_in_file_system,
            export_kind=normalized_export_kind,
            destination_policy=destination_policy,
            attempt_id=attempt_id,
        )
    )
    raise typer.Exit(rc)


def _emit_export_payload(payload: Any, *, text: str) -> None:
    if _json_mode():
        output.emit_json(payload)
        return
    typer.echo(text)


def runtime_cache_export(
    cluster_name: str = typer.Option(
        ...,
        "--cluster",
        "--cluster-name",
        help="ParallelCluster whose generation-scoped runtime caches will be saved.",
    ),
    executing_entity: str = typer.Option(
        ...,
        "--executing-entity",
        help="Owner segment for the fresh /fsx/analysis_results staging root.",
    ),
    cache_export_id: str = typer.Option(
        ...,
        "--cache-export-id",
        help="Immutable execution segment for the fresh runtime-cache staging root.",
    ),
    destination_s3_uri: str = typer.Option(
        ...,
        "--destination-s3-uri",
        help=("Empty non-overlapping S3 prefix ending in <executing-entity>/<cache-export-id>/."),
    ),
    region: Optional[str] = context_option(
        "aws_region",
        None,
        "--region",
        help="AWS region for the cluster and FSx.",
        required=True,
    ),
    output_dir: Path = typer.Option(
        ...,
        "--output-dir",
        help="New local directory for runtime_cache_export.yaml and the DRA receipt.",
    ),
    human_requestor: str = typer.Option(
        ...,
        "--human-requestor",
        help="Human requestor recorded in the analysis-root lock and visit evidence.",
    ),
    profile: Optional[str] = typer.Option(
        None,
        "--profile",
        help="AWS CLI profile. Defaults to AWS_PROFILE when omitted.",
    ),
    cache_user: str = typer.Option(
        "ubuntu",
        "--cache-user",
        help="Generation-scoped cache owner: ubuntu, daylily, or ec2-user.",
    ),
    container_entry: List[str] = typer.Option(
        [],
        "--container-entry",
        help="Publish only this exact real container cache filename; repeat for multiple images. Excludes Conda environments and unselected images.",
    ),
    stage_timeout_seconds: int = typer.Option(
        7200,
        "--stage-timeout-seconds",
        help="SSM timeout for cp -a staging on the headnode.",
    ),
    export_timeout_seconds: int = typer.Option(
        5400,
        "--export-timeout-seconds",
        help="Timeout for the FSx DRA attach, export task, and safe detach.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Render the immutable staging and DRA plan without AWS or FSx mutations.",
    ),
) -> None:
    """Save complete runtime caches to S3 exclusively through an FSx DRA."""

    from daylily_ec.runtime_cache_export import (
        RuntimeCacheExportError,
        RuntimeCacheExportOptions,
        run_runtime_cache_export,
    )

    try:
        payload = run_runtime_cache_export(
            RuntimeCacheExportOptions(
                cluster_name=cluster_name,
                executing_entity=executing_entity,
                cache_export_id=cache_export_id,
                destination_s3_uri=destination_s3_uri,
                region=region,
                profile=profile,
                output_dir=output_dir.expanduser().resolve(),
                human_requestor=human_requestor,
                cache_user=cache_user,
                container_entries=tuple(container_entry),
                stage_timeout_seconds=stage_timeout_seconds,
                export_timeout_seconds=export_timeout_seconds,
                dry_run=dry_run,
            )
        )
        _emit_export_payload(
            payload,
            text=(
                f"Runtime-cache export {payload['status']}: {payload['stage_root']}\n"
                f"Transport: {payload['transport']}\n"
                f"S3 destination: {payload['destination_s3_uri']}"
            ),
        )
    except (RuntimeCacheExportError, ValueError) as exc:
        _exit_headnode_error(exc)


def exports_inspect(
    cluster_name: str = typer.Option(..., "--cluster-name", "--cluster"),
    fsx_file_system_id: str = typer.Option(..., "--fsx-file-system-id"),
    source_path: str = typer.Option(..., "--source-path"),
    destination_s3_uri: str = typer.Option(..., "--destination-s3-uri"),
    destination_analysis_id: str = typer.Option(..., "--destination-analysis-id"),
    started_after: str = typer.Option(..., "--started-after"),
    started_before: str = typer.Option(..., "--started-before"),
    native_inventory_manifest: Optional[Path] = typer.Option(
        None, "--native-inventory-manifest",
        help="Supplied complete native source inventory; verify fresh FSx and S3 without a DayOA receipt.",
    ),
    expected_inventory_sha256: Optional[str] = typer.Option(
        None, "--expected-inventory-sha256", help="Exact supplied native manifest SHA-256; required with its path.",
    ),
    verification_phase: str = typer.Option(
        "detached", "--verification-phase",
        help="detached proves completed preserving export; native attached verifies inventory before detach and reports incomplete.",
    ),
    mapped_root_representation: Optional[str] = typer.Option(
        None, "--mapped-root-representation",
        help="Native-only dra-prefix: retain source root metadata in evidence, require no S3 prefix object. Unspecified requires root object.",
    ),
    pre_export_inventory_manifest: Optional[Path] = typer.Option(
        None, "--pre-export-inventory-manifest",
        help="Explicit genuine pre-export native inventory enabling exact pre/post directory-atime evidence; post inventory remains required.",
    ),
    expected_pre_export_inventory_sha256: Optional[str] = typer.Option(
        None, "--expected-pre-export-inventory-sha256", help="Exact pre-export inventory file SHA-256, paired with its path.",
    ),
    task_id: Optional[str] = typer.Option(None, "--task-id", help="Exact existing successful task, required to disambiguate repeated exports."),
    association_id: Optional[str] = typer.Option(
        None, "--association-id", help="Exact retained output DRA; requires both explicit association creation-window bounds and --task-id."),
    association_started_after: Optional[str] = typer.Option(
        None, "--association-started-after", help="Start of the supplied original DRA creation window, at most six hours."),
    association_started_before: Optional[str] = typer.Option(
        None, "--association-started-before", help="End of the supplied original DRA creation window; no later than selected task creation."),
    attempt_id: Optional[str] = typer.Option(None, "--attempt-id", help="Also append this verified inspection to the matching existing native attempt; never backfill history."),
    region: Optional[str] = context_option("aws_region", None, "--region", required=True),
    profile: Optional[str] = context_option("aws_profile", None, "--profile", required=True),
) -> None:
    """Read-only prove one completed transfer after its caller lost the receipt."""

    from daylily_ec.workflow.export_data import inspect_completed_export

    try:
        native_options = {}
        if verification_phase not in {"attached", "detached"}:
            raise ValueError("--verification-phase must be attached or detached")
        if (native_inventory_manifest is None) != (expected_inventory_sha256 is None):
            raise ValueError("Both --native-inventory-manifest and --expected-inventory-sha256 are required")
        if (pre_export_inventory_manifest is None) != (expected_pre_export_inventory_sha256 is None):
            raise ValueError("Both --pre-export-inventory-manifest and --expected-pre-export-inventory-sha256 are required")
        if pre_export_inventory_manifest is not None and native_inventory_manifest is None:
            raise ValueError("Pre-export inventory requires explicit native post inventory")
        if mapped_root_representation is not None:
            if native_inventory_manifest is None:
                raise ValueError("--mapped-root-representation requires explicit native inventory")
            if mapped_root_representation != "dra-prefix":
                raise ValueError("--mapped-root-representation must be dra-prefix when supplied")
        if native_inventory_manifest is not None:
            from daylily_ec.export_inventory import (
                SOURCE_PROBE_TIMEOUT_SECONDS, build_scan_script, load_manifest, parse_scan_output,
            )

            manifest, digest = load_manifest(native_inventory_manifest.expanduser(), str(expected_inventory_sha256))

            def source_probe(mount_name):
                from daylily_ec.aws.ssm import resolve_remote_user
                _, _, _, target = _resolve_headnode_cli_target(profile=profile, region=region, cluster=cluster_name)
                remote_user = resolve_remote_user(target.instance_id, str(region), profile=profile, as_user="auto")
                return _run_headnode_semantic_script(
                    profile=profile, region=region, cluster=cluster_name,
                    script=lambda remote_user: build_scan_script(
                        source_path, mount_name,
                        exclude_export_history=manifest.get("export_history_exclusion") is not None,
                        remote_user=remote_user,
                    ), parser=parse_scan_output,
                    comment="DYEC read-only exact native export inventory", timeout=SOURCE_PROBE_TIMEOUT_SECONDS,
                )
            native_options = {"native_inventory": manifest, "native_inventory_sha256": digest,
                              "source_inventory_probe": source_probe, "verification_phase": verification_phase,
                              "mapped_root_representation": mapped_root_representation}
            if pre_export_inventory_manifest is not None:
                pre_manifest, pre_digest = load_manifest(pre_export_inventory_manifest.expanduser(), str(expected_pre_export_inventory_sha256))
                native_options.update(pre_export_inventory=pre_manifest, pre_export_inventory_sha256=pre_digest)
        elif verification_phase != "detached":
            raise ValueError("--verification-phase attached requires explicit native inventory")
        payload = inspect_completed_export(
            cluster_name=cluster_name,
            fsx_file_system_id=fsx_file_system_id,
            source_path=source_path,
            destination_s3_uri=destination_s3_uri,
            destination_analysis_id=destination_analysis_id,
            started_after=started_after,
            started_before=started_before,
            region=str(region),
            profile=profile,
            expected_task_id=task_id,
            expected_association_id=association_id,
            association_started_after=association_started_after,
            association_started_before=association_started_before,
            **native_options,
        )
        if attempt_id:
            from daylily_ec.export_attempts import ExportHistoryError, open_export_history, record_inspection
            history = open_export_history(source_path=source_path, cluster_name=cluster_name,
                                          region=str(region), profile=profile)
            attempts = [e for e in history.read()["events"] if e["attempt_id"] == attempt_id]
            if not attempts or attempts[-1].get("task_id") != payload.get("task_id"):
                raise ExportHistoryError("inspection does not match the specified retained attempt; no history was invented")
            payload["export_history_update"] = record_inspection(history, payload)
        _emit_export_payload(
            payload,
            text=(
                (f"Native inventory verified before detach: {payload['task_id']}\n"
                 if verification_phase == "attached" else f"Completed export verified: {payload['task_id']}\n")
                +
                f"S3 destination: {payload['destination_s3_uri']}"
                + (f"\nWarning: {len(payload['warnings'])} S3 directories have timestamp differences; "
                   "retain the inventory and warning receipt for restoration."
                   if payload.get("warnings") else "")
            ),
        )
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def exports_reconcile_directory_metadata(
    request_file: Path = typer.Argument(..., help="Exact file-based native inspection request."),
    expected_request_sha256: str = typer.Option(..., "--expected-request-sha256"),
    receipt_file: Path = typer.Option(..., "--receipt-file", help="New durable local receipt outside the frozen source."),
    agent_id: str = typer.Option(..., "--agent-id", help="Exact current native source-lock owner."),
    apply: bool = typer.Option(False, "--apply", help="Copy the reviewed directory timestamp metadata, then run the full strict inspector."),
    expected_plan_sha256: Optional[str] = typer.Option(None, "--expected-plan-sha256"),
    region: str = context_option("aws_region", None, "--region", required=True),
    profile: str = context_option("aws_profile", None, "--profile", required=True),
) -> None:
    """Reconcile stale timestamps on existing S3 directories; never delete or alter source times."""
    import hashlib
    from daylily_ec.aws.context import AWSContext
    from daylily_ec.export_directory_metadata import reconcile_directory_metadata
    from daylily_ec.export_inventory import SOURCE_PROBE_TIMEOUT_SECONDS, build_scan_script, load_manifest, parse_scan_output
    from daylily_ec.headnode_observability import _script
    from daylily_ec.workflow.export_data import analysis_headnode_path, inspect_completed_export, normalize_export_source_path

    try:
        if request_file.is_symlink() or not request_file.is_file():
            raise ValueError("Reconciliation request must be an explicit regular file")
        raw = request_file.read_bytes()
        if len(raw) > 256 * 1024 or hashlib.sha256(raw).hexdigest() != expected_request_sha256:
            raise ValueError("Reconciliation request size or SHA256 mismatch")
        request = json.loads(raw)
        required = {"schema_version", "cluster_name", "fsx_file_system_id", "source_path",
                    "destination_s3_uri", "destination_analysis_id", "started_after", "started_before",
                    "native_inventory_manifest", "expected_inventory_sha256", "pre_export_inventory_manifest",
                    "expected_pre_export_inventory_sha256", "expected_task_id", "mapped_root_representation"}
        association_keys = {"expected_association_id", "association_started_after", "association_started_before"}
        if not isinstance(request, dict):
            raise ValueError("Invalid exact directory metadata reconciliation request")
        retained_association = request.get("schema_version") == "dyec.exports.directory_metadata.request.v2"
        expected_keys = required | association_keys if retained_association else required
        if (set(request) != expected_keys
                or request.get("schema_version") not in {
                    "dyec.exports.directory_metadata.request.v1", "dyec.exports.directory_metadata.request.v2"}
                or not all(isinstance(value, str) and value for value in request.values())
                or request["mapped_root_representation"] != "dra-prefix"):
            raise ValueError("Invalid exact directory metadata reconciliation request")
        cluster = request["cluster_name"]
        root = analysis_headnode_path(normalize_export_source_path(request["source_path"])).rstrip("/")
        if str(receipt_file.expanduser().resolve()).startswith(root + "/"):
            raise ValueError("Receipt must remain outside the frozen source")
        manifest, digest = load_manifest(Path(request["native_inventory_manifest"]), request["expected_inventory_sha256"])
        pre, pre_digest = load_manifest(Path(request["pre_export_inventory_manifest"]), request["expected_pre_export_inventory_sha256"])
        ctx = AWSContext.build_region(region, profile=profile)
        fsx, s3, cloudtrail = ctx.client("fsx"), ctx.client("s3"), ctx.client("cloudtrail")

        def probe(mount_name):
            return _run_headnode_semantic_script(
                profile=profile, region=region, cluster=cluster,
                script=lambda remote_user: build_scan_script(root, mount_name, remote_user=remote_user),
                parser=parse_scan_output, comment="DYEC directory metadata exact source inventory",
                timeout=SOURCE_PROBE_TIMEOUT_SECONDS)

        def lock_probe():
            body = ("import json, subprocess\n"
                    f"root={root!r}\n"
                    "status=json.loads(subprocess.check_output(['dyec','--json','analysis','lock','status','--analysis-root',root],text=True))\n"
                    "lock=status['owner']\n"
                    f"if not lock or lock.get('agent_id') != {agent_id!r}:\n raise SystemExit('Exact source-lock owner required')\n"
                    "jobs=subprocess.check_output(['squeue','--noheader','--format=%Z'],text=True).splitlines()\n"
                    "if any(p.strip()==root or p.strip().startswith(root+'/') for p in jobs):\n raise SystemExit('Source workflow still active')\n"
                    "print('__DYEC_DIRECTORY_LOCK__='+json.dumps({'ok':True,'root':root,'agent_id':lock['agent_id']}))\n")

            def parse_lock(output):
                rows = [line.split("=", 1)[1] for line in output.splitlines() if line.startswith("__DYEC_DIRECTORY_LOCK__=")]
                if len(rows) != 1 or json.loads(rows[0]).get("ok") is not True:
                    raise ValueError("Exact directory metadata source-lock proof missing")
                return json.loads(rows[0])
            return _run_headnode_semantic_script(
                profile=profile, region=region, cluster=cluster,
                script=lambda remote_user: _script(body, remote_user=remote_user), parser=parse_lock,
                comment="DYEC directory metadata source ownership/activity gate", timeout=120)

        inspection = {key: request[key] for key in (
            "cluster_name", "fsx_file_system_id", "source_path", "destination_s3_uri",
            "destination_analysis_id", "started_after", "started_before", "expected_task_id",
            "mapped_root_representation")}
        if retained_association:
            inspection.update({key: request[key] for key in association_keys})
        inspection.update(region=region, profile=profile, fsx_client=fsx, s3_client=s3,
                          cloudtrail_client=cloudtrail, native_inventory=manifest,
                          native_inventory_sha256=digest, pre_export_inventory=pre,
                          pre_export_inventory_sha256=pre_digest, source_inventory_probe=probe,
                          verification_phase="attached")
        payload = reconcile_directory_metadata(
            client=s3, inspect_export=lambda **kw: inspect_completed_export(**inspection, **kw),
            source_lock_probe=lock_probe, apply=apply, expected_plan_sha256=expected_plan_sha256,
            receipt_file=receipt_file.expanduser())
        _emit_export_payload(payload, text=f"Directory metadata reconciliation {payload['status']}; FSx/S3 data retained")
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def exports_changes(
    cluster_name: str = typer.Option(..., "--cluster"),
    fsx_file_system_id: str = typer.Option(..., "--fsx-file-system-id"),
    source_path: str = typer.Option(..., "--source-path"),
    destination_s3_uri: str = typer.Option(..., "--destination-s3-uri"),
    destination_analysis_id: str = typer.Option(..., "--destination-analysis-id"),
    since: str = typer.Option(..., "--since", help="Start time of the last successful export."),
    region: str = context_option("aws_region", None, "--region", required=True),
    profile: Optional[str] = typer.Option(None, "--profile"),
    max_entries: int = typer.Option(100000, "--max-entries", min=1, max=100000),
) -> None:
    """Check one retained analysis for new exportable results without exporting."""
    from daylily_ec.export_changes import build_export_changes_script, parse_export_changes_output
    from daylily_ec.workflow.export_data import preflight_export
    try:
        preflight = preflight_export(
            cluster_name=cluster_name, fsx_file_system_id=fsx_file_system_id,
            source_path=source_path, destination_s3_uri=destination_s3_uri,
            destination_analysis_id=destination_analysis_id, region=region, profile=profile,
            destination_policy="update-existing",
        )
        scan = _run_headnode_semantic_script(
            profile=profile, region=region, cluster=cluster_name,
            script=build_export_changes_script(source_path, since=since, max_entries=max_entries),
            parser=parse_export_changes_output, comment="DYEC read-only export changes", timeout=300,
        )
        if scan["headnode_path"] != preflight["headnode_path"]:
            raise ValueError("Export change inspection source identity mismatch")
        payload = {**preflight, **scan, "schema_version": "dyec.exports.changes.v1",
                   "operation": "changes", "since": since}
        if preflight["destination_empty"] and scan["scanned_entries"]:
            payload["has_new_results"] = True
            payload["reason"] = "destination_empty"
        _emit_export_payload(payload, text=("New results found" if payload["has_new_results"] else "No new results"))
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def exports_preflight(
    cluster_name: Optional[str] = typer.Option(None, "--cluster-name", "--cluster"),
    fsx_file_system_id: Optional[str] = typer.Option(None, "--fsx-file-system-id"),
    source_path: str = typer.Option(..., "--source-path"),
    destination_s3_uri: str = typer.Option(..., "--destination-s3-uri"),
    destination_analysis_id: Optional[str] = typer.Option(
        None,
        "--destination-analysis-id",
    ),
    export_kind: str = typer.Option(
        "analysis",
        "--export-kind",
        help="Payload contract: analysis or shared-reference.",
    ),
    region: Optional[str] = context_option("aws_region", None, "--region", required=True),
    profile: Optional[str] = typer.Option(None, "--profile"),
    destination_policy: str = typer.Option(
        "new",
        "--destination-policy",
        help=(
            "Use new for an empty prefix or explicit update-existing for an "
            "additive or replacement-only analysis export."
        ),
    ),
) -> None:
    """Read-only validate an exact, non-overlapping export destination."""

    from daylily_ec.workflow.export_data import (
        SHARED_REFERENCE_EXPORT_KIND,
        preflight_export,
    )

    try:
        normalized_export_kind = export_kind.strip().lower().replace("-", "_")
        if normalized_export_kind not in {"analysis", SHARED_REFERENCE_EXPORT_KIND}:
            raise ValueError("--export-kind must be analysis or shared-reference")
        payload = preflight_export(
            cluster_name=cluster_name,
            fsx_file_system_id=fsx_file_system_id,
            source_path=source_path,
            destination_s3_uri=destination_s3_uri,
            destination_analysis_id=destination_analysis_id,
            export_kind=normalized_export_kind,
            destination_policy=destination_policy,
            region=str(region),
            profile=profile,
        )
        _emit_export_payload(
            payload,
            text=(
                f"Export preflight passed: {payload['headnode_path']}\n"
                f"Destination policy: {payload['destination_policy']}\n"
                f"S3 destination empty: {payload['destination_empty']}\n"
                f"S3 destination: {payload['destination_s3_uri']}\n"
                "No overlapping DRA found; no mutation attempted"
            ),
        )
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def exports_attach(
    cluster_name: Optional[str] = typer.Option(None, "--cluster-name", "--cluster"),
    fsx_file_system_id: Optional[str] = typer.Option(None, "--fsx-file-system-id"),
    source_path: str = typer.Option(..., "--source-path"),
    destination_s3_uri: str = typer.Option(..., "--destination-s3-uri"),
    region: Optional[str] = context_option("aws_region", None, "--region", required=True),
    profile: Optional[str] = typer.Option(None, "--profile"),
    wait: bool = typer.Option(True, "--wait/--no-wait"),
    timeout_seconds: int = typer.Option(900, "--timeout-seconds"),
    destination_policy: str = typer.Option(
        "new",
        "--destination-policy",
        help=(
            "Use new for an empty prefix or explicit update-existing for a "
            "nonempty analysis-export prefix."
        ),
    ),
) -> None:
    """Attach a temporary output DRA to a completed analysis directory."""

    from daylily_ec.workflow.export_data import attach_export_dra

    try:
        record = attach_export_dra(
            cluster_name=cluster_name,
            fsx_file_system_id=fsx_file_system_id,
            source_path=source_path,
            destination_s3_uri=destination_s3_uri,
            region=region,
            profile=profile,
            wait=wait,
            timeout_seconds=timeout_seconds,
            destination_policy=destination_policy,
        )
        export_payload = {
            "schema_version": "dyec.exports.attach.v1",
            "ok": True,
            "operation": "attach",
            **record.to_payload(),
        }
        _emit_export_payload(
            export_payload,
            text=(
                f"Export DRA attached: {record.association_id}\n"
                f"Headnode path: {record.headnode_path}\n"
                f"S3 destination: {record.destination_s3_uri}"
            ),
        )
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def exports_history(
    cluster_name: str = typer.Option(..., "--cluster", "--cluster-name"),
    source_path: str = typer.Option(..., "--source-path"),
    region: Optional[str] = context_option("aws_region", None, "--region", required=True),
    profile: Optional[str] = typer.Option(None, "--profile"),
) -> None:
    """Read native in-root attempt history; absent history remains unknown."""
    from daylily_ec.export_attempts import open_export_history
    try:
        history = open_export_history(source_path=source_path, cluster_name=cluster_name,
                                      region=str(region), profile=profile)
        payload = history.read()
        _emit_export_payload(payload, text=json.dumps(payload, indent=2))
    except Exception as exc:
        _exit_headnode_error(exc)


def exports_recover_failed_claim(
    cluster_name: str = typer.Option(..., "--cluster", "--cluster-name"),
    source_path: str = typer.Option(..., "--source-path"),
    attempt_id: str = typer.Option(..., "--attempt-id", help="Exact retained terminal quota-rejected attempt."),
    expected_workflow_owner_id: str = typer.Option(..., "--expected-workflow-owner-id", help="Exact owner from that native attempt history."),
    region: Optional[str] = context_option("aws_region", None, "--region", required=True),
    profile: Optional[str] = typer.Option(None, "--profile"),
) -> None:
    """Release a proven quota-rejected journal claim without FSx/S3 operations."""
    from daylily_ec.export_attempts import open_export_history
    from daylily_ec.versioning import get_version
    try:
        history = open_export_history(source_path=source_path, cluster_name=cluster_name,
                                      region=str(region), profile=profile)
        event = history.recover_failed_workflow(attempt_id, expected_workflow_owner_id)
        payload = {"schema_version": "dyec.exports.recover_failed_claim.v1", "ok": True,
                   "operation": "recover_failed_claim", "export_client_dyec_version": get_version(),
                   "fsx_mutation_attempted": False, "s3_mutation_attempted": False,
                   "event": event}
        _emit_export_payload(payload, text=json.dumps(payload, indent=2))
    except Exception as exc:
        _exit_headnode_error(exc)


def exports_prepare(
    cluster_name: str = typer.Option(..., "--cluster", "--cluster-name"),
    source_path: str = typer.Option(..., "--source-path"),
    destination_s3_uri: str = typer.Option(..., "--destination-s3-uri"),
    region: Optional[str] = context_option("aws_region", None, "--region", required=True),
    profile: Optional[str] = typer.Option(None, "--profile"),
) -> None:
    """Initialize an attempt before a frozen payload inventory; submit no provider work."""
    from daylily_ec.export_attempts import open_export_history
    from daylily_ec.workflow.export_data import normalize_export_source_path, validate_export_destination_s3_uri
    try:
        source = normalize_export_source_path(source_path)
        destination = validate_export_destination_s3_uri(destination_s3_uri, source_path=source,
                                                        cluster_name=cluster_name)
        history = open_export_history(source_path=source, cluster_name=cluster_name,
                                      region=str(region), profile=profile)
        payload = history.begin({"source_path": source, "destination_s3_uri": destination,
            "export_kind": "analysis", "selected_scope": {"task_paths": [source], "manifest_identifiers": None}})
        _emit_export_payload({**payload, "provider_work_submitted": False}, text=f"Prepared attempt: {payload['attempt_id']}")
    except Exception as exc:
        _exit_headnode_error(exc)


def exports_status(
    cluster_name: str = typer.Option(..., "--cluster", "--cluster-name"),
    source_path: str = typer.Option(..., "--source-path"),
    attempt_id: str = typer.Option(..., "--attempt-id"),
    task_id: Optional[str] = typer.Option(None, "--task-id", help="Bind an uncertain submission only after exact provider tag/scope checks."),
    release_inactive_owner: Optional[str] = typer.Option(None, "--release-inactive-owner", help="Explicitly attest this exact workflow owner UUID is inactive and release only its metadata ownership; never submits or detaches work."),
    region: Optional[str] = context_option("aws_region", None, "--region", required=True),
    profile: Optional[str] = typer.Option(None, "--profile"),
) -> None:
    """Observe one retained attempt once; never launch a replacement task."""
    from daylily_ec.export_attempts import open_export_history, reconcile_attempt
    from daylily_ec.workflow.export_data import _create_session
    try:
        history = open_export_history(source_path=source_path, cluster_name=cluster_name,
                                      region=str(region), profile=profile)
        payload = reconcile_attempt(history, attempt_id, _create_session(str(region), profile).client("fsx"),
                                    task_id=task_id)
        if release_inactive_owner:
            payload = history.release_workflow(attempt_id, release_inactive_owner,
                                               reason="operator explicitly attested the exact owner is inactive")
        _emit_export_payload(payload, text=json.dumps(payload, indent=2))
    except Exception as exc:
        _exit_headnode_error(exc)


def exports_run(
    cluster_name: Optional[str] = typer.Option(None, "--cluster-name", "--cluster"),
    fsx_file_system_id: Optional[str] = typer.Option(None, "--fsx-file-system-id"),
    source_path: str = typer.Option(..., "--source-path"),
    destination_s3_uri: str = typer.Option(..., "--destination-s3-uri"),
    region: Optional[str] = context_option("aws_region", None, "--region", required=True),
    profile: Optional[str] = typer.Option(None, "--profile"),
    wait: bool = typer.Option(True, "--wait/--no-wait"),
    timeout_seconds: int = typer.Option(3600, "--timeout-seconds"),
    attempt_id: Optional[str] = typer.Option(None, "--attempt-id", help="Resume exactly this existing native export attempt."),
) -> None:
    """Run an FSx task exporting new or changed entries from one analysis directory."""

    from daylily_ec.workflow.export_data import (
        _create_session,
        resolve_export_fsx_id,
        run_export_task,
    )

    terminal_failure = False
    try:
        session = _create_session(region, profile)
        client = session.client("fsx")
        resolved_fsx_id = resolve_export_fsx_id(
            client,
            cluster_name=cluster_name,
            fsx_file_system_id=fsx_file_system_id,
        )
        from daylily_ec.run_mounts import describe_data_repository_associations
        from daylily_ec.workflow.export_data import require_manual_export_compatible
        for association in describe_data_repository_associations(
            client, filters=[{"Name": "file-system-id", "Values": [resolved_fsx_id]}],
        ):
            require_manual_export_compatible(association)
        payload = run_export_task(
            fsx_file_system_id=resolved_fsx_id,
            source_path=source_path,
            destination_s3_uri=destination_s3_uri,
            cluster_name=cluster_name,
            wait=wait,
            timeout_seconds=timeout_seconds,
            fsx_client=client,
            region=region,
            profile=profile,
            attempt_id=attempt_id,
        )
        payload["fsx_file_system_id"] = resolved_fsx_id
        terminal_failure = payload["task_lifecycle"] in {"FAILED", "CANCELED"}
        payload = {
            "schema_version": "dyec.exports.run.v1",
            "ok": not terminal_failure,
            "operation": "run",
            **payload,
        }
        if terminal_failure:
            payload["error"] = "fsx_export_task_terminal_failure"
        _emit_export_payload(
            payload,
            text=(
                f"Export task {'failed' if terminal_failure else 'started'}: {payload['task_id']}\n"
                f"Lifecycle: {payload['task_lifecycle']}\n"
                f"Report path: {payload['report_path']}"
            ),
        )
    except (KeyboardInterrupt, SystemExit) as exc:
        raise typer.Exit(getattr(exc, "exit_code", 130))
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)
    if terminal_failure:
        raise typer.Exit(1)


def exports_transfer(
    cluster_name: str = typer.Option(..., "--cluster-name", "--cluster"),
    fsx_file_system_id: Optional[str] = typer.Option(None, "--fsx-file-system-id"),
    source_path: str = typer.Option(..., "--source-path"),
    destination_s3_uri: str = typer.Option(..., "--destination-s3-uri"),
    destination_analysis_id: str = typer.Option(..., "--destination-analysis-id"),
    region: Optional[str] = context_option("aws_region", None, "--region", required=True),
    profile: Optional[str] = typer.Option(None, "--profile"),
    timeout_seconds: int = typer.Option(5400, "--timeout-seconds"),
    destination_policy: str = typer.Option(
        "new",
        "--destination-policy",
        help=(
            "Use new for an empty prefix or explicit update-existing for an "
            "additive or replacement-only analysis export."
        ),
    ),
) -> None:
    """Attach, export, and detach one exact analysis directory without deletion."""

    from daylily_ec.workflow.export_data import (
        STATUS_FILENAME,
        ExportOptions,
        run_export_workflow,
    )

    captured_stdout = io.StringIO()
    captured_stderr = io.StringIO()
    try:
        with tempfile.TemporaryDirectory(prefix="dyec-export-transfer-") as output_dir:
            options = ExportOptions(
                cluster_name=cluster_name,
                fsx_file_system_id=fsx_file_system_id,
                source_path=source_path,
                destination_s3_uri=destination_s3_uri,
                destination_analysis_id=destination_analysis_id,
                region=region,
                profile=profile,
                output_dir=Path(output_dir),
                wait=True,
                timeout_seconds=timeout_seconds,
                delete_data_in_file_system=False,
                destination_policy=destination_policy,
            )
            with (
                contextlib.redirect_stdout(captured_stdout),
                contextlib.redirect_stderr(captured_stderr),
            ):
                rc = run_export_workflow(options)
            status_path = options.output_dir / STATUS_FILENAME
            if not status_path.is_file():
                raise RuntimeError("DYEC export transfer did not write its status receipt")
            receipt = yaml.safe_load(status_path.read_text(encoding="utf-8"))
            if not isinstance(receipt, dict) or not isinstance(receipt.get("fsx_export"), dict):
                raise RuntimeError("DYEC export transfer status receipt is invalid")
            payload = dict(receipt["fsx_export"])
            if rc != 0 or payload.get("status") != "success":
                detail = (
                    payload.get("failure_details")
                    or captured_stderr.getvalue()
                    or captured_stdout.getvalue()
                )
                raise RuntimeError(f"DYEC export transfer failed: {detail}")
            if payload.get("delete_data_in_file_system") is not False:
                raise RuntimeError("DYEC export transfer must preserve FSx data")
            if payload.get("detached") is not True:
                raise RuntimeError("DYEC export transfer did not detach its temporary DRA")
            payload = {
                **payload,
                "schema_version": "dyec.exports.transfer.v1",
                "ok": True,
                "operation": "transfer",
            }
            _emit_export_payload(
                payload,
                text=(
                    f"Export transfer complete: {payload['task_id']}\n"
                    f"S3 destination: {payload['destination_s3_uri']}"
                ),
            )
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def exports_cleanup(
    cluster_name: str = typer.Option(..., "--cluster-name", "--cluster"),
    fsx_file_system_id: Optional[str] = typer.Option(None, "--fsx-file-system-id"),
    source_path: str = typer.Option(..., "--source-path"),
    destination_s3_uri: str = typer.Option(..., "--destination-s3-uri"),
    destination_analysis_id: str = typer.Option(..., "--destination-analysis-id"),
    region: Optional[str] = context_option("aws_region", None, "--region", required=True),
    profile: Optional[str] = typer.Option(None, "--profile"),
    timeout_seconds: int = typer.Option(5400, "--timeout-seconds"),
    confirm_fsx_delete: bool = typer.Option(
        False,
        "--confirm-fsx-delete",
        help=(
            "Confirm deletion of the exact /fsx/analysis_results/<owner>/<execution>/ "
            "directory after durable export and registration receipts."
        ),
    ),
) -> None:
    """Delete one exact exported analysis directory from FSx, never from S3."""

    from daylily_ec.workflow.export_data import cleanup_exported_analysis

    if not confirm_fsx_delete:
        raise typer.BadParameter(
            "--confirm-fsx-delete is required for exact post-receipt FSx cleanup",
            param_hint="--confirm-fsx-delete",
        )
    try:
        payload = cleanup_exported_analysis(
            cluster_name=cluster_name,
            fsx_file_system_id=fsx_file_system_id,
            source_path=source_path,
            destination_s3_uri=destination_s3_uri,
            destination_analysis_id=destination_analysis_id,
            region=region,
            profile=profile,
            timeout_seconds=timeout_seconds,
        )
        payload = {
            **payload,
            "schema_version": "dyec.exports.cleanup.v1",
            "ok": True,
            "operation": "cleanup",
        }
        _emit_export_payload(
            payload,
            text=(
                f"FSx analysis cleanup complete: {payload['headnode_path']}\n"
                f"Association: {payload['association_id']}\n"
                "S3 objects preserved"
            ),
        )
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def exports_detach(
    association_id: str = typer.Option(..., "--association-id"),
    region: Optional[str] = context_option("aws_region", None, "--region", required=True),
    profile: Optional[str] = typer.Option(None, "--profile"),
    wait: bool = typer.Option(True, "--wait/--no-wait"),
    timeout_seconds: int = typer.Option(900, "--timeout-seconds"),
    delete_data_in_file_system: bool = typer.Option(
        False,
        "--delete-data-in-file-system",
        help="Delete FSx data in the exported DRA path while detaching.",
    ),
) -> None:
    """Detach an output DRA, optionally deleting cached FSx data."""

    from daylily_ec.workflow.export_data import detach_export_dra

    from daylily_ec.run_mounts import _build_fsx_client, describe_data_repository_associations, is_startup_results_association
    try:
        client = _build_fsx_client(region=region, profile=profile)
        association, = describe_data_repository_associations(client, association_ids=[association_id])
        if is_startup_results_association(association["FileSystemPath"], association["DataRepositoryPath"]):
            raise ValueError("The startup results association belongs to cluster retirement.")
        payload = detach_export_dra(
            fsx_client=client,
            association_id=association_id,
            region=region,
            profile=profile,
            wait=wait,
            timeout_seconds=timeout_seconds,
            delete_data_in_file_system=delete_data_in_file_system,
        )
        payload = {
            "schema_version": "dyec.exports.detach.v1",
            "ok": True,
            "operation": "detach",
            **payload,
        }
        _emit_export_payload(
            payload,
            text=(
                f"Export DRA detached: {association_id}\n"
                f"Lifecycle: {payload['detach_lifecycle']}\n"
                f"DeleteDataInFileSystem: {str(delete_data_in_file_system).lower()}"
            ),
        )
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def aws_s3_presign(
    s3_uri: str = typer.Option(
        ...,
        "--s3-uri",
        help="Exact existing S3 object URI to presign for read-only GET access.",
    ),
    expires_in_seconds: int = typer.Option(
        ...,
        "--expires-in-seconds",
        min=1,
        max=604800,
        help="URL lifetime in seconds; AWS SigV4 permits at most seven days.",
    ),
    region: Optional[str] = context_option("aws_region", None, "--region", required=True),
    profile: Optional[str] = typer.Option(None, "--profile", help="AWS CLI profile."),
) -> None:
    """Verify and presign one exact S3 object for read-only download."""

    from daylily_ec.aws.context import AWSContext
    from daylily_ec.aws.s3_presign import parse_s3_object_uri, presign_get_object

    try:
        parse_s3_object_uri(s3_uri)
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="--s3-uri") from exc

    try:
        aws_ctx = AWSContext.build_region(str(region), profile=profile)
        payload = presign_get_object(
            s3_client=aws_ctx.client("s3"),
            s3_uri=s3_uri,
            expires_in_seconds=expires_in_seconds,
        )
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="--expires-in-seconds") from exc
    except Exception:  # noqa: BLE001
        _exit_versioned_contract_error(
            schema_version="dyec.aws_s3_presign.v1",
            error_code="s3_presign_failed",
            message="The exact S3 object could not be verified and presigned.",
        )

    _emit_payload(
        payload,
        (
            f"Presigned GET URL for {payload['s3_uri']}\n"
            f"Expires at: {payload['expires_at']}\n"
            f"{payload['url']}"
        ),
    )


def delete(
    cluster_name: Optional[str] = typer.Option(
        None,
        "--cluster-name",
        help="ParallelCluster name. Prompts when omitted.",
    ),
    region: Optional[str] = typer.Option(
        None,
        "--region",
        help="AWS region where the cluster lives. Prompts when omitted.",
    ),
    profile: Optional[str] = typer.Option(
        None,
        "--profile",
        help="AWS CLI profile. Defaults to AWS_PROFILE env var.",
    ),
    state_file: Optional[Path] = typer.Option(
        None,
        "--state-file",
        help="Optional state JSON file from a previous dyec run.",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        help="Skip the FSx deletion confirmation prompt.",
    ),
    force: bool = typer.Option(False, "--force", help="Delete without workload/export-drain gates. Unexported FSx data may be lost; S3 is retained."),
    results_drain_receipt: Optional[Path] = typer.Option(
        None, "--results-drain-receipt", help="Use an existing native drain receipt for this mirror. By default delete waits for automatic export.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Inspect the delete target without changing AWS resources.",
    ),
) -> None:
    """Delete a cluster and monitor teardown to completion."""

    from daylily_ec.workflow.delete_cluster import (
        DeleteOptions,
        run_delete_dry_run,
        run_delete_workflow,
    )

    _warn_if_dayec_env_inactive()
    options = DeleteOptions(
        cluster_name=cluster_name,
        region=region,
        profile=profile,
        state_file=state_file,
        yes=yes,
        force=force,
        results_drain_receipt=results_drain_receipt,
    )
    if _json_mode():
        schema_version = "dyec.cluster.delete.v1"
        if not cluster_name or not region or not profile:
            _exit_versioned_contract_error(
                schema_version=schema_version,
                error_code="cluster_delete_identity_required",
                message=(
                    "JSON cluster deletion requires explicit --cluster-name, --region, "
                    "and --profile"
                ),
            )
        started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        started = time.monotonic()
        captured_stdout = io.StringIO()
        captured_stderr = io.StringIO()
        with (
            contextlib.redirect_stdout(captured_stdout),
            contextlib.redirect_stderr(captured_stderr),
        ):
            rc = run_delete_dry_run(options) if dry_run else run_delete_workflow(options)
        if rc != 0:
            _exit_versioned_contract_error(
                schema_version=schema_version,
                error_code=(
                    "cluster_delete_plan_failed" if dry_run else "cluster_delete_failed"
                ),
                message=(
                    "The exact cluster delete plan could not be verified"
                    if dry_run
                    else "The exact cluster deletion did not complete"
                ),
            )
        payload = {
            "schema_version": schema_version,
            "ok": True,
            "operation": "delete",
            "status": "planned" if dry_run else "deleted",
            "dry_run": dry_run,
            "force": force,
            "cluster": cluster_name,
            "region": region,
            "profile": profile,
            "destructive_action_performed": not dry_run,
            "results_drain": options.results_drain,
            "regional_admission_follow_up": (
                {"state": "NOT_ATTEMPTED"} if dry_run else options.capacity_reconciliation
            ),
            "started_at": started_at,
            "completed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "elapsed_seconds": round(max(0.0, time.monotonic() - started), 3),
        }
        output.emit_json(payload)
        return
    rc = run_delete_dry_run(options) if dry_run else run_delete_workflow(options)
    raise typer.Exit(rc)


def resources_resolve(
    resource: str = typer.Argument(..., help="Exact relative file path inside the DYEC payload."),
) -> None:
    """Resolve one immutable packaged resource as a versioned receipt."""

    from daylily_ec.resources.contracts import PublicContractError, resolve_resource_receipt

    try:
        payload = resolve_resource_receipt(resource)
    except PublicContractError as exc:
        _exit_versioned_contract_error(
            schema_version="dyec.resources.resolve.v1",
            error_code="resource_resolution_failed",
            message=str(exc),
        )
    _emit_payload(payload, json.dumps(payload, indent=2, sort_keys=True))


def resources_materialize(
    resource: str = typer.Argument(..., help="Exact relative file path inside the DYEC payload."),
    output_path: str = typer.Option(
        ...,
        "--output",
        help="Absolute protected file path to write atomically.",
    ),
) -> None:
    """Materialize one immutable resource with a protected versioned receipt."""

    from daylily_ec.resources.contracts import (
        PublicContractError,
        materialize_resource_receipt,
    )

    try:
        payload = materialize_resource_receipt(resource, output_path)
    except PublicContractError as exc:
        _exit_versioned_contract_error(
            schema_version="dyec.resources.materialize.v1",
            error_code="resource_materialization_failed",
            message=str(exc),
        )
    _emit_payload(payload, json.dumps(payload, indent=2, sort_keys=True))


def set_vars(
    aws_profile: Optional[str] = typer.Option(
        None,
        "--profile",
        help="Set the project-local AWS profile; a blank value clears it.",
    ),
    aws_region: Optional[str] = typer.Option(
        None,
        "--region",
        help="Set the project-local AWS region; a blank value clears it.",
    ),
    aws_region_az: Optional[str] = typer.Option(
        None,
        "--region-az",
        help="Set the project-local AWS region and availability zone; a blank value clears it.",
    ),
    cluster_admin_email: Optional[str] = typer.Option(
        None,
        "--cluster-admin-email",
        help="Set the project-local AWS Budget notification email; a blank value clears it.",
    ),
) -> None:
    """Update supplied fields in $PWD/.dyec.config.yaml only."""

    supplied = {
        field: value
        for field, value in {
            "aws_profile": aws_profile,
            "aws_region": aws_region,
            "aws_region_az": aws_region_az,
            "cluster_admin_email": cluster_admin_email,
        }.items()
        if value is not None
    }
    if not supplied:
        raise click.UsageError(
            "set-vars requires at least one of --profile, --region, --region-az, "
            "or --cluster-admin-email."
        )
    context, affected, present = update_local_context(updates=supplied)
    action = "Updated" if present else "Cleared"
    typer.echo(f"{action} {', '.join(affected)} in {context.path}")


def unset_vars(
    clear_profile: bool = typer.Option(False, "--profile", help="Clear aws_profile."),
    clear_region: bool = typer.Option(False, "--region", help="Clear aws_region."),
    clear_region_az: bool = typer.Option(
        False,
        "--region-az",
        help="Clear aws_region_az.",
    ),
    clear_cluster_admin_email: bool = typer.Option(
        False,
        "--cluster-admin-email",
        help="Clear cluster_admin_email.",
    ),
) -> None:
    """Clear selected project-local context fields, or all fields by default."""

    selected = tuple(
        field
        for field, enabled in (
            ("aws_profile", clear_profile),
            ("aws_region", clear_region),
            ("aws_region_az", clear_region_az),
            ("cluster_admin_email", clear_cluster_admin_email),
        )
        if enabled
    )
    context, affected, present = clear_local_context(fields=selected)
    if present:
        typer.echo(f"Cleared {', '.join(affected)} in {context.path}")
    else:
        typer.echo(f"Cleared {', '.join(affected)}; removed empty {context.path}")


def slurm_accounting_jobs(
    profile: str = typer.Option(..., "--profile"),
    region: str = typer.Option(..., "--region"),
    cluster: str = typer.Option(..., "--cluster"),
    hours: int = typer.Option(24, "--hours", min=1, max=168),
    limit: int = typer.Option(500, "--limit", min=1, max=1000),
) -> None:
    """Read bounded accounting history and attachment details from one cluster."""
    from daylily_ec.operations_management import accounting_jobs
    payload = accounting_jobs(profile=profile, region=region, cluster=cluster, hours=hours, limit=limit)
    _emit_payload(payload, json.dumps(payload, indent=2))


def slurm_accounting_health(
    profile: str = typer.Option(..., "--profile"),
    region: str = typer.Option(..., "--region"),
) -> None:
    """Read regional provider identity and verify a bounded local database query."""
    from daylily_ec.aws.context import AWSContext
    from daylily_ec.operations_management import accounting_health
    payload = accounting_health(AWSContext.build_region(region, profile=profile), region=region)
    _emit_payload(payload, json.dumps(payload, indent=2))


def cost_centers_health(
    profile: str = typer.Option(..., "--profile"),
    home_region: str = typer.Option(..., "--home-region"),
    table_name: str = typer.Option("dayec-cost-centers", "--table-name"),
    usage_table_name: str = typer.Option("dayec-cost-center-usage", "--usage-table-name"),
) -> None:
    """Read provider state and bounded readability of both cost-center tables."""
    from daylily_ec.aws.context import AWSContext
    from daylily_ec.operations_management import registry_health
    ctx = AWSContext.build_region(home_region, profile=profile)
    payload = registry_health(ctx.client("dynamodb"), region=home_region,
                             table_name=table_name, usage_table_name=usage_table_name)
    _emit_payload(payload, json.dumps(payload, indent=2))


def aws_budget_status(
    cluster: str = typer.Argument(...),
    profile: str = typer.Option(..., "--profile"),
    region: str = typer.Option(..., "--region"),
) -> None:
    """Read one exact provider cluster budget and its enforcement tag."""
    from daylily_ec.aws.context import AWSContext
    from daylily_ec.operations_management import cluster_budget_status
    details = _describe_cluster_payload(profile=profile, region=region, cluster=cluster)
    payload = cluster_budget_status(AWSContext.build_region(region, profile=profile),
        profile=profile, region=region, cluster=cluster, cluster_details=details)
    _emit_payload(payload, json.dumps(payload, indent=2))


def aws_budget_create(
    cluster: str = typer.Argument(..., help="Exact existing cluster and budget name."),
    monthly_cap_usd: str = typer.Option(..., "--monthly-cap-usd"),
    owner_email: List[str] = typer.Option(..., "--owner-email"),
    profile: str = typer.Option(..., "--profile"),
    region: str = typer.Option(..., "--region"),
    dry_run: bool = typer.Option(False, "--dry-run"),
) -> None:
    """Create one missing fixed monthly cluster-tag budget with reviewed owners."""
    from daylily_ec.aws.context import AWSContext
    from daylily_ec.operations_management import create_cluster_budget
    details = _describe_cluster_payload(profile=profile, region=region, cluster=cluster)
    if details.get("clusterName") != cluster:
        raise typer.BadParameter("Exact existing cluster identity is required")
    ctx = AWSContext.build_region(region, profile=profile)
    payload = create_cluster_budget(ctx.client("budgets"), account_id=ctx.account_id,
        cluster=cluster, monthly_cap_usd=monthly_cap_usd, owner_emails=owner_email, dry_run=dry_run)
    _emit_payload(payload, json.dumps(payload, indent=2))


def aws_budget_set_limit(
    name: str = typer.Argument(
        ..., help="Existing AWS Budget name (cluster name for DYEC clusters)."
    ),
    monthly_cap_usd: str = typer.Option(
        ..., "--monthly-cap-usd", help="Replacement monthly USD cap."
    ),
    expected_current_monthly_cap_usd: str = typer.Option(
        ...,
        "--expected-current-monthly-cap-usd",
        help="Required current monthly USD cap; mismatch fails before mutation.",
    ),
    profile: Optional[str] = context_option(
        "aws_profile",
        None,
        "--profile",
        help="AWS CLI profile.",
        required=True,
    ),
    region: Optional[str] = context_option(
        "aws_region",
        None,
        "--region",
        help="AWS Budgets home region.",
        required=True,
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Validate the exact old/new cap contract without updating AWS.",
    ),
) -> None:
    """Replace one fixed monthly USD AWS Budget limit with exact old-cap proof."""

    from daylily_ec.aws.budgets import update_budget_limit
    from daylily_ec.aws.context import AWSContext

    try:
        aws_ctx = AWSContext.build_region(str(region), profile=profile)
        result = update_budget_limit(
            aws_ctx.client("budgets"),
            aws_ctx.account_id,
            name,
            monthly_cap_usd,
            expected_current_amount=expected_current_monthly_cap_usd,
            dry_run=dry_run,
        )
    except (RuntimeError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)

    payload = {
        "budget_name": result.budget_name,
        "previous_monthly_cap_usd": result.previous_amount,
        "requested_monthly_cap_usd": result.requested_amount,
        "observed_monthly_cap_usd": result.observed_amount,
        "unit": result.unit,
        "changed": result.changed,
        "dry_run": result.dry_run,
        "update_submitted": result.update_submitted,
        "region": str(region),
    }
    if _json_mode():
        output.emit_json(payload)
    else:
        typer.echo(json.dumps(payload, indent=2, sort_keys=True))


def aws_audit_api_calls(
    profile: Optional[str] = context_option(
        "aws_profile",
        None,
        "--profile",
        help="Exact AWS CLI profile to audit.",
        required=True,
    ),
    account_id: str = typer.Option(
        ...,
        "--account-id",
        help="Expected 12-digit AWS account id; included in every exact cache key.",
    ),
    start: str = typer.Option(
        ...,
        "--start",
        help="Inclusive billing and CloudTrail start date in YYYY-MM-DD form.",
    ),
    end: str = typer.Option(
        ...,
        "--end",
        help="Exclusive billing and CloudTrail end date in YYYY-MM-DD form.",
    ),
    trail_region: str = typer.Option(
        ...,
        "--trail-region",
        help="Region used for CloudTrail LookupEvents.",
    ),
    resource_region: List[str] = typer.Option(
        ...,
        "--resource-region",
        help="Region searched for source-IP EC2 mappings. Repeat for multiple regions.",
    ),
    output_dir: Path = typer.Option(
        ...,
        "--output-dir",
        help="Explicit directory for the summary and CSV evidence.",
    ),
    cache_dir: Path = typer.Option(
        ...,
        "--cache-dir",
        help="Explicit persistent exact-request cache directory.",
    ),
    cache_max_age_hours: float = typer.Option(
        24.0,
        "--cache-max-age-hours",
        min=0.0,
        help="Maximum age of a reusable exact-request cache entry.",
    ),
    cloudtrail_slices_per_day: int = typer.Option(
        4,
        "--cloudtrail-slices-per-day",
        min=1,
        help="Bounded sampling slices per day; must divide 24 evenly.",
    ),
    cloudtrail_events_per_slice: int = typer.Option(
        25,
        "--cloudtrail-events-per-slice",
        min=1,
        max=50,
        help="Maximum CloudTrail events collected from each slice.",
    ),
    top_source_ips: int = typer.Option(
        5,
        "--top-source-ips",
        min=0,
        help="Number of sampled source IPs to map through EC2 Elastic IPs.",
    ),
    top_principals: int = typer.Option(
        3,
        "--top-principals",
        min=0,
        help="Number of sampled IAM user principals to enrich.",
    ),
    paid_call_budget: int = typer.Option(
        1,
        "--paid-call-budget",
        min=0,
        max=300,
        help=(
            "Maximum live paid Cost Explorer calls allowed in this run; capped at 300 "
            "for a $3.00 ceiling at the observed $0.01/request rate."
        ),
    ),
    cache_only: bool = typer.Option(
        False,
        "--cache-only/--allow-live-calls",
        help="Guarantee zero live AWS calls; fail on missing or stale cache entries.",
    ),
    refresh: bool = typer.Option(
        False,
        "--refresh/--reuse-cache",
        help="Bypass valid cache entries; paid calls remain budget-limited.",
    ),
    ce_min_interval_seconds: float = typer.Option(
        1.0,
        "--ce-min-interval-seconds",
        min=0.0,
        help="Minimum interval between live Cost Explorer calls.",
    ),
    cloudtrail_min_interval_seconds: float = typer.Option(
        0.5,
        "--cloudtrail-min-interval-seconds",
        min=0.0,
        help="Minimum interval between live CloudTrail calls.",
    ),
    other_min_interval_seconds: float = typer.Option(
        0.2,
        "--other-min-interval-seconds",
        min=0.0,
        help="Minimum interval between other live read calls per AWS service.",
    ),
) -> None:
    """Audit Cost Explorer request charges and attribute sampled callers."""

    from datetime import date

    from daylily_ec.aws.api_call_audit import ApiCallAuditConfig, run_api_call_audit

    _warn_if_dayec_env_inactive()
    try:
        parsed_start = date.fromisoformat(start)
        parsed_end = date.fromisoformat(end)
        summary = run_api_call_audit(
            ApiCallAuditConfig(
                profile=profile,
                account_id=account_id,
                start_date=parsed_start,
                end_date=parsed_end,
                trail_region=trail_region,
                resource_regions=tuple(resource_region),
                output_dir=output_dir,
                cache_dir=cache_dir,
                cache_max_age_seconds=cache_max_age_hours * 60 * 60,
                cloudtrail_slices_per_day=cloudtrail_slices_per_day,
                cloudtrail_events_per_slice=cloudtrail_events_per_slice,
                top_source_ips=top_source_ips,
                top_principals=top_principals,
                paid_call_budget=paid_call_budget,
                cache_only=cache_only,
                refresh=refresh,
                ce_min_interval_seconds=ce_min_interval_seconds,
                cloudtrail_min_interval_seconds=cloudtrail_min_interval_seconds,
                other_min_interval_seconds=other_min_interval_seconds,
            )
        )
    except (OSError, RuntimeError, ValueError) as exc:
        _exit_headnode_error(exc)

    if _json_mode():
        output.emit_json(summary)
        return
    reuse = summary["request_reuse"]
    typer.echo(
        json.dumps(
            {
                "output_dir": str(output_dir.expanduser().resolve()),
                "billed_api_requests": summary["billed_api_requests"],
                "billed_api_cost_usd": summary["billed_api_cost_usd"],
                "cache_hits": reuse["cache_hits"],
                "live_calls": reuse["live_calls"],
                "paid_live_calls": reuse["paid_live_calls"],
            },
            indent=2,
            sort_keys=True,
        )
    )


def aws_audit_cost_resources(
    profile: Optional[str] = context_option(
        "aws_profile",
        None,
        "--profile",
        help="Exact AWS CLI profile to audit.",
        required=True,
    ),
    account_id: str = typer.Option(
        ...,
        "--account-id",
        help="Expected 12-digit AWS account id included in every cache key.",
    ),
    start: str = typer.Option(
        ...,
        "--start",
        help="Inclusive service-cost start date in YYYY-MM-DD form.",
    ),
    end: str = typer.Option(
        ...,
        "--end",
        help="Exclusive service/resource cost and utilization end date.",
    ),
    resource_start: str = typer.Option(
        ...,
        "--resource-start",
        help="Inclusive resource-detail start date; no more than 14 days before --end.",
    ),
    control_region: str = typer.Option(
        ...,
        "--control-region",
        help="Explicit region for identity, enabled-region, and global control reads.",
    ),
    output_dir: Path = typer.Option(
        ...,
        "--output-dir",
        help="Explicit absent or empty directory for machine-readable outputs.",
    ),
    cache_dir: Path = typer.Option(
        ...,
        "--cache-dir",
        help="Explicit persistent exact-request cache directory reused across runs.",
    ),
    history_file: Path = typer.Option(
        ...,
        "--history-file",
        help="Explicit persistent type/resource history JSON used across runs.",
    ),
    initialize_history: bool = typer.Option(
        False,
        "--initialize-history",
        help="Create a missing history file; rejected when history already exists.",
    ),
    cost_tag_key: List[str] = typer.Option(
        [],
        "--cost-tag-key",
        help="Cost-allocation tag key to group by value. Repeat for multiple keys.",
    ),
    cluster_tag_key: List[str] = typer.Option(
        ...,
        "--cluster-tag-key",
        help="Explicit cluster tag key. Repeat for all supported cluster tag contracts.",
    ),
    discover_cost_tag_keys: bool = typer.Option(
        True,
        "--discover-cost-tag-keys/--skip-cost-tag-key-discovery",
        help="Use one or more budgeted Cost Explorer pages to catalog active tag keys.",
    ),
    include_budgets: bool = typer.Option(
        True,
        "--include-budgets/--skip-budgets",
        help="Collect cached read-only budgets, filters, alerts, subscribers, actions, and tags.",
    ),
    parallelcluster_executable: Path = typer.Option(
        ...,
        "--parallelcluster-executable",
        help="Explicit pcluster executable used only for cached read-only cluster calls.",
    ),
    parallelcluster_region: List[str] = typer.Option(
        ...,
        "--parallelcluster-region",
        help="Region queried through pcluster. Repeat for every required cluster region.",
    ),
    utilization_limit: int = typer.Option(
        50,
        "--utilization-limit",
        min=0,
        help="Maximum highest-cost current resources selected for metric enrichment.",
    ),
    utilization_period_seconds: int = typer.Option(
        3600,
        "--utilization-period-seconds",
        min=60,
        help="CloudWatch metric period for supported type-specific enrichers.",
    ),
    paid_call_budget: int = typer.Option(
        50,
        "--paid-call-budget",
        min=0,
        max=300,
        help=(
            "Maximum live Cost Explorer pages in this run; hard-capped at 300 / "
            "$3.00 at the observed $0.01 primary-view request rate."
        ),
    ),
    cache_max_age_hours: float = typer.Option(
        24.0,
        "--cache-max-age-hours",
        min=0.0,
        help="Maximum age of a reusable exact-request cache entry.",
    ),
    cache_only: bool = typer.Option(
        False,
        "--cache-only/--allow-live-calls",
        help="Guarantee zero live AWS/pcluster calls; fail on missing or stale cache.",
    ),
    refresh: bool = typer.Option(
        False,
        "--refresh/--reuse-cache",
        help="Bypass valid cache entries while retaining throttles and paid-call ceiling.",
    ),
    ce_min_interval_seconds: float = typer.Option(
        1.0,
        "--ce-min-interval-seconds",
        min=0.0,
        help="Minimum interval between live Cost Explorer calls.",
    ),
    other_min_interval_seconds: float = typer.Option(
        0.2,
        "--other-min-interval-seconds",
        min=0.0,
        help="Minimum interval between other live read calls per AWS service.",
    ),
    parallelcluster_min_interval_seconds: float = typer.Option(
        0.5,
        "--parallelcluster-min-interval-seconds",
        min=0.0,
        help="Minimum interval between live read-only pcluster calls.",
    ),
) -> None:
    """Collect reusable cost, tag, budget, lifecycle, and utilization datasets."""

    from datetime import date

    from daylily_ec.aws.on_demand_cost_report import (
        OnDemandCostReportConfig,
        run_on_demand_cost_report,
    )

    _warn_if_dayec_env_inactive()
    try:
        summary = run_on_demand_cost_report(
            OnDemandCostReportConfig(
                profile=profile,
                account_id=account_id,
                start_date=date.fromisoformat(start),
                end_date=date.fromisoformat(end),
                resource_start_date=date.fromisoformat(resource_start),
                control_region=control_region,
                output_dir=output_dir,
                cache_dir=cache_dir,
                history_path=history_file,
                initialize_history=initialize_history,
                cost_tag_keys=tuple(cost_tag_key),
                cluster_tag_keys=tuple(cluster_tag_key),
                discover_cost_tag_keys=discover_cost_tag_keys,
                include_budgets=include_budgets,
                parallelcluster_executable=parallelcluster_executable,
                parallelcluster_regions=tuple(parallelcluster_region),
                utilization_limit=utilization_limit,
                utilization_period_seconds=utilization_period_seconds,
                paid_call_budget=paid_call_budget,
                cache_max_age_seconds=cache_max_age_hours * 60 * 60,
                cache_only=cache_only,
                refresh=refresh,
                ce_min_interval_seconds=ce_min_interval_seconds,
                other_min_interval_seconds=other_min_interval_seconds,
                parallelcluster_min_interval_seconds=(parallelcluster_min_interval_seconds),
            )
        )
    except (OSError, RuntimeError, ValueError) as exc:
        _exit_headnode_error(exc)

    if _json_mode():
        output.emit_json(summary)
        return
    typer.echo(
        json.dumps(
            {
                "output_dir": str(output_dir.expanduser().resolve()),
                "resources": summary["counts"]["resources"],
                "untagged_resources": summary["counts"]["untagged_resources"],
                "budgets": summary["counts"]["budgets"],
                "paid_live_calls": summary["paid_call_guard"]["actual_paid_live_calls"],
                "estimated_cost_explorer_cost_usd": summary["paid_call_guard"][
                    "actual_estimated_cost_usd_at_observed_rate"
                ],
            },
            indent=2,
            sort_keys=True,
        )
    )


def pricing_snapshot(
    region: Optional[List[str]] = typer.Option(
        None,
        "--region",
        help="AWS region to monitor. Repeat for multiple regions.",
    ),
    partition: Optional[List[str]] = typer.Option(
        None,
        "--partition",
        help="Production partition name. Repeat for multiple partitions.",
    ),
    all_config_partitions: bool = typer.Option(
        False,
        "--all-config-partitions",
        help="Use every exact Slurm queue from the explicitly supplied cluster config.",
    ),
    config: Optional[str] = typer.Option(
        None,
        "--config",
        help="Cluster YAML used as the partition source of truth.",
    ),
    profile: Optional[str] = typer.Option(
        None,
        "--profile",
        help="AWS CLI profile. Defaults to AWS_PROFILE env var.",
    ),
    table_view: bool = typer.Option(
        False,
        "--table-view",
        help="Render one pricing-summary row per partition and availability zone.",
    ),
    target_capacity_vcpus: Optional[int] = typer.Option(
        None,
        "--target-capacity-vcpus",
        min=1,
        help="Explicit vCPU target used to request EC2 Spot Placement Scores.",
    ),
) -> None:
    """Emit a pricing snapshot for the requested regions and partitions."""

    from daylily_ec.aws.pricing_snapshots import (
        collect_pricing_snapshot,
        format_pricing_snapshot_table,
        load_cluster_partition_names,
        load_partition_instance_types,
    )

    _warn_if_dayec_env_inactive()
    if table_view and _json_mode():
        raise typer.BadParameter("--table-view cannot be combined with --json")
    if table_view and target_capacity_vcpus is None:
        raise typer.BadParameter("--target-capacity-vcpus is required with --table-view")
    if all_config_partitions:
        if partition:
            raise typer.BadParameter(
                "--all-config-partitions cannot be combined with --partition"
            )
        if not str(config or "").strip():
            raise typer.BadParameter(
                "--all-config-partitions requires an explicit --config"
            )
        partition = load_cluster_partition_names(cluster_config_path=config)
    payload = collect_pricing_snapshot(
        regions=region,
        partitions=partition,
        cluster_config_path=config,
        profile=profile,
        target_capacity_vcpus=target_capacity_vcpus,
    ).to_dict()
    payload.update(
        {
            "schema_version": "dyec.pricing.snapshot.v1",
            "ok": True,
            "dyec_version": versioning.get_version(),
            "profile": _resolved_aws_profile(profile),
            "all_config_partitions": all_config_partitions,
            "partition_instance_types": load_partition_instance_types(
                cluster_config_path=str(payload["cluster_config_path"]),
                partitions=payload["partitions"],
            ),
        }
    )

    if table_view:
        typer.echo(format_pricing_snapshot_table(payload))
        return
    if _json_mode():
        output.emit_json(payload)
        return
    typer.echo(json.dumps(payload, indent=2, sort_keys=False))


def pricing_spot_logs(
    profile: Optional[str] = typer.Option(
        None,
        "--profile",
        help="AWS CLI profile. Defaults to AWS_PROFILE env var.",
    ),
    region: Optional[str] = typer.Option(
        None,
        "--region",
        help="AWS region. Prompts when omitted.",
    ),
    cluster: Optional[str] = typer.Option(
        None,
        "--cluster",
        "--cluster-name",
        help="ParallelCluster name. Prompts when omitted.",
    ),
    path: Optional[List[str]] = typer.Option(
        None,
        "--path",
        help="Remote directory to scan. Repeatable. Defaults to /fsx/logs, /fsx/scratch, and /fsx/tmp.",
    ),
    name_glob: Optional[List[str]] = typer.Option(
        None,
        "--name-glob",
        help="Remote file-name glob to scan. Repeatable. Defaults to *.log.",
    ),
    output_file: Optional[Path] = typer.Option(
        None,
        "--output",
        "-o",
        help="Write CSV to this local file instead of stdout.",
    ),
    cost_output: Optional[Path] = typer.Option(
        None,
        "--cost-output",
        help="Write per-instance compute cost interval summary CSV to this local file.",
    ),
    cost_price_source: str = typer.Option(
        "history",
        "--cost-price-source",
        help="Price source for cost intervals: history or logged.",
    ),
    remote_user: str = typer.Option(
        "auto",
        "--remote-user",
        help="Remote login user for SSM Run Command: auto, ubuntu, or ec2-user.",
    ),
    timeout: int = typer.Option(
        300,
        "--timeout",
        help="SSM command timeout in seconds.",
    ),
    allow_empty: bool = typer.Option(
        False,
        "--allow-empty",
        help="Emit an empty CSV/JSON payload instead of failing when no rows are found.",
    ),
) -> None:
    """Fetch cluster spot-price logs from the head node as one CSV."""

    from daylily_ec.aws.ssm import (
        SsmCommandFailedError,
        SsmError,
        run_shell,
        wait_for_ssm_online,
    )
    from daylily_ec.scripts.common import CommandError
    from daylily_ec.spot_price_logs import (
        DEFAULT_SPOT_LOG_NAME_GLOBS,
        DEFAULT_SPOT_LOG_PATHS,
        build_remote_spot_price_log_script,
        build_spot_cost_intervals,
        extract_remote_spot_price_payload,
        normalize_spot_price_rows,
        spot_cost_intervals_to_csv,
        spot_price_rows_to_csv,
    )

    _warn_if_dayec_env_inactive()
    remote_paths = path or list(DEFAULT_SPOT_LOG_PATHS)
    remote_name_globs = name_glob or list(DEFAULT_SPOT_LOG_NAME_GLOBS)
    try:
        resolved_profile, resolved_region, resolved_cluster, target = _resolve_headnode_cli_target(
            profile=profile,
            region=region,
            cluster=cluster,
        )
        wait_for_ssm_online(
            target.instance_id,
            resolved_region,
            profile=resolved_profile,
            timeout=120,
        )
        result = run_shell(
            target.instance_id,
            resolved_region,
            build_remote_spot_price_log_script(
                paths=remote_paths,
                name_globs=remote_name_globs,
            ),
            profile=resolved_profile,
            as_user=remote_user,
            timeout=timeout,
            comment="Daylily spot price log export",
        )
        remote_payload = extract_remote_spot_price_payload(result.stdout)
    except SsmCommandFailedError as exc:
        if exc.result.stderr.strip():
            typer.echo(exc.result.stderr.rstrip(), err=True)
        _exit_headnode_error(exc)
    except (CommandError, SsmError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
        _exit_headnode_error(exc)

    rows = normalize_spot_price_rows(
        remote_payload["rows"],
        cluster=resolved_cluster,
        headnode_instance_id=target.instance_id,
    )
    if not rows and not allow_empty:
        _exit_headnode_error(
            RuntimeError(
                "No spot price log rows found under "
                + ", ".join(remote_paths)
                + " with name globs "
                + ", ".join(remote_name_globs)
            )
        )

    ec2_client = None
    if cost_price_source == "history" and rows:
        import boto3

        ec2_client = boto3.Session(
            profile_name=resolved_profile,
            region_name=resolved_region,
        ).client("ec2")
    try:
        node_headnode_cost_intervals = build_spot_cost_intervals(
            rows,
            price_source=cost_price_source,
            ec2_client=ec2_client,
            compute_only=False,
        )
        compute_cost_intervals = build_spot_cost_intervals(
            rows,
            price_source=cost_price_source,
            ec2_client=ec2_client,
            compute_only=True,
        )
    except ValueError as exc:
        _exit_headnode_error(exc)

    payload = {
        "schema_version": "dyec.pricing.spot_logs.v1",
        "ok": True,
        "dyec_version": versioning.get_version(),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "profile": resolved_profile,
        "cluster": resolved_cluster,
        "headnode_instance_id": target.instance_id,
        "region": resolved_region,
        "paths": remote_payload.get("paths", remote_paths),
        "name_globs": remote_payload.get("name_globs", remote_name_globs),
        "visited_files": remote_payload.get("visited_files", 0),
        "row_count": len(rows),
        "rows": rows,
        "node_headnode_cost_interval_count": len(node_headnode_cost_intervals),
        "node_headnode_cost_intervals": node_headnode_cost_intervals,
        "compute_cost_interval_count": len(compute_cost_intervals),
        "compute_cost_intervals": compute_cost_intervals,
        "cost_price_source": cost_price_source,
        "all_node_intervals": True,
    }
    if cost_output is not None:
        cost_output.parent.mkdir(parents=True, exist_ok=True)
        cost_output.write_text(
            spot_cost_intervals_to_csv(node_headnode_cost_intervals), encoding="utf-8"
        )
    if _json_mode():
        output.emit_json(payload)
        return

    csv_text = spot_price_rows_to_csv(rows)
    if output_file is not None:
        output_file.parent.mkdir(parents=True, exist_ok=True)
        output_file.write_text(csv_text, encoding="utf-8")
        if cost_output is not None:
            typer.echo(f"{output_file}\n{cost_output}")
        else:
            typer.echo(str(output_file))
        return
    if cost_output is not None:
        typer.echo(f"cost intervals: {cost_output}", err=True)
    typer.echo(csv_text.rstrip("\n"))


def _run_aws_validate_command(
    mode: str,
    *,
    profile: str,
    region_az: str,
    config: Optional[str],
    gap_analysis: Optional[Path],
) -> None:
    from daylily_ec.aws.validation import (
        AwsValidationError,
        AwsValidationOptions,
        run_aws_validation,
    )
    from daylily_ec.workflow.create_cluster import EXIT_AWS_FAILURE

    _warn_if_dayec_env_inactive()
    try:
        rc, report = run_aws_validation(
            AwsValidationOptions(
                mode=mode,  # type: ignore[arg-type]
                profile=profile,
                region_az=region_az,
                config_path=config,
                gap_analysis_path=gap_analysis,
            )
        )
    except (AwsValidationError, FileNotFoundError, RuntimeError, ValueError) as exc:
        if _json_mode():
            output.emit_json({"mode": mode, "error": str(exc)})
        else:
            output.error(f"AWS validation failed to start: {exc}")
        raise SystemExit(EXIT_AWS_FAILURE) from exc

    if _json_mode():
        output.emit_json(report.model_dump(mode="json"))
        raise SystemExit(rc)

    output.print_text(
        "AWS validation %s: PASS=%s WARN=%s FAIL=%s"
        % (
            mode,
            report.summary.get("PASS", 0),
            report.summary.get("WARN", 0),
            report.summary.get("FAIL", 0),
        )
    )
    root_unverified = [
        check
        for check in report.checks
        if check.id.startswith("iam.simulation.")
        and check.status.value == "WARN"
        and check.details.get("simulation_performed") is False
    ]
    if root_unverified:
        output.warning(
            "WARN iam.simulation.root_unverified: IAM cannot simulate the account-root "
            f"principal; {len(root_unverified)} operator permission groups are UNKNOWN. "
            "Use the actual non-root operator profile for PASS/FAIL decisions."
        )
    for check in report.checks:
        if check in root_unverified:
            continue
        if check.status.value == "PASS":
            continue
        line = f"{check.status.value} {check.id}"
        if check.remediation:
            line = f"{line}: {check.remediation}"
        if check.status.value == "FAIL":
            output.error(line)
        else:
            output.warning(line)
    if gap_analysis is not None:
        output.print_text(f"Validation report written: {gap_analysis}")
    if rc == 0:
        output.success("AWS validation passed.")
    else:
        output.error("AWS validation found permission, readiness, or quota gaps.")
    raise SystemExit(rc)


def aws_capacity_snapshot(
    region: str = typer.Option(..., "--region", help="Exact AWS region."),
    profile: str = typer.Option(..., "--profile", help="Exact AWS CLI profile."),
    quota_family: Optional[List[str]] = typer.Option(
        None,
        "--quota-family",
        help="EC2 vCPU quota family; repeat for each required family.",
    ),
) -> None:
    """Return exact regional vCPU use/headroom or an explicit incomplete snapshot."""

    from daylily_ec.aws.capacity_snapshot import (
        CAPACITY_SNAPSHOT_SCHEMA,
        CapacitySnapshotError,
        build_capacity_snapshot,
    )
    from daylily_ec.aws.context import AWSContext

    try:
        aws_ctx = AWSContext.build_region(region, profile=profile)
        payload = build_capacity_snapshot(
            ec2_client=aws_ctx.client("ec2"),
            autoscaling_client=aws_ctx.client("autoscaling"),
            service_quotas_client=aws_ctx.client("service-quotas"),
            cloudwatch_client=aws_ctx.client("cloudwatch"),
            profile=aws_ctx.profile,
            account_id=aws_ctx.account_id,
            region=aws_ctx.region,
            quota_families=quota_family or (),
        )
    except (CapacitySnapshotError, ValueError) as exc:
        click.echo(str(exc), err=True)
        _exit_versioned_contract_error(
            schema_version=CAPACITY_SNAPSHOT_SCHEMA,
            error_code="capacity_snapshot_failed",
            message="The exact regional capacity snapshot could not be constructed.",
        )
    except Exception:  # noqa: BLE001 - never surface raw provider diagnostics
        click.echo("The regional capacity provider operation failed closed.", err=True)
        _exit_versioned_contract_error(
            schema_version=CAPACITY_SNAPSHOT_SCHEMA,
            error_code="capacity_snapshot_provider_failed",
            message="The exact regional capacity snapshot could not be constructed.",
        )
    payload["dyec_version"] = versioning.get_version()
    _emit_payload(payload, json.dumps(payload, indent=2, sort_keys=True))


def aws_validate_permissions(
    profile: Optional[str] = context_option(
        "aws_profile",
        None,
        "--profile",
        help="Explicit named AWS CLI profile to validate; 'default' is rejected.",
        required=True,
    ),
    region_az: Optional[str] = context_option(
        "aws_region_az",
        None,
        "--region-az",
        help="Target AWS availability zone, e.g. us-west-2b.",
        required=True,
    ),
    config: Optional[str] = typer.Option(
        None,
        "--config",
        help="Daylily config path used for runtime-policy and cost-control readiness.",
    ),
    gap_analysis: Optional[Path] = typer.Option(
        None,
        "--gap-analysis",
        help="Write the complete AWS permissions, readiness, and quotas Markdown report.",
    ),
) -> None:
    """Validate AWS permissions needed by Daylily."""

    _run_aws_validate_command(
        "permissions",
        profile=profile,
        region_az=region_az,
        config=config,
        gap_analysis=gap_analysis,
    )


def aws_validate_quotas(
    profile: Optional[str] = context_option(
        "aws_profile",
        None,
        "--profile",
        help="Explicit named AWS CLI profile to validate; 'default' is rejected.",
        required=True,
    ),
    region_az: Optional[str] = context_option(
        "aws_region_az",
        None,
        "--region-az",
        help="Target AWS availability zone, e.g. us-west-2b.",
        required=True,
    ),
    config: Optional[str] = typer.Option(
        None,
        "--config",
        help="Daylily config path to render for quota demand.",
    ),
    gap_analysis: Optional[Path] = typer.Option(
        None,
        "--gap-analysis",
        help="Write the complete AWS permissions, readiness, and quotas Markdown report.",
    ),
) -> None:
    """Validate AWS quotas needed by the rendered Daylily cluster."""

    _run_aws_validate_command(
        "quotas",
        profile=profile,
        region_az=region_az,
        config=config,
        gap_analysis=gap_analysis,
    )


def aws_validate_all(
    profile: Optional[str] = context_option(
        "aws_profile",
        None,
        "--profile",
        help="Explicit named AWS CLI profile to validate; 'default' is rejected.",
        required=True,
    ),
    region_az: Optional[str] = context_option(
        "aws_region_az",
        None,
        "--region-az",
        help="Target AWS availability zone, e.g. us-west-2b.",
        required=True,
    ),
    config: Optional[str] = typer.Option(
        None,
        "--config",
        help="Daylily config path used for readiness checks and rendered quota demand.",
    ),
    gap_analysis: Optional[Path] = typer.Option(
        None,
        "--gap-analysis",
        help="Write the complete AWS permissions, readiness, and quotas Markdown report.",
    ),
) -> None:
    """Validate AWS permissions and quotas needed by Daylily."""

    _run_aws_validate_command(
        "all",
        profile=profile,
        region_az=region_az,
        config=config,
        gap_analysis=gap_analysis,
    )


def headnode_init(
    cluster_budget_name: Optional[str] = typer.Option(
        None,
        "--cluster-budget-name",
        help="Canonical cluster AWS Budget name.",
    ),
    project: Optional[str] = typer.Option(
        None,
        "--project",
        help="Deprecated alias for --cluster-budget-name.",
    ),
    cost_center: Optional[str] = typer.Option(
        None,
        "--cost-center",
        help="Canonical Slurm cost center; defaults to <cluster>-ccenter.",
    ),
    profile: Optional[str] = typer.Option(
        None,
        "--profile",
        help="AWS CLI profile. Defaults to AWS_PROFILE env var.",
    ),
    skip_cluster_budget_check: bool = typer.Option(
        False,
        "--skip-cluster-budget-check",
        help="Skip cluster-budget membership validation and AWS budget lookups.",
    ),
    non_interactive: bool = typer.Option(
        False,
        "--non-interactive",
        help="Disable prompts and emit warnings instead of asking for input.",
    ),
    emit_shell: bool = typer.Option(
        False,
        "--emit-shell",
        help="Print shell code for eval-based bootstrap flows.",
    ),
) -> None:
    """Initialize canonical headnode cost context and optionally repair a missing budget."""

    from daylily_ec.headnode import run_headnode_init

    _warn_if_dayec_env_inactive()
    raise typer.Exit(
        run_headnode_init(
            cluster_budget_name=cluster_budget_name,
            project=project,
            cost_center=cost_center,
            profile=profile,
            skip_cluster_budget_check=skip_cluster_budget_check,
            non_interactive=non_interactive,
            emit_shell=emit_shell,
        )
    )


def _resolve_headnode_cli_selection(
    *,
    profile: Optional[str],
    region: Optional[str],
    cluster: Optional[str],
):
    from daylily_ec.scripts.common import CommandError, need_cmd, resolve_cluster, resolve_region

    resolved_profile = profile or os.environ.get("AWS_PROFILE")
    if not resolved_profile:
        raise CommandError("AWS profile is required. Set AWS_PROFILE or use --profile.")

    need_cmd("aws")
    need_cmd("pcluster")

    resolved_region = resolve_region(resolved_profile, region)
    resolved_cluster = resolve_cluster(resolved_profile, resolved_region, cluster)
    return resolved_profile, resolved_region, resolved_cluster


def _resolve_headnode_cli_target(
    *,
    profile: Optional[str],
    region: Optional[str],
    cluster: Optional[str],
):
    from daylily_ec.aws.ssm import resolve_headnode_instance_id

    resolved_profile, resolved_region, resolved_cluster = _resolve_headnode_cli_selection(
        profile=profile,
        region=region,
        cluster=cluster,
    )
    target = resolve_headnode_instance_id(
        resolved_cluster,
        resolved_region,
        profile=resolved_profile,
    )
    return resolved_profile, resolved_region, resolved_cluster, target


def _describe_headnode_cluster(
    *,
    profile: str,
    region: str,
    cluster: str,
) -> dict[str, object]:
    from daylily_ec.scripts.common import CommandError, aws_env

    try:
        proc = subprocess.run(
            [
                "pcluster",
                "describe-cluster",
                "--cluster-name",
                cluster,
                "--region",
                region,
            ],
            capture_output=True,
            text=True,
            env=aws_env(profile=profile, region=region),
        )
    except FileNotFoundError as exc:
        raise CommandError("pcluster CLI not found on PATH.") from exc

    if proc.returncode != 0:
        raise CommandError(f"pcluster describe-cluster failed: {_command_failure_detail(proc)}")

    try:
        payload = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise CommandError("Failed to parse pcluster describe-cluster output.") from exc

    if not isinstance(payload, dict):
        raise CommandError("pcluster describe-cluster returned non-object JSON.")
    return payload


def _exit_headnode_error(exc: BaseException) -> None:
    output.error(str(exc))
    raise typer.Exit(1)


def _exit_versioned_contract_error(
    *,
    schema_version: str,
    error_code: str,
    message: str,
    stage: str | None = None,
    reason_code: str | None = None,
) -> None:
    """Exit one public JSON contract without leaking raw provider diagnostics."""

    if _json_mode():
        payload = {
            "schema_version": schema_version,
            "ok": False,
            "error_code": error_code,
            "error": message,
        }
        if stage is not None and reason_code is not None:
            payload["stage"] = stage
            payload["reason_code"] = reason_code
        output.emit_json(payload)
    else:
        output.error(message)
    raise typer.Exit(1)


def _exit_workflow_ssm_failure(exc) -> None:
    """Surface the remote workflow probe's diagnostics, not only the SSM wrapper RC."""

    payload = {
        "ok": False,
        "instance_id": exc.result.instance_id,
        "ssm_command_id": exc.result.command_id,
        "status": exc.result.status,
        "response_code": exc.result.response_code,
        "stdout": exc.result.stdout,
        "stderr": exc.result.stderr,
        "error": str(exc),
    }
    if _json_mode():
        output.emit_json(payload)
    else:
        if exc.result.stdout.strip():
            typer.echo(exc.result.stdout.rstrip())
        if exc.result.stderr.strip():
            typer.echo(exc.result.stderr.rstrip(), err=True)
        output.error(str(exc))
    raise typer.Exit(exc.result.response_code or 1) from exc


def headnode_connect(
    profile: Optional[str] = typer.Option(
        None,
        "--profile",
        help="AWS CLI profile. Defaults to AWS_PROFILE env var.",
    ),
    region: Optional[str] = typer.Option(
        None,
        "--region",
        help="AWS region. Prompts when omitted.",
    ),
    cluster: Optional[str] = typer.Option(
        None,
        "--cluster",
        "--cluster-name",
        help="ParallelCluster name. Prompts when omitted.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Print the Session Manager command without opening a session.",
    ),
    remote_user: str = typer.Option(
        "auto",
        "--remote-user",
        help="Remote login user: auto, ubuntu, or ec2-user.",
    ),
    session_document_name: str = typer.Option(
        "SSM-SessionManagerRunShell",
        "--session-document-name",
        help="Exact SSM Session document whose user and login-shell contract must match.",
    ),
) -> None:
    """Open a cluster-appropriate bash login/interactive shell on a headnode."""

    from daylily_ec.aws.ssm import (
        SsmError,
        require_session_document_name,
        resolve_remote_user,
        start_session,
        wait_for_ssm_online,
    )
    from daylily_ec.scripts.common import CommandError

    _warn_if_dayec_env_inactive()
    try:
        session_document_name = require_session_document_name(session_document_name)
        resolved_profile, resolved_region, resolved_cluster, target = _resolve_headnode_cli_target(
            profile=profile,
            region=region,
            cluster=cluster,
        )
        wait_for_ssm_online(
            target.instance_id,
            resolved_region,
            profile=resolved_profile,
            timeout=120,
        )
        resolved_remote_user = resolve_remote_user(
            target.instance_id,
            resolved_region,
            profile=resolved_profile,
            as_user=remote_user,
        )
        connect_cmd = (
            "aws ssm start-session "
            f"--region {resolved_region} "
            f"--target {target.instance_id} "
            f"--document-name {shlex.quote(session_document_name)}"
        )
        public_argv = [
            "dyec",
            "headnode",
            "connect",
            "--profile",
            resolved_profile,
            "--region",
            resolved_region,
            "--cluster",
            resolved_cluster,
            "--remote-user",
            resolved_remote_user,
            "--session-document-name",
            session_document_name,
        ]
        payload = {
            "schema_version": "dyec.headnode.connection.v1",
            "ok": True,
            "available": True,
            "profile": resolved_profile,
            "region": resolved_region,
            "cluster": resolved_cluster,
            "instance_id": target.instance_id,
            "remote_user": resolved_remote_user,
            "session_document_name": session_document_name,
            "command_argv": public_argv,
            "command": shlex.join(public_argv),
        }
        if _json_mode():
            if not dry_run:
                _exit_versioned_contract_error(
                    schema_version="dyec.headnode.connection.v1",
                    error_code="json_connection_requires_dry_run",
                    message="JSON headnode connection inspection requires --dry-run.",
                )
            output.emit_json(payload)
            return
        output.print_text(
            f"Opening Session Manager session as {resolved_remote_user} to {target.instance_id} "
            f"(cluster={resolved_cluster} region={resolved_region} profile={resolved_profile})"
        )
        output.print_text(f"Session Manager command: {connect_cmd}")
        if dry_run:
            raise typer.Exit(0)
        raise typer.Exit(
            start_session(
                target.instance_id,
                resolved_region,
                profile=resolved_profile,
                as_user=resolved_remote_user,
                replace_process=True,
                session_document_name=session_document_name,
            )
        )
    except (CommandError, SsmError, TimeoutError) as exc:
        _exit_headnode_error(exc)


def headnode_info(
    profile: Optional[str] = typer.Option(
        None,
        "--profile",
        help="AWS CLI profile. Defaults to AWS_PROFILE env var.",
    ),
    region: Optional[str] = typer.Option(
        None,
        "--region",
        help="AWS region. Prompts when omitted.",
    ),
    cluster: Optional[str] = typer.Option(
        None,
        "--cluster",
        "--cluster-name",
        help="ParallelCluster name. Prompts when omitted.",
    ),
) -> None:
    """Return the full pcluster describe-cluster payload for a headnode."""

    from daylily_ec.scripts.common import CommandError

    _warn_if_dayec_env_inactive()
    try:
        resolved_profile, resolved_region, resolved_cluster = _resolve_headnode_cli_selection(
            profile=profile,
            region=region,
            cluster=cluster,
        )
        payload = _describe_headnode_cluster(
            profile=resolved_profile,
            region=resolved_region,
            cluster=resolved_cluster,
        )
    except CommandError as exc:
        _exit_headnode_error(exc)

    if _json_mode():
        output.emit_json(payload)
        return
    typer.echo(json.dumps(payload, indent=2, sort_keys=False))


def headnode_jobs(
    profile: Optional[str] = typer.Option(
        None,
        "--profile",
        help="AWS CLI profile. Defaults to AWS_PROFILE env var.",
    ),
    region: Optional[str] = typer.Option(
        None,
        "--region",
        help="AWS region. Prompts when omitted.",
    ),
    cluster: Optional[str] = typer.Option(
        None,
        "--cluster",
        "--cluster-name",
        help="ParallelCluster name. Prompts when omitted.",
    ),
    remote_user: str = typer.Option(
        "auto",
        "--remote-user",
        help="Remote login user for SSM Run Command: auto, ubuntu, or ec2-user.",
    ),
) -> None:
    """Print Slurm jobs from the headnode using the Daylily sq format."""

    from daylily_ec.aws.ssm import (
        SsmCommandFailedError,
        SsmError,
        run_shell,
        wait_for_ssm_online,
    )
    from daylily_ec.headnode import SQUEUE_FORMAT
    from daylily_ec.scripts.common import CommandError

    _warn_if_dayec_env_inactive()
    try:
        resolved_profile, resolved_region, _resolved_cluster, target = _resolve_headnode_cli_target(
            profile=profile,
            region=region,
            cluster=cluster,
        )
        wait_for_ssm_online(
            target.instance_id,
            resolved_region,
            profile=resolved_profile,
            timeout=120,
        )
        result = run_shell(
            target.instance_id,
            resolved_region,
            "set -euo pipefail\nsqueue -o " + shlex.quote(SQUEUE_FORMAT),
            profile=resolved_profile,
            as_user=remote_user,
            timeout=120,
            comment="Daylily headnode Slurm jobs",
        )
    except SsmCommandFailedError as exc:
        if exc.result.stderr.strip():
            typer.echo(exc.result.stderr.rstrip(), err=True)
        _exit_headnode_error(exc)
    except (CommandError, SsmError, TimeoutError) as exc:
        _exit_headnode_error(exc)

    if result.stdout:
        typer.echo(result.stdout.rstrip())
    if result.stderr:
        typer.echo(result.stderr.rstrip(), err=True)


def headnode_run(
    command: str = typer.Argument(..., help="Command string to run on the headnode."),
    profile: Optional[str] = typer.Option(
        None,
        "--profile",
        help="AWS CLI profile. Defaults to AWS_PROFILE env var.",
    ),
    region: Optional[str] = typer.Option(
        None,
        "--region",
        help="AWS region. Prompts when omitted.",
    ),
    cluster: Optional[str] = typer.Option(
        None,
        "--cluster",
        "--cluster-name",
        help="ParallelCluster name. Prompts when omitted.",
    ),
    cwd: Optional[str] = typer.Option(
        None,
        "--cwd",
        help="Optional working directory on the headnode before running the command.",
    ),
    remote_user: str = typer.Option(
        "auto",
        "--remote-user",
        help="Remote login user for SSM Run Command: auto, ubuntu, or ec2-user.",
    ),
    timeout: int = typer.Option(
        300,
        "--timeout",
        help="SSM command timeout in seconds.",
    ),
) -> None:
    """Run one arbitrary command on the headnode and return stdout/stderr."""

    from daylily_ec.aws.ssm import (
        SsmCommandFailedError,
        SsmError,
        run_shell,
        wait_for_ssm_online,
    )
    from daylily_ec.scripts.common import CommandError

    _warn_if_dayec_env_inactive()
    try:
        if not command.strip():
            raise CommandError("command must not be blank")
        resolved_profile, resolved_region, resolved_cluster, target = _resolve_headnode_cli_target(
            profile=profile,
            region=region,
            cluster=cluster,
        )
        wait_for_ssm_online(
            target.instance_id,
            resolved_region,
            profile=resolved_profile,
            timeout=120,
        )
        script_lines = ["set -euo pipefail"]
        if cwd:
            script_lines.append(f"cd {shlex.quote(cwd)}")
        script_lines.append(command)
        result = run_shell(
            target.instance_id,
            resolved_region,
            "\n".join(script_lines),
            profile=resolved_profile,
            as_user=remote_user,
            timeout=timeout,
            comment="DYEC headnode run",
        )
        payload = {
            "ok": True,
            "cluster": resolved_cluster,
            "region": resolved_region,
            "instance_id": target.instance_id,
            "ssm_command_id": result.command_id,
            "response_code": result.response_code,
            "stdout": result.stdout,
            "stderr": result.stderr,
        }
        if _json_mode():
            output.emit_json(payload)
            return
        if result.stdout:
            typer.echo(result.stdout.rstrip())
        if result.stderr:
            typer.echo(result.stderr.rstrip(), err=True)
    except SsmCommandFailedError as exc:
        payload = {
            "ok": False,
            "instance_id": exc.result.instance_id,
            "ssm_command_id": exc.result.command_id,
            "status": exc.result.status,
            "response_code": exc.result.response_code,
            "stdout": exc.result.stdout,
            "stderr": exc.result.stderr,
            "error": str(exc),
        }
        if _json_mode():
            output.emit_json(payload)
        else:
            if exc.result.stdout:
                typer.echo(exc.result.stdout.rstrip())
            if exc.result.stderr:
                typer.echo(exc.result.stderr.rstrip(), err=True)
            output.error(str(exc))
        raise typer.Exit(exc.result.response_code or 1) from exc
    except (CommandError, SsmError, TimeoutError) as exc:
        _exit_headnode_error(exc)


def _run_headnode_semantic_script(
    *,
    profile: Optional[str],
    region: Optional[str],
    cluster: Optional[str],
    script: Union[str, Callable[[str], str]],
    parser,
    comment: str,
    timeout: int = 120,
) -> dict[str, Any]:
    from daylily_ec.aws.context import AWSContext
    from daylily_ec.aws.ssm import (
        SsmCommandFailedError, SsmError, resolve_remote_user, run_shell, wait_for_ssm_online,
    )
    from daylily_ec.scripts.common import CommandError

    try:
        if isinstance(timeout, bool) or timeout < 1:
            raise ValueError("timeout must be a positive integer")
        resolved_profile, resolved_region, resolved_cluster, target = _resolve_headnode_cli_target(
            profile=profile,
            region=region,
            cluster=cluster,
        )
        aws_context = AWSContext.build_region(resolved_region, resolved_profile)
        wait_for_ssm_online(
            target.instance_id,
            resolved_region,
            profile=resolved_profile,
            timeout=120,
        )
        remote_user = resolve_remote_user(
            target.instance_id,
            resolved_region,
            profile=resolved_profile,
            as_user="auto",
        )
        remote_script = script(remote_user) if callable(script) else script
        try:
            result = run_shell(
                target.instance_id,
                resolved_region,
                remote_script,
                profile=resolved_profile,
                as_user=remote_user,
                timeout=timeout,
                comment=comment,
            )
        except SsmCommandFailedError as exc:
            # Preserve a native failure receipt when one exists. Probes that
            # exit before their marker retain the original provider failure.
            detail = str(exc.result.stderr or exc).strip()[-2000:]
            try:
                failed_payload = parser(exc.result.stdout)
            except (ValueError, RuntimeError):
                failed_payload = None
            if isinstance(failed_payload, dict) and failed_payload.get("ok") is False:
                native_error = str(failed_payload.get("error") or "").strip()
                if native_error:
                    detail = f"{native_error}: {detail}"
            raise CommandError(f"Semantic headnode command failed: {detail}") from exc
        payload = parser(result.stdout)
        if not isinstance(payload, dict):
            raise ValueError("semantic headnode parser must return a JSON object")
        if payload.get("ok") is False:
            raise CommandError(
                f"Semantic headnode command failed: {payload.get('error') or 'remote probe failed'}"
            )
        return {
            **payload,
            "profile": resolved_profile,
            "account_id": aws_context.account_id,
            "cluster": resolved_cluster,
            "region": resolved_region,
            "instance_id": target.instance_id,
            "ssm_command_id": result.command_id,
        }
    except (CommandError, SsmError, TimeoutError, ValueError, RuntimeError):
        raise


def _emit_headnode_payload(payload: dict[str, Any]) -> None:
    if _json_mode():
        output.emit_json(payload)
        return
    typer.echo(json.dumps(payload, indent=2, sort_keys=True))


_SEMANTIC_OPERATION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")


def _semantic_operation_id(value: str) -> str:
    resolved = str(value or "")
    if not _SEMANTIC_OPERATION_ID_RE.fullmatch(resolved):
        raise ValueError(
            "operation_id must be 1-64 characters using only letters, numbers, '.', '_', ':', or '-'"
        )
    return resolved


def headnode_system_info(
    profile: Optional[str] = typer.Option(None, "--profile", help="AWS CLI profile."),
    region: Optional[str] = typer.Option(None, "--region", help="AWS region."),
    cluster: Optional[str] = typer.Option(None, "--cluster", "--cluster-name"),
    timeout: int = typer.Option(120, "--timeout", help="SSM command timeout in seconds."),
) -> None:
    """Return bounded static headnode host facts as JSON."""

    from daylily_ec.headnode_observability import (
        build_system_info_script,
        parse_system_info_output,
    )

    _warn_if_dayec_env_inactive()
    try:
        payload = _run_headnode_semantic_script(
            profile=profile,
            region=region,
            cluster=cluster,
            script=build_system_info_script(),
            parser=parse_system_info_output,
            comment="DYEC headnode system info",
            timeout=timeout,
        )
        _emit_headnode_payload(payload)
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def headnode_fsx_usage(
    profile: Optional[str] = typer.Option(None, "--profile", help="AWS CLI profile."),
    region: Optional[str] = typer.Option(None, "--region", help="AWS region."),
    cluster: Optional[str] = typer.Option(None, "--cluster", "--cluster-name"),
    timeout: int = typer.Option(120, "--timeout", help="SSM command timeout in seconds."),
) -> None:
    """Return bounded `df -Pk /fsx` facts as JSON."""

    from daylily_ec.headnode_observability import (
        build_fsx_usage_script,
        parse_fsx_usage_output,
    )

    _warn_if_dayec_env_inactive()
    try:
        payload = _run_headnode_semantic_script(
            profile=profile,
            region=region,
            cluster=cluster,
            script=lambda remote_user: build_fsx_usage_script(remote_user=remote_user),
            parser=parse_fsx_usage_output,
            comment="DYEC headnode FSx usage",
            timeout=timeout,
        )
        _emit_headnode_payload(payload)
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def headnode_analysis_roots(
    profile: Optional[str] = typer.Option(None, "--profile", help="AWS CLI profile."),
    region: Optional[str] = typer.Option(None, "--region", help="AWS region."),
    cluster: Optional[str] = typer.Option(None, "--cluster", "--cluster-name"),
    mode: str = typer.Option(
        "direct",
        "--mode",
        help="Discovery mode: direct or recursive-dayoa.",
    ),
    max_results: int = typer.Option(200, "--max-results", help="Maximum analyses returned."),
    max_depth: int = typer.Option(8, "--max-depth", help="Recursive search depth."),
    max_scanned_entries: int = typer.Option(
        10000,
        "--max-scanned-entries",
        help="Maximum filesystem entries inspected.",
    ),
    timeout: int = typer.Option(300, "--timeout", help="SSM command timeout in seconds."),
) -> None:
    """Discover DayOA analysis roots under /fsx/analysis_results with bounded traversal."""

    from daylily_ec.headnode_observability import (
        build_analysis_discovery_script,
        parse_analysis_discovery_output,
    )

    _warn_if_dayec_env_inactive()
    try:
        payload = _run_headnode_semantic_script(
            profile=profile,
            region=region,
            cluster=cluster,
            script=lambda remote_user: build_analysis_discovery_script(
                mode,
                max_results=max_results,
                max_depth=max_depth,
                max_scanned_entries=max_scanned_entries,
                remote_user=remote_user,
            ),
            parser=parse_analysis_discovery_output,
            comment="DYEC headnode analysis discovery",
            timeout=timeout,
        )
        _emit_headnode_payload(payload)
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def headnode_dayoa_controllers(
    profile: Optional[str] = typer.Option(None, "--profile", help="AWS CLI profile."),
    region: Optional[str] = typer.Option(None, "--region", help="AWS region."),
    cluster: Optional[str] = typer.Option(None, "--cluster", "--cluster-name"),
    max_controllers: Optional[int] = typer.Option(
        None,
        "--max-controllers",
        help="Optional explicit controller-row limit; omitted returns all rows.",
    ),
    max_tmux_panes: Optional[int] = typer.Option(
        None,
        "--max-tmux-panes",
        help="Optional explicit tmux-pane limit; omitted returns all rows.",
    ),
    max_slurm_jobs: Optional[int] = typer.Option(
        None,
        "--max-slurm-jobs",
        help="Optional explicit Slurm-job limit; omitted returns all rows.",
    ),
    timeout: int = typer.Option(180, "--timeout", help="SSM command timeout in seconds."),
) -> None:
    """Inventory all DayOA controllers, tmux panes, and Slurm jobs by default."""

    from daylily_ec.headnode_control import (
        build_controller_inventory_script,
        parse_controller_inventory_output,
    )

    _warn_if_dayec_env_inactive()
    try:
        payload = _run_headnode_semantic_script(
            profile=profile,
            region=region,
            cluster=cluster,
            script=lambda remote_user: build_controller_inventory_script(
                max_controllers=max_controllers,
                max_tmux_panes=max_tmux_panes,
                max_slurm_jobs=max_slurm_jobs,
                remote_user=remote_user,
            ),
            parser=parse_controller_inventory_output,
            comment="DYEC headnode controller inventory",
            timeout=timeout,
        )
        _emit_headnode_payload(payload)
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def headnode_scheduler_snapshot(
    profile: Optional[str] = typer.Option(None, "--profile", help="Exact AWS CLI profile."),
    region: Optional[str] = typer.Option(None, "--region", help="Exact AWS region."),
    cluster: Optional[str] = typer.Option(None, "--cluster", "--cluster-name"),
    max_jobs: Optional[int] = typer.Option(
        None,
        "--max-jobs",
        help="Optional explicit job-row limit; omitted returns all rows.",
    ),
    max_nodes: Optional[int] = typer.Option(
        None,
        "--max-nodes",
        help="Optional explicit node-row limit; omitted returns all rows.",
    ),
    timeout: int = typer.Option(120, "--timeout", help="SSM timeout in seconds."),
) -> None:
    """Return a complete, versioned scheduler snapshot by default."""

    from daylily_ec.headnode_receipts import (
        HeadnodeReceiptError,
        build_scheduler_snapshot_script,
        parse_scheduler_snapshot,
    )

    _warn_if_dayec_env_inactive()
    try:
        payload = _run_headnode_semantic_script(
            profile=profile,
            region=region,
            cluster=cluster,
            script=build_scheduler_snapshot_script(max_jobs=max_jobs, max_nodes=max_nodes),
            parser=parse_scheduler_snapshot,
            comment="DYEC scheduler snapshot",
            timeout=timeout,
        )
        _emit_headnode_payload(payload)
    except HeadnodeReceiptError as exc:
        _exit_versioned_contract_error(
            schema_version="dyec.headnode.scheduler_snapshot.v1",
            error_code="scheduler_snapshot_failed",
            message=str(exc),
        )
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def headnode_runtime_identity(
    profile: Optional[str] = typer.Option(None, "--profile", help="Exact AWS CLI profile."),
    region: Optional[str] = typer.Option(None, "--region", help="Exact AWS region."),
    cluster: Optional[str] = typer.Option(None, "--cluster", "--cluster-name"),
    timeout: int = typer.Option(120, "--timeout", help="Bounded SSM timeout in seconds."),
) -> None:
    """Return one typed installed-DYEC version and Git-provenance receipt."""

    from daylily_ec.headnode_receipts import (
        RUNTIME_IDENTITY_SCHEMA,
        HeadnodeReceiptError,
        build_runtime_identity_script,
        parse_runtime_identity,
    )

    _warn_if_dayec_env_inactive()
    try:
        payload = _run_headnode_semantic_script(
            profile=profile,
            region=region,
            cluster=cluster,
            script=build_runtime_identity_script(),
            parser=parse_runtime_identity,
            comment="DYEC headnode runtime identity",
            timeout=timeout,
        )
        _emit_headnode_payload(payload)
    except HeadnodeReceiptError as exc:
        _exit_versioned_contract_error(
            schema_version=RUNTIME_IDENTITY_SCHEMA,
            error_code="runtime_identity_failed",
            message=str(exc),
        )
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def headnode_controller_evidence(
    profile: str = typer.Option(..., "--profile", help="Exact AWS CLI profile."),
    region: str = typer.Option(..., "--region", help="Exact AWS region."),
    cluster: str = typer.Option(..., "--cluster", "--cluster-name"),
    analysis_root: str = typer.Option(
        ...,
        "--analysis-root",
        help="Exact /fsx/analysis_results/<owner>/<analysis_id> root.",
    ),
    controller_pid: str = typer.Option(..., "--controller-pid", help="Persisted controller PID."),
    confirm_pid: str = typer.Option(..., "--confirm-pid", help="Must exactly match controller PID."),
    expected_cwd: str = typer.Option(
        ...,
        "--expected-cwd",
        help="Persisted exact controller working directory beneath the analysis root.",
    ),
    log_file: str = typer.Option(
        ...,
        "--log-file",
        help="Exact relative Snakemake log path beneath the analysis root.",
    ),
    dag_file: str = typer.Option(
        ...,
        "--dag-file",
        help="Exact relative existing DAG path beneath the analysis root.",
    ),
    output_dir: str = typer.Option(
        ...,
        "--output-dir",
        help="Absolute owned 0700 directory for atomic local evidence materialization.",
    ),
    staging_s3_uri: str = typer.Option(
        ...,
        "--staging-s3-uri",
        help="Required caller-managed s3://bucket/prefix relay; one unique object is retained.",
    ),
    timeout: int = typer.Option(180, "--timeout", help="Bounded SSM timeout in seconds."),
) -> None:
    """Stage and atomically materialize one fixed controller log/DAG evidence pair."""

    from daylily_ec.headnode_receipts import (
        MAX_ENVELOPE_BYTES,
        HeadnodeReceiptError,
        build_controller_evidence_script,
        materialize_controller_evidence,
        parse_controller_evidence_envelope,
        parse_staged_controller_evidence,
    )

    _warn_if_dayec_env_inactive()
    try:
        transfer_prefix = _headnode_transfer_prefix(
            staging_s3_uri=staging_s3_uri,
            cluster=cluster,
        )
        envelope_s3_uri = f"{transfer_prefix}/controller-evidence.json"
        remote_payload = _run_headnode_semantic_script(
            profile=profile,
            region=region,
            cluster=cluster,
            script=build_controller_evidence_script(
                analysis_root=analysis_root,
                controller_pid=controller_pid,
                confirm_pid=confirm_pid,
                expected_cwd=expected_cwd,
                log_file=log_file,
                dag_file=dag_file,
                staging_s3_uri=envelope_s3_uri,
            ),
            parser=parse_staged_controller_evidence,
            comment="DYEC bounded controller evidence",
            timeout=timeout,
        )
        if remote_payload.get("envelope_s3_uri") != envelope_s3_uri:
            raise HeadnodeReceiptError("controller evidence relay identity changed")
        with tempfile.TemporaryDirectory(prefix="dyec-controller-evidence-") as temporary_dir:
            envelope_path = Path(temporary_dir) / "controller-evidence.json"
            _run_aws_s3_cp(
                [envelope_s3_uri, str(envelope_path)],
                profile=remote_payload["profile"],
                region=remote_payload["region"],
            )
            if envelope_path.stat().st_size > MAX_ENVELOPE_BYTES:
                raise HeadnodeReceiptError("controller evidence relay exceeded the fixed size bound")
            envelope = parse_controller_evidence_envelope(
                envelope_path.read_bytes(),
                staged_receipt=remote_payload,
            )
        materialized = materialize_controller_evidence(
            envelope,
            output_dir=output_dir,
            staged_receipt=remote_payload,
        )
        materialized.update(
            {
                "profile": remote_payload["profile"],
                "region": remote_payload["region"],
                "cluster": remote_payload["cluster"],
                "instance_id": remote_payload["instance_id"],
                "ssm_command_id": remote_payload["ssm_command_id"],
                "generated_at": remote_payload["collected_at"],
            }
        )
        _emit_headnode_payload(materialized)
    except HeadnodeReceiptError as exc:
        _exit_versioned_contract_error(
            schema_version="dyec.headnode.controller_evidence.v1",
            error_code="controller_evidence_failed",
            message=str(exc),
        )
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def headnode_dayoa_controller_action(
    profile: Optional[str] = typer.Option(None, "--profile", help="AWS CLI profile."),
    region: Optional[str] = typer.Option(None, "--region", help="AWS region."),
    cluster: Optional[str] = typer.Option(None, "--cluster", "--cluster-name"),
    pid: str = typer.Option(..., "--pid", help="Controller process PID."),
    confirm_pid: str = typer.Option(
        ...,
        "--confirm-pid",
        help="Must exactly match --pid.",
    ),
    analysis_root: str = typer.Option(
        ...,
        "--analysis-root",
        help="Exact /fsx/analysis_results/<owner>/<analysis> root for the controller.",
    ),
    action: str = typer.Option(..., "--action", help="stop, restart, or kill."),
    operation_id: str = typer.Option(
        ..., "--operation-id", help="Unique caller operation identifier."
    ),
    timeout: int = typer.Option(120, "--timeout", help="SSM command timeout in seconds."),
) -> None:
    """Signal one validated DayOA controller process by exact PID and analysis root."""

    from daylily_ec.headnode_control import (
        build_controller_action_script,
        parse_controller_action_output,
    )

    _warn_if_dayec_env_inactive()
    try:
        resolved_operation_id = _semantic_operation_id(operation_id)
        payload = _run_headnode_semantic_script(
            profile=profile,
            region=region,
            cluster=cluster,
            script=build_controller_action_script(
                pid=pid,
                confirm_pid=confirm_pid,
                expected_analysis_root=analysis_root,
                action=action,
            ),
            parser=parse_controller_action_output,
            comment=f"DYEC headnode controller {action} ({resolved_operation_id})",
            timeout=timeout,
        )
        payload["operation_id"] = resolved_operation_id
        _emit_headnode_payload(payload)
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def headnode_slurm_job_action(
    job_ids: List[str] = typer.Option(
        ..., "--job-id", help="Exact Slurm job ID; repeat for multiple jobs."
    ),
    profile: Optional[str] = typer.Option(None, "--profile", help="AWS CLI profile."),
    region: Optional[str] = typer.Option(None, "--region", help="AWS region."),
    cluster: Optional[str] = typer.Option(None, "--cluster", "--cluster-name"),
    action: str = typer.Option(..., "--action", help="suspend, resume, or cancel."),
    timeout: int = typer.Option(120, "--timeout", help="SSM command timeout in seconds."),
) -> None:
    """Run an explicit Slurm job action against listed job IDs only."""

    from daylily_ec.headnode_control import (
        build_slurm_job_action_script,
        parse_slurm_job_action_output,
    )

    _warn_if_dayec_env_inactive()
    try:
        payload = _run_headnode_semantic_script(
            profile=profile,
            region=region,
            cluster=cluster,
            script=build_slurm_job_action_script(action=action, job_ids=job_ids),
            parser=parse_slurm_job_action_output,
            comment=f"DYEC headnode Slurm job {action}",
            timeout=timeout,
        )
        _emit_headnode_payload(payload)
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def headnode_slurm_drain(
    profile: Optional[str] = typer.Option(None, "--profile", help="AWS CLI profile."),
    region: Optional[str] = typer.Option(None, "--region", help="AWS region."),
    cluster: Optional[str] = typer.Option(None, "--cluster", "--cluster-name"),
    confirm_cluster: str = typer.Option(
        ...,
        "--confirm-cluster",
        help="Must exactly match the resolved --cluster.",
    ),
    reason: str = typer.Option(..., "--reason", help="Reason recorded for drain."),
    operation_id: str = typer.Option(..., "--operation-id", help="Operator-provided action id."),
    timeout: int = typer.Option(120, "--timeout", help="SSM command timeout in seconds."),
) -> None:
    """Drain all Slurm nodes with exact cluster confirmation; never cancel jobs."""

    from daylily_ec.headnode_control import (
        build_slurm_all_node_state_script,
        parse_slurm_all_node_state_output,
    )

    _warn_if_dayec_env_inactive()
    try:
        resolved_operation_id = _semantic_operation_id(operation_id)
        resolved_profile, resolved_region, resolved_cluster = _resolve_headnode_cli_selection(
            profile=profile,
            region=region,
            cluster=cluster,
        )
        script = build_slurm_all_node_state_script(
            action="drain",
            cluster=resolved_cluster,
            confirm_cluster=confirm_cluster,
            reason=reason,
            operation_id=resolved_operation_id,
        )
        payload = _run_headnode_semantic_script(
            profile=resolved_profile,
            region=resolved_region,
            cluster=resolved_cluster,
            script=script,
            parser=parse_slurm_all_node_state_output,
            timeout=timeout,
            comment=f"DYEC Slurm all-node drain ({resolved_operation_id})",
        )
        _emit_headnode_payload(payload)
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def _normalize_staging_s3_uri(value: str) -> str:
    cleaned = str(value or "").strip().rstrip("/")
    if not cleaned.startswith("s3://"):
        raise ValueError("--staging-s3-uri must be an s3:// URI.")
    bucket_and_key = cleaned[len("s3://") :]
    if not bucket_and_key or "/" not in bucket_and_key:
        raise ValueError("--staging-s3-uri must include a bucket and prefix.")
    return cleaned


def _headnode_transfer_prefix(*, staging_s3_uri: str, cluster: str) -> str:
    safe_cluster = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in cluster)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    return (
        f"{_normalize_staging_s3_uri(staging_s3_uri)}/"
        f"dyec-headnode-transfer/{safe_cluster}/{stamp}-{uuid.uuid4().hex[:12]}"
    )


def _run_aws_s3_cp(args: list[str], *, profile: str, region: str) -> None:
    from daylily_ec.scripts.common import CommandError, aws_env

    try:
        proc = subprocess.run(
            ["aws", "s3", "cp", *args],
            capture_output=True,
            text=True,
            env=aws_env(profile=profile, region=region),
        )
    except FileNotFoundError as exc:
        raise CommandError("aws CLI not found on PATH.") from exc
    if proc.returncode != 0:
        raise CommandError(f"aws s3 cp failed: {_command_failure_detail(proc)}")


def headnode_upload(
    local_path: Path = typer.Argument(..., help="Local file or directory to upload."),
    remote_path: str = typer.Argument(..., help="Destination path on the headnode."),
    profile: Optional[str] = typer.Option(
        None,
        "--profile",
        help="AWS CLI profile. Defaults to AWS_PROFILE env var.",
    ),
    region: Optional[str] = typer.Option(
        None,
        "--region",
        help="AWS region. Prompts when omitted.",
    ),
    cluster: Optional[str] = typer.Option(
        None,
        "--cluster",
        "--cluster-name",
        help="ParallelCluster name. Prompts when omitted.",
    ),
    staging_s3_uri: str = typer.Option(
        ...,
        "--staging-s3-uri",
        help="Required temporary s3://bucket/prefix used as the relay between local and headnode.",
    ),
    recursive: bool = typer.Option(
        False,
        "-r",
        "--recursive",
        help="Recursively copy a directory.",
    ),
    remote_user: str = typer.Option(
        "auto",
        "--remote-user",
        help="Remote login user for SSM Run Command: auto, ubuntu, or ec2-user.",
    ),
    timeout: int = typer.Option(
        900,
        "--timeout",
        help="SSM command timeout in seconds for the headnode copy step.",
    ),
) -> None:
    """Copy a local file or directory to the headnode through an explicit S3 relay."""

    from daylily_ec.aws.ssm import (
        SsmCommandFailedError,
        SsmError,
        run_shell,
        wait_for_ssm_online,
    )
    from daylily_ec.scripts.common import CommandError

    _warn_if_dayec_env_inactive()
    try:
        source = local_path.expanduser()
        if recursive:
            if not source.is_dir():
                raise CommandError(f"Recursive upload source is not a directory: {source}")
        elif not source.is_file():
            raise CommandError(f"Upload source is not a regular file: {source}")

        resolved_profile, resolved_region, resolved_cluster, target = _resolve_headnode_cli_target(
            profile=profile,
            region=region,
            cluster=cluster,
        )
        transfer_prefix = _headnode_transfer_prefix(
            staging_s3_uri=staging_s3_uri,
            cluster=resolved_cluster,
        )
        if recursive:
            relay_source = transfer_prefix + "/"
            _run_aws_s3_cp(
                ["--recursive", str(source), relay_source],
                profile=resolved_profile,
                region=resolved_region,
            )
            remote_script = "\n".join(
                [
                    "set -euo pipefail",
                    f"mkdir -p {shlex.quote(remote_path)}",
                    f"aws s3 cp --recursive {shlex.quote(relay_source)} {shlex.quote(remote_path)}",
                ]
            )
        else:
            relay_source = f"{transfer_prefix}/{source.name}"
            _run_aws_s3_cp(
                [str(source), relay_source],
                profile=resolved_profile,
                region=resolved_region,
            )
            remote_script = "\n".join(
                [
                    "set -euo pipefail",
                    f"remote_path={shlex.quote(remote_path)}",
                    'if [[ "$remote_path" == */ ]]; then mkdir -p "$remote_path"; '
                    'else mkdir -p "$(dirname "$remote_path")"; fi',
                    f'aws s3 cp {shlex.quote(relay_source)} "$remote_path"',
                ]
            )

        wait_for_ssm_online(
            target.instance_id,
            resolved_region,
            profile=resolved_profile,
            timeout=120,
        )
        result = run_shell(
            target.instance_id,
            resolved_region,
            remote_script,
            profile=resolved_profile,
            as_user=remote_user,
            timeout=timeout,
            comment="DYEC headnode upload",
        )
    except SsmCommandFailedError as exc:
        if exc.result.stderr.strip():
            typer.echo(exc.result.stderr.rstrip(), err=True)
        _exit_headnode_error(exc)
    except (CommandError, SsmError, TimeoutError, ValueError) as exc:
        _exit_headnode_error(exc)

    payload = {
        "direction": "upload",
        "cluster": resolved_cluster,
        "region": resolved_region,
        "instance_id": target.instance_id,
        "local_path": str(source),
        "remote_path": remote_path,
        "recursive": recursive,
        "staging_s3_uri": transfer_prefix + "/",
        "ssm_command_id": result.command_id,
    }
    if _json_mode():
        output.emit_json(payload)
        return
    output.success(f"Uploaded {source} to {remote_path} on {resolved_cluster}.")
    output.print_text(f"S3 relay retained at {transfer_prefix}/")


def headnode_download(
    remote_path: str = typer.Argument(..., help="Source path on the headnode."),
    local_path: Path = typer.Argument(..., help="Local destination file or directory."),
    profile: Optional[str] = typer.Option(
        None,
        "--profile",
        help="AWS CLI profile. Defaults to AWS_PROFILE env var.",
    ),
    region: Optional[str] = typer.Option(
        None,
        "--region",
        help="AWS region. Prompts when omitted.",
    ),
    cluster: Optional[str] = typer.Option(
        None,
        "--cluster",
        "--cluster-name",
        help="ParallelCluster name. Prompts when omitted.",
    ),
    staging_s3_uri: str = typer.Option(
        ...,
        "--staging-s3-uri",
        help="Required temporary s3://bucket/prefix used as the relay between headnode and local.",
    ),
    recursive: bool = typer.Option(
        False,
        "-r",
        "--recursive",
        help="Recursively copy a directory.",
    ),
    remote_user: str = typer.Option(
        "auto",
        "--remote-user",
        help="Remote login user for SSM Run Command: auto, ubuntu, or ec2-user.",
    ),
    timeout: int = typer.Option(
        900,
        "--timeout",
        help="SSM command timeout in seconds for the headnode copy step.",
    ),
) -> None:
    """Copy a file or directory from the headnode to local storage through an S3 relay."""

    from daylily_ec.aws.ssm import (
        SsmCommandFailedError,
        SsmError,
        run_shell,
        wait_for_ssm_online,
    )
    from daylily_ec.scripts.common import CommandError

    _warn_if_dayec_env_inactive()
    try:
        resolved_profile, resolved_region, resolved_cluster, target = _resolve_headnode_cli_target(
            profile=profile,
            region=region,
            cluster=cluster,
        )
        transfer_prefix = _headnode_transfer_prefix(
            staging_s3_uri=staging_s3_uri,
            cluster=resolved_cluster,
        )
        if recursive:
            relay_source = transfer_prefix + "/"
            remote_script = "\n".join(
                [
                    "set -euo pipefail",
                    f"test -d {shlex.quote(remote_path)}",
                    f"aws s3 cp --recursive {shlex.quote(remote_path)} {shlex.quote(relay_source)}",
                ]
            )
        else:
            remote_name = PurePosixPath(remote_path).name
            if not remote_name:
                raise CommandError("Non-recursive remote path must name a file.")
            relay_source = f"{transfer_prefix}/{remote_name}"
            remote_script = "\n".join(
                [
                    "set -euo pipefail",
                    f"test -f {shlex.quote(remote_path)}",
                    f"aws s3 cp {shlex.quote(remote_path)} {shlex.quote(relay_source)}",
                ]
            )

        wait_for_ssm_online(
            target.instance_id,
            resolved_region,
            profile=resolved_profile,
            timeout=120,
        )
        result = run_shell(
            target.instance_id,
            resolved_region,
            remote_script,
            profile=resolved_profile,
            as_user=remote_user,
            timeout=timeout,
            comment="DYEC headnode download",
        )
        destination = local_path.expanduser()
        if recursive:
            destination.mkdir(parents=True, exist_ok=True)
            _run_aws_s3_cp(
                ["--recursive", relay_source, str(destination)],
                profile=resolved_profile,
                region=resolved_region,
            )
        else:
            if str(local_path).endswith(os.sep):
                destination.mkdir(parents=True, exist_ok=True)
            elif destination.parent:
                destination.parent.mkdir(parents=True, exist_ok=True)
            _run_aws_s3_cp(
                [relay_source, str(destination)],
                profile=resolved_profile,
                region=resolved_region,
            )
    except SsmCommandFailedError as exc:
        if exc.result.stderr.strip():
            typer.echo(exc.result.stderr.rstrip(), err=True)
        _exit_headnode_error(exc)
    except (CommandError, SsmError, TimeoutError, ValueError) as exc:
        _exit_headnode_error(exc)

    payload = {
        "direction": "download",
        "cluster": resolved_cluster,
        "region": resolved_region,
        "instance_id": target.instance_id,
        "remote_path": remote_path,
        "local_path": str(destination),
        "recursive": recursive,
        "staging_s3_uri": transfer_prefix + "/",
        "ssm_command_id": result.command_id,
    }
    if _json_mode():
        output.emit_json(payload)
        return
    output.success(f"Downloaded {remote_path} from {resolved_cluster} to {destination}.")
    output.print_text(f"S3 relay retained at {transfer_prefix}/")


def _configure_headnode_command(
    *,
    profile: Optional[str],
    region: Optional[str],
    cluster: Optional[str],
    repo_overrides: Optional[Path],
    state_file: Optional[Path],
    dyec_deploy_key_secret_arn: Optional[str],
    dayoa_deploy_key_secret_arn: Optional[str],
    github_token_secret_arn: str,
    sequencing_data_s3_uri: Optional[str],
    remote_user: str,
    force: bool,
    controller_source_ref: Optional[str] = None,
    controller_source_commit: Optional[str] = None,
) -> None:
    from daylily_ec.aws.ssm import SsmError, resolve_headnode_instance_id, wait_for_ssm_online
    from daylily_ec.headnode_config_inputs import resolve_headnode_deploy_key_inputs
    from daylily_ec.scripts.common import CommandError
    from daylily_ec.scripts.daylily_cfg_headnode import _load_repo_overrides
    from daylily_ec.workflow.create_cluster import (
        configure_headnode,
        resolve_configured_headnode_repo_spec,
        validate_controller_source_selection,
    )

    _warn_if_dayec_env_inactive()
    def _explicit_deploy_key_value(value: Optional[str], *, option_name: str) -> str:
        if value is None:
            return ""
        cleaned = value.strip()
        if not cleaned:
            raise CommandError(f"{option_name} must be non-empty")
        return cleaned

    # Reject an explicitly supplied blank key reference before resolving or contacting a
    # headnode. An omitted option remains distinct from a blank value and may use the
    # exact state-file authority path below.
    try:
        try:
            validate_controller_source_selection(controller_source_ref, controller_source_commit)
        except RuntimeError as exc:
            raise CommandError(str(exc)) from exc
        dyec_key_arn = _explicit_deploy_key_value(
            dyec_deploy_key_secret_arn,
            option_name="--dyec-deploy-key-secret-arn",
        )
        dayoa_key_arn = _explicit_deploy_key_value(
            dayoa_deploy_key_secret_arn,
            option_name="--dayoa-deploy-key-secret-arn",
        )
        github_token_arn = github_token_secret_arn.strip()
        # Validate the explicit credential authority before looking up a live
        # headnode. A missing, partial, or malformed authority is a local
        # command error; it must not trigger provider discovery as a side effect.
        resolved_profile, resolved_region, resolved_cluster = _resolve_headnode_cli_selection(
            profile=profile,
            region=region,
            cluster=cluster,
        )
        deploy_key_inputs = resolve_headnode_deploy_key_inputs(
            cluster_name=resolved_cluster,
            region=resolved_region,
            state_file=state_file,
            dyec_deploy_key_secret_arn=dyec_key_arn,
            dayoa_deploy_key_secret_arn=dayoa_key_arn,
        )
        sequencing_source = ""
        analysis_results_binding = None
        if deploy_key_inputs.state_path is not None:
            saved_state = json.loads(deploy_key_inputs.state_path.read_text())
            if saved_state.get("analysis_results_storage") == "mirror-v1":
                from daylily_ec.results_binding import validate_results_binding
                analysis_results_binding = validate_results_binding(saved_state.get("analysis_results_binding"))
            if saved_state.get("sequencing_data_s3_uri"):
                from daylily_ec.sequencing_data import normalize_sequencing_uri
                sequencing_source = normalize_sequencing_uri(saved_state["sequencing_data_s3_uri"])
        if sequencing_data_s3_uri is not None:
            from daylily_ec.sequencing_data import normalize_sequencing_uri
            supplied_source = normalize_sequencing_uri(sequencing_data_s3_uri)
            if sequencing_source and supplied_source != sequencing_source:
                raise CommandError("Explicit sequencing source differs from the exact saved state")
            sequencing_source = supplied_source
        if not sequencing_source:
            raise CommandError("Supply --sequencing-data-s3-uri when no exact saved sequencing binding exists")
        target = resolve_headnode_instance_id(
            resolved_cluster,
            resolved_region,
            profile=resolved_profile,
        )
        overrides = _load_repo_overrides(str(repo_overrides) if repo_overrides else None)
        try:
            if controller_source_ref is None:
                dyec_repo_spec = resolve_configured_headnode_repo_spec(deploy_key_auth=True)
            else:
                dyec_repo_spec = resolve_configured_headnode_repo_spec(
                    deploy_key_auth=True, source_ref=controller_source_ref,
                )
        except RuntimeError as exc:
            raise CommandError(f"Unable to resolve the running DYEC release: {exc}") from exc
        wait_for_ssm_online(
            target.instance_id,
            resolved_region,
            profile=resolved_profile,
            timeout=120,
        )
        ok = configure_headnode(
            cluster_name=resolved_cluster,
            head_node_instance_id=target.instance_id,
            region=resolved_region,
            profile=resolved_profile,
            dyec_deploy_key_secret_arn=deploy_key_inputs.dyec_secret_arn,
            dyec_deploy_key_region=resolved_region,
            dyec_repo_url=dyec_repo_spec.url,
            dyec_repo_ref=dyec_repo_spec.ref,
            dyec_repo_commit=controller_source_commit or "",
            dayoa_deploy_key_secret_arn=deploy_key_inputs.dayoa_secret_arn,
            dayoa_deploy_key_region=resolved_region,
            github_token_secret_arn=github_token_arn,
            github_token_region=resolved_region if github_token_arn else "",
            repo_overrides=overrides or None,
            remote_user=remote_user,
            force=force,
            sequencing_data_s3_uri=sequencing_source,
            analysis_results_binding=analysis_results_binding,
        )
        if not ok:
            raise CommandError(f"Headnode configuration failed for cluster '{resolved_cluster}'.")
    except (CommandError, SsmError, TimeoutError) as exc:
        _exit_headnode_error(exc)

    if deploy_key_inputs.state_path is not None:
        output.print_text(
            "Using deploy-key references from state "
            f"{deploy_key_inputs.state_path} and config {deploy_key_inputs.config_path}."
        )
    output.success(f"Headnode configured via SSM for cluster '{resolved_cluster}'.")


def headnode_configure(
    controller_source_ref: Optional[str] = typer.Option(
        None, "--controller-source-ref",
        help="Explicit numeric controller release, paired with --controller-source-commit; records the actual configurator separately.",
    ),
    controller_source_commit: Optional[str] = typer.Option(
        None, "--controller-source-commit",
        help="Full immutable commit required at the selected controller release before native installation.",
    ),
    profile: Optional[str] = typer.Option(
        None,
        "--profile",
        help="AWS CLI profile. Defaults to AWS_PROFILE env var.",
    ),
    region: Optional[str] = typer.Option(
        None,
        "--region",
        help="AWS region. Prompts when omitted.",
    ),
    cluster: Optional[str] = typer.Option(
        None,
        "--cluster",
        "--cluster-name",
        help="ParallelCluster name. Prompts when omitted.",
    ),
    repo_overrides: Optional[Path] = typer.Option(
        None,
        "--repo-overrides",
        help="File containing repo overrides as repo-key:git-ref lines.",
    ),
    state_file: Optional[Path] = typer.Option(
        None,
        "--state-file",
        help=(
            "Exact local DYEC create-state JSON to use for deploy-key references. "
            "Required unless both exact deploy-key options are supplied."
        ),
    ),
    dyec_deploy_key_secret_arn: Optional[str] = typer.Option(
        None,
        "--dyec-deploy-key-secret-arn",
        help=(
            "Optional exact Secrets Manager ARN for the DYEC deploy key. Provide this and "
            "--dayoa-deploy-key-secret-arn together only to override the state-backed default."
        ),
    ),
    dayoa_deploy_key_secret_arn: Optional[str] = typer.Option(
        None,
        "--dayoa-deploy-key-secret-arn",
        help=(
            "Optional exact Secrets Manager ARN for the DayOA deploy key. Provide this and "
            "--dyec-deploy-key-secret-arn together only to override the state-backed default."
        ),
    ),
    github_token_secret_arn: str = typer.Option(
        "",
        "--github-token-secret-arn",
        help=(
            "Exact Secrets Manager ARN for the Daylily GitHub token. The token must allow "
            "read/write access to the DayOA and DYEC repositories; the headnode role must "
            "already allow access to this secret."
        ),
    ),
    sequencing_data_s3_uri: Optional[str] = typer.Option(
        None, "--sequencing-data-s3-uri",
        help="Exact sequencing root when recovering without state; must match any saved binding.",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help=(
            "Delete the exact DAYOA and DAY-EC Conda prefixes, including partial metadata, clean local "
            "Conda caches, and rebuild the pinned toolchain under an exclusive maintenance lock."
        ),
    ),
) -> None:
    """Configure a headnode with the same exact release as this DYEC executable."""

    _configure_headnode_command(
        profile=profile,
        region=region,
        cluster=cluster,
        repo_overrides=repo_overrides,
        state_file=state_file,
        dyec_deploy_key_secret_arn=dyec_deploy_key_secret_arn,
        dayoa_deploy_key_secret_arn=dayoa_deploy_key_secret_arn,
        github_token_secret_arn=github_token_secret_arn,
        sequencing_data_s3_uri=sequencing_data_s3_uri,
        remote_user="ubuntu",
        force=force,
        controller_source_ref=controller_source_ref,
        controller_source_commit=controller_source_commit,
    )


def headnode_configure_dragen(
    controller_source_ref: Optional[str] = typer.Option(
        None, "--controller-source-ref",
        help="Explicit numeric controller release, paired with --controller-source-commit; records the actual configurator separately.",
    ),
    controller_source_commit: Optional[str] = typer.Option(
        None, "--controller-source-commit",
        help="Full immutable commit required at the selected controller release before native installation.",
    ),
    profile: Optional[str] = typer.Option(
        None,
        "--profile",
        help="AWS CLI profile. Defaults to AWS_PROFILE env var.",
    ),
    region: Optional[str] = typer.Option(
        None,
        "--region",
        help="AWS region. Prompts when omitted.",
    ),
    cluster: Optional[str] = typer.Option(
        None,
        "--cluster",
        "--cluster-name",
        help="ParallelCluster name. Prompts when omitted.",
    ),
    repo_overrides: Optional[Path] = typer.Option(
        None,
        "--repo-overrides",
        help="File containing repo overrides as repo-key:git-ref lines.",
    ),
    state_file: Optional[Path] = typer.Option(
        None,
        "--state-file",
        help=(
            "Exact local DYEC create-state JSON to use for deploy-key references. "
            "Required unless both exact deploy-key options are supplied."
        ),
    ),
    dyec_deploy_key_secret_arn: Optional[str] = typer.Option(
        None,
        "--dyec-deploy-key-secret-arn",
        help=(
            "Optional exact Secrets Manager ARN for the DYEC deploy key. Provide this and "
            "--dayoa-deploy-key-secret-arn together only to override the state-backed default."
        ),
    ),
    dayoa_deploy_key_secret_arn: Optional[str] = typer.Option(
        None,
        "--dayoa-deploy-key-secret-arn",
        help=(
            "Optional exact Secrets Manager ARN for the DayOA deploy key. Provide this and "
            "--dyec-deploy-key-secret-arn together only to override the state-backed default."
        ),
    ),
    sequencing_data_s3_uri: Optional[str] = typer.Option(
        None, "--sequencing-data-s3-uri",
        help="Exact sequencing root when recovering without state; must match any saved binding.",
    ),
    github_token_secret_arn: str = typer.Option(
        "",
        "--github-token-secret-arn",
        help=(
            "Exact Secrets Manager ARN for the Daylily GitHub token. The token must allow "
            "read/write access to the DayOA and DYEC repositories; the headnode role must "
            "already allow access to this secret."
        ),
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help=(
            "Delete the exact DAYOA and DAY-EC Conda prefixes, including partial metadata, clean local "
            "Conda caches, and rebuild the pinned toolchain under an exclusive maintenance lock."
        ),
    ),
) -> None:
    """Configure a DRAGEN headnode with the same release as this DYEC executable."""

    _configure_headnode_command(
        profile=profile,
        region=region,
        cluster=cluster,
        repo_overrides=repo_overrides,
        state_file=state_file,
        dyec_deploy_key_secret_arn=dyec_deploy_key_secret_arn,
        dayoa_deploy_key_secret_arn=dayoa_deploy_key_secret_arn,
        github_token_secret_arn=github_token_secret_arn,
        sequencing_data_s3_uri=sequencing_data_s3_uri,
        remote_user="ec2-user",
        force=force,
        controller_source_ref=controller_source_ref,
        controller_source_commit=controller_source_commit,
    )


def _invoke_workflow_launch(argv: list[str]) -> int:
    from daylily_ec.scripts.daylily_run_omics_analysis_headnode import main as launch_main

    return int(launch_main(argv))


def _parse_workflow_launch_metadata(launch_stdout: str) -> dict[str, Any]:
    parsed: dict[str, Any] = {}
    for line in launch_stdout.splitlines():
        if line.startswith("__DAYLILY_SESSION__="):
            parsed["session_name"] = line.split("=", 1)[1].strip()
        elif line.startswith("__DAYLILY_RUN_DIR__="):
            parsed["run_dir"] = line.split("=", 1)[1].strip()
        elif line.startswith("__DAYLILY_REPO_PATH__="):
            parsed["repo_path"] = line.split("=", 1)[1].strip()
        elif line.startswith("__DAYLILY_DY_COMMAND__="):
            parsed["dy_command"] = line.split("=", 1)[1].strip()
        elif line.startswith("__DYEC_WORKFLOW_TARGET__="):
            parsed["target"] = json.loads(line.split("=", 1)[1])
        elif line.startswith("__DYEC_COST_CONTEXT__="):
            from daylily_ec.cost_context import parse_cost_context

            if "cost_context" in parsed:
                raise ValueError("workflow launch reported duplicate cost contexts")
            try:
                raw_context = json.loads(line.split("=", 1)[1].strip())
                cost_context = parse_cost_context(raw_context)
            except (json.JSONDecodeError, TypeError, ValueError) as exc:
                raise ValueError("workflow launch reported an invalid cost context") from exc
            parsed["cost_context"] = cost_context.to_dict()
    return parsed


CG_SLIM_MATERIALIZATION_MARKER = "__DYEC_CG_SLIM_MATERIALIZATION__="


def _cg_slim_materialization_script(workflow_paths: list[str]) -> str:
    """Build the bounded read-only headnode verifier for two mounted CG files."""

    return "\n".join(
        [
            "set -euo pipefail",
            "python3 - " + shlex.quote(json.dumps(workflow_paths)) + " <<'PY'",
            "import json",
            "import os",
            "import stat",
            "import sys",
            "paths = json.loads(sys.argv[1])",
            "for path in paths:",
            "    state = os.stat(path)",
            "    if not stat.S_ISREG(state.st_mode):",
            "        raise SystemExit('not a regular file: ' + path)",
            "    with open(path, 'rb') as handle:",
            "        gzip_magic = handle.read(2).hex()",
            "    if gzip_magic != '1f8b':",
            "        raise SystemExit('not a gzip stream: ' + path)",
            "    payload = {'workflow_path': path, 'size_bytes': state.st_size, 'gzip_magic': gzip_magic}",
            f"    print({CG_SLIM_MATERIALIZATION_MARKER!r} + json.dumps(payload, sort_keys=True))",
            "PY",
        ]
    )


def _parse_cg_slim_materialization(
    stdout: str, *, expected_paths: list[str]
) -> list[dict[str, object]]:
    """Parse exactly the two marker payloads emitted by the read-only verifier."""

    verified: list[dict[str, object]] = []
    for line in stdout.splitlines():
        if not line.startswith(CG_SLIM_MATERIALIZATION_MARKER):
            continue
        try:
            payload = json.loads(line[len(CG_SLIM_MATERIALIZATION_MARKER) :])
        except json.JSONDecodeError as exc:
            raise ValueError("mounted CG verifier emitted invalid JSON") from exc
        if not isinstance(payload, dict):
            raise ValueError("mounted CG verifier payload must be an object")
        verified.append(payload)
    if [str(item.get("workflow_path") or "") for item in verified] != expected_paths:
        raise ValueError("mounted CG verifier did not attest the exact expected pair in order")
    return verified


def samples_materialize_cg_slim(
    inputs_json: Path = typer.Option(
        ...,
        "--inputs-json",
        help="Explicit controller_analysis_units_inputs.json with exact CG source mappings.",
    ),
    output_dir: Path = typer.Option(
        ...,
        "--output-dir",
        help="Required new local directory for the inputs JSON and native preparation receipts.",
    ),
    reference_s3_uri: str = typer.Option(
        ...,
        "--reference-s3-uri",
        help="Exact S3 root mounted at --reference-fsx-root.",
    ),
    reference_fsx_root: str = typer.Option(
        ...,
        "--reference-fsx-root",
        help="Exact mounted reference role root; must be /fsx/references.",
    ),
    profile: Optional[str] = typer.Option(None, "--profile", help="AWS CLI profile."),
    region: Optional[str] = typer.Option(None, "--region", help="AWS region."),
    cluster: str = typer.Option(
        ...,
        "--cluster",
        "--cluster-name",
        help="Cluster whose headnode exposes the mounted slim inputs.",
    ),
    remote_user: str = typer.Option(
        "auto",
        "--remote-user",
        help="Remote SSM login user: auto, ubuntu, or ec2-user.",
    ),
) -> None:
    """Create a materialized JSON preparation receipt for an exact mounted CG slim pair."""

    from datetime import datetime, timezone

    from daylily_ec.aws.ssm import resolve_remote_user, run_shell, wait_for_ssm_online
    from daylily_ec.complete_genomics_manifest import (
        finalize_complete_genomics_slim_mounted_reference_materialization,
        generate_complete_genomics_slim_mounted_reference_inputs,
    )
    from daylily_ec.identity_receipts import validate as validate_identities
    from daylily_ec.manifest_set import atomic_json, load_analysis_inputs

    _warn_if_dayec_env_inactive()
    destination = output_dir.expanduser().resolve()
    temporary_root: Path | None = None
    try:
        if destination.exists():
            raise ValueError(
                f"refusing to overwrite existing CG slim preparation directory: {destination}"
            )
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary_root = Path(
            tempfile.mkdtemp(prefix=".dyec-cg-slim-materialize-", dir=str(destination.parent))
        )
        staged_bundle = temporary_root / "manifest"
        generate_complete_genomics_slim_mounted_reference_inputs(
            source=inputs_json.expanduser().resolve(),
            output_dir=staged_bundle,
            reference_s3_uri=reference_s3_uri,
            reference_fsx_root=reference_fsx_root,
        )
        manifests = load_analysis_inputs(staged_bundle / "controller_analysis_units_inputs.json")
        [sequencing_input] = manifests.rows["sequencing_inputs.tsv"]
        expected_paths = [
            sequencing_input["ILMN_R1_PATH"],
            sequencing_input["ILMN_R2_PATH"],
        ]
        resolved_profile, resolved_region, resolved_cluster, target = _resolve_headnode_cli_target(
            profile=profile,
            region=region,
            cluster=cluster,
        )
        wait_for_ssm_online(
            target.instance_id,
            resolved_region,
            profile=resolved_profile,
            timeout=120,
        )
        resolved_remote_user = resolve_remote_user(
            target.instance_id,
            resolved_region,
            profile=resolved_profile,
            as_user=remote_user,
        )
        remote_result = run_shell(
            target.instance_id,
            resolved_region,
            _cg_slim_materialization_script(expected_paths),
            profile=resolved_profile,
            as_user=resolved_remote_user,
            timeout=120,
            comment="Verify mounted Complete Genomics slim inputs",
        )
        files_verified = _parse_cg_slim_materialization(
            remote_result.stdout,
            expected_paths=expected_paths,
        )
        verified_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        receipt = finalize_complete_genomics_slim_mounted_reference_materialization(
            inputs_json=staged_bundle / "controller_analysis_units_inputs.json",
            files_verified=files_verified,
            verified_at=verified_at,
            headnode={
                "cluster": resolved_cluster,
                "region": resolved_region,
                "instance_id": target.instance_id,
                "ssm_command_id": remote_result.command_id,
                "remote_user": resolved_remote_user,
            },
        )
        identity_validation = validate_identities(staged_bundle / "controller_analysis_units_inputs.json")
        atomic_json(staged_bundle / "identity_validation_receipt.json", identity_validation)
        os.replace(staged_bundle, destination)
        temporary_root.rmdir()
        temporary_root = None
        payload = {
            "schema_version": "dyec.complete_genomics.slim_materialization.v1",
            "inputs_json": str(destination / "controller_analysis_units_inputs.json"),
            "source_inputs_json": str(inputs_json.expanduser().resolve()),
            "staging_receipt": receipt,
            "identity_validation": identity_validation,
        }
        if _json_mode():
            output.emit_json(payload)
        else:
            typer.echo(f"Materialized CG slim JSON inputs at {destination}")
    except Exception as exc:  # noqa: BLE001
        if temporary_root is not None:
            shutil.rmtree(temporary_root, ignore_errors=True)
        _exit_headnode_error(exc)


def samples_stage() -> None:
    """The retired multi-TSV staging interface is unavailable."""

    raise typer.BadParameter(
        "Multi-TSV sample staging has been removed. Use dyec catalog "
        "prepare-inputs or launch with --inputs-json identifying one "
        "controller_analysis_units_inputs.json document."
    )


def samples_run() -> None:
    """The retired consolidated-table staging/launch interface is unavailable."""

    raise typer.BadParameter(
        "The legacy samples run interface has been removed. Use dyec catalog "
        "launch --inputs-json with one controller_analysis_units_inputs.json; "
        "no source discovery or staging has been performed."
    )


def _run_identity_operation(operation, *, output_path: Optional[Path], **kwargs: object) -> None:
    """Execute one provider-neutral local identity operation."""

    from daylily_ec.identity_receipts import IdentityReceiptError, write_payload
    from daylily_ec.manifest_set import ManifestSetError

    try:
        payload = operation(**kwargs)
        write_payload(payload, output_path)
    except (IdentityReceiptError, ManifestSetError, OSError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    if _json_mode():
        output.emit_json(payload)
    else:
        output.print_text(json.dumps(payload, indent=2, sort_keys=True))
        if output_path is not None:
            output.success(f"Wrote identity evidence: {output_path.expanduser().resolve()}")


def identities_validate(
    inputs_json: Path = typer.Option(..., "--inputs-json", help="Canonical analysis inputs JSON."),
    output_path: Optional[Path] = typer.Option(
        None, "--output", help="Optional JSON receipt path."
    ),
) -> None:
    """Validate local JSON record topology and identity eligibility."""

    from daylily_ec.identity_receipts import validate

    _run_identity_operation(
        validate,
        output_path=output_path,
        inputs_json=inputs_json,
    )


def identities_plan(
    inputs_json: Path = typer.Option(..., "--inputs-json", help="Canonical analysis inputs JSON."),
    identity_receipt: Optional[Path] = typer.Option(
        None,
        "--identity-receipt",
        help="Optional local owner-issued identity receipt; no service lookup is performed.",
    ),
    output_path: Optional[Path] = typer.Option(None, "--output", help="Optional plan JSON path."),
) -> None:
    """Plan hash-bound local identity receipt application without network access."""

    from daylily_ec.identity_receipts import plan

    _run_identity_operation(
        plan,
        output_path=output_path,
        inputs_json=inputs_json,
        identity_receipt=identity_receipt,
    )


def identities_apply(
    inputs_json: Path = typer.Option(..., "--inputs-json", help="Canonical analysis inputs JSON."),
    plan_path: Path = typer.Option(..., "--plan", help="Hash-bound local identity plan JSON."),
    output_dir: Path = typer.Option(..., "--output-dir", help="Required empty output directory."),
) -> None:
    """Apply a local identity receipt into a new input document in an empty directory."""

    from daylily_ec.identity_receipts import apply

    _run_identity_operation(
        apply,
        output_path=None,
        inputs_json=inputs_json,
        plan_path=plan_path,
        output_dir=output_dir,
    )


def identities_status(
    inputs_json: Path = typer.Option(..., "--inputs-json", help="Canonical analysis inputs JSON."),
    output_path: Optional[Path] = typer.Option(None, "--output", help="Optional status JSON path."),
) -> None:
    """Report blank, test, and owner-issued local identifier counts."""

    from daylily_ec.identity_receipts import status

    _run_identity_operation(status, output_path=output_path, inputs_json=inputs_json)


def identities_evidence(
    inputs_json: Path = typer.Option(..., "--inputs-json", help="Canonical analysis inputs JSON."),
    output_path: Path = typer.Option(..., "--output", help="Required evidence JSON path."),
) -> None:
    """Write checksumed provider-neutral identity evidence."""

    from daylily_ec.identity_receipts import evidence

    _run_identity_operation(evidence, output_path=output_path, inputs_json=inputs_json)


def workflow_launch(
    profile: Optional[str] = typer.Option(None, "--profile", help="AWS CLI profile."),
    region: Optional[str] = typer.Option(None, "--region", help="AWS region."),
    agent_id: Optional[str] = typer.Option(
        None, "--agent-id",
        help="Explicit stable caller identity preserved for controller locks, including dry/continuation. Does not authorize takeover.",
    ),
    cluster: Optional[str] = typer.Option(
        None,
        "--cluster",
        "--cluster-name",
        help="ParallelCluster name.",
    ),
    inputs_json: Optional[Path] = typer.Option(
        None,
        "--inputs-json",
        help="Canonical analysis inputs JSON file.",
    ),
    payload_staging_s3_uri: Optional[str] = typer.Option(
        None,
        "--payload-staging-s3-uri",
        help=(
            "Explicit s3://bucket/prefix relay for large local launch payloads such as "
            "one analysis inputs JSON. Required when manifest payloads would exceed SSM limits."
        ),
    ),
    remote_user: str = typer.Option(
        "auto",
        "--remote-user",
        help="Headnode login user for launch setup and tmux controller: auto, ubuntu, or ec2-user.",
    ),
    input_contract: str = typer.Option(
        "analysis_inputs_json",
        "--input-contract",
        help="Explicit input contract: analysis_inputs_json or none.",
    ),
    input_staging: bool = typer.Option(
        True,
        "--input-staging/--no-input-staging",
        help="Copy the single analysis inputs JSON into the workflow clone.",
    ),
    default_activation: bool = typer.Option(
        True,
        "--default-activation/--no-default-activation",
        help="Run the standard dyoainit plus dy-a Slurm setup before --dy-command.",
    ),
    day_profile: str = typer.Option(
        "slurm",
        "--day-profile",
        help="Explicit DayOA activation profile: slurm or slurm_rhel (native DRAGEN).",
    ),
    analysis_lock: bool = typer.Option(
        True,
        "--analysis-lock/--no-analysis-lock",
        help="Acquire an analysis-root write lock for the controller before running dy-r.",
    ),
    session_name: Optional[str] = typer.Option(
        None,
        "--session-name",
        help="Tmux session name. Defaults to --analysis-id.",
    ),
    analysis_id: str = typer.Option(
        ...,
        "--analysis-id",
        help="Required analysis identifier used for the FSx analysis directory.",
    ),
    release_results_cache_on_success: bool = typer.Option(False, "--release-results-cache-on-success",
        help="Release eligible mirrored files in this capsule after successful live finalization."),
    executing_entity: Optional[str] = typer.Option(
        None,
        "--executing-entity",
        "-u",
        help="User or system identifier used under /fsx/analysis_results. Defaults to --cluster.",
    ),
    repository: str = typer.Option(
        "daylily-omics-analysis",
        "--repository",
        help="Repository key to pass to day-clone.",
    ),
    git_tag: Optional[str] = typer.Option(
        None,
        "--git-tag",
        "-t",
        help="Required explicit DayOA branch or tag passed to day-clone.",
    ),
    cluster_budget_name: Optional[str] = typer.Option(
        None,
        "--cluster-budget-name",
        help="AWS Budget identity; must exactly equal --cluster.",
    ),
    project: Optional[str] = typer.Option(
        None,
        "--project",
        help="Deprecated alias for --cluster-budget-name.",
    ),
    cost_center: Optional[str] = typer.Option(
        None,
        "--cost-center",
        help="Active Slurm cost center. Defaults to <cluster>-ccenter.",
    ),
    pass_on_budget_exceeded: bool = typer.Option(
        False,
        "--pass-on-budget-exceeded",
        help="Request warning-only handling of an exceeded cluster AWS Budget.",
    ),
    skip_cluster_budget_check: bool = typer.Option(
        True,
        "--skip-cluster-budget-check/--strict-cluster-budget-check",
        help="Skip or enable cluster-budget validation in dyoainit.",
    ),
    genome: Optional[str] = typer.Option(None, "--genome", help="Activation genome; must equal settings.genome_build in the inputs JSON."),
    jobs: int = typer.Option(6, "--jobs", help="Snakemake job count."),
    target: str = typer.Option(
        "produce_snv_concordances",
        "--target",
        help="Workflow target.",
    ),
    dy_command: Optional[str] = typer.Option(
        None,
        "--dy-command",
        help="Override the dy-r command entirely.",
    ),
    snakemake_extra: Optional[str] = typer.Option(
        None,
        "--snakemake-extra",
        help="Additional arguments appended to dy-r.",
    ),
    produce_rulegraph: Optional[str] = typer.Option(
        None,
        "--produce-rulegraph",
        help="Override the DYEC default passed to dy-r; value must be true or false.",
    ),
    produce_filegraph: Optional[str] = typer.Option(
        None,
        "--produce-filegraph",
        help="Override the DYEC default passed to dy-r; value must be true or false.",
    ),
    produce_dag: Optional[str] = typer.Option(
        None,
        "--produce-dag",
        help="Override the DYEC default passed to dy-r; value must be true or false.",
    ),
    no_containerized: bool = typer.Option(
        False,
        "--no-containerized",
        help="Disable DAY_CONTAINERIZED.",
    ),
    export_destination_s3_uri: Optional[str] = typer.Option(
        None,
        "--export-destination-s3-uri",
        help=(
            "S3 auto-export destination. A full destination is preserved; an export root "
            "is expanded to <root>/<cluster>/<analysis-id>/."
        ),
    ),
    export_trigger: str = typer.Option(
        "none",
        "--export-trigger",
        help="Auto-export trigger: none, on-success, on-fail, or all.",
    ),
    delete_on_export_success: bool = typer.Option(
        False,
        "--delete-on-export-success",
        help="Delete the FSx analysis directory after a successful requested export.",
    ),
    replace_existing_analysis_dir: bool = typer.Option(
        False,
        "--replace-existing-analysis-dir",
        help=(
            "Explicit retry mode: remove an existing same analysis directory before launch. "
            "Existing analysis directories fail hard unless this flag is set."
        ),
    ),
    reuse_existing_analysis_dir: bool = typer.Option(
        False,
        "--reuse-existing-analysis-dir",
        help=(
            "Continue an existing exact analysis root without replacing it. Requires "
            "--input-contract none and --no-input-staging; DYEC verifies and checks out "
            "the explicit --git-tag before starting the new controller."
        ),
    ),
    reuse_local_git_ref: bool = typer.Option(
        False,
        "--reuse-local-git-ref",
        help=(
            "For an existing-analysis continuation, resolve the explicit --git-tag only "
            "from the existing checkout; do not fetch from origin."
        ),
    ),
    reuse_local_git_commit: Optional[str] = typer.Option(
        None,
        "--reuse-local-git-commit",
        help=(
            "Full immutable commit required to exist in the existing checkout. Requires "
            "--reuse-existing-analysis-dir and --reuse-local-git-ref; DYEC never fetches "
            "or substitutes a revision."
        ),
    ),
    revalidate_from_dry_attempt: Optional[str] = typer.Option(
        None, "--revalidate-from-dry-attempt",
        help="Repeat an exact successful native dry capsule after a controller-only failure; preserve all inputs and prior receipts.",
    ),
    continue_from_dry_attempt: Optional[str] = typer.Option(
        None, "--continue-from-dry-attempt", help="Exact native terminal dry attempt UUID to continue.",
    ),
    expect_dry_proof_sha256: Optional[str] = typer.Option(
        None, "--expect-dry-proof-sha256", help="Expected immutable native dry-proof digest.",
    ),
    continuation_id: Optional[str] = typer.Option(
        None, "--continuation-id", help="Caller UUID claiming one durable live-continuation intent.",
    ),
    pinned_source_test_override: Optional[str] = typer.Option(
        None,
        "--pinned-source-test-override",
        help=(
            "Reasoned test-only override for one explicitly approved dirty reused checkout. "
            "Requires local ref+commit, --dry-run, and no export."
        ),
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Append -n to the effective workflow command, including a supplied --dy-command.",
    ),
    rerun_triggers: Optional[List[str]] = typer.Option(
        None,
        "--rerun-triggers",
        help=(
            "Explicit Snakemake rerun trigger to add to dy-r. Repeat for multiple triggers; "
            "do not also embed it in --dy-command. For example: --rerun-triggers mtime"
        ),
    ),
) -> None:
    """Launch daylily-omics-analysis inside tmux on the headnode."""

    from daylily_ec.scripts.common import CommandError
    from daylily_ec.workflow.dyr_preflight import (
        DyrPreflightOptionsError,
        parse_strict_bool,
    )

    _warn_if_dayec_env_inactive()
    from daylily_ec.workflow_continuation import ContinuationError, validate_flags

    try:
        is_continuation = validate_flags(locals())
    except ContinuationError as exc:
        raise typer.BadParameter(str(exc), param_hint="--continue-from-dry-attempt") from exc
    if not str(git_tag or "").strip():
        raise typer.BadParameter(
            "--git-tag is required; DYEC never discovers or defaults a DayOA revision",
            param_hint="--git-tag",
        )
    if day_profile not in {"slurm", "slurm_rhel"}:
        raise typer.BadParameter(
            "--day-profile accepts only: slurm, slurm_rhel",
            param_hint="--day-profile",
        )
    if input_contract not in {"analysis_inputs_json", "none"}:
        raise typer.BadParameter(
            "--input-contract accepts only: analysis_inputs_json, none",
            param_hint="--input-contract",
        )
    if reuse_existing_analysis_dir:
        if replace_existing_analysis_dir:
            raise typer.BadParameter(
                "--reuse-existing-analysis-dir cannot be combined with "
                "--replace-existing-analysis-dir",
                param_hint="--reuse-existing-analysis-dir",
            )
        if input_contract != "none" and not (dry_run and input_contract in {"analysis_inputs_json"}):
            raise typer.BadParameter(
                "--reuse-existing-analysis-dir requires --input-contract none, or "
                "--dry-run --input-contract analysis_inputs_json for a fresh proof of preserved inputs",
                param_hint="--input-contract",
            )
        if input_staging:
            raise typer.BadParameter(
                "--reuse-existing-analysis-dir requires --no-input-staging",
                param_hint="--input-staging",
            )
        if inputs_json is not None:
            raise typer.BadParameter(
                "--reuse-existing-analysis-dir cannot rewrite staging or manifest inputs; "
                "continue the exact existing analysis root",
                param_hint="--reuse-existing-analysis-dir",
            )
    else:
        if reuse_local_git_ref:
            raise typer.BadParameter(
                "--reuse-local-git-ref requires --reuse-existing-analysis-dir",
                param_hint="--reuse-local-git-ref",
            )
        if reuse_local_git_commit is not None:
            raise typer.BadParameter(
                "--reuse-local-git-commit requires --reuse-existing-analysis-dir",
                param_hint="--reuse-local-git-commit",
            )
    if reuse_local_git_commit is not None:
        if not reuse_local_git_ref:
            raise typer.BadParameter(
                "--reuse-local-git-commit requires --reuse-local-git-ref",
                param_hint="--reuse-local-git-commit",
            )
        if re.fullmatch(r"[0-9a-f]{40}", reuse_local_git_commit) is None:
            raise typer.BadParameter(
                "--reuse-local-git-commit must be a lowercase 40-character commit SHA",
                param_hint="--reuse-local-git-commit",
            )
    if pinned_source_test_override is not None:
        pinned_source_test_override = pinned_source_test_override.strip()
        if not pinned_source_test_override:
            raise typer.BadParameter(
                "--pinned-source-test-override requires a non-empty reason",
                param_hint="--pinned-source-test-override",
            )
        if "\n" in pinned_source_test_override or "\r" in pinned_source_test_override:
            raise typer.BadParameter(
                "--pinned-source-test-override reason must be single-line",
                param_hint="--pinned-source-test-override",
            )
        if not reuse_existing_analysis_dir:
            raise typer.BadParameter(
                "--pinned-source-test-override requires --reuse-existing-analysis-dir",
                param_hint="--pinned-source-test-override",
            )
        if not reuse_local_git_ref:
            raise typer.BadParameter(
                "--pinned-source-test-override requires --reuse-local-git-ref",
                param_hint="--pinned-source-test-override",
            )
        if reuse_local_git_commit is None:
            raise typer.BadParameter(
                "--pinned-source-test-override requires --reuse-local-git-commit",
                param_hint="--pinned-source-test-override",
            )
        if not dry_run:
            raise typer.BadParameter(
                "--pinned-source-test-override requires --dry-run",
                param_hint="--pinned-source-test-override",
            )
    resolved_rerun_triggers = list(rerun_triggers or [])
    allowed_rerun_triggers = {"code", "input", "mtime", "params", "software-env"}
    invalid_rerun_triggers = sorted(set(resolved_rerun_triggers) - allowed_rerun_triggers)
    if invalid_rerun_triggers:
        raise typer.BadParameter(
            "--rerun-triggers accepts only: " + ", ".join(sorted(allowed_rerun_triggers)),
            param_hint="--rerun-triggers",
        )
    if inputs_json is not None:
        if input_contract != "analysis_inputs_json" or not input_staging:
            raise typer.BadParameter("--inputs-json requires staged analysis_inputs_json", param_hint="--inputs-json")
        from daylily_ec.manifest_set import ManifestSetError, load_analysis_inputs
        try:
            inputs = load_analysis_inputs(inputs_json)
        except (ManifestSetError, OSError) as exc:
            raise typer.BadParameter(str(exc), param_hint="--inputs-json") from exc
        input_genome = inputs.settings.get("genome_build")
        if not isinstance(input_genome, str) or not input_genome.strip():
            raise typer.BadParameter("inputs settings.genome_build is required", param_hint="--inputs-json")
        if genome is not None and genome != input_genome:
            raise typer.BadParameter("--genome must equal inputs settings.genome_build", param_hint="--genome")
        genome = input_genome
        if inputs.provenance.get("artifact_recovery") and (reuse_existing_analysis_dir or replace_existing_analysis_dir):
            raise typer.BadParameter("artifact recovery requires a fresh, absent capsule")
    elif input_contract == "analysis_inputs_json" and input_staging:
        raise typer.BadParameter("workflow launch requires --inputs-json", param_hint="--inputs-json")
    if default_activation and genome is None:
        raise typer.BadParameter(
            "--genome is required when activating an existing capsule without staged inputs",
            param_hint="--genome",
        )
    producer_option_values: dict[str, str] = {}
    for flag, value in (
        ("--produce-rulegraph", produce_rulegraph),
        ("--produce-filegraph", produce_filegraph),
        ("--produce-dag", produce_dag),
    ):
        if value is None:
            continue
        try:
            parsed = parse_strict_bool(value, option=flag)
        except DyrPreflightOptionsError as exc:
            raise typer.BadParameter(str(exc), param_hint=flag) from exc
        producer_option_values[flag] = "true" if parsed else "false"
    cost_context = _resolve_cli_cost_context(
        cluster=cluster,
        cluster_budget_name=cluster_budget_name,
        project=project,
        cost_center=cost_center,
    )
    resolved_executing_entity = _resolve_executing_entity_option(
        executing_entity=executing_entity,
        cluster=cluster,
    )
    resolved_export_destination_s3_uri = _validate_analysis_launch_options(
        analysis_id=analysis_id,
        executing_entity=resolved_executing_entity,
        cluster=cluster,
        export_destination_s3_uri=export_destination_s3_uri,
        export_trigger=export_trigger,
        delete_on_export_success=delete_on_export_success,
    )
    from daylily_ec.scripts.daylily_run_omics_analysis_headnode import validate_controller_agent_id
    try:
        validate_controller_agent_id(agent_id)
    except CommandError as exc:
        raise typer.BadParameter(str(exc), param_hint="--agent-id") from exc
    resolved_session_name = session_name or analysis_id
    argv: list[str] = []
    for flag, value in (
        ("--profile", profile),
        ("--region", region),
        ("--agent-id", agent_id),
        ("--cluster", cluster),
        ("--inputs-json", str(inputs_json.expanduser()) if inputs_json else None),
        ("--payload-staging-s3-uri", payload_staging_s3_uri),
        ("--remote-user", remote_user),
        ("--input-contract", input_contract),
        ("--session-name", resolved_session_name),
        ("--analysis-id", analysis_id),
        ("--executing-entity", resolved_executing_entity),
        ("--repository", repository),
        ("--git-tag", git_tag),
        ("--reuse-local-git-commit", reuse_local_git_commit),
        ("--revalidate-from-dry-attempt", revalidate_from_dry_attempt),
        ("--continue-from-dry-attempt", continue_from_dry_attempt),
        ("--expect-dry-proof-sha256", expect_dry_proof_sha256),
        ("--continuation-id", continuation_id),
        ("--pinned-source-test-override", pinned_source_test_override),
        ("--cluster-budget-name", cost_context.cluster_budget),
        ("--cost-center", cost_context.cost_center),
        ("--day-profile", day_profile),
        ("--genome", genome),
        ("--jobs", str(jobs)),
        ("--target", target),
        ("--dy-command", dy_command),
        ("--snakemake-extra", snakemake_extra),
        ("--export-destination-s3-uri", resolved_export_destination_s3_uri),
    ):
        if value is not None:
            argv.extend([flag, value])
    for rerun_trigger in resolved_rerun_triggers:
        argv.extend(["--rerun-triggers", rerun_trigger])
    for flag, value in producer_option_values.items():
        argv.extend([flag, value])
    if release_results_cache_on_success:
        argv.append("--release-results-cache-on-success")
    if pass_on_budget_exceeded:
        argv.append("--pass-on-budget-exceeded")
    if not input_staging:
        argv.append("--no-input-staging")
    if not default_activation:
        argv.append("--no-default-activation")
    if not analysis_lock:
        argv.append("--no-analysis-lock")
    argv.append(
        "--skip-cluster-budget-check"
        if skip_cluster_budget_check
        else "--strict-cluster-budget-check"
    )
    if no_containerized:
        argv.append("--no-containerized")
    if delete_on_export_success:
        argv.append("--delete-on-export-success")
    if replace_existing_analysis_dir:
        argv.append("--replace-existing-analysis-dir")
    if reuse_existing_analysis_dir:
        argv.append("--reuse-existing-analysis-dir")
    if reuse_local_git_ref:
        argv.append("--reuse-local-git-ref")
    if dry_run:
        argv.append("--dry-run")

    try:
        if not _json_mode():
            raise typer.Exit(_invoke_workflow_launch(argv))
        launch_stdout_buffer = io.StringIO()
        with contextlib.redirect_stdout(launch_stdout_buffer):
            launch_rc = _invoke_workflow_launch(argv)
        if launch_rc != 0:
            raise typer.Exit(launch_rc)
        from daylily_ec.resources.contracts import WORKFLOW_LAUNCH_SCHEMA
        from daylily_ec.scripts.daylily_run_omics_analysis_headnode import parse_workflow_launch

        launched = parse_workflow_launch(launch_stdout_buffer.getvalue())
        if not launched.target_identity or (is_continuation and not (
            launched.continuation_receipt or launched.continuation_pending
        )):
            raise CommandError("native workflow launch omitted required target or continuation receipt")
        output.emit_json({
            "schema_version": WORKFLOW_LAUNCH_SCHEMA,
            "ok": not is_continuation or launched.continuation_receipt is not None,
            "phase": "dry_run" if dry_run else "live", "target": launched.target_identity,
            "workflow_launch": {
                "session_name": launched.session_name, "tmux_session_name": launched.tmux_session_name,
                "run_dir": launched.run_dir, "repo_path": launched.repo_path,
                "dy_command": launched.dy_command,
                "controller_target": launched.controller_target.to_dict(),
            },
            "continuation_receipt": launched.continuation_receipt,
            "continuation_pending": launched.continuation_pending,
        })
    except CommandError as exc:
        _exit_headnode_error(exc)


def repositories_commands(
    dyec_version: str = typer.Option(
        ...,
        "--dyec-version",
        help="Exact immutable numeric DYEC catalog build.",
    ),
    repository: Optional[str] = typer.Option(
        None,
        "--repository",
        help="Limit the receipt result to one exact repository identity.",
    ),
    command_id: Optional[str] = typer.Option(
        None,
        "--command-id",
        help="Limit the receipt result to one exact command identity.",
    ),
) -> None:
    """List immutable repository-command identities for one numeric DYEC build."""

    from daylily_ec.resources.contracts import (
        REPOSITORIES_COMMANDS_SCHEMA,
        PublicContractError,
        canonical_json_digest,
        catalog_receipt,
    )

    try:
        payload = catalog_receipt(REPOSITORIES_COMMANDS_SCHEMA, dyec_version)
        commands = list(payload["contract"]["commands"])
        if repository:
            selected_repository = repository.strip()
            commands = [
                row for row in commands if row.get("repository") == selected_repository
            ]
            if not commands:
                raise PublicContractError("requested repository is not present in the exact build")
        if command_id:
            selected_command = command_id.strip()
            commands = [row for row in commands if row.get("command_id") == selected_command]
            if len(commands) != 1:
                raise PublicContractError("requested command is not present in the exact build")
        payload["result"] = {
            "repository": repository.strip() if repository else None,
            "command_id": command_id.strip() if command_id else None,
            "commands": commands,
        }
        payload["receipt_sha256"] = canonical_json_digest(
            {key: value for key, value in payload.items() if key != "receipt_sha256"}
        )
        if _json_mode():
            output.emit_json(payload)
            return
        typer.echo(json.dumps(payload, indent=2, sort_keys=True))
    except PublicContractError as exc:
        _exit_versioned_contract_error(
            schema_version=REPOSITORIES_COMMANDS_SCHEMA,
            error_code="repositories_commands_failed",
            message=str(exc),
        )


def repositories_deploy_key_secret_status(
    secret_arn: str = typer.Argument(
        ...,
        help="Exact configured Daylily deploy-key Secrets Manager ARN.",
    ),
    profile: Optional[str] = context_option(
        "aws_profile",
        None,
        "--profile",
        help="Exact AWS CLI profile.",
        required=True,
    ),
    region: Optional[str] = context_option(
        "aws_region",
        None,
        "--region",
        help="Exact AWS region containing the secret.",
        required=True,
    ),
) -> None:
    """Inspect deletion state for one exact deploy-key secret without reading it."""

    from dataclasses import asdict

    from daylily_ec.aws.context import AWSContext
    from daylily_ec.aws.github_deploy_key_secret import inspect_deploy_key_secret

    try:
        aws_ctx = AWSContext.build_region(str(region), profile=profile)
        result = inspect_deploy_key_secret(aws_ctx, secret_arn=secret_arn)
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)

    payload = {
        "schema_version": "dyec.repositories.deploy_key_secret_status.v1",
        **asdict(result),
        "secret_value_read": False,
    }
    if _json_mode():
        output.emit_json(payload)
        return
    typer.echo(json.dumps(payload, indent=2, sort_keys=True))


def _catalog_load_command(
    command_id: str,
    *,
    dyec_version: Optional[str] = None,
    features: Optional[List[str]] = None,
):
    from daylily_ec.repositories import load_repository_catalog
    from daylily_ec.resources.contracts import PublicContractError, require_numeric_catalog_build
    from daylily_ec.scripts.common import CommandError

    try:
        build = require_numeric_catalog_build(dyec_version)
    except PublicContractError as exc:
        raise CommandError(str(exc)) from exc
    catalog = load_repository_catalog()
    try:
        command = catalog.get_command_for_dyec_build(command_id, build)
        if features:
            feature_values = [str(value or "").strip() for value in features]
            if any(not value for value in feature_values) or len(set(feature_values)) != len(feature_values):
                raise CommandError("--feature values must be explicit and unique")
            command = command.with_features(feature_values)
    except KeyError as exc:
        raise CommandError(str(exc)) from exc
    return catalog, command


def _catalog_command_summary(command: Any) -> dict[str, Any]:
    return {
        "command_id": command.command_id,
        "repository": command.repository,
        "display_name": command.display_name,
        "description": command.description,
        "type": command.type,
        "validated_version": command.validated_version,
        "validation_pending": command.validation_pending,
        "source_release_pending": command.source_release_pending,
        **({
            "unavailable_reason": command.unavailable_reason,
            "execution_available": not command.unavailable_reason and not command.source_release_pending,
            "assessment": "NOT_ASSESSED" if command.validation_pending else "ASSESSED",
            "recipe_generation": command.recipe_generation,
            "sentieon_recipe": command.sentieon_recipe,
            "cpu_tool": command.cpu_tool,
        } if command.type == "prodv3" else {}),
        "execution_preparation": command.execution_preparation.model_dump(mode="json") if command.execution_preparation else None,
        "validation_evidence_s3_uri_prefix": command.validation_evidence_s3_uri_prefix,
        "command_class": command.command_class,
        "input_contract": command.input_contract,
        "requires_staging": command.requires_staging,
        "requires_run_mount": command.requires_run_mount,
        "inputs_json_template": command.inputs_json_template,
        "input_preparation": command.input_preparation.model_dump(mode="json") if command.input_preparation else None,
        "contributing_data_receipt_required": command.contributing_data_receipt_required,
        "artifact_recovery_required": command.artifact_recovery_required,
        "test_data_profile": command.test_data_profile,
        "compatible_platforms": list(command.compatible_platforms),
        "compatible_cluster_types": list(command.compatible_cluster_types),
        "compatible_data_modes": list(command.compatible_data_modes),
        "git_tag": command.git_tag,
        "genome": command.genome,
        "day_profile": command.day_profile,
        "jobs": command.jobs,
    }


def _catalog_input_preparation(
    command: Any, *, dyec_version: str, inputs_json: Optional[str],
    profile: Optional[str], region: Optional[str], cluster: Optional[str], remote_user: str,
) -> Optional[dict[str, Any]]:
    if command.input_preparation is None:
        return None
    required_context = {"--inputs-json": inputs_json, "--profile": profile, "--region": region, "--cluster": cluster}
    missing = [option for option, value in required_context.items() if not str(value or "").strip()]
    if missing:
        raise ValueError("Declared catalog input preparation requires explicit " + ", ".join(missing))
    argv = [
        "dyec", "catalog", "prepare-inputs", command.command_id,
        "--dyec-version", dyec_version,
        "--inputs-json", str(inputs_json),
        "--output-dir", "<new-prepared-inputs-directory>",
        "--profile", str(profile), "--region", str(region),
        "--cluster", str(cluster), "--remote-user", remote_user,
    ]
    return {
        "required_before_launch": True,
        "contract": command.input_preparation.model_dump(mode="json"),
        "prepare_argv": argv,
        "prepare_command": shlex.join(argv),
        "instruction": "Select an explicit new --output-dir, run this preparation action, then pass its returned inputs_json to catalog render/launch. Preparation never launches work or changes the source fixture.",
    }


def _catalog_validate_explicit_inputs(
    command: Any, *, inputs_json: Optional[str],
    source_profile: Any,
    replace_existing_analysis_dir: bool = False,
    require_staging_receipt: bool = False,
    preparation_command: Optional[str] = None,
) -> Optional[str]:
    from daylily_ec.scripts.common import CommandError
    from daylily_ec.manifest_set import GIAB_REFERENCE_PREPARATION_TARGET, load_analysis_inputs
    if command.input_contract == "none":
        if inputs_json:
            raise CommandError("utility commands do not accept --inputs-json")
        return None
    if not inputs_json:
        raise CommandError(f"Catalog command {command.command_id} requires --inputs-json")
    inputs = load_analysis_inputs(inputs_json)
    if inputs.provenance.get("permitted_target") == GIAB_REFERENCE_PREPARATION_TARGET:
        if (
            command.command_id != GIAB_REFERENCE_PREPARATION_TARGET
            or list(command.targets) != [GIAB_REFERENCE_PREPARATION_TARGET]
        ):
            raise CommandError("The GIAB engineering reference inputs require their private preparation command")
    expected_kind = "run_qc" if command.command_class == "run_analysis" else "analysis"
    if inputs.kind != expected_kind:
        raise CommandError(f"{command.command_id} requires inputs kind={expected_kind}")
    recipe_generation = getattr(command, "recipe_generation", None)
    if recipe_generation and inputs.settings.get("recipe_generation") != recipe_generation:
        raise CommandError(
            f"{command.command_id} requires inputs settings.recipe_generation={recipe_generation!r}"
        )
    sentieon_recipe = getattr(command, "sentieon_recipe", "")
    if sentieon_recipe:
        settings = inputs.settings.get("sentieon_prodv3")
        assignments = settings.get("recipes") if isinstance(settings, dict) else None
        units = {unit["ANALYSIS_UNIT_UID"] for unit in inputs.rows["analysis_units.tsv"]}
        if not isinstance(assignments, dict) or set(assignments) != units or any(
            recipes != [sentieon_recipe] for recipes in assignments.values()
        ):
            raise CommandError(
                f"{command.command_id} requires Sentieon recipe {sentieon_recipe!r} "
                "for every declared analysis unit"
            )
    cpu_tool = getattr(command, "cpu_tool", "")
    if cpu_tool:
        settings = inputs.settings.get("prodv3_cpu_tools")
        recipes = settings.get("recipes") if isinstance(settings, dict) else None
        if not isinstance(recipes, list) or not recipes or any(
            not isinstance(recipe, dict) or recipe.get("tool") != cpu_tool
            for recipe in recipes
        ):
            raise CommandError(
                f"{command.command_id} requires explicit prodv3_cpu_tools recipes "
                f"for {cpu_tool!r}"
            )
    if inputs.settings.get("genome_build") != command.genome:
        raise CommandError(
            f"{command.command_id} requires inputs settings.genome_build={command.genome!r}"
        )
    for required, key in (
        (command.contributing_data_receipt_required, "contributing_data"),
        (command.artifact_recovery_required, "artifact_recovery"),
    ):
        if required and not isinstance(inputs.provenance.get(key), dict):
            raise CommandError(f"{command.command_id} requires provenance.{key} in the inputs JSON")
    if inputs.provenance.get("artifact_recovery") and replace_existing_analysis_dir:
        raise CommandError("artifact recovery requires a fresh, absent analysis capsule")
    requirements = command.input_requirements
    if inputs.kind == "run_qc":
        required_fields = {
            source_profile.run_context_source_s3_column,
            source_profile.run_context_mount_id_column,
        } - {""}
        for index, row in enumerate(inputs.document["runs"], start=1):
            for field in required_fields:
                if not str(row.get(field) or "").strip():
                    raise CommandError(f"run {index} requires explicit {field} for its source mount contract")
            for field, value in requirements.required_run_context_values.items():
                actual = str(row.get(field) or "").strip()
                if actual != value:
                    raise CommandError(f"run {index} requires {field}={value!r}; received {actual!r}")
    else:
        # A formerly consolidated sample row is now the explicit ordered sources
        # of one analysis unit. Preserve the same required/alternative field sets.
        sources = {row["SEQUENCING_INPUT_UID"]: row for row in inputs.rows["sequencing_inputs.tsv"]}
        selected: dict[str, list[dict[str, str]]] = {}
        for link in inputs.rows["analysis_unit_inputs.tsv"]:
            selected.setdefault(link["ANALYSIS_UNIT_UID"], []).append(sources[link["SEQUENCING_INPUT_UID"]])
        for unit in inputs.rows["analysis_units.tsv"]:
            populated = {
                field for row in selected[unit["ANALYSIS_UNIT_UID"]]
                for field, value in row.items()
                if str(value).strip().lower() not in {"", "na", "none", "null"}
            }
            missing = set(requirements.required_source_columns) - populated
            if missing:
                raise CommandError(
                    f"analysis unit {unit['ANALYSIS_UNIT_UID']} requires source field(s): "
                    + ", ".join(sorted(missing))
                )
            alternatives = requirements.accepted_source_column_sets
            if alternatives and not any(set(fields).issubset(populated) for fields in alternatives):
                raise CommandError(
                    f"analysis unit {unit['ANALYSIS_UNIT_UID']} requires one source field set: "
                    + " or ".join("+".join(fields) for fields in alternatives)
                )
    if command.staging_receipt_required:
        receipt = inputs.provenance.get("staging_receipt")
        if not isinstance(receipt, dict):
            if not require_staging_receipt:
                return "missing"
            raise CommandError("controller_analysis_units_inputs.json provenance.staging_receipt is required; run catalog prepare-inputs")
        state = str(receipt.get("state") or "state_missing")
        if state != "materialized" and require_staging_receipt:
            hint = f" Run {preparation_command}" if preparation_command else ""
            raise CommandError("controller_analysis_units_inputs.json preparation must be materialized before launch." + hint)
        return state
    return None


def _catalog_render_payload(
    *,
    command_id: str,
    dyec_version: Optional[str],
    analysis_id: str,
    executing_entity: Optional[str],
    profile: Optional[str],
    region: Optional[str],
    cluster: Optional[str],
    git_tag: Optional[str],
    inputs_json: Optional[Path],
    payload_staging_s3_uri: Optional[str],
    remote_user: str,
    session_name: Optional[str],
    cluster_budget_name: Optional[str],
    project: Optional[str],
    cost_center: Optional[str],
    dry_run: bool,
    skip_cluster_budget_check: bool,
    export_destination_s3_uri: Optional[str],
    export_trigger: str,
    delete_on_export_success: bool,
    replace_existing_analysis_dir: bool,
    features: Optional[List[str]] = None,
    require_staging_receipt: bool = False,
    campaign_jobs: Optional[int] = None,
    campaign_restart_times: Optional[int] = None,
    campaign_print_shell_commands: bool = False,
    campaign_keep_going: bool = False,
    release_results_cache_on_success: bool = False,
    resolve_storage: bool = True,
) -> dict[str, Any]:
    catalog, command = _catalog_load_command(
        command_id,
        dyec_version=dyec_version,
        features=features,
    )
    command.require_source_release()
    resolved_dyec_version = catalog.resolve_dyec_build_key(dyec_version)
    cost_context = _resolve_cli_cost_context(
        cluster=cluster,
        cluster_budget_name=cluster_budget_name,
        project=project,
        cost_center=cost_center,
    )
    resolved_executing_entity = _resolve_executing_entity_option(
        executing_entity=executing_entity,
        cluster=cluster,
    )
    resolved_export_destination_s3_uri = _validate_analysis_launch_options(
        analysis_id=analysis_id,
        executing_entity=resolved_executing_entity,
        cluster=cluster,
        export_destination_s3_uri=export_destination_s3_uri,
        export_trigger=export_trigger,
        delete_on_export_success=delete_on_export_success,
    )
    inputs_json_text = str(inputs_json.expanduser()) if inputs_json else None
    preparation = _catalog_input_preparation(
        command, dyec_version=resolved_dyec_version, inputs_json=inputs_json_text,
        profile=profile, region=region, cluster=cluster, remote_user=remote_user,
    )
    preparation_state = _catalog_validate_explicit_inputs(
        command,
        source_profile=catalog.test_data_profiles[command.test_data_profile],
        replace_existing_analysis_dir=replace_existing_analysis_dir,
        inputs_json=inputs_json_text,
        require_staging_receipt=require_staging_receipt,
        preparation_command=preparation["prepare_command"] if preparation else None,
    )
    if preparation is not None:
        preparation["staging_receipt_state"] = preparation_state
        preparation["required_before_launch"] = preparation_state != "materialized"
        preparation["launch_ready"] = preparation_state == "materialized"
        if preparation_state == "materialized":
            preparation["prepare_argv"] = None
            preparation["prepare_command"] = None
            preparation["instruction"] = "The supplied JSON document has its required native materialized receipt; use this exact file for launch. No preparation rerun is required."
    resolved_git_tag = git_tag or command.git_tag
    workflow_argv = command.launch_argv(
        analysis_id=analysis_id,
        executing_entity=resolved_executing_entity,
        git_tag=resolved_git_tag,
        profile=profile,
        region=region,
        cluster=cluster,
        inputs_json=inputs_json_text,
        session_name=session_name,
        cluster_budget_name=cost_context.cluster_budget,
        cost_center=cost_context.cost_center,
        dry_run=dry_run,
        skip_cluster_budget_check=skip_cluster_budget_check,
        export_destination_s3_uri=resolved_export_destination_s3_uri,
        export_trigger=export_trigger,
        delete_on_export_success=delete_on_export_success,
        replace_existing_analysis_dir=replace_existing_analysis_dir,
        remote_user=remote_user,
    )
    if payload_staging_s3_uri:
        workflow_argv.extend(["--payload-staging-s3-uri", payload_staging_s3_uri])
    from daylily_ec.workflow.dyr_preflight import apply_campaign_execution_options
    command_index = workflow_argv.index("--dy-command") + 1
    workflow_argv[command_index] = apply_campaign_execution_options(
        workflow_argv[command_index], jobs=campaign_jobs,
        restart_times=campaign_restart_times,
        print_shell_commands=campaign_print_shell_commands,
        keep_going=campaign_keep_going,
    )
    if release_results_cache_on_success:
        workflow_argv[command_index] += " --release-results-cache-on-success"
    storage = {}
    if resolve_storage and cluster and region and profile:
        from daylily_ec.results_operations import cluster_results_binding
        from daylily_ec.analysis_identity import analysis_results_location
        binding = cluster_results_binding(cluster, region, profile)
        if binding is None and release_results_cache_on_success:
            raise ValueError("Results cache release requires a mirror-enabled cluster.")
        if binding and replace_existing_analysis_dir:
            raise ValueError("Replacing a mirrored capsule would delete its S3 contents.")
        storage = analysis_results_location(binding=binding, executing_entity=resolved_executing_entity,
                                            analysis_id=analysis_id)
    return {
        **storage,
        "release_results_cache_on_success": release_results_cache_on_success,
        "command_catalog_version": catalog.command_catalog_version,
        "dyec_version": resolved_dyec_version,
        "result_export": (
            catalog.result_export.model_dump(mode="json")
            if catalog.result_export is not None
            else None
        ),
        "command": _catalog_command_summary(command),
        "input_preparation": preparation,
        "analysis_id": analysis_id,
        "executing_entity": resolved_executing_entity,
        "git_tag": resolved_git_tag,
        "dry_run": dry_run,
        "cluster_budget": cost_context.cluster_budget,
        "cost_center": cost_context.cost_center,
        "cost_context_sha256": cost_context.context_sha256,
        "campaign_execution_options": {
            "jobs": campaign_jobs, "restart_times": campaign_restart_times,
            "print_shell_commands": campaign_print_shell_commands,
            "keep_going": campaign_keep_going,
        },
        "workflow_argv": workflow_argv,
        "export_destination_s3_uri": resolved_export_destination_s3_uri,
        "payload_staging_s3_uri": payload_staging_s3_uri,
    }


def _catalog_product_matrix_section(dyec_version: str, command_id: Optional[str] = None, *, condition=None, recipe=None, execution=None) -> dict[str, Any]:
    """Read the explicit product-matrix registry from the selected immutable bundle."""
    from daylily_ec.repositories import load_repository_catalog
    from daylily_ec.resources import resource_path
    from daylily_ec.resources.contracts import require_numeric_catalog_build

    build = require_numeric_catalog_build(dyec_version)
    catalog = load_repository_catalog()
    if build not in catalog.dyec_builds:
        raise ValueError("requested DYEC build is not present in this immutable catalog")
    section = catalog.product_matrix
    if not section:
        raise ValueError("product_matrix section is not present in this immutable catalog")
    payload = json.loads(resource_path(section["resource"]).read_text())
    from daylily_ec.product_matrix_catalog import select_registry
    payload = select_registry(payload, build=build, condition=condition, recipe=recipe,
                              execution=execution, command=command_id)
    return {"schema_version": "dyec.catalog.product-matrix.v2", "dyec_build": build, "section": "product_matrix", "result": payload}


def catalog_list(
    condition: Optional[str] = typer.Option(None, "--condition", help="Exact product_matrix condition ID."),
    recipe: Optional[str] = typer.Option(None, "--recipe", help="Exact registered product_matrix recipe ID."),
    execution: Optional[str] = typer.Option(None, "--execution", help="Exact historical execution ID."),
    section: str = typer.Option("pipelines", "--section", help="Catalog section: pipelines or product_matrix."),
    repository: Optional[str] = typer.Option(
        None,
        "--repository",
        help="Limit output to one repository key.",
    ),
    command_class: Optional[str] = typer.Option(
        None,
        "--command-class",
        help="Limit output to sample_analysis, run_analysis, or utility.",
    ),
    command_type: Optional[str] = typer.Option(
        None,
        "--type",
        help="Limit output to prod, prodv3, test, dev, or research.",
    ),
    dyec_version: str = typer.Option(
        ...,
        "--dyec-version",
        help="Exact immutable numeric DYEC catalog build.",
    ),
) -> None:
    """List versioned immutable command-catalog entries."""

    if section == "product_matrix":
        try:
            payload = _catalog_product_matrix_section(dyec_version, condition=condition, recipe=recipe, execution=execution)
            if repository or command_class or command_type:
                raise ValueError("pipeline filters do not apply to product_matrix; select a family with catalog show")
            output.emit_json(payload) if _json_mode() else typer.echo(json.dumps(payload, indent=2, sort_keys=True))
        except Exception as exc:
            _exit_versioned_contract_error(schema_version="dyec.catalog.product-matrix.v2", error_code="catalog_section_failed", message=str(exc))
        return
    if any(value is not None for value in (condition, recipe, execution)):
        raise typer.BadParameter("condition/recipe/execution selectors require --section product_matrix")
    if section != "pipelines":
        _exit_versioned_contract_error(schema_version="dyec.catalog.list.v1", error_code="catalog_section_failed", message="section must be pipelines or product_matrix")
        return

    from daylily_ec.resources.contracts import (
        CATALOG_LIST_SCHEMA,
        PublicContractError,
        canonical_json_digest,
        catalog_receipt,
    )

    try:
        payload = catalog_receipt(CATALOG_LIST_SCHEMA, dyec_version)
        commands = list(payload["contract"]["commands"])
        if repository:
            repo_key = repository.strip()
            commands = [command for command in commands if command.get("repository") == repo_key]
            if not commands:
                raise PublicContractError("requested repository is not present in the exact build")
        if command_class:
            commands = [command for command in commands if command.get("command_class") == command_class]
        if command_type:
            commands = [command for command in commands if command.get("type") == command_type]
        payload["result"] = {
            "repository": repository.strip() if repository else None,
            "command_class": command_class,
            "type": command_type,
            "commands": commands,
            "accession_commands": [] if repository or command_class or command_type else payload["contract"]["accession_commands"],
        }
        payload["receipt_sha256"] = canonical_json_digest(
            {key: value for key, value in payload.items() if key != "receipt_sha256"}
        )
        if _json_mode():
            output.emit_json(payload)
            return
        typer.echo(json.dumps(payload, indent=2, sort_keys=True))
    except PublicContractError as exc:
        _exit_versioned_contract_error(
            schema_version=CATALOG_LIST_SCHEMA,
            error_code="catalog_list_failed",
            message=str(exc),
        )


def catalog_alternatives(
    command_id: Optional[str] = typer.Argument(None, help="One exact alternative/native recipe ID."),
    dyec_version: str = typer.Option(
        ..., "--dyec-version", help="Exact immutable numeric DYEC catalog build."
    ),
) -> None:
    """List native recipes, or show one recipe and its native success evidence.

    Discovery only: execute the returned recipe in an interactive headnode tmux
    shell using its own engine. DayOA launch/status receipts do not apply.
    """
    from daylily_ec.repositories import load_repository_catalog
    from daylily_ec.resources.contracts import canonical_json_digest, require_numeric_catalog_build

    try:
        build_key = require_numeric_catalog_build(dyec_version)
        catalog = load_repository_catalog()
        if build_key not in catalog.dyec_builds:
            raise ValueError("requested alternative catalog build is not installed")
        commands = catalog.dyec_builds[build_key].alternative_commands
        if command_id is not None:
            if command_id not in commands:
                raise ValueError("requested alternative/native command is not present in the exact build")
            commands = {command_id: commands[command_id]}
        payload = {
            "schema_version": "dyec.catalog.alternatives.v1",
            "ok": True,
            "dyec_version": build_key,
            "section": "alternative_commands",
            "execution_mode": "native_interactive",
            "commands": {key: value.model_dump(mode="json") for key, value in commands.items()},
        }
        payload["receipt_sha256"] = canonical_json_digest(payload)
        if _json_mode():
            output.emit_json(payload)
            return
        typer.echo(json.dumps(payload, indent=2, sort_keys=True))
    except Exception as exc:  # noqa: BLE001
        _exit_versioned_contract_error(
            schema_version="dyec.catalog.alternatives.v1",
            error_code="catalog_alternatives_failed",
            message=str(exc),
        )


def catalog_show(
    condition: Optional[str] = typer.Option(None, "--condition", help="Exact product_matrix condition ID."),
    recipe: Optional[str] = typer.Option(None, "--recipe", help="Exact registered product_matrix recipe ID."),
    execution: Optional[str] = typer.Option(None, "--execution", help="Exact historical execution ID."),
    section: str = typer.Option("pipelines", "--section", help="Catalog section: pipelines or product_matrix."),
    command_id: Optional[str] = typer.Argument(None, help="Repository catalog command id."),
    dyec_version: str = typer.Option(
        ...,
        "--dyec-version",
        help="Exact immutable numeric DYEC catalog build.",
    ),
    feature: Optional[List[str]] = typer.Option(
        None,
        "--feature",
        help="Explicit optional feature identifier; repeat for multiple features.",
    ),
) -> None:
    """Show one exact command-catalog entry and its resolved-command digest."""

    if section == "product_matrix":
        try:
            if feature:
                raise ValueError("pipeline features do not apply to product_matrix evidence records")
            payload = _catalog_product_matrix_section(dyec_version, command_id, condition=condition, recipe=recipe, execution=execution)
            output.emit_json(payload) if _json_mode() else typer.echo(json.dumps(payload, indent=2, sort_keys=True))
        except Exception as exc:
            _exit_versioned_contract_error(schema_version="dyec.catalog.product-matrix.v2", error_code="catalog_section_failed", message=str(exc))
        return
    if any(value is not None for value in (condition, recipe, execution)):
        raise typer.BadParameter("condition/recipe/execution selectors require --section product_matrix")
    if section != "pipelines":
        _exit_versioned_contract_error(schema_version="dyec.catalog.show.v1", error_code="catalog_section_failed", message="section must be pipelines or product_matrix")
        return

    if command_id is None:
        raise typer.BadParameter("Pipeline catalog show requires a command ID")
    try:
        from daylily_ec.resources.contracts import (
            CATALOG_SHOW_SCHEMA,
            canonical_json_digest,
            catalog_receipt,
        )

        payload = catalog_receipt(
            CATALOG_SHOW_SCHEMA,
            dyec_version,
            command_id=command_id,
            features=feature or (),
        )
        payload["result"] = {"command": (payload["contract"]["commands"] or payload["contract"]["accession_commands"])[0]}
        payload["receipt_sha256"] = canonical_json_digest(
            {key: value for key, value in payload.items() if key != "receipt_sha256"}
        )
        if _json_mode():
            output.emit_json(payload)
            return
        typer.echo(json.dumps(payload, indent=2, sort_keys=True))
    except Exception as exc:  # noqa: BLE001
        _exit_versioned_contract_error(
            schema_version="dyec.catalog.show.v1",
            error_code="catalog_show_failed",
            message=str(exc),
        )


def catalog_campaign_check(
    context_file: Path = typer.Option(
        ..., "--context-file", help="Exact local human-approved campaign context JSON."
    ),
    command_id: str = typer.Option(..., "--command-id"),
    analysis_id: str = typer.Option(..., "--analysis-id"),
    action: str = typer.Option(
        ..., "--action", help="Exact approved catalog-dry or workflow-continue action."
    ),
) -> None:
    """Read-only campaign target check; does not approve or dispatch a workflow."""
    from daylily_ec.campaign_target import check_campaign_target

    try:
        payload = check_campaign_target(
            context_file=context_file.expanduser().absolute(),
            command_id=command_id,
            analysis_id=analysis_id,
            action=action,
        )
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)
        return
    output.emit_json(payload)


def catalog_validation_compare(
    command_id: str = typer.Argument(..., help="Repository catalog command id."),
    dyec_version: str = typer.Option(
        ...,
        "--dyec-version",
        help="Exact immutable numeric DYEC catalog build.",
    ),
    profile: Optional[str] = typer.Option(None, "--profile", help="AWS CLI profile."),
    region: Optional[str] = typer.Option(None, "--region", help="AWS region."),
) -> None:
    """Quickly compare a catalog command against its stored successful S3 evidence."""

    try:
        from daylily_ec.catalog_validation import compare_command_validation_evidence

        catalog, command = _catalog_load_command(command_id, dyec_version=dyec_version)
        payload = compare_command_validation_evidence(
            command,
            profile=profile,
            region=region,
        ).to_payload()
        payload["dyec_version"] = catalog.resolve_dyec_build_key(dyec_version)
        if _json_mode():
            output.emit_json(payload)
            return
        typer.echo(json.dumps(payload, indent=2, sort_keys=False))
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def catalog_prepare_inputs(
    command_id: str = typer.Argument(..., help="Catalog command whose declared input preparation is requested."),
    dyec_version: str = typer.Option(..., "--dyec-version", help="Exact immutable numeric DYEC catalog build."),
    inputs_json: Path = typer.Option(..., "--inputs-json", help="Explicit canonical JSON containing the catalog-declared preparation source mapping."),
    output_dir: Path = typer.Option(..., "--output-dir", help="Explicit new directory for the prepared controller_analysis_units_inputs.json and native receipts."),
    profile: str = typer.Option(..., "--profile", help="Exact AWS CLI profile for mounted-source preparation."),
    region: str = typer.Option(..., "--region", help="Exact AWS region."),
    cluster: str = typer.Option(..., "--cluster", help="Exact cluster exposing the declared mounted references."),
    remote_user: str = typer.Option("auto", "--remote-user", help="Native login user: auto, ubuntu, or ec2-user."),
) -> None:
    """Prepare explicit catalog inputs through the declared existing materializer."""
    try:
        _, command = _catalog_load_command(command_id, dyec_version=dyec_version)
        preparation = command.input_preparation
        if preparation is None:
            raise ValueError(f"Catalog command {command_id} declares no input preparation action")
        source_path = inputs_json.expanduser().resolve()
        if not source_path.is_file():
            raise ValueError(f"Explicit source inputs JSON is missing: {source_path}")
        source_manifest = source_path.parent / preparation.source_inputs_json
        if source_manifest.resolve() != source_path:
            raise ValueError("--inputs-json must identify the catalog-declared preparation source exactly")
        # Delegate generation, mounted-file admission and the materialized receipt
        # transition to their existing owner. Do not duplicate its validation or
        # read back successful output, and never rewrite the shipped fixture.
        samples_materialize_cg_slim(
            inputs_json=source_manifest, output_dir=output_dir,
            reference_s3_uri=preparation.reference_s3_uri,
            reference_fsx_root=preparation.reference_fsx_root,
            profile=profile, region=region, cluster=cluster, remote_user=remote_user,
        )
    except typer.Exit:
        raise
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def catalog_render(
    command_id: str = typer.Argument(..., help="Repository catalog command id."),
    analysis_id: str = typer.Option(..., "--analysis-id", help="FSx analysis identifier."),
    release_results_cache_on_success: bool = typer.Option(False, "--release-results-cache-on-success",
        help="Release eligible mirrored files in this capsule after successful live finalization."),
    executing_entity: Optional[str] = typer.Option(
        None,
        "--executing-entity",
        "-u",
        help="User/system identifier under /fsx/analysis_results. Defaults to --cluster.",
    ),
    dyec_version: str = typer.Option(
        ...,
        "--dyec-version",
        help="Exact immutable numeric DYEC catalog build.",
    ),
    feature: Optional[List[str]] = typer.Option(
        None,
        "--feature",
        help="Explicit optional feature identifier; repeat for multiple features.",
    ),
    profile: Optional[str] = typer.Option(None, "--profile", help="AWS CLI profile."),
    region: Optional[str] = typer.Option(None, "--region", help="AWS region."),
    cluster: Optional[str] = typer.Option(None, "--cluster", "--cluster-name"),
    git_tag: Optional[str] = typer.Option(None, "--git-tag", "-t", help="Override DayOA tag."),
    inputs_json: Optional[Path] = typer.Option(
        None,
        "--inputs-json",
        help="Canonical analysis inputs JSON file.",
    ),
    payload_staging_s3_uri: Optional[str] = typer.Option(
        None,
        "--payload-staging-s3-uri",
        help="Explicit s3://bucket/prefix relay for large local launch payloads.",
    ),
    remote_user: str = typer.Option(
        "auto",
        "--remote-user",
        help="Headnode login user for launch setup and tmux controller: auto, ubuntu, or ec2-user.",
    ),
    session_name: Optional[str] = typer.Option(None, "--session-name"),
    cluster_budget_name: Optional[str] = typer.Option(
        None,
        "--cluster-budget-name",
        help="AWS Budget identity; must exactly equal --cluster.",
    ),
    project: Optional[str] = typer.Option(
        None,
        "--project",
        help="Deprecated alias for --cluster-budget-name.",
    ),
    cost_center: Optional[str] = typer.Option(
        None,
        "--cost-center",
        help="Explicit active Slurm cost center for the rendered workflow launch.",
    ),
    dry_run: bool = typer.Option(False, "--dry-run", "-n", help="Render dry-run dy-r command."),
    skip_cluster_budget_check: bool = typer.Option(
        True,
        "--skip-cluster-budget-check/--strict-cluster-budget-check",
        help="Skip or enable cluster-budget validation in dyoainit.",
    ),
    export_destination_s3_uri: Optional[str] = typer.Option(None, "--export-destination-s3-uri"),
    export_trigger: str = typer.Option("none", "--export-trigger"),
    delete_on_export_success: bool = typer.Option(False, "--delete-on-export-success"),
    replace_existing_analysis_dir: bool = typer.Option(False, "--replace-existing-analysis-dir"),
    campaign_jobs: Optional[int] = typer.Option(None, "--campaign-jobs", min=1, help="Override -j only for this campaign invocation."),
    campaign_restart_times: Optional[int] = typer.Option(None, "--campaign-restart-times", min=0, help="Override Snakemake -T job retries only for this campaign invocation."),
    campaign_print_shell_commands: bool = typer.Option(False, "--campaign-print-shell-commands", help="Include -p for this campaign invocation."),
    campaign_keep_going: bool = typer.Option(False, "--campaign-keep-going", help="Include -k for this campaign invocation."),
) -> None:
    """Render the exact `dyec workflow launch` argv for a catalog command."""

    try:
        payload = _catalog_render_payload(
            command_id=command_id,
            dyec_version=dyec_version,
            analysis_id=analysis_id,
            executing_entity=executing_entity,
            profile=profile,
            region=region,
            cluster=cluster,
            git_tag=git_tag,
            inputs_json=inputs_json,
            payload_staging_s3_uri=payload_staging_s3_uri,
            remote_user=remote_user,
            session_name=session_name,
            cluster_budget_name=cluster_budget_name,
            project=project,
            cost_center=cost_center,
            dry_run=dry_run,
            skip_cluster_budget_check=skip_cluster_budget_check,
            export_destination_s3_uri=export_destination_s3_uri,
            export_trigger=export_trigger,
            delete_on_export_success=delete_on_export_success,
            replace_existing_analysis_dir=replace_existing_analysis_dir,
            features=feature,
            campaign_jobs=campaign_jobs,
            campaign_restart_times=campaign_restart_times,
            campaign_print_shell_commands=campaign_print_shell_commands,
            campaign_keep_going=campaign_keep_going,
            release_results_cache_on_success=release_results_cache_on_success,
        )
        from daylily_ec.resources.contracts import CATALOG_RENDER_SCHEMA, catalog_receipt

        payload = catalog_receipt(
            CATALOG_RENDER_SCHEMA,
            dyec_version,
            command_id=command_id,
            features=feature or (),
            extra={
                "render": payload,
                "render_sha256": hashlib.sha256(
                    json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
                ).hexdigest(),
            },
        )
        if _json_mode():
            output.emit_json(payload)
            return
        typer.echo(json.dumps(payload, indent=2, sort_keys=False))
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def catalog_launch(
    command_id: str = typer.Argument(..., help="Repository catalog command id."),
    analysis_id: Optional[str] = typer.Option(None, "--analysis-id", help="Required for a DayOA workflow; not used for an accession declaration."),
    release_results_cache_on_success: bool = typer.Option(False, "--release-results-cache-on-success",
        help="Release eligible mirrored files in this capsule after successful live finalization."),
    executing_entity: Optional[str] = typer.Option(
        None,
        "--executing-entity",
        "-u",
        help="User/system identifier under /fsx/analysis_results. Defaults to --cluster.",
    ),
    dyec_version: str = typer.Option(
        ...,
        "--dyec-version",
        help="Exact immutable numeric DYEC catalog build.",
    ),
    feature: Optional[List[str]] = typer.Option(
        None,
        "--feature",
        help="Explicit optional feature identifier; repeat for multiple features.",
    ),
    profile: Optional[str] = typer.Option(None, "--profile", help="AWS CLI profile."),
    region: Optional[str] = typer.Option(None, "--region", help="AWS region."),
    cluster: Optional[str] = typer.Option(None, "--cluster", "--cluster-name"),
    git_tag: Optional[str] = typer.Option(None, "--git-tag", "-t", help="Override DayOA tag."),
    inputs_json: Optional[Path] = typer.Option(None, "--inputs-json"),
    payload_staging_s3_uri: Optional[str] = typer.Option(
        None,
        "--payload-staging-s3-uri",
        help="Explicit s3://bucket/prefix relay for large local launch payloads.",
    ),
    remote_user: str = typer.Option(
        "auto",
        "--remote-user",
        help="Headnode login user for launch setup and tmux controller: auto, ubuntu, or ec2-user.",
    ),
    session_name: Optional[str] = typer.Option(None, "--session-name"),
    cluster_budget_name: Optional[str] = typer.Option(
        None,
        "--cluster-budget-name",
        help="AWS Budget identity; must exactly equal --cluster.",
    ),
    project: Optional[str] = typer.Option(
        None,
        "--project",
        help="Deprecated alias for --cluster-budget-name.",
    ),
    cost_center: Optional[str] = typer.Option(
        None,
        "--cost-center",
        help="Explicit active Slurm cost center for the launched workflow.",
    ),
    dry_run: bool = typer.Option(False, "--dry-run", "-n", help="Launch dry-run dy-r command."),
    skip_cluster_budget_check: bool = typer.Option(
        True,
        "--skip-cluster-budget-check/--strict-cluster-budget-check",
        help="Skip or enable cluster-budget validation in dyoainit.",
    ),
    export_destination_s3_uri: Optional[str] = typer.Option(None, "--export-destination-s3-uri"),
    export_trigger: str = typer.Option("none", "--export-trigger"),
    delete_on_export_success: bool = typer.Option(False, "--delete-on-export-success"),
    replace_existing_analysis_dir: bool = typer.Option(False, "--replace-existing-analysis-dir"),
    campaign_jobs: Optional[int] = typer.Option(None, "--campaign-jobs", min=1, help="Override -j only for this campaign invocation."),
    campaign_restart_times: Optional[int] = typer.Option(None, "--campaign-restart-times", min=0, help="Override Snakemake -T job retries only for this campaign invocation."),
    campaign_print_shell_commands: bool = typer.Option(False, "--campaign-print-shell-commands", help="Include -p for this campaign invocation."),
    campaign_keep_going: bool = typer.Option(False, "--campaign-keep-going", help="Include -k for this campaign invocation."),
) -> None:
    """Quick-launch one command-catalog entry through the standard workflow launcher."""

    try:
        # This ID is reserved by the typed catalog. Resolve the pinned build; do
        # not infer an unknown-assay action from a typo or a missing entry.
        if command_id == "unknown-assay":
            from daylily_ec.resources.contracts import CATALOG_SHOW_SCHEMA, catalog_receipt
            receipt = catalog_receipt(CATALOG_SHOW_SCHEMA, dyec_version, command_id=command_id,
                                      features=feature or ())
            declaration, = receipt["contract"]["accession_commands"]
            # No analysis ID, rendering, cluster resolution, or controller invocation.
            typer.echo(json.dumps(declaration["result"]))
            return
        if not analysis_id:
            raise typer.BadParameter("--analysis-id is required for a DayOA workflow")
        _warn_if_dayec_env_inactive()
        payload = _catalog_render_payload(
            command_id=command_id,
            dyec_version=dyec_version,
            analysis_id=analysis_id,
            executing_entity=executing_entity,
            profile=profile,
            region=region,
            cluster=cluster,
            git_tag=git_tag,
            inputs_json=inputs_json,
            payload_staging_s3_uri=payload_staging_s3_uri,
            remote_user=remote_user,
            session_name=session_name,
            cluster_budget_name=cluster_budget_name,
            project=project,
            cost_center=cost_center,
            dry_run=dry_run,
            skip_cluster_budget_check=skip_cluster_budget_check,
            export_destination_s3_uri=export_destination_s3_uri,
            export_trigger=export_trigger,
            delete_on_export_success=delete_on_export_success,
            replace_existing_analysis_dir=replace_existing_analysis_dir,
            features=feature,
            campaign_jobs=campaign_jobs,
            campaign_restart_times=campaign_restart_times,
            campaign_print_shell_commands=campaign_print_shell_commands,
            campaign_keep_going=campaign_keep_going,
            release_results_cache_on_success=release_results_cache_on_success,
            require_staging_receipt=True, resolve_storage=False,
        )
        launch_stdout_buffer = io.StringIO()
        with contextlib.redirect_stdout(launch_stdout_buffer):
            launch_rc = _invoke_workflow_launch(payload["workflow_argv"][2:])
        launch_stdout = launch_stdout_buffer.getvalue()
        if launch_rc != 0:
            if launch_stdout:
                typer.echo(launch_stdout, nl=False)
            raise typer.Exit(launch_rc)
        launch_metadata = _parse_workflow_launch_metadata(launch_stdout)
        from daylily_ec.resources.contracts import CATALOG_LAUNCH_SCHEMA, catalog_receipt

        target = launch_metadata.get("target", {})
        for field in ("results_binding", "analysis_root", "analysis_s3_uri"):
            if field in target:
                payload[field] = target[field]
        render_payload = payload
        payload = catalog_receipt(
            CATALOG_LAUNCH_SCHEMA,
            dyec_version,
            command_id=command_id,
            features=feature or (),
            extra={
                "render": render_payload,
                "render_sha256": hashlib.sha256(
                    json.dumps(render_payload, sort_keys=True, separators=(",", ":")).encode(
                        "utf-8"
                    )
                ).hexdigest(),
                "workflow_launch": launch_metadata,
            },
        )
        if _json_mode():
            output.emit_json(payload)
            return
        if launch_stdout:
            typer.echo(launch_stdout, nl=False)
    except typer.Exit:
        raise
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def _emit_mount_payload(payload: Any, *, text: str) -> None:
    if _json_mode():
        output.emit_json(payload)
        return
    typer.echo(text)


def _create_mount_payload(
    *,
    cluster: Optional[str],
    fsx_file_system_id: Optional[str],
    region: str,
    profile: Optional[str],
    source_s3_uri: str,
    purpose: str,
    mount_id: Optional[str],
    run_id: Optional[str],
    platform: str,
    file_system_path: Optional[str],
    read_only: bool,
    batch_import_metadata_on_create: bool,
    auto_import: str,
    auto_export: Optional[str],
    allow_writeback_admin: bool,
    wait: bool,
    timeout_seconds: int,
    tag: List[str],
) -> Any:
    from daylily_ec.run_mounts import (
        CreateRunMountRequest,
        create_run_mount,
        parse_auto_export_events,
        parse_auto_import_events,
        parse_tags,
    )

    auto_export_events = parse_auto_export_events(
        auto_export,
        allow_writeback_admin=allow_writeback_admin,
        read_only=read_only,
    )
    request = CreateRunMountRequest(
        cluster_name=cluster,
        fsx_file_system_id=fsx_file_system_id,
        region=region,
        profile=profile,
        source_s3_uri=source_s3_uri,
        purpose=purpose,
        mount_id=mount_id,
        run_id=run_id,
        platform=platform,
        file_system_path=file_system_path,
        read_only=read_only,
        batch_import_metadata_on_create=batch_import_metadata_on_create,
        auto_import_events=parse_auto_import_events(auto_import),
        auto_export_events=auto_export_events,
        allow_writeback_admin=allow_writeback_admin,
        wait=wait,
        timeout_seconds=timeout_seconds,
        tags=parse_tags(tag, purpose=purpose),
    )
    return create_run_mount(request)


def mounts_create(
    source_s3_uri: str = typer.Argument(
        ...,
        metavar="S3_URI",
        help="S3 prefix to mount; the final folder becomes the mount id.",
    ),
    purpose: str = typer.Option(
        "run",
        "--purpose",
        help=(
            "Mount purpose: run, reference, runtime-asset, control-data, "
            "staging, or custom."
        ),
    ),
    cluster: Optional[str] = typer.Option(
        None,
        "--cluster",
        "--cluster-name",
        help="ParallelCluster name used to resolve the FSx file system.",
    ),
    fsx_file_system_id: Optional[str] = typer.Option(
        None,
        "--fsx-file-system-id",
        help="Explicit FSx file system id. Required when --cluster is omitted.",
    ),
    region: Optional[str] = context_option(
        "aws_region",
        None,
        "--region",
        help="AWS region.",
        required=True,
    ),
    profile: Optional[str] = typer.Option(None, "--profile", help="AWS profile."),
    mount_id: Optional[str] = typer.Option(None, "--mount-id", help="Safe mount id."),
    run_id: Optional[str] = typer.Option(None, "--run-id", help="Run id for local records."),
    platform: str = typer.Option("OTHER", "--platform", help="Run platform."),
    file_system_path: Optional[str] = typer.Option(
        None,
        "--file-system-path",
        help="FSx API path, normally /run_dir_mounts/<mount_id>/.",
    ),
    read_only: bool = typer.Option(
        True,
        "--read-only/--no-read-only",
        help="Keep the source S3 prefix read-only by policy. Writeback requires .dyec_rw.",
    ),
    batch_import_metadata_on_create: bool = typer.Option(
        True,
        "--batch-import-metadata-on-create/--no-batch-import-metadata-on-create",
        help="Ask FSx to import metadata when the DRA is created.",
    ),
    auto_import: str = typer.Option(
        "NEW,CHANGED",
        "--auto-import",
        help="Comma-separated FSx AutoImport events, none, or all.",
    ),
    auto_export: Optional[str] = typer.Option(
        None,
        "--auto-export",
        help="Forbidden unless --allow-writeback-admin, --no-read-only, and .dyec_rw are set.",
    ),
    allow_writeback_admin: bool = typer.Option(
        False,
        "--allow-writeback-admin",
        help="Explicit admin override allowing AutoExport writeback policy.",
    ),
    wait: bool = typer.Option(False, "--wait/--no-wait", help="Wait for AVAILABLE."),
    timeout_seconds: int = typer.Option(900, "--timeout-seconds", help="Wait timeout."),
    tag: List[str] = typer.Option([], "--tag", help="Repeatable KEY=VALUE DRA tag."),
) -> None:
    """Create an FSx DRA mount; defaults read-only unless writeback is explicitly allowed."""

    from daylily_ec.run_mounts import format_mount_created

    try:
        record = _create_mount_payload(
            cluster=cluster,
            fsx_file_system_id=fsx_file_system_id,
            region=region,
            profile=profile,
            source_s3_uri=source_s3_uri,
            purpose=purpose,
            mount_id=mount_id,
            run_id=run_id,
            platform=platform,
            file_system_path=file_system_path,
            read_only=read_only,
            batch_import_metadata_on_create=batch_import_metadata_on_create,
            auto_import=auto_import,
            auto_export=auto_export,
            allow_writeback_admin=allow_writeback_admin,
            wait=wait,
            timeout_seconds=timeout_seconds,
            tag=tag,
        )
        payload = {
            "schema_version": "dyec.mounts.create.v1",
            "ok": True,
            "operation": "create",
            **record.to_output_payload(),
        }
        _emit_mount_payload(payload, text=format_mount_created(record))
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def mount_rundir(
    source_s3_uri: str = typer.Argument(
        ...,
        metavar="S3_URI",
        help="S3 run-directory URI to mount; the final folder becomes the mount id.",
    ),
    cluster: Optional[str] = typer.Option(None, "--cluster", "--cluster-name"),
    fsx_file_system_id: Optional[str] = typer.Option(None, "--fsx-file-system-id"),
    region: Optional[str] = context_option("aws_region", None, "--region", required=True),
    profile: Optional[str] = typer.Option(None, "--profile"),
    mount_id: Optional[str] = typer.Option(None, "--mount-id"),
    run_id: Optional[str] = typer.Option(None, "--run-id"),
    platform: str = typer.Option("OTHER", "--platform"),
    file_system_path: Optional[str] = typer.Option(None, "--file-system-path"),
    read_only: bool = typer.Option(True, "--read-only/--no-read-only"),
    batch_import_metadata_on_create: bool = typer.Option(
        True,
        "--batch-import-metadata-on-create/--no-batch-import-metadata-on-create",
    ),
    auto_import: str = typer.Option("NEW,CHANGED", "--auto-import"),
    auto_export: Optional[str] = typer.Option(None, "--auto-export"),
    allow_writeback_admin: bool = typer.Option(False, "--allow-writeback-admin"),
    wait: bool = typer.Option(False, "--wait/--no-wait"),
    timeout_seconds: int = typer.Option(900, "--timeout-seconds"),
    tag: List[str] = typer.Option([], "--tag"),
) -> None:
    """Alias for `dyec mounts create`."""

    from daylily_ec.run_mounts import format_mount_created

    try:
        record = _create_mount_payload(
            cluster=cluster,
            fsx_file_system_id=fsx_file_system_id,
            region=region,
            profile=profile,
            source_s3_uri=source_s3_uri,
            purpose="run",
            mount_id=mount_id,
            run_id=run_id,
            platform=platform,
            file_system_path=file_system_path,
            read_only=read_only,
            batch_import_metadata_on_create=batch_import_metadata_on_create,
            auto_import=auto_import,
            auto_export=auto_export,
            allow_writeback_admin=allow_writeback_admin,
            wait=wait,
            timeout_seconds=timeout_seconds,
            tag=tag,
        )
        _emit_mount_payload(record.to_output_payload(), text=format_mount_created(record))
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def mounts_admission(
    request: List[str] = typer.Option(..., "--request", help="JSON with source_s3_uri and file_system_path; repeat for each proposed mount."),
    cluster: Optional[str] = typer.Option(None, "--cluster", "--cluster-name"),
    fsx_file_system_id: Optional[str] = typer.Option(None, "--fsx-file-system-id"),
    region: Optional[str] = context_option("aws_region", None, "--region", required=True),
    profile: Optional[str] = typer.Option(None, "--profile"),
) -> None:
    """Show FSx DRA reuse or allocation eligibility for prospective read-only mounts."""
    from daylily_ec.run_mounts import inspect_mount_admission

    try:
        receipt = inspect_mount_admission(cluster_name=cluster, fsx_file_system_id=fsx_file_system_id,
                                          region=region, profile=profile,
                                          requests=[json.loads(value) for value in request])
        _emit_mount_payload(receipt, text="\n".join(
            f"{row['source_s3_uri']} {row['disposition']}" for row in receipt["requests"]
        ))
    except Exception as exc:
        _exit_headnode_error(exc)


def mounts_list(
    cluster: Optional[str] = typer.Option(None, "--cluster", "--cluster-name"),
    fsx_file_system_id: Optional[str] = typer.Option(None, "--fsx-file-system-id"),
    region: Optional[str] = context_option("aws_region", None, "--region", required=True),
    profile: Optional[str] = typer.Option(None, "--profile"),
    purpose: Optional[str] = typer.Option(None, "--purpose"),
) -> None:
    """List managed FSx DRA mounts."""

    from daylily_ec.run_mounts import format_mount_list, list_run_mounts

    try:
        records = list_run_mounts(
            cluster_name=cluster,
            fsx_file_system_id=fsx_file_system_id,
            region=region,
            profile=profile,
            purpose=purpose,
        )
        payload = {
            "schema_version": "dyec.mounts.list.v1",
            "ok": True,
            "operation": "list",
            "mounts": [record.to_output_payload() for record in records],
        }
        _emit_mount_payload(payload, text=format_mount_list(records))
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def mounts_describe(
    mount_id: Optional[str] = typer.Option(None, "--mount-id"),
    association_id: Optional[str] = typer.Option(None, "--association-id"),
    cluster: Optional[str] = typer.Option(None, "--cluster", "--cluster-name"),
    fsx_file_system_id: Optional[str] = typer.Option(None, "--fsx-file-system-id"),
    region: Optional[str] = context_option("aws_region", None, "--region", required=True),
    profile: Optional[str] = typer.Option(None, "--profile"),
) -> None:
    """Describe one FSx run directory mount."""

    from daylily_ec.run_mounts import describe_run_mount, format_mount_described

    try:
        record = describe_run_mount(
            mount_id=mount_id,
            association_id=association_id,
            cluster_name=cluster,
            fsx_file_system_id=fsx_file_system_id,
            region=region,
            profile=profile,
        )
        payload = {
            "schema_version": "dyec.mounts.describe.v1",
            "ok": True,
            "operation": "describe",
            **record.to_output_payload(),
        }
        _emit_mount_payload(payload, text=format_mount_described(record))
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def mounts_delete(
    mount_id: Optional[str] = typer.Option(None, "--mount-id"),
    association_id: Optional[str] = typer.Option(None, "--association-id"),
    cluster: Optional[str] = typer.Option(None, "--cluster", "--cluster-name"),
    fsx_file_system_id: Optional[str] = typer.Option(None, "--fsx-file-system-id"),
    region: Optional[str] = context_option("aws_region", None, "--region", required=True),
    profile: Optional[str] = typer.Option(None, "--profile"),
    wait: bool = typer.Option(False, "--wait/--no-wait"),
    timeout_seconds: int = typer.Option(900, "--timeout-seconds"),
) -> None:
    """Delete one FSx DRA without deleting S3 objects or cached FSx data."""

    from daylily_ec.run_mounts import delete_run_mount, format_mount_deleted

    try:
        record = delete_run_mount(
            mount_id=mount_id,
            association_id=association_id,
            cluster_name=cluster,
            fsx_file_system_id=fsx_file_system_id,
            region=region,
            profile=profile,
            wait=wait,
            timeout_seconds=timeout_seconds,
        )
        payload = {
            "schema_version": "dyec.mounts.delete.v1",
            "ok": True,
            "operation": "delete",
            **record.to_output_payload(),
        }
        _emit_mount_payload(payload, text=format_mount_deleted(record))
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def mounts_release_cache(
    directory: str = typer.Argument(..., help="Input file/directory under /fsx/sequencing_run_data/ (including its root), or an explicit legacy run mount."),
    pattern: Optional[List[str]] = typer.Option(
        None, "--pattern", help="Repeatable filename glob narrowing all regular files; quote wildcards."
    ),
    remote: bool = typer.Option(
        False,
        "--remote",
        help="Run on one explicitly identified Ubuntu cluster headnode through DYEC SSM transport.",
    ),
    profile: Optional[str] = typer.Option(None, "--profile", help="Exact AWS profile for remote release."),
    region: Optional[str] = typer.Option(None, "--region", help="Exact AWS region for remote release."),
    cluster: Optional[str] = typer.Option(None, "--cluster", help="Exact ParallelCluster name for remote release."),
    expected_headnode_instance_id: Optional[str] = typer.Option(
        None,
        "--expected-headnode-instance-id",
        help="Required current EC2 headnode identity fence for remote release.",
    ),
    expected_fsx_file_system_id: Optional[str] = typer.Option(
        None,
        "--expected-fsx-file-system-id",
        help="Required current FSx filesystem identity fence for remote release.",
    ),
    timeout_seconds: Optional[int] = typer.Option(
        None,
        "--timeout-seconds",
        help="Required bounded SSM completion timeout for remote release.",
    ),
    receipt_command_id: Optional[str] = typer.Option(
        None,
        "--receipt-command-id",
        help="Read-only reconciliation of this original SSM release operation; never submits release again.",
    ),
) -> None:
    """Evict each cached file immediately; prioritize large resident files and stream progress."""
    from daylily_ec.run_mount_cache import (
        REMOTE_RELEASE_SCHEMA,
        RemoteCacheReleaseError,
        reconcile_run_cache_remote,
        release_run_cache,
        release_run_cache_remote,
    )

    try:
        remote_values = {
            "profile": profile,
            "region": region,
            "cluster": cluster,
            "expected_headnode_instance_id": expected_headnode_instance_id,
            "expected_fsx_file_system_id": expected_fsx_file_system_id,
            "timeout_seconds": timeout_seconds,
        }
        if not remote and (
            any(value is not None for value in remote_values.values())
            or receipt_command_id is not None
        ):
            raise ValueError("Remote identity and timeout flags require --remote.")
        if remote:
            if receipt_command_id is not None and not receipt_command_id.strip():
                raise ValueError("--receipt-command-id must not be blank.")
            missing = [name for name, value in remote_values.items() if value is None or value == ""]
            if missing:
                raise ValueError(
                    "Remote cache release requires explicit values for: " + ", ".join(missing)
                )
            kwargs = {
                "patterns": pattern or (),
                "profile": str(profile),
                "region": str(region),
                "cluster": str(cluster),
                "expected_headnode_instance_id": str(expected_headnode_instance_id),
                "expected_fsx_file_system_id": str(expected_fsx_file_system_id),
                "timeout_seconds": int(timeout_seconds),
            }
            if receipt_command_id:
                payload = reconcile_run_cache_remote(
                    directory,
                    receipt_command_id=receipt_command_id,
                    **kwargs,
                )
            else:
                payload = release_run_cache_remote(directory, **kwargs)
        else:
            payload = release_run_cache(directory, patterns=pattern or ())
    except RemoteCacheReleaseError as exc:
        _emit_mount_payload(exc.receipt, text=f"ERROR: {exc}")
        raise typer.Exit(1) from exc
    except Exception as exc:  # noqa: BLE001
        if remote:
            failure = {
                "schema_version": REMOTE_RELEASE_SCHEMA,
                "operation": "release-cache",
                "ok": False,
                "request": {
                    "path": directory,
                    "patterns": list(pattern or ()),
                    "receipt_command_id": receipt_command_id,
                    **remote_values,
                },
                "resolved": None,
                "ssm": {
                    "command_id": None,
                    "instance_id": None,
                    "status": "NOT_STARTED",
                    "response_code": None,
                    "result": "INVALID_REQUEST",
                },
                "release": None,
                "error": str(exc),
            }
            _emit_mount_payload(failure, text=f"ERROR: {exc}")
            raise typer.Exit(1) from exc
        _exit_headnode_error(exc)
    release = payload.get("release") if remote else payload
    release = release or {}
    text = (
        f"Cache release: {release.get('files_accepted', 0)} files accepted in "
        f"{release.get('batches_accepted', 0)} batches; {release.get('skipped_links', 0)} "
        f"links and {release.get('skipped_special_files', 0)} special files skipped."
    )
    text += (
        f"\nObserved allocated-block decrease: {release.get('observed_allocated_bytes_decrease', 0)} bytes; "
        f"{release.get('skipped_uncached_files', 0)} uncached files skipped."
        " This is not net filesystem free-space growth."
    )
    if remote:
        text += f"\nSSM command: {payload['ssm']['command_id']} ({payload['ssm']['result']})."
    if not payload["ok"]:
        text += f"\nERROR: {payload.get('error') or release.get('error')}"
    _emit_mount_payload(payload, text=text)
    if not payload["ok"]:
        raise typer.Exit(1)


def mounts_release_staging_cache(
    input_file: List[str] = typer.Option(..., "--input-file", help="Repeatable exact regular file under the named staging association; no directories or globs."),
    association_id: str = typer.Option(..., "--association-id"),
    expected_source_s3_uri: str = typer.Option(..., "--expected-source-s3-uri"),
    expected_fsx_file_system_id: str = typer.Option(..., "--expected-fsx-file-system-id"),
    expected_headnode_instance_id: str = typer.Option(..., "--expected-headnode-instance-id"),
    cluster: str = typer.Option(..., "--cluster"),
    profile: str = typer.Option(..., "--profile"),
    region: str = typer.Option(..., "--region"),
    output_dir: Path = typer.Option(..., "--output-dir"),
    timeout_seconds: int = typer.Option(3600, "--timeout-seconds"),
    resume: bool = typer.Option(False, "--resume", help="Continue the retained native task/token; never replace uncertain work."),
) -> None:
    """Evict named S3-backed staging files through a guarded native FSx release task."""
    from daylily_ec.staging_cache_release import release_staging_cache

    try:
        payload = release_staging_cache(
            input_files=input_file, association_id=association_id,
            expected_source_s3_uri=expected_source_s3_uri,
            expected_fsx_file_system_id=expected_fsx_file_system_id,
            expected_headnode_instance_id=expected_headnode_instance_id,
            cluster=cluster, profile=profile, region=region, output_dir=output_dir,
            timeout_seconds=timeout_seconds, resume=resume,
        )
    except Exception as exc:
        _exit_headnode_error(exc)
    task = payload.get("task") or {}
    _emit_mount_payload(
        payload,
        text=f"Staging cache release {task.get('TaskId', 'not admitted')}: {payload['state']}. "
        "Names, metadata and S3 data are retained; native task status is not measured net free-space growth.",
    )
    if not payload["ok"]:
        raise typer.Exit(1)


def mounts_verify(
    mount_id: Optional[str] = typer.Option(None, "--mount-id"),
    association_id: Optional[str] = typer.Option(None, "--association-id"),
    cluster: str = typer.Option(..., "--cluster", "--cluster-name"),
    fsx_file_system_id: Optional[str] = typer.Option(None, "--fsx-file-system-id"),
    region: Optional[str] = context_option("aws_region", None, "--region", required=True),
    profile: Optional[str] = typer.Option(None, "--profile"),
    platform: Optional[str] = typer.Option(None, "--platform"),
    timeout_seconds: int = typer.Option(300, "--timeout-seconds"),
) -> None:
    """Verify a run mount path is usable on the cluster headnode."""

    from daylily_ec.run_mounts import format_mount_verified, verify_run_mount

    try:
        payload = verify_run_mount(
            mount_id=mount_id,
            association_id=association_id,
            cluster_name=cluster,
            fsx_file_system_id=fsx_file_system_id,
            region=region,
            profile=profile,
            platform=platform,
            timeout_seconds=timeout_seconds,
        )
        payload = {
            "schema_version": "dyec.mounts.verify.v1",
            "ok": True,
            "operation": "verify",
            **payload,
        }
        _emit_mount_payload(payload, text=format_mount_verified(payload))
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def _workflow_run_dir(
    session: Optional[str],
    run_dir: Optional[str],
    *,
    remote_user: str = "ubuntu",
) -> str:
    from daylily_ec.scripts.common import CommandError

    if bool(session) == bool(run_dir):
        raise CommandError("Provide exactly one of --session or --run-dir.")
    if run_dir:
        return run_dir.rstrip("/")
    return f"/home/{remote_user}/daylily-runs/{session}"


def _read_workflow_file(
    *,
    profile: Optional[str],
    region: Optional[str],
    cluster: Optional[str],
    session: Optional[str],
    run_dir: Optional[str],
    filename: str,
    remote_user: str = "auto",
    tail_lines: Optional[int] = None,
):
    from daylily_ec.aws.ssm import SsmError, resolve_remote_user, run_shell, wait_for_ssm_online
    from daylily_ec.scripts.common import CommandError

    try:
        resolved_profile, resolved_region, _resolved_cluster, target = _resolve_headnode_cli_target(
            profile=profile,
            region=region,
            cluster=cluster,
        )
        wait_for_ssm_online(
            target.instance_id,
            resolved_region,
            profile=resolved_profile,
            timeout=120,
        )
        resolved_remote_user = resolve_remote_user(
            target.instance_id,
            resolved_region,
            profile=resolved_profile,
            as_user=remote_user,
        )
        resolved_run_dir = _workflow_run_dir(
            session,
            run_dir,
            remote_user=resolved_remote_user,
        )
        file_path = f"{resolved_run_dir}/{filename}"
        if tail_lines is None:
            read_command = 'cat "$FILE_PATH"'
        else:
            read_command = f'tail -n {max(tail_lines, 1)} "$FILE_PATH"'
        script = f"""
set +e +u
set +o pipefail 2>/dev/null || true
if [[ "$(id -un)" != {shlex.quote(resolved_remote_user)} ]]; then
  echo "__DAYLILY_ERROR__=wrong_user"
  exit 5
fi
FILE_PATH={shlex.quote(file_path)}
if [[ ! -f "$FILE_PATH" ]]; then
  echo "__DAYLILY_ERROR__=missing_file:$FILE_PATH"
  exit 2
fi
{read_command}
"""
        return run_shell(
            target.instance_id,
            resolved_region,
            script,
            profile=resolved_profile,
            as_user=resolved_remote_user,
            timeout=120,
            comment=f"Read Daylily workflow {filename}",
        )
    except (CommandError, SsmError, TimeoutError) as exc:
        _exit_headnode_error(exc)


def _read_workflow_controller_log(
    *,
    profile: Optional[str],
    region: Optional[str],
    cluster: Optional[str],
    session: Optional[str],
    run_dir: Optional[str],
    remote_user: str,
    tail_lines: int,
):
    """Read the controller-owned log attributed by the clone-resident v2 status."""

    from daylily_ec.aws.ssm import SsmError, resolve_remote_user, run_shell, wait_for_ssm_online
    from daylily_ec.scripts.common import CommandError

    observability = _collect_workflow_observability(
        profile=profile,
        region=region,
        cluster=cluster,
        session=session,
        run_dir=run_dir,
        repo_path=None,
        controller_pid=None,
        snakemake_log=None,
        remote_user=remote_user,
    )
    repo_text = str(observability.get("repo_path") or "").strip()
    repo_path = PurePosixPath(repo_text)
    if (
        not repo_path.is_absolute()
        or repo_path.name != "daylily-omics-analysis"
        or "analysis_results" not in repo_path.parts
    ):
        raise CommandError("Clone-resident v2 status has an invalid DayOA repository path.")
    log_path = repo_path / ".dyec" / "controller.log"

    try:
        resolved_profile, resolved_region, _resolved_cluster, target = _resolve_headnode_cli_target(
            profile=profile,
            region=region,
            cluster=cluster,
        )
        wait_for_ssm_online(
            target.instance_id,
            resolved_region,
            profile=resolved_profile,
            timeout=120,
        )
        resolved_remote_user = resolve_remote_user(
            target.instance_id,
            resolved_region,
            profile=resolved_profile,
            as_user=remote_user,
        )
        script = f"""
set +e +u
set +o pipefail 2>/dev/null || true
if [[ "$(id -un)" != {shlex.quote(resolved_remote_user)} ]]; then
  echo "__DAYLILY_ERROR__=wrong_user"
  exit 5
fi
FILE_PATH={shlex.quote(str(log_path))}
case "$FILE_PATH" in
  /fsx/analysis_results/*/daylily-omics-analysis/.dyec/controller.log) ;;
  *) echo "__DAYLILY_ERROR__=invalid_controller_log_path"; exit 5 ;;
esac
if [[ ! -f "$FILE_PATH" ]]; then
  echo "__DAYLILY_ERROR__=missing_file:$FILE_PATH"
  exit 2
fi
tail -n {max(tail_lines, 1)} "$FILE_PATH"
"""
        return run_shell(
            target.instance_id,
            resolved_region,
            script,
            profile=resolved_profile,
            as_user=resolved_remote_user,
            timeout=120,
            comment="Read Daylily workflow controller log",
        )
    except (CommandError, SsmError, TimeoutError) as exc:
        _exit_headnode_error(exc)


def _parse_workflow_status_payload(stdout: str) -> dict[str, Any]:
    from daylily_ec.scripts.common import CommandError

    try:
        payload = json.loads(stdout or "{}")
    except json.JSONDecodeError:
        start = stdout.find("{")
        end = stdout.rfind("}")
        if start < 0 or end <= start:
            raise
        payload = json.loads(stdout[start : end + 1])
    if not isinstance(payload, dict):
        raise CommandError("Workflow status file contained non-object JSON.")
    return payload


def _collect_workflow_observability(
    *,
    profile: Optional[str],
    region: Optional[str],
    cluster: Optional[str],
    session: Optional[str],
    run_dir: Optional[str],
    repo_path: Optional[str],
    controller_pid: Optional[int],
    snakemake_log: Optional[str],
    remote_user: str,
    tail_lines: Optional[int] = None,
    match_text: Optional[str] = None,
    before_lines: int = 40,
    after_lines: int = 80,
    max_matches: int = 1,
    rule_name: Optional[str] = None,
    timeout_seconds: int = 300,
) -> dict[str, Any]:
    """Collect invocation-attributed controller, log, progress, and Slurm evidence."""

    from daylily_ec.aws.ssm import resolve_remote_user, run_shell, wait_for_ssm_online
    from daylily_ec.scripts.common import CommandError
    from daylily_ec.workflow_observability import (
        build_remote_probe_command,
        normalize_repo_path,
        normalize_rule_name,
        normalize_snakemake_log,
    )

    manual_requested = any(
        value is not None for value in (repo_path, controller_pid, snakemake_log)
    )
    if manual_requested:
        if repo_path is None or controller_pid is None:
            raise CommandError(
                "Manual/recovery inspection requires both --repo-path and --controller-pid."
            )
        if run_dir is not None:
            raise CommandError("Manual/recovery inspection does not accept --run-dir.")
        try:
            resolved_repo_path = normalize_repo_path(repo_path)
            resolved_snakemake_log = (
                normalize_snakemake_log(snakemake_log, repo_path=resolved_repo_path)
                if snakemake_log
                else None
            )
        except RuntimeError as exc:
            raise CommandError(str(exc)) from exc
        if controller_pid < 1:
            raise CommandError("--controller-pid must be a positive integer.")
        mode = "manual"
        resolved_run_dir = None
    else:
        mode = "launched"
        resolved_repo_path = None
        resolved_snakemake_log = None

    resolved_profile, resolved_region, _resolved_cluster, target = _resolve_headnode_cli_target(
        profile=profile,
        region=region,
        cluster=cluster,
    )
    wait_for_ssm_online(
        target.instance_id,
        resolved_region,
        profile=resolved_profile,
        timeout=timeout_seconds,
    )
    resolved_remote_user = resolve_remote_user(
        target.instance_id,
        resolved_region,
        profile=resolved_profile,
        as_user=remote_user,
    )
    if mode == "launched":
        resolved_run_dir = _workflow_run_dir(
            session,
            run_dir,
            remote_user=resolved_remote_user,
        )

    probe_arguments = ["--mode", mode]
    if session:
        probe_arguments.extend(["--session", session])
    if resolved_run_dir:
        probe_arguments.extend(["--run-dir", resolved_run_dir])
    if resolved_repo_path:
        probe_arguments.extend(["--repo-path", resolved_repo_path])
    if controller_pid is not None:
        probe_arguments.extend(["--controller-pid", str(controller_pid)])
    if resolved_snakemake_log:
        probe_arguments.extend(["--snakemake-log", resolved_snakemake_log])
    if tail_lines is not None:
        if isinstance(tail_lines, bool) or tail_lines < 1:
            raise CommandError("--lines must be a positive integer.")
        probe_arguments.extend(["--tail-lines", str(tail_lines)])
    if match_text is not None:
        if tail_lines is not None:
            raise CommandError("--lines tailing and --match search are mutually exclusive.")
        probe_arguments.extend(
            [
                "--match",
                match_text,
                "--before-lines",
                str(before_lines),
                "--after-lines",
                str(after_lines),
                "--max-matches",
                str(max_matches),
            ]
        )
    if rule_name is not None:
        if tail_lines is not None or match_text is not None:
            raise CommandError("--rule cannot be combined with log tailing or matching.")
        try:
            resolved_rule_name = normalize_rule_name(rule_name)
        except RuntimeError as exc:
            raise CommandError(str(exc)) from exc
        probe_arguments.extend(["--rule", resolved_rule_name])
    result = run_shell(
        target.instance_id,
        resolved_region,
        build_remote_probe_command(probe_arguments),
        profile=resolved_profile,
        as_user=resolved_remote_user,
        timeout=timeout_seconds,
        comment="Inspect exact Daylily workflow invocation",
    )
    return _parse_workflow_status_payload(result.stdout)


def _parse_marked_json_payload(stdout: str, *, marker: str, context: str) -> dict[str, Any]:
    from daylily_ec.scripts.common import CommandError

    marked = [line[len(marker) :] for line in stdout.splitlines() if line.startswith(marker)]
    if len(marked) != 1:
        raise CommandError(f"{context} output did not contain exactly one marker")
    try:
        payload = json.loads(marked[0].strip())
    except json.JSONDecodeError as exc:
        raise CommandError(f"{context} marker payload was not valid JSON") from exc
    if not isinstance(payload, dict):
        raise CommandError(f"{context} marker payload was not an object")
    return payload


def _download_remote_json_payload(
    *,
    instance_id: str,
    region: str,
    profile: str,
    remote_user: str,
    remote_path: str,
    expected_size: int,
    expected_sha256: str,
    comment: str,
    max_size_bytes: int = 20 * 1024 * 1024,
) -> dict[str, Any]:
    from daylily_ec.aws.ssm import run_shell
    from daylily_ec.scripts.common import CommandError

    if expected_size < 0:
        raise CommandError("remote JSON manifest reported a negative size")
    if expected_size > max_size_bytes:
        raise CommandError(
            f"remote JSON payload is {expected_size} bytes, above the "
            f"{max_size_bytes} byte transfer limit"
        )
    chunk_bytes = 15000
    chunk_marker = "__DYEC_REMOTE_JSON_CHUNK__="
    digest = hashlib.sha256()
    chunks: list[bytes] = []
    for offset in range(0, expected_size, chunk_bytes):
        count = min(chunk_bytes, expected_size - offset)
        script = (
            "set -euo pipefail\n"
            f"test -f {shlex.quote(remote_path)}\n"
            f"printf '%s' {shlex.quote(chunk_marker)}\n"
            f"dd if={shlex.quote(remote_path)} bs=1 skip={offset} count={count} status=none | base64 -w0\n"
            "printf '\\n'"
        )
        result = run_shell(
            instance_id,
            region,
            script,
            profile=profile,
            as_user=remote_user,
            timeout=120,
            comment=comment,
        )
        marked = [
            line[len(chunk_marker) :]
            for line in result.stdout.splitlines()
            if line.startswith(chunk_marker)
        ]
        if len(marked) != 1:
            raise CommandError("remote JSON chunk output did not contain exactly one marker")
        try:
            chunk = base64.b64decode(marked[0].strip(), validate=True)
        except (ValueError, binascii.Error) as exc:
            raise CommandError("remote JSON chunk was not valid base64") from exc
        digest.update(chunk)
        chunks.append(chunk)
    payload_bytes = b"".join(chunks)
    if len(payload_bytes) != expected_size:
        raise CommandError("remote JSON transfer failed size verification")
    actual_sha256 = digest.hexdigest()
    if actual_sha256 != expected_sha256:
        raise CommandError("remote JSON transfer failed SHA-256 verification")
    try:
        payload = json.loads(payload_bytes.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise CommandError("remote JSON payload contained malformed JSON after transfer") from exc
    if not isinstance(payload, dict):
        raise CommandError("remote JSON payload was not an object")
    return payload


def _collect_remote_json_payload(
    *,
    instance_id: str,
    region: str,
    profile: str,
    remote_user: str,
    remote_argv: list[str],
    operation: str,
    timeout: int,
) -> dict[str, Any]:
    from daylily_ec.aws.ssm import run_shell
    from daylily_ec.scripts.common import CommandError

    remote_json = f"/tmp/dyec-{operation.replace('_', '-')}-{uuid.uuid4().hex}.json"
    remote_raw = f"{remote_json}.raw"
    remote_manifest = f"{remote_json}.manifest"
    manifest_marker = "__DYEC_REMOTE_JSON_MANIFEST__="
    script = "\n".join(
        [
            "set -euo pipefail",
            "command -v dyec >/dev/null",
            f"remote_json={shlex.quote(remote_json)}",
            f"remote_raw={shlex.quote(remote_raw)}",
            f"remote_manifest={shlex.quote(remote_manifest)}",
            f"manifest_marker={shlex.quote(manifest_marker)}",
            f'{shlex.join(remote_argv)} > "$remote_raw"',
            'python3 - "$remote_raw" "$remote_json" "$remote_manifest" "$manifest_marker" <<\'PY\'',
            "import hashlib, json, pathlib, sys",
            "raw_path = pathlib.Path(sys.argv[1])",
            "path = pathlib.Path(sys.argv[2])",
            "manifest_path = pathlib.Path(sys.argv[3])",
            "manifest_marker = sys.argv[4]",
            "raw_text = raw_path.read_text(encoding='utf-8')",
            "decoder = json.JSONDecoder()",
            "candidates = []",
            "try:",
            "    parsed = json.loads(raw_text)",
            "    if isinstance(parsed, dict):",
            "        candidates.append(parsed)",
            "except json.JSONDecodeError:",
            "    for index, char in enumerate(raw_text):",
            "        if char != '{':",
            "            continue",
            "        try:",
            "            parsed, end = decoder.raw_decode(raw_text, index)",
            "        except json.JSONDecodeError:",
            "            continue",
            "        if isinstance(parsed, dict) and not raw_text[end:].strip():",
            "            candidates.append(parsed)",
            "if len(candidates) != 1:",
            "    raise SystemExit('ERROR: remote command did not emit exactly one JSON object')",
            "data = (json.dumps(candidates[0], sort_keys=True) + '\\n').encode('utf-8')",
            "path.write_bytes(data)",
            "payload = {",
            "    'path': str(path),",
            "    'size': len(data),",
            "    'sha256': hashlib.sha256(data).hexdigest(),",
            "}",
            "manifest_path.write_text(json.dumps(payload, sort_keys=True) + '\\n', encoding='utf-8')",
            "print(manifest_marker + json.dumps(payload, sort_keys=True))",
            "PY",
        ]
    )
    result = run_shell(
        instance_id,
        region,
        script,
        profile=profile,
        as_user=remote_user,
        timeout=timeout,
        comment=f"Collect {operation} JSON",
    )
    manifest = _parse_marked_json_payload(
        result.stdout,
        marker=manifest_marker,
        context="remote JSON manifest",
    )
    remote_path = manifest.get("path")
    size = manifest.get("size")
    sha256 = manifest.get("sha256")
    if not isinstance(remote_path, str) or not remote_path.startswith("/tmp/"):
        raise CommandError("remote JSON manifest did not include a /tmp path")
    if not isinstance(size, int):
        raise CommandError("remote JSON manifest did not include an integer size")
    if not isinstance(sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise CommandError("remote JSON manifest did not include a SHA-256 digest")
    try:
        return _download_remote_json_payload(
            instance_id=instance_id,
            region=region,
            profile=profile,
            remote_user=remote_user,
            remote_path=remote_path,
            expected_size=size,
            expected_sha256=sha256,
            comment=f"Read {operation} JSON chunk",
        )
    finally:
        cleanup_script = (
            "set +e\n"
            f"rm -f {shlex.quote(remote_path)} "
            f"{shlex.quote(str(remote_path) + '.raw')} "
            f"{shlex.quote(str(remote_path) + '.manifest')}"
        )
        with contextlib.suppress(Exception):
            run_shell(
                instance_id,
                region,
                cleanup_script,
                profile=profile,
                as_user=remote_user,
                timeout=60,
                comment=f"Clean {operation} JSON",
            )


def _analysis_inputs_snapshot_remote_argv(analysis_root: str) -> list[str]:
    """Build the bounded, read-only remote projection for one canonical input document."""

    script = "\n".join(
        [
            "import base64, hashlib, json, sys",
            "from pathlib import Path",
            "from daylily_ec.analysis_lock import normalize_analysis_root, write_visit",
            "root = normalize_analysis_root(sys.argv[1])",
            "write_visit(root, mode='export', intent='snapshot exact canonical JSON inputs for DYEC relaunch')",
            "config = root / 'daylily-omics-analysis' / 'config'",
            "names = ('controller_analysis_units_inputs.json',)",
            f"limit = {MAX_ANALYSIS_INPUTS_SNAPSHOT_BYTES}",
            "total = 0",
            "files = {}",
            "for name in names:",
            "    path = config / name",
            "    if path.is_symlink() or not path.is_file():",
            "        raise SystemExit('required regular manifest is missing: ' + str(path))",
            "    data = path.read_bytes()",
            "    total += len(data)",
            "    if total > limit:",
            "        raise SystemExit('JSON input snapshot exceeds bounded transfer limit')",
            "    files[name] = {'size_bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest(), 'content_base64': base64.b64encode(data).decode('ascii')}",
            "payload = {'schema_version': 'dyec.analysis_inputs_snapshot.v1', 'analysis_root': str(root), 'source_config_dir': str(config), 'total_size_bytes': total, 'files': files}",
            "print(json.dumps(payload, sort_keys=True))",
        ]
    )
    return ["python3", "-c", script, analysis_root]


def _materialize_analysis_inputs_snapshot(
    payload: dict[str, Any],
    *,
    output_dir: Path,
) -> dict[str, Any]:
    """Validate and atomically materialize a remote exact JSON input snapshot."""

    from daylily_ec.manifest_set import INPUTS_FILENAME, ManifestSetError, load_analysis_inputs

    names = (INPUTS_FILENAME,)
    from daylily_ec.scripts.common import CommandError

    if payload.get("schema_version") != ANALYSIS_INPUTS_SNAPSHOT_SCHEMA:
        raise CommandError("analysis manifest snapshot has an unsupported schema version")
    analysis_root = payload.get("analysis_root")
    source_config_dir = payload.get("source_config_dir")
    file_payloads = payload.get("files")
    total_size = payload.get("total_size_bytes")
    if not isinstance(analysis_root, str) or not analysis_root.startswith("/fsx/"):
        raise CommandError("analysis manifest snapshot did not include a valid analysis root")
    if not isinstance(source_config_dir, str) or not source_config_dir.startswith(
        analysis_root + "/"
    ):
        raise CommandError("analysis manifest snapshot did not include a valid config directory")
    if not isinstance(file_payloads, dict) or set(file_payloads) != set(names):
        raise CommandError("analysis manifest snapshot did not contain exactly the canonical JSON input file")
    if isinstance(total_size, bool) or not isinstance(total_size, int) or total_size < 0:
        raise CommandError("analysis manifest snapshot did not include a valid total byte count")
    if total_size > MAX_ANALYSIS_INPUTS_SNAPSHOT_BYTES:
        raise CommandError("analysis manifest snapshot exceeds the bounded transfer limit")

    decoded: dict[str, bytes] = {}
    expected_hashes: dict[str, str] = {}
    for name in names:
        record = file_payloads[name]
        if not isinstance(record, dict):
            raise CommandError(f"analysis manifest snapshot entry is invalid: {name}")
        encoded = record.get("content_base64")
        expected_size = record.get("size_bytes")
        expected_hash = record.get("sha256")
        if not isinstance(encoded, str):
            raise CommandError(f"analysis manifest snapshot entry has no content: {name}")
        if (
            isinstance(expected_size, bool)
            or not isinstance(expected_size, int)
            or expected_size < 0
        ):
            raise CommandError(f"analysis manifest snapshot entry has an invalid size: {name}")
        if (
            not isinstance(expected_hash, str)
            or re.fullmatch(r"[0-9a-f]{64}", expected_hash) is None
        ):
            raise CommandError(f"analysis manifest snapshot entry has an invalid digest: {name}")
        try:
            content = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise CommandError(
                f"analysis manifest snapshot entry is not valid base64: {name}"
            ) from exc
        if len(content) != expected_size:
            raise CommandError(f"analysis manifest snapshot entry size mismatch: {name}")
        if hashlib.sha256(content).hexdigest() != expected_hash:
            raise CommandError(f"analysis manifest snapshot entry digest mismatch: {name}")
        decoded[name] = content
        expected_hashes[name] = expected_hash
    if sum(len(content) for content in decoded.values()) != total_size:
        raise CommandError("analysis manifest snapshot total size mismatch")

    destination = output_dir.expanduser().resolve()
    if destination.exists():
        raise CommandError(f"refusing to overwrite manifest snapshot destination: {destination}")
    if not destination.parent.is_dir():
        raise CommandError(
            f"manifest snapshot destination parent does not exist: {destination.parent}"
        )
    temporary = destination.with_name(f".{destination.name}.partial-{uuid.uuid4().hex}")
    try:
        temporary.mkdir(mode=0o700)
        for name in names:
            (temporary / name).write_bytes(decoded[name])
        inputs = load_analysis_inputs(temporary / INPUTS_FILENAME)
        if dict(inputs.hashes) != expected_hashes:
            raise CommandError("materialized analysis manifest snapshot hashes do not match source")
        receipt = {
            "schema_version": ANALYSIS_INPUTS_SNAPSHOT_SCHEMA,
            "analysis_root": analysis_root,
            "source_config_dir": source_config_dir,
            "output_dir": str(destination),
            "inputs_json": str(destination / INPUTS_FILENAME),
            "inputs_sha256": expected_hashes[INPUTS_FILENAME],
            "total_size_bytes": total_size,
            "lineage_validated": True,
        }
        (temporary / "dyec_analysis_inputs_snapshot.json").write_text(
            json.dumps(receipt, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        temporary.replace(destination)
        return receipt
    except ManifestSetError as exc:
        raise CommandError(str(exc)) from exc
    finally:
        if temporary.exists():
            shutil.rmtree(temporary, ignore_errors=True)


def _workflow_timeout_observation(exc: Exception, *, session: Optional[str],
                                  run_dir: Optional[str], repo_path: Optional[str],
                                  timeout_seconds: int) -> dict[str, Any]:
    """Expose an unavailable read without inventing a workflow outcome."""
    result = getattr(exc, "result", None)
    return {
        "schema_version": "dyec.workflow_observability.v1",
        "session": session, "run_dir": run_dir, "repo_path": repo_path,
        "state": "UNKNOWN",
        "observation": {
            "available": False, "timed_out": True,
            "observed_at": datetime.now(timezone.utc).isoformat(),
            "timeout_seconds": timeout_seconds,
            "command_id": getattr(exc, "command_id", getattr(result, "command_id", None)),
            "instance_id": getattr(exc, "instance_id", getattr(result, "instance_id", None)),
            "remote_status": getattr(exc, "remote_status", getattr(result, "status", None)),
            "error": str(exc), "workflow_terminal": False,
        },
        "terminal": {
            "controller_exit_code": None, "controller_exit_code_attributed": False,
            "day_run_exit_code": None, "snakemake_exit_code": None,
        },
        "controller": {"attributed": False, "live": None},
        "jobs": {"available": False, "submitted_count": None, "finished_count": None},
        "slurm": {"available": False, "state_counts": None, "states": None},
        "transport": {"complete": False},
        "semantics": {"inspection_exit_code_is_workflow_exit_code": False,
                      "timeout_is_workflow_failure": False},
    }


def workflow_repair_cost_context(
    cluster: str = typer.Option(..., "--cluster"),
    region: str = typer.Option(..., "--region"),
    profile: str = typer.Option(..., "--profile"),
    repo_path: Path = typer.Option(..., "--repo-path", help="Exact existing DayOA checkout on the headnode."),
    attempt_id: str = typer.Option(..., "--attempt-id", help="Latest terminal native attempt; no submitted jobs."),
    expected_context_sha256: str = typer.Option(..., "--expected-context-sha256", help="Exact old cost-context identity hash."),
    cluster_budget_name: str = typer.Option(..., "--cluster-budget-name", help="Unchanged budget, exactly the cluster name."),
    cost_center: str = typer.Option(..., "--cost-center", help="Explicit existing active center; never created or edited."),
    requested_by: str = typer.Option(..., "--requested-by"),
    reason: str = typer.Option(..., "--reason"),
    home_region: str = typer.Option("us-west-2", "--home-region"),
    timeout_seconds: int = typer.Option(180, "--timeout-seconds", min=1),
) -> None:
    """Repair only an inactive capsule's cost artifact, preserving its history.

    An exact old hash, the normal analysis write lock and terminal/no-submission
    evidence are mandatory. Existing proofs are unchanged and cannot authorize
    continuation after the cost fingerprint changes: perform a fresh normal dry.
    """
    try:
        from daylily_ec.aws.cost_centers import get_cost_center, cost_center_is_expired
        from daylily_ec.cost_context import resolve_cost_context
        from daylily_ec.workflow_continuation import checked_sha, checked_uuid
        from daylily_ec.workflow_cost_repair import build_remote_script, parse_remote_result
        checked_sha(expected_context_sha256)
        checked_uuid(attempt_id)
        resolve_cost_context(cluster=cluster, cluster_budget_name=cluster_budget_name,
                             cost_center=cost_center)
        if not repo_path.is_absolute() or ".." in repo_path.parts or repo_path.name != "daylily-omics-analysis":
            raise ValueError("--repo-path must be an exact absolute DayOA checkout")
        _, client = _cost_center_context(profile, home_region)
        center = get_cost_center(client, cost_center)
        if center.status != "active" or cost_center_is_expired(center):
            raise ValueError("Explicit existing cost center is not active")
        request = {"repo_path": str(repo_path), "cluster": cluster,
            "cluster_budget_name": cluster_budget_name, "cost_center": cost_center,
            "attempt_id": attempt_id, "expected_context_sha256": expected_context_sha256,
            "requested_by": requested_by, "reason": reason,
            "existing_center": center.to_dict(), "producer": versioning.get_configurator_identity()}
        payload = _run_headnode_semantic_script(profile=profile, region=region, cluster=cluster,
            script=lambda user: build_remote_script(request, remote_user=user),
            parser=parse_remote_result, timeout=timeout_seconds,
            comment="DYEC exact inactive capsule cost-context repair")
        _emit_headnode_payload(payload)
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def workflow_reconcile_failed_attempt(
    analysis_root: Path = typer.Option(..., "--analysis-root", help="Exact existing analysis root on this headnode."),
    attempt_id: str = typer.Option(..., "--attempt-id", help="Exact stale native live attempt UUID."),
    reason: str = typer.Option(..., "--reason", help="Reported failure and reason for abandonment; never success."),
    evidence_reference: List[str] = typer.Option(..., "--evidence-reference", help="Retained failure evidence reference; repeatable, recorded as reported evidence."),
    request: bool = typer.Option(False, "--request/--no-request", help="Read-only proposal and token; no lock or receipt changes."),
    confirm_token: Optional[str] = typer.Option(None, "--confirm-token", help="Token from the exact prior proposal."),
    approved_by: Optional[str] = typer.Option(None, "--approved-by", help="Explicit human approver; required to apply."),
) -> None:
    """Explicitly reconcile one quiescent failed attempt without rewriting status.

    Run on the headnode, including through dyec headnode run. This operation
    never stops work, takes over a foreign lock, infers unknown exit codes,
    or makes an existing ineligible proof eligible.
    """
    try:
        from daylily_ec.workflow_reconciliation import reconcile
        payload = reconcile(analysis_root / "daylily-omics-analysis", attempt_id,
            reason=reason, references=evidence_reference, request=request,
            confirm_token=confirm_token, approved_by=approved_by)
        _emit_analysis_payload(payload, text=json.dumps(payload, sort_keys=True))
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def workflow_reconcile_launch(
    profile: str = typer.Option(..., "--profile"),
    region: str = typer.Option(..., "--region"),
    cluster: str = typer.Option(..., "--cluster"),
    account_id: str = typer.Option(..., "--account-id"),
    instance_id: str = typer.Option(..., "--instance-id"),
    analysis_root: str = typer.Option(..., "--analysis-root"),
    session: str = typer.Option(..., "--session"),
    launch_window_start: str = typer.Option(..., "--launch-window-start"),
    dispatcher_stopped_at: str = typer.Option(..., "--dispatcher-stopped-at"),
    dispatcher_stopped: bool = typer.Option(False, "--dispatcher-stopped"),
    timeout_seconds: int = typer.Option(180, "--timeout-seconds", min=1, max=600),
) -> None:
    """Prove whether an interrupted launch may be abandoned; never replay it."""
    from daylily_ec.workflow_launch_reconciliation import reconcile_launch
    _warn_if_dayec_env_inactive()
    try:
        _emit_headnode_payload(reconcile_launch(
            profile=profile, region=region, cluster=cluster, account_id=account_id,
            instance_id=instance_id, analysis_root=analysis_root, session=session,
            launch_window_start=launch_window_start, dispatcher_stopped_at=dispatcher_stopped_at,
            dispatcher_stopped=dispatcher_stopped, timeout_seconds=timeout_seconds))
    except Exception as exc:
        _exit_headnode_error(exc)


def workflow_status(
    profile: Optional[str] = typer.Option(None, "--profile", help="AWS CLI profile."),
    region: Optional[str] = typer.Option(None, "--region", help="AWS region."),
    cluster: Optional[str] = typer.Option(None, "--cluster", "--cluster-name"),
    session: Optional[str] = typer.Option(
        None,
        "--session",
        "--session-name",
        help="Tmux session/run name.",
    ),
    run_dir: Optional[str] = typer.Option(None, "--run-dir", help="Explicit run directory."),
    repo_path: Optional[str] = typer.Option(
        None,
        "--repo-path",
        help="Exact DayOA checkout for a manual/recovery controller.",
    ),
    controller_pid: Optional[int] = typer.Option(
        None,
        "--controller-pid",
        help="Exact live or terminal manual/recovery controller PID.",
    ),
    snakemake_log: Optional[str] = typer.Option(
        None,
        "--snakemake-log",
        help="Exact manual/recovery .snakemake log when FD correlation is unavailable.",
    ),
    remote_user: str = typer.Option(
        "auto",
        "--remote-user",
        help="Remote login user for default run-dir resolution: auto, ubuntu, or ec2-user.",
    ),
    timeout_seconds: int = typer.Option(
        300, "--timeout-seconds", min=1,
        envvar="DYEC_WORKFLOW_STATUS_TIMEOUT_SECONDS",
        help="Seconds to await each remote status observation (default: 300). A timeout reports UNKNOWN, not a terminal workflow failure.",
    ),
    receipt_wait_seconds: int = typer.Option(
        90,
        "--receipt-wait-seconds",
        min=0,
        max=300,
        help=(
            "Bounded wait for a just-launched controller to create its clone-resident v2 status; "
            "0 preserves immediate failure for a missing receipt."
        ),
    ),
    rule: Optional[str] = typer.Option(
        None,
        "--rule",
        help="Summarize exact submitted, finished, and active jobs/AUs for one rule.",
    ),
) -> None:
    """Report exact workflow state; rc0 means the query succeeded, not the analysis.

    Workflow outcome and controller/DayOA/Snakemake exits are separate fields.
    Attributable native failure or audited operator reconciliation exposes FAILED
    while preserving historical status records and unavailable exit codes.
    """

    from daylily_ec.aws.ssm import SsmCommandFailedError, SsmError
    from daylily_ec.scripts.common import CommandError

    _warn_if_dayec_env_inactive()
    receipt_deadline = time.monotonic() + receipt_wait_seconds
    while True:
        try:
            payload = _collect_workflow_observability(
                profile=profile,
                region=region,
                cluster=cluster,
                session=session,
                run_dir=run_dir,
                repo_path=repo_path,
                controller_pid=controller_pid,
                snakemake_log=snakemake_log,
                remote_user=remote_user,
                rule_name=rule,
                timeout_seconds=timeout_seconds,
            )
            break
        except SsmCommandFailedError as exc:
            if exc.result.status == "TimedOut":
                payload = _workflow_timeout_observation(
                    exc, session=session, run_dir=run_dir, repo_path=repo_path,
                    timeout_seconds=timeout_seconds,
                )
                break
            stderr = str(getattr(exc.result, "stderr", ""))
            receipt_missing = (
                "clone-resident status v2 is missing" in stderr
                or "controller target receipt is missing" in stderr
            )
            if receipt_missing and time.monotonic() < receipt_deadline:
                time.sleep(min(2.0, max(0.0, receipt_deadline - time.monotonic())))
                continue
            _exit_workflow_ssm_failure(exc)
        except TimeoutError as exc:
            payload = _workflow_timeout_observation(
                exc, session=session, run_dir=run_dir, repo_path=repo_path,
                timeout_seconds=timeout_seconds,
            )
            break
        except (CommandError, SsmError, json.JSONDecodeError) as exc:
            _exit_headnode_error(exc)

    if _json_mode():
        output.emit_json(payload)
        return
    from daylily_ec.workflow_postrun import readable_summary
    for line in readable_summary(payload):
        typer.echo(line)
    typer.echo(json.dumps(payload, indent=2, sort_keys=False))


def workflow_logs(
    profile: Optional[str] = typer.Option(None, "--profile", help="AWS CLI profile."),
    region: Optional[str] = typer.Option(None, "--region", help="AWS region."),
    cluster: Optional[str] = typer.Option(None, "--cluster", "--cluster-name"),
    session: Optional[str] = typer.Option(
        None,
        "--session",
        "--session-name",
        help="Tmux session/run name.",
    ),
    run_dir: Optional[str] = typer.Option(None, "--run-dir", help="Explicit run directory."),
    repo_path: Optional[str] = typer.Option(
        None,
        "--repo-path",
        help="Exact DayOA checkout for a manual/recovery controller.",
    ),
    controller_pid: Optional[int] = typer.Option(
        None,
        "--controller-pid",
        help="Exact live or terminal manual/recovery controller PID.",
    ),
    snakemake_log: Optional[str] = typer.Option(
        None,
        "--snakemake-log",
        help="Exact manual/recovery .snakemake log when FD correlation is unavailable.",
    ),
    remote_user: str = typer.Option(
        "auto",
        "--remote-user",
        help="Remote login user for default run-dir resolution: auto, ubuntu, or ec2-user.",
    ),
    lines: int = typer.Option(200, "--lines", min=1, help="Number of log lines to print."),
    stream: str = typer.Option(
        "tmux",
        "--stream",
        help="Log stream: tmux, controller, or snakemake.",
    ),
    match: Optional[str] = typer.Option(
        None,
        "--match",
        help="Search the exact attributed Snakemake log for one literal line fragment.",
    ),
    before_lines: int = typer.Option(
        40,
        "--before-lines",
        min=0,
        help="Context lines before each literal match.",
    ),
    after_lines: int = typer.Option(
        80,
        "--after-lines",
        min=0,
        help="Context lines after each literal match.",
    ),
    max_matches: int = typer.Option(
        1,
        "--max-matches",
        min=1,
        help="Maximum literal matches to return.",
    ),
) -> None:
    """Tail or search a workflow tmux, controller, or exact Snakemake log."""

    from daylily_ec.aws.ssm import SsmCommandFailedError, SsmError
    from daylily_ec.scripts.common import CommandError

    _warn_if_dayec_env_inactive()
    normalized_stream = stream.strip().lower()
    try:
        if match is not None and normalized_stream != "snakemake":
            raise CommandError("--match applies only to --stream snakemake.")
        if match is None and (before_lines != 40 or after_lines != 80 or max_matches != 1):
            raise CommandError("--before-lines, --after-lines, and --max-matches require --match.")
        if normalized_stream in {"tmux", "controller"} and any(
            value is not None for value in (repo_path, controller_pid, snakemake_log)
        ):
            raise CommandError(
                "--repo-path, --controller-pid, and --snakemake-log apply only to "
                "--stream snakemake."
            )
        if normalized_stream == "tmux":
            result = _read_workflow_file(
                profile=profile,
                region=region,
                cluster=cluster,
                session=session,
                run_dir=run_dir,
                filename="tmux.log",
                remote_user=remote_user,
                tail_lines=lines,
            )
        elif normalized_stream == "controller":
            result = _read_workflow_controller_log(
                profile=profile,
                region=region,
                cluster=cluster,
                session=session,
                run_dir=run_dir,
                remote_user=remote_user,
                tail_lines=lines,
            )
        elif normalized_stream == "snakemake":
            payload = _collect_workflow_observability(
                profile=profile,
                region=region,
                cluster=cluster,
                session=session,
                run_dir=run_dir,
                repo_path=repo_path,
                controller_pid=controller_pid,
                snakemake_log=snakemake_log,
                remote_user=remote_user,
                tail_lines=None if match is not None else lines,
                match_text=match,
                before_lines=before_lines,
                after_lines=after_lines,
                max_matches=max_matches,
            )
            log = payload.get("snakemake_log")
            attributed_repo = payload.get("repo_path")
            if not isinstance(log, dict) or not isinstance(attributed_repo, str):
                raise CommandError("Workflow status did not contain exact Snakemake attribution.")
            attributed_log = log.get("path")
            if not isinstance(attributed_log, str) or not attributed_log:
                problem = str(log.get("problem") or "exact attribution is unavailable")
                raise CommandError(f"Cannot read Snakemake log: {problem}.")
            from daylily_ec.workflow_observability import (
                decode_snakemake_match_context,
                decode_snakemake_tail,
            )

            if match is not None:
                match_payload = log.get("match_context")
                if not isinstance(match_payload, dict) or match_payload.get("match_count") == 0:
                    raise CommandError(
                        "The exact attributed Snakemake log contains no requested literal match."
                    )
                context = decode_snakemake_match_context(match_payload)
                if context:
                    typer.echo(context, nl=False)
            else:
                tail = decode_snakemake_tail(log.get("tail"))
                if tail:
                    typer.echo(tail, nl=False)
            return
        else:
            raise typer.BadParameter(
                "--stream must be exactly 'tmux', 'controller', or 'snakemake'"
            )
    except SsmCommandFailedError as exc:
        _exit_workflow_ssm_failure(exc)
    except (CommandError, SsmError, TimeoutError, RuntimeError) as exc:
        _exit_headnode_error(exc)
    if result.stdout:
        typer.echo(result.stdout.rstrip())
    if result.stderr:
        typer.echo(result.stderr.rstrip(), err=True)


def _normalize_benchmark_genome_build(genome_build: str) -> str:
    resolved = str(genome_build or "").strip()
    if resolved not in BENCHMARK_GENOME_BUILDS:
        raise typer.BadParameter(
            "--genome-build must be one of: " + ", ".join(sorted(BENCHMARK_GENOME_BUILDS))
        )
    return resolved


def _normalize_benchmark_analysis_root(analysis_root: str) -> str:
    raw = str(analysis_root or "").strip().rstrip("/")
    if not raw:
        raise typer.BadParameter("--analysis-root is required")
    if "\x00" in raw or "\n" in raw or "\r" in raw:
        raise typer.BadParameter("--analysis-root must be a single POSIX path")
    path = PurePosixPath(raw)
    if not path.is_absolute():
        raise typer.BadParameter("--analysis-root must be an absolute headnode path")
    if any(part in {".", ".."} for part in path.parts):
        raise typer.BadParameter("--analysis-root must not contain . or .. path segments")
    if path.parts[:3] != ("/", "fsx", "analysis_results"):
        raise typer.BadParameter(
            "--analysis-root must be under /fsx/analysis_results/<owner>/<analysis_id>"
        )
    if path.name == "daylily-omics-analysis":
        raise typer.BadParameter(
            "--analysis-root must be the parent analysis directory, not the DayOA clone. "
            "Use /fsx/analysis_results/<owner>/<analysis_id>."
        )
    if len(path.parts) != 5:
        raise typer.BadParameter(
            "--analysis-root must be /fsx/analysis_results/<owner>/<analysis_id>"
        )
    return path.as_posix()


def _normalize_benchmark_idempotency_key(value: str) -> str:
    resolved = str(value or "").strip()
    if not _IDEMPOTENCY_KEY_RE.fullmatch(resolved):
        raise typer.BadParameter(
            "--idempotency-key must be 8-128 characters using letters, numbers, '.', '_', ':', or '-'"
        )
    return resolved


def _build_workflow_collect_benchmarks_script(
    *,
    analysis_root: str,
    genome_build: str,
    cluster: str,
    human_requestor: str,
    idempotency_key: str,
    input_digest: str,
    target: str,
    remote_user: str,
    max_bytes: int,
    max_rows: int,
) -> str:
    return f"""
set -euo pipefail
if [[ "$(id -un)" != {shlex.quote(remote_user)} ]]; then
  echo "DYEC benchmark collection must run as {remote_user}; got $(id -un)." >&2
  exit 64
fi

ANALYSIS_ROOT={shlex.quote(analysis_root)}
GENOME_BUILD={shlex.quote(genome_build)}
DYEC_CLUSTER_NAME={shlex.quote(cluster)}
export DAYOA_HUMAN_REQUESTOR={shlex.quote(human_requestor)}
export DAYLILY_BENCHMARK_IDEMPOTENCY_KEY={shlex.quote(idempotency_key)}
export DAYLILY_BENCHMARK_INPUT_DIGEST={shlex.quote(input_digest)}
export DAYLILY_BENCHMARK_TARGET={shlex.quote(target)}
export DAYLILY_BENCHMARK_MAX_BYTES={max_bytes}
export DAYLILY_BENCHMARK_MAX_ROWS={max_rows}
agent_stamp="$(date -u +%Y%m%dT%H%M%SZ)"
export DAYOA_AGENT_ID="dyec-benchmark-${{GENOME_BUILD}}-${{agent_stamp}}-$$"
export DAYOA_AGENT_KIND="dyec-cli"
export DAYOA_TMUX_SESSION=""
export DAYOA_LEDGER_PATH=""
export DYEC_CLUSTER="$DYEC_CLUSTER_NAME"

DAYOA_ROOT="${{ANALYSIS_ROOT}}/daylily-omics-analysis"
COLLECTOR="bin/util/benchmarks/collect_day_benchmark_data.sh"
REPORT_DIR="${{DAYOA_ROOT}}/results/day/${{GENOME_BUILD}}/reports/benchmark_snapshots/${{DAYLILY_BENCHMARK_IDEMPOTENCY_KEY}}"
SUMMARY_TSV="${{REPORT_DIR}}/benchmarks_summary.tsv"
COLLECTION_RECEIPT="${{REPORT_DIR}}/benchmarks_collection_receipt.json"

dyec analysis visit --analysis-root "$ANALYSIS_ROOT" --mode read \\
  --intent "inspect benchmark snapshot replay receipt" >/dev/null

if [[ -f "$COLLECTION_RECEIPT" ]]; then
  replay_payload="$(python3 - "$COLLECTION_RECEIPT" "$SUMMARY_TSV" "$DAYLILY_BENCHMARK_IDEMPOTENCY_KEY" <<'PY'
import hashlib
import json
import os
import pathlib
import sys

receipt_path = pathlib.Path(sys.argv[1])
summary_path = pathlib.Path(sys.argv[2])
requested_key = sys.argv[3]
payload = json.loads(receipt_path.read_text(encoding="utf-8"))
if payload.get("idempotency_key") == requested_key:
    if payload.get("input_digest") != os.environ["DAYLILY_BENCHMARK_INPUT_DIGEST"]:
        raise SystemExit("existing benchmark idempotency receipt input digest mismatch")
    if payload.get("target") != os.environ["DAYLILY_BENCHMARK_TARGET"]:
        raise SystemExit("existing benchmark idempotency receipt target mismatch")
    content = summary_path.read_bytes()
    if payload.get("summary_sha256") != hashlib.sha256(content).hexdigest():
        raise SystemExit("existing benchmark idempotency receipt digest mismatch")
    if payload.get("bytes") != len(content):
        raise SystemExit("existing benchmark idempotency receipt size mismatch")
    print("__DAYLILY_BENCHMARK_COLLECTION__=" + json.dumps(payload, sort_keys=True))
PY
)"
  if [[ -n "$replay_payload" ]]; then
    printf '%s\n' "$replay_payload"
    exit 0
  fi
fi

case "$GENOME_BUILD" in
  hg38|hg38_broad|b37) ;;
  *)
    echo "Unsupported genome build: $GENOME_BUILD. Expected hg38, hg38_broad, or b37." >&2
    exit 64
    ;;
esac
if [[ "$ANALYSIS_ROOT" != /fsx/analysis_results/* ]]; then
  echo "Analysis root must be under /fsx/analysis_results: $ANALYSIS_ROOT" >&2
  exit 64
fi
if [[ ! -d "$ANALYSIS_ROOT" ]]; then
  echo "Analysis root does not exist on the headnode: $ANALYSIS_ROOT" >&2
  exit 66
fi
if [[ ! -d "$DAYOA_ROOT" ]]; then
  echo "DayOA clone does not exist: $DAYOA_ROOT" >&2
  exit 66
fi
if [[ ! -f "$DAYOA_ROOT/dyoainit" ]]; then
  echo "DayOA initializer missing: $DAYOA_ROOT/dyoainit" >&2
  exit 66
fi
if [[ ! -f "$DAYOA_ROOT/$COLLECTOR" ]]; then
  echo "DayOA benchmark collector missing: $DAYOA_ROOT/$COLLECTOR" >&2
  exit 66
fi
if ! command -v dyec >/dev/null 2>&1; then
  echo "dyec CLI is required on the headnode for analysis lock auditing. Run dyec headnode configure, then retry." >&2
  exit 66
fi

lock_acquired=0
release_lock() {{
  local rc="$1"
  if [[ "$lock_acquired" == "1" ]]; then
    if ! dyec analysis lock release \\
      --analysis-root "$ANALYSIS_ROOT" \\
      --human-requestor "$DAYOA_HUMAN_REQUESTOR" \\
      --note "benchmark collector finished rc=${{rc}}" >/dev/null; then
      echo "Warning: failed to release DYEC analysis lock for $ANALYSIS_ROOT" >&2
    fi
  fi
}}
trap 'rc=$?; release_lock "$rc"; exit "$rc"' EXIT

dyec analysis lock acquire \\
  --analysis-root "$ANALYSIS_ROOT" \\
  --operation write \\
  --intent "collect DayOA benchmark summary for $GENOME_BUILD" \\
  --human-requestor "$DAYOA_HUMAN_REQUESTOR" \\
  --command-summary "bash $COLLECTOR $GENOME_BUILD --snapshot-dir $REPORT_DIR" \\
  --operation-scope "benchmark-collection:$GENOME_BUILD" >/dev/null
lock_acquired=1

cd "$DAYOA_ROOT"
# The collector is a standalone report tool. Activating a workflow profile here
# would unnecessarily rewrite runtime configuration in the pinned capsule.
if ! grep -q -- '--snapshot-dir' "$COLLECTOR"; then
  echo "This DayOA pin lacks benchmark snapshots; DayOA 17.0.60 or newer is required. Preserve this capsule and its workflow-owned report." >&2
  exit 64
fi
mkdir -p -- "$(dirname "$REPORT_DIR")"
bash "$COLLECTOR" "$GENOME_BUILD" --snapshot-dir "$REPORT_DIR"

if [[ ! -s "$SUMMARY_TSV" ]]; then
  echo "Benchmark summary was not created or is empty: $SUMMARY_TSV" >&2
  exit 1
fi

export DAYLILY_BENCHMARK_ANALYSIS_ROOT="$ANALYSIS_ROOT"
export DAYLILY_BENCHMARK_DAYOA_ROOT="$DAYOA_ROOT"
export DAYLILY_BENCHMARK_GENOME_BUILD="$GENOME_BUILD"
export DAYLILY_BENCHMARK_REPORT_DIR="$REPORT_DIR"
export DAYLILY_BENCHMARK_SUMMARY_TSV="$SUMMARY_TSV"
export DAYLILY_BENCHMARK_ROW_COUNT="$(wc -l < "$SUMMARY_TSV" | tr -d ' ')"
export DAYLILY_BENCHMARK_BYTES="$(wc -c < "$SUMMARY_TSV" | tr -d ' ')"
if (( DAYLILY_BENCHMARK_BYTES > DAYLILY_BENCHMARK_MAX_BYTES )); then
  echo "Benchmark summary exceeds the requested byte limit." >&2
  exit 65
fi
if (( DAYLILY_BENCHMARK_ROW_COUNT > DAYLILY_BENCHMARK_MAX_ROWS )); then
  echo "Benchmark summary exceeds the requested row limit." >&2
  exit 65
fi
export DAYLILY_BENCHMARK_SHA256="$(sha256sum "$SUMMARY_TSV" | awk '{{print $1}}')"
export DAYLILY_BENCHMARK_RECEIPT="$COLLECTION_RECEIPT"
export DAYLILY_BENCHMARK_CLUSTER="$DYEC_CLUSTER_NAME"
python3 - <<'PY'
import datetime
import json
import os

payload = {{
    "schema_version": "dyec.workflow.collect_benchmarks.v1",
    "ok": True,
    "status": "complete",
    "collected_at": datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
    "cluster": os.environ["DAYLILY_BENCHMARK_CLUSTER"],
    "requestor": os.environ["DAYOA_HUMAN_REQUESTOR"],
    "analysis_root": os.environ["DAYLILY_BENCHMARK_ANALYSIS_ROOT"],
    "dayoa_root": os.environ["DAYLILY_BENCHMARK_DAYOA_ROOT"],
    "genome_build": os.environ["DAYLILY_BENCHMARK_GENOME_BUILD"],
    "report_dir": os.environ["DAYLILY_BENCHMARK_REPORT_DIR"],
    "summary_tsv": os.environ["DAYLILY_BENCHMARK_SUMMARY_TSV"],
    "row_count": int(os.environ["DAYLILY_BENCHMARK_ROW_COUNT"] or "0"),
    "bytes": int(os.environ["DAYLILY_BENCHMARK_BYTES"] or "0"),
    "summary_sha256": os.environ["DAYLILY_BENCHMARK_SHA256"],
    "idempotency_key": os.environ["DAYLILY_BENCHMARK_IDEMPOTENCY_KEY"],
    "input_digest": os.environ["DAYLILY_BENCHMARK_INPUT_DIGEST"],
    "target": os.environ["DAYLILY_BENCHMARK_TARGET"],
    "max_bytes": int(os.environ["DAYLILY_BENCHMARK_MAX_BYTES"]),
    "max_rows": int(os.environ["DAYLILY_BENCHMARK_MAX_ROWS"]),
    "receipt_path": os.environ["DAYLILY_BENCHMARK_RECEIPT"],
}}
receipt_path = payload["receipt_path"]
temporary_path = receipt_path + ".tmp"
with open(temporary_path, "w", encoding="utf-8") as handle:
    json.dump(payload, handle, sort_keys=True)
    handle.write("\\n")
    handle.flush()
    os.fsync(handle.fileno())
os.chmod(temporary_path, 0o600)
os.replace(temporary_path, receipt_path)
print("__DAYLILY_BENCHMARK_COLLECTION__=" + json.dumps(payload, sort_keys=True))
PY
"""


def _parse_benchmark_collection_payload(stdout: str) -> dict[str, Any]:
    from daylily_ec.scripts.common import CommandError

    marker = "__DAYLILY_BENCHMARK_COLLECTION__="
    for line in stdout.splitlines():
        if line.startswith(marker):
            payload = json.loads(line.split("=", 1)[1])
            if not isinstance(payload, dict):
                raise CommandError("Benchmark collection payload contained non-object JSON.")
            return payload
    raise CommandError("Benchmark collection output did not include a payload marker.")


def workflow_collect_benchmarks(
    profile: Optional[str] = typer.Option(None, "--profile", help="AWS CLI profile."),
    region: Optional[str] = typer.Option(None, "--region", help="AWS region."),
    cluster: Optional[str] = typer.Option(None, "--cluster", "--cluster-name"),
    analysis_root: str = typer.Option(
        ...,
        "--analysis-root",
        help="/fsx/analysis_results/<owner>/<analysis_id> directory containing daylily-omics-analysis.",
    ),
    genome_build: str = typer.Option(
        ...,
        "--genome-build",
        "--build",
        help="DayOA genome build: hg38, hg38_broad, or b37.",
    ),
    human_requestor: str = typer.Option(
        ...,
        "--human-requestor",
        "--human",
        help="Explicit human requestor recorded in the receipt and analysis-root lock.",
    ),
    idempotency_key: str = typer.Option(
        ...,
        "--idempotency-key",
        help="Explicit stable request idempotency key for this exact collection request.",
    ),
    max_bytes: int = typer.Option(
        MAX_COLLECTED_BENCHMARK_BYTES,
        "--max-bytes",
        help="Maximum complete benchmark summary bytes, at most 4194304.",
    ),
    max_rows: int = typer.Option(
        MAX_COLLECTED_BENCHMARK_ROWS,
        "--max-rows",
        help="Maximum complete benchmark summary rows, at most 10000.",
    ),
    timeout: int = typer.Option(
        1800,
        "--timeout",
        help="Maximum seconds for the remote benchmark collection command.",
    ),
    remote_user: str = typer.Option(
        "auto",
        "--remote-user",
        help="Remote login user for benchmark collection: auto, ubuntu, or ec2-user.",
    ),
) -> None:
    """Collect a separate benchmark snapshot without altering workflow-owned reports."""

    from daylily_ec.aws.ssm import (
        SsmCommandFailedError,
        SsmError,
        run_shell,
        wait_for_ssm_online,
    )
    from daylily_ec.scripts.common import CommandError

    _warn_if_dayec_env_inactive()
    try:
        resolved_build = _normalize_benchmark_genome_build(genome_build)
        resolved_analysis_root = _normalize_benchmark_analysis_root(analysis_root)
        resolved_human = str(human_requestor or "").strip()
        if not resolved_human or any(character in resolved_human for character in "\r\n\x00"):
            raise typer.BadParameter("--human-requestor must be explicit single-line text")
        resolved_idempotency_key = _normalize_benchmark_idempotency_key(idempotency_key)
        if isinstance(max_bytes, bool) or not 1 <= max_bytes <= MAX_COLLECTED_BENCHMARK_BYTES:
            raise typer.BadParameter("--max-bytes must be between 1 and 4194304")
        if isinstance(max_rows, bool) or not 1 <= max_rows <= MAX_COLLECTED_BENCHMARK_ROWS:
            raise typer.BadParameter("--max-rows must be between 1 and 10000")
        from daylily_ec.aws.ssm import resolve_remote_user

        resolved_profile, resolved_region, resolved_cluster, target = _resolve_headnode_cli_target(
            profile=profile,
            region=region,
            cluster=cluster,
        )
        wait_for_ssm_online(
            target.instance_id,
            resolved_region,
            profile=resolved_profile,
            timeout=120,
        )
        resolved_remote_user = resolve_remote_user(
            target.instance_id,
            resolved_region,
            profile=resolved_profile,
            as_user=remote_user,
        )
        benchmark_target = (
            f"results/day/{resolved_build}/reports/benchmark_snapshots/"
            f"{resolved_idempotency_key}/benchmarks_summary.tsv"
        )
        benchmark_input = {
            "schema_version": WORKFLOW_BENCHMARK_RECEIPT_SCHEMA,
            "profile": resolved_profile,
            "region": resolved_region,
            "cluster": resolved_cluster,
            "analysis_root": resolved_analysis_root,
            "target": benchmark_target,
            "genome_build": resolved_build,
            "requestor": resolved_human,
            "max_bytes": max_bytes,
            "max_rows": max_rows,
            "remote_user": resolved_remote_user,
        }
        benchmark_input_digest = hashlib.sha256(
            json.dumps(benchmark_input, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        script = _build_workflow_collect_benchmarks_script(
            analysis_root=resolved_analysis_root,
            genome_build=resolved_build,
            cluster=resolved_cluster,
            human_requestor=resolved_human,
            idempotency_key=resolved_idempotency_key,
            input_digest=benchmark_input_digest,
            target=benchmark_target,
            remote_user=resolved_remote_user,
            max_bytes=max_bytes,
            max_rows=max_rows,
        )
        result = run_shell(
            target.instance_id,
            resolved_region,
            script,
            profile=resolved_profile,
            as_user=resolved_remote_user,
            timeout=timeout,
            comment=f"Collect DayOA benchmarks for {resolved_analysis_root}",
        )
        collected = _parse_benchmark_collection_payload(result.stdout)
        summary_sha256 = str(collected.get("summary_sha256") or "")
        if not re.fullmatch(r"[0-9a-f]{64}", summary_sha256):
            raise CommandError("Benchmark collection receipt has no valid summary SHA-256.")
        if collected.get("idempotency_key") != resolved_idempotency_key:
            raise CommandError("Benchmark collection receipt idempotency key does not match.")
        if not isinstance(collected.get("bytes"), int) or int(collected["bytes"]) < 1:
            raise CommandError("Benchmark collection receipt has an invalid output size.")
        if int(collected["bytes"]) > max_bytes:
            raise CommandError("Benchmark collection receipt exceeds the requested byte limit.")
        row_count = collected.get("row_count")
        if isinstance(row_count, bool) or not isinstance(row_count, int) or not 1 <= row_count <= max_rows:
            raise CommandError("Benchmark collection receipt has an invalid row count.")
        if collected.get("schema_version") != WORKFLOW_BENCHMARK_RECEIPT_SCHEMA:
            raise CommandError("Benchmark collection receipt schema does not match.")
        if (
            collected.get("requestor") != resolved_human
            or collected.get("cluster") != resolved_cluster
            or collected.get("analysis_root") != resolved_analysis_root
            or collected.get("genome_build") != resolved_build
            or collected.get("target") != benchmark_target
            or collected.get("input_digest") != benchmark_input_digest
        ):
            raise CommandError("Benchmark collection receipt identity does not match.")
        payload = {
            "schema_version": WORKFLOW_BENCHMARK_RECEIPT_SCHEMA,
            "ok": True,
            "status": "complete",
            "profile": resolved_profile,
            "region": resolved_region,
            "cluster": resolved_cluster,
            "instance_id": target.instance_id,
            "ssm_command_id": result.command_id,
            "requestor": resolved_human,
            "idempotency_key": resolved_idempotency_key,
            "analysis_root": resolved_analysis_root,
            "target": benchmark_target,
            "input_digest": benchmark_input_digest,
            "output": collected,
        }
        payload["receipt_sha256"] = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
    except SsmCommandFailedError as exc:
        if exc.result.stdout.strip():
            typer.echo(exc.result.stdout.rstrip())
        if exc.result.stderr.strip():
            typer.echo(exc.result.stderr.rstrip(), err=True)
        _exit_headnode_error(exc)
    except (CommandError, SsmError, TimeoutError, json.JSONDecodeError, typer.BadParameter) as exc:
        _exit_versioned_contract_error(
            schema_version=WORKFLOW_BENCHMARK_RECEIPT_SCHEMA,
            error_code="benchmark_collection_failed",
            message=str(exc),
        )

    if result.stderr:
        typer.echo(result.stderr.rstrip(), err=True)
    if _json_mode():
        output.emit_json(payload)
        return
    output.success("Benchmark summary collected.")
    collected_output = payload["output"]
    output.print_text(f"Analysis root: {collected_output['analysis_root']}")
    output.print_text(f"DayOA root:    {collected_output['dayoa_root']}")
    output.print_text(f"Genome build:  {collected_output['genome_build']}")
    output.print_text(f"Summary TSV:   {collected_output['summary_tsv']}")
    output.print_text(f"Rows:          {collected_output['row_count']}")


def workflow_benchmark_report(
    analysis_root: str = typer.Option(
        ...,
        "--analysis-root",
        help="Exact /fsx/analysis_results/<owner>/<analysis> root.",
    ),
    genome_build: str = typer.Option(
        ...,
        "--genome-build",
        help="Exact benchmark genome build: b37, hg38, or hg38_broad.",
    ),
    max_bytes: int = typer.Option(
        4 * 1024 * 1024,
        "--max-bytes",
        help="Maximum canonical benchmark TSV size to parse.",
    ),
    max_rows: int = typer.Option(
        10000,
        "--max-rows",
        help="Maximum canonical benchmark TSV rows to return.",
    ),
    profile: Optional[str] = typer.Option(None, "--profile", help="AWS CLI profile."),
    region: Optional[str] = typer.Option(None, "--region", help="AWS region."),
    cluster: Optional[str] = typer.Option(None, "--cluster", "--cluster-name"),
    timeout: int = typer.Option(300, "--timeout", help="SSM command timeout in seconds."),
) -> None:
    """Parse one existing canonical DayOA benchmark summary without modifying it."""

    from daylily_ec.headnode_observability import (
        build_benchmark_report_script,
        parse_benchmark_report_output,
    )

    _warn_if_dayec_env_inactive()
    try:
        payload = _run_headnode_semantic_script(
            profile=profile,
            region=region,
            cluster=cluster,
            script=build_benchmark_report_script(
                analysis_root,
                genome_build,
                max_bytes=max_bytes,
                max_rows=max_rows,
            ),
            parser=parse_benchmark_report_output,
            comment=f"DYEC benchmark report for {analysis_root}",
            timeout=timeout,
        )
        _emit_headnode_payload(payload)
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def _parse_workflow_stop_payload(stdout: str) -> dict[str, Any]:
    from daylily_ec.scripts.common import CommandError

    marker = "__DAYLILY_WORKFLOW_STOP__="
    for line in stdout.splitlines():
        if line.startswith(marker):
            payload = json.loads(line.split("=", 1)[1])
            if not isinstance(payload, dict):
                raise CommandError("Workflow stop payload contained non-object JSON.")
            return payload
    raise CommandError("Workflow stop output did not include a stop payload marker.")


def workflow_stop(
    profile: Optional[str] = typer.Option(None, "--profile", help="AWS CLI profile."),
    region: Optional[str] = typer.Option(None, "--region", help="AWS region."),
    cluster: Optional[str] = typer.Option(None, "--cluster", "--cluster-name"),
    session: Optional[str] = typer.Option(None, "--session", help="Tmux session/run name."),
    run_dir: Optional[str] = typer.Option(None, "--run-dir", help="Explicit run directory."),
    remote_user: str = typer.Option(
        "auto",
        "--remote-user",
        help="Remote login user for default run-dir resolution: auto, ubuntu, or ec2-user.",
    ),
    cancel_slurm_jobs: bool = typer.Option(
        False,
        "--cancel-slurm-jobs",
        help="Also cancel initially selected Slurm jobs still active after the controller stop.",
    ),
    job_name_pattern: Optional[str] = typer.Option(
        None,
        "--job-name-pattern",
        help="Python regex used to select Slurm job names when --cancel-slurm-jobs is set.",
    ),
    timeout: int = typer.Option(
        120,
        "--timeout",
        help="Maximum seconds for the remote stop command.",
    ),
    force_kill_session: bool = typer.Option(
        False,
        "--force-kill-session",
        help="Kill the named tmux session instead of sending Ctrl-C and waiting.",
    ),
    analysis_root: Optional[str] = typer.Option(
        None,
        "--analysis-root",
        help="Required exact analysis root; current caller must own its write lock.",
    ),
    release_analysis_lock: bool = typer.Option(
        False,
        "--release-analysis-lock",
        help="Report controller-owned lock cleanup or release the caller's lock after tmux exits.",
    ),
) -> None:
    """Stop a headnode workflow tmux controller, with explicit optional Slurm cancellation."""

    from daylily_ec.aws.ssm import (
        SsmCommandFailedError,
        SsmError,
        resolve_remote_user,
        run_shell,
        wait_for_ssm_online,
    )
    from daylily_ec.scripts.common import CommandError

    _warn_if_dayec_env_inactive()
    if cancel_slurm_jobs and not str(job_name_pattern or "").strip():
        raise typer.BadParameter("--job-name-pattern is required with --cancel-slurm-jobs")
    if job_name_pattern and not cancel_slurm_jobs:
        raise typer.BadParameter("--job-name-pattern requires --cancel-slurm-jobs")
    if release_analysis_lock and not str(analysis_root or "").strip():
        raise typer.BadParameter("--analysis-root is required with --release-analysis-lock")
    if not str(analysis_root or "").strip():
        raise typer.BadParameter("--analysis-root is required for guarded workflow stop")
    from daylily_ec.headnode_control import _analysis_root
    try:
        analysis_root = _analysis_root(analysis_root)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    caller_agent_id = os.environ.get("DAYOA_AGENT_ID", "").strip()
    if not caller_agent_id:
        raise typer.BadParameter("DAYOA_AGENT_ID must explicitly identify the current lock-owning caller")

    try:
        resolved_profile, resolved_region, _resolved_cluster, target = _resolve_headnode_cli_target(
            profile=profile,
            region=region,
            cluster=cluster,
        )
        wait_for_ssm_online(
            target.instance_id,
            resolved_region,
            profile=resolved_profile,
            timeout=120,
        )
        resolved_remote_user = resolve_remote_user(
            target.instance_id,
            resolved_region,
            profile=resolved_profile,
            as_user=remote_user,
        )
        resolved_run_dir = _workflow_run_dir(
            session,
            run_dir,
            remote_user=resolved_remote_user,
        )
        resolved_session = session or Path(resolved_run_dir).name
        script = f"""
set -euo pipefail
export DAYLILY_WORKFLOW_SESSION={shlex.quote(resolved_session)}
export DAYLILY_WORKFLOW_RUN_DIR={shlex.quote(resolved_run_dir)}
export DAYLILY_CANCEL_SLURM_JOBS={shlex.quote("true" if cancel_slurm_jobs else "false")}
export DAYLILY_JOB_NAME_PATTERN={shlex.quote(job_name_pattern or "")}
export DAYLILY_FORCE_KILL_SESSION={shlex.quote("true" if force_kill_session else "false")}
export DAYLILY_RELEASE_ANALYSIS_LOCK={shlex.quote("true" if release_analysis_lock else "false")}
export DAYLILY_ANALYSIS_ROOT={shlex.quote(analysis_root or "")}
export DAYOA_AGENT_ID={shlex.quote(caller_agent_id)}
export DAYOA_AGENT_KIND={shlex.quote(os.environ.get("DAYOA_AGENT_KIND", "dyec-cli"))}
export DAYOA_HUMAN_REQUESTOR={shlex.quote(os.environ.get("DAYOA_HUMAN_REQUESTOR", getpass.getuser()))}
python3 - <<'PY'
import datetime
import json
import os
import pathlib
import re
import subprocess
import sys
import time
from daylily_ec.analysis_lock import assert_operation_allowed, lock_dir
from daylily_ec.execution_status import controller_attempt, read_execution_status
from daylily_ec.scripts.daylily_run_omics_analysis_headnode import parse_controller_target


def run(command, *, env=None):
    return subprocess.run(command, capture_output=True, text=True, env=env)


def require_command(name):
    result = run(["bash", "-lc", f"command -v {{name}}"])
    if result.returncode != 0:
        raise SystemExit(f"required command not found on headnode PATH: {{name}}")


def tmux_session_name(session_name):
    return re.sub(r"[^A-Za-z0-9_-]", "_", session_name)


def tmux_present(name):
    return run(["tmux", "has-session", "-t", "=" + name]).returncode == 0


def slurm_jobs_matching(pattern_text):
    require_command("squeue")
    pattern = re.compile(pattern_text)
    result = run(["squeue", "-h", "-o", "%A\\t%j"])
    if result.returncode != 0:
        raise SystemExit(result.stderr.strip() or result.stdout.strip() or "squeue failed")
    jobs = []
    for raw_line in result.stdout.splitlines():
        if not raw_line.strip():
            continue
        try:
            job_id, job_name = raw_line.split("\\t", 1)
        except ValueError:
            continue
        if pattern.search(job_name):
            if not re.fullmatch(r"[1-9][0-9]*(?:_[0-9]+)?", job_id):
                raise SystemExit("selected Slurm job has an invalid ID")
            jobs.append({{"job_id": job_id, "name": job_name}})
    return jobs


def require_jobs_in_root(jobs, root):
    require_command("scontrol")
    for job in jobs:
        result = run(["scontrol", "show", "job", "--oneliner", job["job_id"]])
        fields = dict(part.split("=", 1) for part in result.stdout.split() if "=" in part)
        cwd = pathlib.Path(fields.get("WorkDir", ""))
        expected_owner = "ubuntu(" + str(os.getuid()) + ")"
        if (result.returncode != 0 or fields.get("UserId") != expected_owner
                or not cwd.is_absolute()
                or not (cwd.resolve() == root or root in cwd.resolve().parents)):
            raise SystemExit("selected Slurm job owner/WorkDir is outside the exact analysis root: " + job["job_id"])


session = os.environ["DAYLILY_WORKFLOW_SESSION"]
run_dir = pathlib.Path(os.environ["DAYLILY_WORKFLOW_RUN_DIR"])
cancel_slurm = os.environ["DAYLILY_CANCEL_SLURM_JOBS"] == "true"
job_name_pattern = os.environ.get("DAYLILY_JOB_NAME_PATTERN", "")
force_kill_session = os.environ["DAYLILY_FORCE_KILL_SESSION"] == "true"
release_analysis_lock = os.environ["DAYLILY_RELEASE_ANALYSIS_LOCK"] == "true"
analysis_root = os.environ.get("DAYLILY_ANALYSIS_ROOT", "").strip()
session_tmux = tmux_session_name(session)
require_command("tmux")
before_tmux = tmux_present(session_tmux)
if not before_tmux and not cancel_slurm and not release_analysis_lock:
    raise SystemExit("exact requested tmux session not found")
jobs_before = slurm_jobs_matching(job_name_pattern) if cancel_slurm else []
root = pathlib.Path(analysis_root).resolve()
assert_operation_allowed(
    analysis_root, operation="kill", intent="explicit guarded workflow stop",
    human_requestor=os.environ["DAYOA_HUMAN_REQUESTOR"],
    command_summary="workflow stop " + session_tmux,
)
def exact_tmux_pane():
    panes = run(["tmux", "list-panes", "-s", "-t", "=" + session_tmux, "-F",
                 "#{{session_name}}\\t#{{session_id}}\\t#{{window_id}}\\t#{{pane_id}}\\t#{{pane_pid}}\\t#{{pane_current_path}}"])
    rows = panes.stdout.splitlines()
    if panes.returncode != 0 or len(rows) != 1:
        raise SystemExit("workflow stop requires exactly one attributable tmux pane")
    fields = rows[0].split("\\t")
    if (len(fields) != 6 or fields[0] != session_tmux
            or not re.fullmatch(r"[$][0-9]+", fields[1])
            or not re.fullmatch(r"@[0-9]+", fields[2])
            or not re.fullmatch(r"%[0-9]+", fields[3])
            or not re.fullmatch(r"[1-9][0-9]*", fields[4])):
        raise SystemExit("workflow stop tmux session/window/pane identity is invalid")
    pane_path = pathlib.Path(fields[5])
    if not pane_path.is_absolute():
        raise SystemExit("tmux pane path is not absolute")
    pane_root = pane_path.resolve()
    if not (pane_root == root or root in pane_root.parents):
        raise SystemExit("tmux pane is outside the exact analysis root")
    return dict(session_name=fields[0], session_id=fields[1], window_id=fields[2],
                pane_id=fields[3], pane_pid=int(fields[4]), pane_path=fields[5])

selected_pane = exact_tmux_pane() if before_tmux else None
if jobs_before:
    require_jobs_in_root(jobs_before, root)

# Linux tmux reports the Bash foreground group leader while its dy-r child
# remains active. Only the native terminal receipt for this exact attempt is
# completion evidence; shell names or disappearance of tmux are insufficient.
controller_target = None
controller_start_identity = None
controller_terminal_receipt = None
target_path = run_dir / "controller_target.json"

def exact_controller_receipt():
    if not target_path.is_file() or target_path.is_symlink():
        raise SystemExit("exact controller target receipt is missing")
    observed = parse_controller_target(target_path.read_text(encoding="utf-8"))
    if observed != controller_target:
        raise SystemExit("controller target changed during stop")
    status = read_execution_status(
        pathlib.Path(observed.cwd) / "status.json",
        repo_path=observed.cwd, analysis_root=observed.analysis_root,
    )
    controller = controller_attempt(
        status, attempt_id=observed.status_attempt_id,
        session_name=observed.controller_id,
    )["controller"]
    if controller["pid"] != observed.pid:
        raise SystemExit("native controller PID does not match exact target")
    if controller_start_identity is not None and controller["started_at"] != controller_start_identity:
        raise SystemExit("native controller start identity changed during stop")
    return controller

if before_tmux and not force_kill_session:
    if not target_path.is_file() or target_path.is_symlink():
        raise SystemExit("exact controller target receipt is missing")
    controller_target = parse_controller_target(target_path.read_text(encoding="utf-8"))
    if controller_target.controller_id != session_tmux or controller_target.analysis_root != str(root):
        raise SystemExit("controller target does not match exact session/analysis root")
    initial_controller = exact_controller_receipt()
    controller_start_identity = initial_controller["started_at"]
    if initial_controller["state"] != "running":
        raise SystemExit("exact native controller attempt is already terminal; no signal sent")

killed_tmux = False
interrupted_tmux = False
interrupt_completed = False
interrupt_wait_seconds = 90
if before_tmux:
    assert_operation_allowed(analysis_root, operation="kill", intent="exact pane workflow-stop mutation")
    if exact_tmux_pane() != selected_pane:
        raise SystemExit("exact tmux session/window/pane/path changed before stop; no signal sent")
    if force_kill_session:
        kill = run(["tmux", "kill-session", "-t", "=" + session_tmux])
        if kill.returncode != 0:
            raise SystemExit(
                kill.stderr.strip() or kill.stdout.strip() or "tmux kill-session failed"
            )
        killed_tmux = True
    else:
        if exact_controller_receipt()["state"] != "running":
            raise SystemExit("exact native controller attempt ended before stop; no signal sent")
        interrupt = run(["tmux", "send-keys", "-t", selected_pane["pane_id"], "C-c"])
        if interrupt.returncode != 0:
            raise SystemExit(
                interrupt.stderr.strip() or interrupt.stdout.strip() or "tmux send-keys C-c failed"
            )
        interrupted_tmux = True
        interrupt_deadline = time.time() + interrupt_wait_seconds
        while time.time() < interrupt_deadline:
            observed_controller = exact_controller_receipt()
            if observed_controller["state"] in {{"succeeded", "failed"}}:
                controller_terminal_receipt = observed_controller
                interrupt_completed = True
                break
            time.sleep(2)
        # A graceful request must never escalate into an unrequested kill.
        # Preserve the controller pane and its evidence for explicit recovery.

jobs_after = slurm_jobs_matching(job_name_pattern) if cancel_slurm else []
selected_jobs = {{(job["job_id"], job["name"]) for job in jobs_before}}
jobs_to_cancel = [job for job in jobs_after if (job["job_id"], job["name"]) in selected_jobs]
scancelled_job_ids = []
if jobs_to_cancel:
    require_command("scancel")
    require_jobs_in_root(jobs_to_cancel, root)
    assert_operation_allowed(analysis_root, operation="kill", intent="explicit exact-root Slurm cancellation")
    scancelled_job_ids = [job["job_id"] for job in jobs_to_cancel]
    cancel = run(["scancel", *scancelled_job_ids])
    if cancel.returncode != 0:
        raise SystemExit(cancel.stderr.strip() or cancel.stdout.strip() or "scancel failed")
    jobs_after = slurm_jobs_matching(job_name_pattern)

after_tmux = tmux_present(session_tmux)

lock_agent_id = os.environ.get("DAYOA_AGENT_ID", "")
lock_release = {{
    "requested": release_analysis_lock,
    "analysis_root": analysis_root or None,
    "agent_id": lock_agent_id,
    "released": False,
    "already_unlocked": False,
    "error": "",
}}
if release_analysis_lock:
    if after_tmux:
        lock_release["error"] = "refusing to release analysis lock while tmux session still exists"
        if interrupt_completed:
            # The controller publishes its terminal receipt before releasing
            # its lock and keeps the login pane for inspection. Allow its own
            # cleanup to finish within the existing graceful-stop deadline.
            active_lock_dir = lock_dir(root)
            while True:
                try:
                    active_lock_dir.lstat()
                except FileNotFoundError:
                    lock_release["already_unlocked"] = True
                    lock_release["error"] = ""
                    break
                if time.time() >= interrupt_deadline:
                    break
                time.sleep(2)
    else:
        require_command("dyec")
        release_env = os.environ.copy()
        # Keep caller identity. A session name is not authority to impersonate
        # the UUID-qualified controller lock owner.
        release = run(
            [
                "dyec",
                "analysis",
                "lock",
                "release",
                "--analysis-root",
                analysis_root,
                "--human-requestor",
                release_env.get("DAYOA_HUMAN_REQUESTOR", os.environ.get("USER", "ubuntu")),
                "--note",
                "controller stopped by dyec workflow stop",
            ],
            env=release_env,
        )
        if release.returncode != 0:
            release_detail = (
                release.stderr.strip() or release.stdout.strip() or "analysis lock release failed"
            )
            if "No active write lock to release:" in release_detail:
                lock_release["already_unlocked"] = True
            else:
                lock_release["error"] = release_detail
        else:
            lock_release["released"] = True

payload = {{
    "session_name": session,
    "run_dir": str(run_dir),
    "tmux_session_name": session_tmux,
    "tmux_session_id": selected_pane["session_id"] if selected_pane else None,
    "tmux_window_id": selected_pane["window_id"] if selected_pane else None,
    "tmux_pane_id": selected_pane["pane_id"] if selected_pane else None,
    "tmux_session_before": before_tmux,
    "tmux_session_after": after_tmux,
    "interrupted_tmux_session": interrupted_tmux,
    "tmux_interrupt_completed": interrupt_completed,
    "tmux_interrupt_wait_seconds": interrupt_wait_seconds,
    "controller_attempt_id": controller_target.status_attempt_id if controller_target else None,
    "controller_terminal_receipt": controller_terminal_receipt,
    "killed_tmux_session": killed_tmux,
    "cancel_slurm_jobs": cancel_slurm,
    "job_name_pattern": job_name_pattern,
    "slurm_jobs_before": jobs_before,
    "scancelled_job_ids": scancelled_job_ids,
    "slurm_jobs_after": jobs_after,
    "clone_resident_status_mutated_by_stop": False,
    "clone_resident_status_note": "not modified; the controller owns its append-only v2 attempt",
    "force_kill_session": force_kill_session,
    "analysis_lock_release": lock_release,
}}
print("__DAYLILY_WORKFLOW_STOP__=" + json.dumps(payload, sort_keys=True))
if lock_release["error"]:
    raise SystemExit(lock_release["error"])
if before_tmux and not force_kill_session and not interrupt_completed:
    raise SystemExit("controller did not stop after Ctrl-C; tmux preserved; review before explicit --force-kill-session")
PY
"""
        result = run_shell(
            target.instance_id,
            resolved_region,
            script,
            profile=resolved_profile,
            as_user=resolved_remote_user,
            timeout=timeout,
            comment=f"Stop Daylily workflow {resolved_session}",
        )
        payload = _parse_workflow_stop_payload(result.stdout)
        payload = {
            "schema_version": "dyec.workflow.stop.v1",
            "ok": True,
            "profile": resolved_profile,
            "region": resolved_region,
            "cluster": _resolved_cluster,
            "instance_id": target.instance_id,
            "ssm_command_id": result.command_id,
            **payload,
        }
    except SsmCommandFailedError as exc:
        if exc.result.stdout.strip():
            typer.echo(exc.result.stdout.rstrip())
        if exc.result.stderr.strip():
            typer.echo(exc.result.stderr.rstrip(), err=True)
        _exit_headnode_error(exc)
    except (CommandError, SsmError, TimeoutError, json.JSONDecodeError) as exc:
        _exit_headnode_error(exc)

    if _json_mode():
        output.emit_json(payload)
        return
    typer.echo(json.dumps(payload, indent=2, sort_keys=True))


def _state_payload(path: Path) -> dict[str, Any]:
    from daylily_ec.state.store import load_state_record

    record = load_state_record(path)
    payload = record.model_dump(mode="json")
    payload["path"] = str(path)
    return payload


def state_list() -> None:
    """List Daylily state files."""

    from daylily_ec.state.store import config_dir

    state_dir = config_dir()
    rows: list[dict[str, Any]] = []
    for path in sorted(state_dir.glob("state_*.json")):
        try:
            rows.append(_state_payload(path))
        except Exception as exc:  # noqa: BLE001
            rows.append({"path": str(path), "error": str(exc)})

    payload = {"state_dir": str(state_dir), "states": rows}
    if _json_mode():
        output.emit_json(payload)
        return

    if not rows:
        output.print_text(f"No state files found in {state_dir}.")
        return
    output.heading("Daylily state files")
    header = "%-32s %-16s %-12s %s" % ("CLUSTER_NAME", "RUN_ID", "REGION", "PATH")
    output.print_text(header)
    output.print_text("%s %s %s %s" % ("\u2500" * 32, "\u2500" * 16, "\u2500" * 12, "\u2500" * 30))
    for row in rows:
        if "error" in row:
            output.print_text("%-32s %-16s %-12s %s" % ("ERROR", "", "", row["path"]))
            continue
        output.print_text(
            "%-32s %-16s %-12s %s"
            % (
                row.get("cluster_name") or "",
                row.get("run_id") or "",
                row.get("region") or "",
                row["path"],
            )
        )


def _latest_state_for_cluster(cluster_name: str) -> dict[str, Any]:
    from daylily_ec.scripts.common import CommandError
    from daylily_ec.state.store import config_dir

    matches: list[dict[str, Any]] = []
    for path in sorted(config_dir().glob("state_*.json")):
        try:
            payload = _state_payload(path)
        except Exception:
            continue
        if payload.get("cluster_name") == cluster_name:
            matches.append(payload)
    if not matches:
        raise CommandError(f"No state file found for cluster '{cluster_name}'.")
    return sorted(matches, key=lambda item: (str(item.get("run_id") or ""), str(item["path"])))[-1]


def state_recover_create(
    preflight_file: Path = typer.Option(..., "--preflight-file"),
    cluster_configuration: Path = typer.Option(..., "--cluster-configuration"),
    sequencing_receipt: Path = typer.Option(..., "--sequencing-receipt"),
    results_receipt: Optional[Path] = typer.Option(None, "--analysis-results-receipt"),
    cost_center: str = typer.Option(..., "--cost-center"),
    heartbeat_email: str = typer.Option(..., "--heartbeat-email"),
    heartbeat_disabled: bool = typer.Option(False, "--heartbeat-disabled"),
    accounting_recovery_receipt: Optional[Path] = typer.Option(None, "--accounting-recovery-receipt"),
) -> None:
    """Recover missing post-create state from exact run evidence; no AWS mutation."""
    from daylily_ec.state.recover_create import recover_create_state

    try:
        payload = recover_create_state(
            preflight_file=preflight_file, cluster_configuration=cluster_configuration,
            sequencing_receipt=sequencing_receipt, cost_center=cost_center, results_receipt=results_receipt,
            heartbeat_email=heartbeat_email, heartbeat_disabled=heartbeat_disabled,
            accounting_recovery_receipt=accounting_recovery_receipt,
        )
    except Exception as exc:
        _exit_headnode_error(exc)
    if _json_mode():
        output.emit_json(payload)
    else:
        typer.echo(json.dumps(payload, indent=2))


def state_finalize_accounting(
    state_file: Path = typer.Option(..., "--state-file"),
    state_sha256: str = typer.Option(..., "--state-sha256"),
    recovery_receipt: Path = typer.Option(..., "--recovery-receipt"),
    recovery_sha256: str = typer.Option(..., "--recovery-sha256"),
    output_file: Path = typer.Option(..., "--output-file"),
) -> None:
    """Finalize an existing failed accounting snapshot without replacing its evidence."""
    from daylily_ec.state.finalize_accounting import finalize_accounting_state

    try:
        payload = finalize_accounting_state(
            state_file=state_file, state_sha256=state_sha256,
            recovery_receipt=recovery_receipt, recovery_sha256=recovery_sha256,
            output_file=output_file,
        )
    except Exception as exc:
        _exit_headnode_error(exc)
    _emit_payload(payload, json.dumps(payload, indent=2, sort_keys=True))


def state_show(
    state_file: Optional[Path] = typer.Option(
        None,
        "--state-file",
        help="State JSON file to show.",
    ),
    cluster_name: Optional[str] = typer.Option(
        None,
        "--cluster-name",
        "--cluster",
        help="Show the newest state file for this cluster.",
    ),
) -> None:
    """Show one Daylily state record."""

    from daylily_ec.scripts.common import CommandError

    try:
        if bool(state_file) == bool(cluster_name):
            raise CommandError("Provide exactly one of --state-file or --cluster-name.")
        payload = (
            _state_payload(state_file.expanduser().resolve())
            if state_file
            else _latest_state_for_cluster(str(cluster_name))
        )
        payload = {
            **payload,
            "schema_version": "dyec.state.show.v1",
            "ok": True,
            "dyec_version": versioning.get_version(),
        }
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)

    if _json_mode():
        output.emit_json(payload)
        return
    typer.echo(json.dumps(payload, indent=2, sort_keys=False))


def _emit_analysis_payload(payload: Any, *, text: Optional[str] = None) -> None:
    if _json_mode():
        output.emit_json(payload)
        return
    if text is not None:
        typer.echo(text)
        return
    typer.echo(json.dumps(payload, indent=2, sort_keys=True, default=str))


def analysis_visit(
    analysis_root: str = typer.Option(..., "--analysis-root", help="Analysis root path."),
    intent: str = typer.Option(..., "--intent", help="Reason for the visit."),
    mode: str = typer.Option(
        "read",
        "--mode",
        help="Visit mode: read, monitor, log, search, query, export, write, unlock, delete, kill.",
    ),
    note: Optional[str] = typer.Option(None, "--note", help="Short visit note."),
    human_requestor: Optional[str] = typer.Option(
        None,
        "--human-requestor",
        "--human",
        help="Human on whose behalf this visit is happening.",
    ),
    s3_visit_uri: Optional[str] = typer.Option(
        None,
        "--s3-visit-uri",
        help="Optional S3 analysis/report prefix where a no-delete visit marker is written.",
    ),
    profile: Optional[str] = typer.Option(
        None,
        "--profile",
        help="Exact AWS profile when the analysis root is on one persisted headnode.",
    ),
    region: Optional[str] = typer.Option(
        None,
        "--region",
        help="Exact AWS region when --cluster is supplied.",
    ),
    cluster: Optional[str] = typer.Option(
        None,
        "--cluster",
        "--cluster-name",
        help="Exact cluster whose headnode owns the analysis root.",
    ),
    remote_user: str = typer.Option(
        "auto",
        "--remote-user",
        help="Remote SSM login user; auto selects the existing platform account for read visits.",
    ),
) -> None:
    """Record an exact local or typed remote analysis-root visit without a write lock."""

    try:
        from daylily_ec.analysis_lock import write_visit

        supplied_remote = (profile is not None, region is not None, cluster is not None)
        if any(supplied_remote) and not all(supplied_remote):
            raise ValueError("remote analysis visit requires exact --profile, --region, and --cluster")
        if cluster is None:
            if remote_user != "auto":
                raise ValueError("--remote-user requires --cluster")
            payload = write_visit(
                analysis_root,
                mode=mode,
                intent=intent,
                note=note,
                human_requestor=human_requestor,
                s3_visit_uri=s3_visit_uri,
            )
        else:
            from daylily_ec.aws.ssm import resolve_remote_user, wait_for_ssm_online

            _warn_if_dayec_env_inactive()
            resolved_profile, resolved_region, resolved_cluster, target = (
                _resolve_headnode_cli_target(
                    profile=profile,
                    region=region,
                    cluster=cluster,
                )
            )
            wait_for_ssm_online(
                target.instance_id,
                resolved_region,
                profile=resolved_profile,
                timeout=120,
            )
            resolved_remote_user = resolve_remote_user(
                target.instance_id,
                resolved_region,
                profile=resolved_profile,
                as_user=remote_user,
            )
            from daylily_ec.analysis_lock import READ_MODES

            if resolved_remote_user != "ubuntu" and mode not in READ_MODES:
                raise ValueError("protected remote analysis visits must run as ubuntu")
            remote_argv = [
                "dyec",
                "--json",
                "analysis",
                "visit",
                "--analysis-root",
                analysis_root,
                "--mode",
                mode,
                "--intent",
                intent,
            ]
            if note:
                remote_argv.extend(("--note", note))
            if human_requestor:
                remote_argv.extend(("--human-requestor", human_requestor))
            if s3_visit_uri:
                remote_argv.extend(("--s3-visit-uri", s3_visit_uri))
            payload = _collect_remote_json_payload(
                instance_id=target.instance_id,
                region=resolved_region,
                profile=resolved_profile,
                remote_user=resolved_remote_user,
                remote_argv=remote_argv,
                operation="analysis_visit",
                timeout=180,
            )
            payload.update(
                {
                    "profile": resolved_profile,
                    "region": resolved_region,
                    "cluster": resolved_cluster,
                    "instance_id": target.instance_id,
                }
            )
        _emit_analysis_payload(
            payload,
            text=f"recorded {mode} visit for {payload['analysis_root']}",
        )
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def analysis_status(
    mode: str = typer.Argument(..., help="Report detail: slim or full."),
    analysis_root: str = typer.Option(..., "--analysis-root", help="Exact analysis root path."),
    profile: Optional[str] = typer.Option(
        None,
        "--profile",
        help="AWS profile for remote cluster inspection.",
    ),
    region: Optional[str] = typer.Option(
        None,
        "--region",
        help="AWS region for remote cluster inspection.",
    ),
    cluster: Optional[str] = typer.Option(
        None,
        "--cluster",
        "--cluster-name",
        help="Cluster whose headnode contains the analysis root; omit when already on the headnode.",
    ),
    remote_user: str = typer.Option(
        "auto",
        "--remote-user",
        help="Remote SSM login user: auto, ubuntu, or ec2-user.",
    ),
    tail_lines: int = typer.Option(
        1000,
        "--tail-lines",
        min=1,
        help="Lines inspected per active-job stream and master log in full mode.",
    ),
) -> None:
    """Report exact-root DayOA progress, jobs, artifacts, filesystem, and telemetry."""

    try:
        from daylily_ec.analysis_status import collect_analysis_status, render_analysis_status

        if cluster:
            from daylily_ec.aws.ssm import resolve_remote_user, wait_for_ssm_online

            _warn_if_dayec_env_inactive()
            resolved_profile, resolved_region, resolved_cluster, target = (
                _resolve_headnode_cli_target(
                    profile=profile,
                    region=region,
                    cluster=cluster,
                )
            )
            wait_for_ssm_online(
                target.instance_id,
                resolved_region,
                profile=resolved_profile,
                timeout=120,
            )
            resolved_remote_user = resolve_remote_user(
                target.instance_id,
                resolved_region,
                profile=resolved_profile,
                as_user=remote_user,
            )
            remote_argv = [
                "dyec",
                "--json",
                "analysis",
                "status",
                mode,
                "--analysis-root",
                analysis_root,
                "--tail-lines",
                str(tail_lines),
            ]
            payload = _collect_remote_json_payload(
                instance_id=target.instance_id,
                region=resolved_region,
                profile=resolved_profile,
                remote_user=resolved_remote_user,
                remote_argv=remote_argv,
                operation=f"{mode}_analysis_status",
                timeout=300,
            )
            payload["cluster"] = {
                "name": resolved_cluster,
                "region": resolved_region,
                "headnode_instance_id": target.instance_id,
            }
        else:
            if profile or region:
                raise ValueError("--profile and --region require --cluster")
            payload = collect_analysis_status(
                analysis_root,
                mode=mode,
                tail_lines=tail_lines,
            )
        _emit_analysis_payload(payload, text=render_analysis_status(payload))
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def analysis_snapshot_inputs(
    analysis_root: str = typer.Option(..., "--analysis-root", help="Exact source analysis root."),
    output_dir: Path = typer.Option(
        ...,
        "--output-dir",
        help="New local directory for the validated JSON input snapshot.",
    ),
    profile: Optional[str] = typer.Option(
        None,
        "--profile",
        help="AWS profile for the source analysis root.",
    ),
    region: Optional[str] = typer.Option(
        None,
        "--region",
        help="AWS region for the source analysis root.",
    ),
    cluster: str = typer.Option(
        ...,
        "--cluster",
        "--cluster-name",
        help="Cluster whose headnode contains the source analysis root.",
    ),
    remote_user: str = typer.Option(
        "auto",
        "--remote-user",
        help="Remote SSM login user: auto, ubuntu, or ec2-user.",
    ),
) -> None:
    """Copy an exact canonical JSON input document through DYEC without rewriting it."""

    try:
        from daylily_ec.aws.ssm import resolve_remote_user, wait_for_ssm_online

        _warn_if_dayec_env_inactive()
        resolved_profile, resolved_region, resolved_cluster, target = _resolve_headnode_cli_target(
            profile=profile,
            region=region,
            cluster=cluster,
        )
        wait_for_ssm_online(
            target.instance_id,
            resolved_region,
            profile=resolved_profile,
            timeout=120,
        )
        resolved_remote_user = resolve_remote_user(
            target.instance_id,
            resolved_region,
            profile=resolved_profile,
            as_user=remote_user,
        )
        payload = _collect_remote_json_payload(
            instance_id=target.instance_id,
            region=resolved_region,
            profile=resolved_profile,
            remote_user=resolved_remote_user,
            remote_argv=_analysis_inputs_snapshot_remote_argv(analysis_root),
            operation="analysis_inputs_snapshot",
            timeout=300,
        )
        result = _materialize_analysis_inputs_snapshot(payload, output_dir=output_dir)
        result["cluster"] = {
            "name": resolved_cluster,
            "region": resolved_region,
            "headnode_instance_id": target.instance_id,
        }
        _emit_analysis_payload(
            result,
            text=(f"materialized validated JSON input snapshot at {result['output_dir']}"),
        )
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def analysis_snapshot_artifacts(
    analysis_root: str = typer.Option(..., "--analysis-root", help="Exact source analysis root."),
    spec_file: Path = typer.Option(
        ...,
        "--spec-file",
        help="Explicit recovery spec; DYEC never discovers reusable artifacts.",
    ),
    output_file: Optional[Path] = typer.Option(
        None,
        "--output-file",
        help="New local path for the strict recovery-source manifest.",
    ),
    profile: Optional[str] = typer.Option(
        None,
        "--profile",
        help="AWS profile for a remote source analysis root.",
    ),
    region: Optional[str] = typer.Option(
        None,
        "--region",
        help="AWS region for a remote source analysis root.",
    ),
    cluster: Optional[str] = typer.Option(
        None,
        "--cluster",
        "--cluster-name",
        help="Cluster whose headnode contains the source analysis root.",
    ),
    remote_user: str = typer.Option(
        "auto",
        "--remote-user",
        help="Remote SSM login user; recovery snapshots must resolve to ubuntu.",
    ),
) -> None:
    """Hash an explicit complete artifact set into a versioned recovery source."""

    from daylily_ec.analysis_recovery import (
        AnalysisRecoveryError,
        load_recovery_spec,
        snapshot_artifacts,
    )
    from daylily_ec.scripts.common import CommandError

    remote_spec_path: str | None = None
    try:
        source_spec = spec_file.expanduser().resolve()
        if source_spec.is_symlink() or not source_spec.is_file():
            raise CommandError(f"recovery spec must be a regular file: {source_spec}")
        # Validate all non-byte topology and ownership fields before any remote work.
        load_recovery_spec(source_spec, analysis_root=Path(analysis_root))
        if cluster is None:
            if profile is not None or region is not None or remote_user != "auto":
                raise CommandError(
                    "--profile, --region, and --remote-user require --cluster"
                )
            from daylily_ec.analysis_lock import normalize_analysis_root, write_visit

            source_root = normalize_analysis_root(analysis_root)
            write_visit(
                source_root,
                mode="read",
                intent="snapshot explicit complete artifacts for a fresh recovery capsule",
            )
            payload = snapshot_artifacts(
                analysis_root=source_root,
                spec_path=source_spec,
            )
        else:
            from daylily_ec.aws.ssm import (
                resolve_remote_user,
                run_shell,
                wait_for_ssm_online,
                write_remote_text,
            )

            _warn_if_dayec_env_inactive()
            resolved_profile, resolved_region, _resolved_cluster, target = (
                _resolve_headnode_cli_target(
                    profile=profile,
                    region=region,
                    cluster=cluster,
                )
            )
            wait_for_ssm_online(
                target.instance_id,
                resolved_region,
                profile=resolved_profile,
                timeout=120,
            )
            resolved_user = resolve_remote_user(
                target.instance_id,
                resolved_region,
                profile=resolved_profile,
                as_user=remote_user,
            )
            if resolved_user != "ubuntu":
                raise CommandError("artifact recovery snapshots must run as ubuntu")
            remote_spec_path = f"/tmp/dyec-analysis-recovery-spec-{uuid.uuid4().hex}.json"
            write_remote_text(
                target.instance_id,
                resolved_region,
                remote_spec_path,
                source_spec.read_text(encoding="utf-8"),
                profile=resolved_profile,
                as_user=resolved_user,
            )
            try:
                payload = _collect_remote_json_payload(
                    instance_id=target.instance_id,
                    region=resolved_region,
                    profile=resolved_profile,
                    remote_user=resolved_user,
                    remote_argv=[
                        "dyec",
                        "--json",
                        "analysis",
                        "snapshot-artifacts",
                        "--analysis-root",
                        analysis_root,
                        "--spec-file",
                        remote_spec_path,
                    ],
                    operation="analysis_artifact_snapshot",
                    timeout=5400,
                )
            finally:
                with contextlib.suppress(Exception):
                    run_shell(
                        target.instance_id,
                        resolved_region,
                        f"rm -f -- {shlex.quote(remote_spec_path)}",
                        profile=resolved_profile,
                        as_user=resolved_user,
                        timeout=60,
                        comment="Clean artifact recovery spec",
                    )
        if output_file is not None:
            destination = output_file.expanduser().resolve()
            if destination.exists():
                raise CommandError(
                    f"refusing to overwrite recovery-source manifest: {destination}"
                )
            if not destination.parent.is_dir():
                raise CommandError(
                    f"recovery-source parent does not exist: {destination.parent}"
                )
            temporary = destination.with_name(f".{destination.name}.partial-{uuid.uuid4().hex}")
            try:
                temporary.write_text(
                    json.dumps(payload, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8",
                )
                os.replace(temporary, destination)
            finally:
                temporary.unlink(missing_ok=True)
        _emit_analysis_payload(
            payload,
            text=(
                f"snapshotted {payload['artifact_count']} exact artifacts"
                + (f" at {output_file.expanduser().resolve()}" if output_file else "")
            ),
        )
    except (AnalysisRecoveryError, CommandError, OSError, ValueError) as exc:
        _exit_headnode_error(exc)


def _download_sample_stats_dag(
    *,
    instance_id: str,
    region: str,
    profile: str,
    remote_user: str,
    remote_path: str,
    expected_size: int,
    expected_sha256: str,
    destination: Path,
) -> dict[str, Any]:
    from daylily_ec.aws.ssm import run_shell

    if expected_size > 20 * 1024 * 1024:
        raise ValueError("DAG PNG exceeds the 20 MiB bounded SSM transfer limit")
    target = destination.expanduser().resolve()
    if target.exists():
        raise ValueError(f"refusing to overwrite DAG destination: {target}")
    if not target.parent.is_dir():
        raise ValueError(f"DAG destination parent does not exist: {target.parent}")
    partial = target.with_name(f".{target.name}.partial")
    if partial.exists():
        raise ValueError(f"refusing to overwrite existing partial DAG transfer: {partial}")
    chunk_bytes = 15000
    try:
        with partial.open("xb") as handle:
            for offset in range(0, expected_size, chunk_bytes):
                script = (
                    "set -euo pipefail\n"
                    f"test -f {shlex.quote(remote_path)}\n"
                    f"dd if={shlex.quote(remote_path)} bs=1 skip={offset} count={min(chunk_bytes, expected_size - offset)} status=none | base64 -w0"
                )
                result = run_shell(
                    instance_id,
                    region,
                    script,
                    profile=profile,
                    as_user=remote_user,
                    timeout=120,
                    comment="Read verified DayOA DAG chunk",
                )
                handle.write(base64.b64decode(result.stdout.strip(), validate=True))
        digest = hashlib.sha256(partial.read_bytes()).hexdigest()
        if partial.stat().st_size != expected_size or digest != expected_sha256:
            raise ValueError("remote DAG transfer failed SHA-256 or size verification")
        partial.replace(target)
        return {"path": str(target), "size_bytes": expected_size, "sha256": digest}
    except Exception:
        partial.unlink(missing_ok=True)
        raise


def command_sample_stats(
    command_id: str = typer.Argument(..., help="Current catalog command ID for this analysis."),
    name: str = typer.Option(..., "--name", help="Required sole top-level JSON report key."),
    analysis_root: str = typer.Option(..., "--analysis-root", help="Exact analysis root path."),
    profile: Optional[str] = typer.Option(
        None, "--profile", help="AWS profile for remote inspection."
    ),
    region: Optional[str] = typer.Option(
        None, "--region", help="AWS region for remote inspection."
    ),
    cluster: Optional[str] = typer.Option(
        None, "--cluster", "--cluster-name", help="Cluster containing the analysis root."
    ),
    remote_user: str = typer.Option(
        "auto",
        "--remote-user",
        help="Remote SSM login user: auto, ubuntu, or ec2-user.",
    ),
    tail_lines: int = typer.Option(
        1000, "--tail-lines", min=1, help="Bounded log lines inspected."
    ),
    dag_output: Optional[Path] = typer.Option(
        None, "--dag-output", help="Exact local filename for a verified DAG PNG copy."
    ),
) -> None:
    """Report source-backed per-unit progress and optionally copy its DAG."""

    try:
        from daylily_ec.command_sample_stats import (
            collect_command_sample_stats,
            copy_dag,
            enrich_aws_context,
            render_command_sample_stats,
        )

        if cluster:
            from daylily_ec.aws.ssm import wait_for_ssm_online

            _warn_if_dayec_env_inactive()
            resolved_profile, resolved_region, resolved_cluster, target = (
                _resolve_headnode_cli_target(
                    profile=profile,
                    region=region,
                    cluster=cluster,
                )
            )
            wait_for_ssm_online(
                target.instance_id, resolved_region, profile=resolved_profile, timeout=120
            )
            remote_argv = [
                "dyec",
                "--json",
                "command",
                "sample-stats",
                command_id,
                "--name",
                name,
                "--analysis-root",
                analysis_root,
                "--tail-lines",
                str(tail_lines),
            ]
            payload = _collect_remote_json_payload(
                instance_id=target.instance_id,
                region=resolved_region,
                profile=resolved_profile,
                remote_user=remote_user,
                remote_argv=remote_argv,
                operation="command_sample_stats",
                timeout=300,
            )
            enrich_aws_context(
                payload,
                profile=resolved_profile,
                region=resolved_region,
                cluster=resolved_cluster,
                headnode_instance_id=target.instance_id,
            )
            if dag_output:
                report = payload[name]
                dag = report["dag"]
                if not dag["available"]:
                    raise ValueError("this analysis has no generated DAG PNG")
                report["dag_download"] = _download_sample_stats_dag(
                    instance_id=target.instance_id,
                    region=resolved_region,
                    profile=resolved_profile,
                    remote_user=remote_user,
                    remote_path=dag["path"],
                    expected_size=int(dag["size_bytes"]),
                    expected_sha256=dag["sha256"],
                    destination=dag_output,
                )
        else:
            if profile or region:
                raise ValueError("--profile and --region require --cluster")
            payload = collect_command_sample_stats(
                analysis_root,
                name=name,
                command_id=command_id,
                tail_lines=tail_lines,
            )
            if dag_output:
                copy_dag(payload, dag_output)
        _emit_analysis_payload(payload, text=render_command_sample_stats(payload))
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def analysis_guard(
    analysis_root: str = typer.Option(..., "--analysis-root", help="Analysis root path."),
    operation: str = typer.Option(
        ...,
        "--operation",
        help="Operation to guard: read, export, write, unlock, delete, or kill.",
    ),
    intent: str = typer.Option(..., "--intent", help="Reason for the guarded operation."),
    human_requestor: Optional[str] = typer.Option(
        None,
        "--human-requestor",
        "--human",
        help="Human on whose behalf this operation is happening.",
    ),
    command: List[str] = typer.Argument(
        [],
        metavar="[-- COMMAND...]",
        help="Optional command to execute only after the guard passes.",
    ),
) -> None:
    """Guard a read/write-like operation against the analysis-root lock state."""

    try:
        from daylily_ec.analysis_lock import assert_operation_allowed, guarded_run

        if command:
            rc = guarded_run(
                analysis_root,
                operation=operation,
                intent=intent,
                command=command,
                human_requestor=human_requestor,
            )
            raise typer.Exit(rc)
        payload = assert_operation_allowed(
            analysis_root,
            operation=operation,
            intent=intent,
            human_requestor=human_requestor,
            command_summary=None,
        )
        _emit_analysis_payload(payload, text=f"allowed {operation} for {analysis_root}")
    except typer.Exit:
        raise
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def analysis_lock_status(
    analysis_root: str = typer.Option(..., "--analysis-root", help="Analysis root path."),
) -> None:
    """Show the current write-lock owner for an analysis root."""

    try:
        from daylily_ec.analysis_lock import lock_status

        payload = lock_status(analysis_root)
        text = "unlocked"
        if payload["locked"]:
            owner = payload["owner"] or {}
            text = "locked by " + str(owner.get("agent_id", "unknown"))
        _emit_analysis_payload(payload, text=text)
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def analysis_lock_acquire(
    analysis_root: str = typer.Option(..., "--analysis-root", help="Analysis root path."),
    operation: str = typer.Option(
        "write",
        "--operation",
        help="Protected operation scope: write, unlock, delete, or kill.",
    ),
    intent: str = typer.Option(..., "--intent", help="Reason for acquiring the lock."),
    human_requestor: Optional[str] = typer.Option(
        None,
        "--human-requestor",
        "--human",
        help="Human on whose behalf this lock is acquired.",
    ),
    command_summary: Optional[str] = typer.Option(
        None,
        "--command-summary",
        help="Short summary of the controller/workflow command protected by this lock.",
    ),
    operation_scope: Optional[str] = typer.Option(
        None,
        "--operation-scope",
        help="Optional narrower scope recorded in owner metadata.",
    ),
) -> None:
    """Acquire an atomic analysis-root write lock with mkdir semantics."""

    try:
        from daylily_ec.analysis_lock import acquire_lock

        payload = acquire_lock(
            analysis_root,
            operation=operation,
            intent=intent,
            human_requestor=human_requestor,
            command_summary=command_summary,
            operation_scope=operation_scope,
        )
        _emit_analysis_payload(payload, text=f"acquired {operation} lock for {analysis_root}")
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def analysis_lock_release(
    analysis_root: str = typer.Option(..., "--analysis-root", help="Analysis root path."),
    human_requestor: Optional[str] = typer.Option(
        None,
        "--human-requestor",
        "--human",
        help="Human on whose behalf this lock is released.",
    ),
    note: Optional[str] = typer.Option(None, "--note", help="Release note."),
) -> None:
    """Release the current agent's analysis-root write lock."""

    try:
        from daylily_ec.analysis_lock import release_lock

        payload = release_lock(
            analysis_root,
            human_requestor=human_requestor,
            note=note,
        )
        _emit_analysis_payload(payload, text=f"released lock for {analysis_root}")
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def analysis_lock_heartbeat(
    analysis_root: str = typer.Option(..., "--analysis-root", help="Analysis root path."),
    human_requestor: Optional[str] = typer.Option(
        None,
        "--human-requestor",
        "--human",
        help="Human on whose behalf this heartbeat is recorded.",
    ),
    note: Optional[str] = typer.Option(None, "--note", help="Heartbeat note."),
) -> None:
    """Append a heartbeat for the current agent's active write lock."""

    try:
        from daylily_ec.analysis_lock import heartbeat_lock

        payload = heartbeat_lock(
            analysis_root,
            human_requestor=human_requestor,
            note=note,
        )
        _emit_analysis_payload(payload, text=f"heartbeat recorded for {analysis_root}")
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def analysis_lock_takeover(
    analysis_root: str = typer.Option(..., "--analysis-root", help="Analysis root path."),
    operation: str = typer.Option(
        "write",
        "--operation",
        help="Protected operation scope: write, unlock, delete, or kill.",
    ),
    reason: str = typer.Option(..., "--reason", help="Reason takeover is being requested."),
    request: bool = typer.Option(
        False,
        "--request/--no-request",
        help="Print the takeover token and current owner without mutating the lock.",
    ),
    confirm_token: Optional[str] = typer.Option(
        None,
        "--confirm-token",
        help="Token from a prior --request output.",
    ),
    approved_by: Optional[str] = typer.Option(
        None,
        "--approved-by",
        help="Human approver for the explicit takeover.",
    ),
    intent: str = typer.Option(
        "explicit approved takeover",
        "--intent",
        help="Intent recorded for the new lock owner.",
    ),
    human_requestor: Optional[str] = typer.Option(
        None,
        "--human-requestor",
        "--human",
        help="Human on whose behalf the takeover is happening.",
    ),
    command_summary: Optional[str] = typer.Option(
        None,
        "--command-summary",
        help="Short summary of the command protected after takeover.",
    ),
) -> None:
    """Request or execute a double-approved lock takeover."""

    try:
        from daylily_ec.analysis_lock import takeover_lock, takeover_request

        if request:
            payload = takeover_request(analysis_root, operation=operation, reason=reason)
            _emit_analysis_payload(
                payload,
                text=(
                    "takeover token "
                    + str(payload["token"])
                    + " for "
                    + str(payload["analysis_root"])
                ),
            )
            return
        if not confirm_token:
            raise typer.BadParameter("--confirm-token is required unless --request is set")
        payload = takeover_lock(
            analysis_root,
            operation=operation,
            confirm_token=confirm_token,
            approved_by=approved_by or "",
            reason=reason,
            intent=intent,
            human_requestor=human_requestor,
            command_summary=command_summary,
        )
        _emit_analysis_payload(payload, text=f"took over {operation} lock for {analysis_root}")
    except Exception as exc:  # noqa: BLE001
        _exit_headnode_error(exc)


def tests_pytest(
    coverage: bool = typer.Option(
        False,
        "--coverage",
        help="Run pytest with branch coverage for daylily_ec and fail below 80%.",
    ),
    pytest_args: Optional[List[str]] = typer.Argument(
        None,
        help="Arguments passed to pytest after `--`.",
    ),
) -> None:
    """Run the local pytest suite through the active Python environment."""

    from daylily_ec.tests_runner import TestsRunnerError, run_pytest

    _warn_if_dayec_env_inactive()
    try:
        rc = run_pytest(coverage=coverage, pytest_args=pytest_args or [])
    except TestsRunnerError as exc:
        raise typer.BadParameter(str(exc)) from exc
    raise typer.Exit(rc)


def tests_command_catalog(
    cluster: str = typer.Option(..., "--cluster", "--cluster-name", help="Target cluster name."),
    profile: Optional[str] = context_option(
        "aws_profile",
        None,
        "--profile",
        help="AWS CLI profile.",
        required=True,
    ),
    region: Optional[str] = context_option(
        "aws_region",
        None,
        "--region",
        help="AWS region.",
        required=True,
    ),
    command_codes: str = typer.Option(
        ...,
        "--command-codes",
        help="Comma/space-separated command ids from this exact DYEC build.",
    ),
    evidence_s3_uri: str = typer.Option(
        ...,
        "--evidence-s3-uri",
        help="S3 root for command-catalog evidence export.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Launch only dry-run workflow phases.",
    ),
    parallel: int = typer.Option(16, "--parallel", help="Maximum concurrent launched phases."),
    jobs: Optional[int] = typer.Option(
        None,
        "--jobs",
        help="Override the per-command Snakemake job count from the catalog.",
    ),
    executing_entity: str = typer.Option(
        "ubuntu",
        "--executing-entity",
        "-u",
        help="Analysis-result owner under /fsx/analysis_results.",
    ),
    output_dir: Optional[Path] = typer.Option(
        None,
        "--output-dir",
        help="Local evidence directory. Defaults to docs/plans/<stamp>_dyec_tests_command_catalog_logs.",
    ),
    stamp: Optional[str] = typer.Option(
        None,
        "--stamp",
        help="UTC stamp for reproducible evidence paths. Defaults to current UTC.",
    ),
    timeout_minutes: int = typer.Option(
        360,
        "--timeout-minutes",
        help="Minutes to wait for each launched workflow phase to finish.",
    ),
    poll_interval_seconds: int = typer.Option(
        30,
        "--poll-interval-seconds",
        help="Seconds between workflow status polls.",
    ),
    status_timeout_seconds: int = typer.Option(
        300, "--status-timeout-seconds", min=1,
        envvar="DYEC_WORKFLOW_STATUS_TIMEOUT_SECONDS",
        help="Seconds to await each status query; timeouts are tracked and polling continues.",
    ),
    catalog_config: Optional[Path] = typer.Option(
        None,
        "--catalog-config",
        help="Path to daylily_pipeline_command_catalog.yaml.",
    ),
) -> None:
    """Run command-catalog prep tests on a cluster with exported evidence."""

    from daylily_ec.aws.ssm import SsmCommandFailedError
    from daylily_ec.tests_runner import (
        CommandCatalogOptions,
        RenderedPhase,
        TestsRunnerError,
        WorkflowLaunchMetadata,
        run_command_catalog,
    )

    _warn_if_dayec_env_inactive()

    def status_reader(
        metadata: WorkflowLaunchMetadata,
        phase: RenderedPhase,
    ) -> dict[str, Any]:
        session_name = metadata.session_name or phase.session_name
        try:
            observability = _collect_workflow_observability(
                profile=profile,
                region=region,
                cluster=cluster,
                session=session_name,
                run_dir=None if session_name else (metadata.run_dir or None),
                repo_path=None, controller_pid=None, snakemake_log=None, remote_user="auto",
                timeout_seconds=status_timeout_seconds,
            )
        except SsmCommandFailedError as exc:
            if exc.result.status != "TimedOut":
                raise
            observability = _workflow_timeout_observation(
                exc, session=session_name, run_dir=metadata.run_dir or None,
                repo_path=metadata.repo_path or None, timeout_seconds=status_timeout_seconds,
            )
        except TimeoutError as exc:
            observability = _workflow_timeout_observation(
                exc, session=session_name, run_dir=metadata.run_dir or None,
                repo_path=metadata.repo_path or None, timeout_seconds=status_timeout_seconds,
            )
        terminal = observability.get("terminal")
        if not isinstance(terminal, dict):
            raise RuntimeError("workflow observability omitted terminal v2 status")
        return {
            "state": observability.get("state"),
            "observation": observability.get("observation"),
            "controller_exit_code": terminal.get("controller_exit_code"),
            "day_run_exit_code": terminal.get("day_run_exit_code"),
            "snakemake_exit_code": terminal.get("snakemake_exit_code"),
            "status_path": (
                observability.get("status", {}).get("path")
                if isinstance(observability.get("status"), dict)
                else None
            ),
        }

    try:
        result = run_command_catalog(
            CommandCatalogOptions(
                cluster=cluster,
                profile=profile,
                region=region,
                command_codes=command_codes,
                evidence_s3_uri=evidence_s3_uri,
                dry_run_only=dry_run,
                parallel=parallel,
                jobs=jobs,
                executing_entity=executing_entity,
                output_dir=output_dir,
                stamp=stamp,
                timeout_minutes=timeout_minutes,
                poll_interval_seconds=poll_interval_seconds,
                catalog_config=catalog_config,
            ),
            launch_func=_invoke_workflow_launch,
            status_func=status_reader,
        )
    except (TestsRunnerError, RuntimeError, ValueError) as exc:
        _exit_headnode_error(exc)

    payload = result.to_payload()
    if _json_mode():
        output.emit_json(payload)
    else:
        typer.echo(json.dumps(payload, indent=2, sort_keys=True))
    raise typer.Exit(result.rc)


def tests_command_catalog_performance(
    benchmark_rows_tsv: Path = typer.Option(
        ...,
        "--benchmark-rows",
        help="Command-catalog benchmark_rows.tsv produced from DayOA benchmark files.",
    ),
    rule_summary_tsv: Optional[Path] = typer.Option(
        None,
        "--rule-summary",
        help="Optional rule_resource_summary.tsv with per-rule recommendations and packing.",
    ),
    slurm_jobs_tsv: Optional[Path] = typer.Option(
        None,
        "--slurm-jobs",
        help="Optional slurm_jobs_with_packing.tsv with job/node packing evidence.",
    ),
    dyec_version: str = typer.Option(..., "--dyec-version", help="DYEC version key to record."),
    dayoa_version: str = typer.Option("", "--dayoa-version", help="DayOA version/ref under test."),
    cluster: str = typer.Option("", "--cluster", "--cluster-name", help="Cluster name."),
    run_id: str = typer.Option("", "--run-id", help="Command-catalog run id or stamp."),
    output_dir: Path = typer.Option(
        ...,
        "--output-dir",
        help="Directory for command_catalog_performance_profile.json and summary TSV.",
    ),
    history_json: Optional[Path] = typer.Option(
        None,
        "--history-json",
        help="Historical comparator JSON keyed by DYEC version.",
    ),
    catalog_config: Optional[Path] = typer.Option(
        None,
        "--catalog-config",
        help="Path to daylily_pipeline_command_catalog.yaml.",
    ),
    command_id: Optional[List[str]] = typer.Option(
        None,
        "--command-id",
        help="Explicit command id to include; repeatable. Defaults to ids present in TSVs.",
    ),
    include_all_catalog_commands: bool = typer.Option(
        False,
        "--include-all-catalog-commands",
        help="Include every catalog command even if no benchmark rows were captured.",
    ),
    dev_command_id: Optional[List[str]] = typer.Option(
        None,
        "--dev-command-id",
        help="Command id to classify as the dev evidence cohort; repeatable.",
    ),
    prod_command_id: Optional[List[str]] = typer.Option(
        None,
        "--prod-command-id",
        help="Command id to force into the prod evidence cohort; repeatable.",
    ),
    captured_at: Optional[str] = typer.Option(
        None,
        "--captured-at",
        help="Optional UTC timestamp to store in the profile.",
    ),
    replace_existing_version: bool = typer.Option(
        False,
        "--replace-existing-version",
        help="Replace an existing dyec_versions[--dyec-version] history entry.",
    ),
) -> None:
    """Summarize command-catalog benchmarks and update the performance history."""

    from daylily_ec.command_catalog_performance import (
        CommandCatalogPerformanceError,
        CommandCatalogPerformanceOptions,
        build_command_catalog_performance_profile,
    )

    _warn_if_dayec_env_inactive()
    try:
        profile = build_command_catalog_performance_profile(
            CommandCatalogPerformanceOptions(
                benchmark_rows_tsv=benchmark_rows_tsv,
                rule_summary_tsv=rule_summary_tsv,
                slurm_jobs_tsv=slurm_jobs_tsv,
                dyec_version=dyec_version,
                dayoa_version=dayoa_version,
                cluster=cluster,
                run_id=run_id,
                output_dir=output_dir,
                history_json=history_json,
                catalog_config=catalog_config,
                command_ids=tuple(command_id or []),
                include_all_catalog_commands=include_all_catalog_commands,
                dev_command_ids=frozenset(dev_command_id or []),
                prod_command_ids=frozenset(prod_command_id or []),
                captured_at=captured_at,
                replace_existing_version=replace_existing_version,
            )
        )
    except (CommandCatalogPerformanceError, RuntimeError, ValueError) as exc:
        _exit_headnode_error(exc)

    if _json_mode():
        output.emit_json(profile)
    else:
        typer.echo(json.dumps(profile, indent=2, sort_keys=True))


def register(registry, cli_spec) -> None:
    _ = cli_spec
    from daylily_ec.cockpit import cockpit_command
    from daylily_ec.overview_cli import (
        cost_controls_status_command,
        overview_snapshot_command,
        prompt_configure_command,
        prompt_refresh_command,
        shell_init_command,
    )
    from daylily_ec.themes import (
        theme_list_command,
        theme_preview_command,
        theme_set_command,
        theme_terminal_apply_command,
        theme_terminal_restore_command,
    )

    register_root_command(
        registry,
        "cockpit",
        cockpit_command,
        required_policy(interactive=True, long_running=True),
    )
    register_root_command(
        registry,
        "create",
        create,
        REQUIRED_MUTATING_LONG_RUNNING,
    )
    register_root_command(
        registry,
        "preflight",
        preflight,
        REQUIRED_LONG_RUNNING,
    )
    register_root_command(
        registry,
        "drift",
        drift,
        REQUIRED_JSON,
    )
    register_root_command(
        registry,
        "cluster-info",
        cluster_info,
        REQUIRED_JSON,
    )
    register_root_command(
        registry,
        "export",
        export,
        required_policy(mutates_state=True, long_running=True),
    )
    register_root_command(
        registry,
        "delete",
        delete,
        required_policy(supports_json=True, mutates_state=True, long_running=True),
    )
    register_root_command(
        registry,
        "set-vars",
        set_vars,
        EXEMPT,
    )
    register_root_command(
        registry,
        "unset-vars",
        unset_vars,
        EXEMPT,
    )
    register_group_commands(
        registry,
        "agent",
        "Operational guidance for agents using DYEC safely.",
        [("guidance", agent_guidance, EXEMPT_JSON)],
    )
    register_group_commands(
        registry,
        "resources",
        "Immutable packaged resource resolution and materialization receipts.",
        [
            ("resolve", resources_resolve, REQUIRED_JSON),
            (
                "materialize",
                resources_materialize,
                required_policy(supports_json=True, mutates_state=True),
            ),
        ],
    )
    register_group_commands(
        registry,
        "pricing",
        "Spot pricing inspection helpers.",
        [
            ("snapshot", pricing_snapshot, REQUIRED_JSON),
            ("spot-logs", pricing_spot_logs, required_policy(supports_json=True)),
        ],
    )
    register_group_commands(
        registry,
        "aws",
        "AWS readiness validation helpers.",
        [("capacity-snapshot", aws_capacity_snapshot, REQUIRED_JSON)],
    )
    register_group_commands(
        registry,
        "aws/budget",
        "AWS Budget inspection and limit management.",
        [
            ("status", aws_budget_status, required_policy(supports_json=True)),
            ("create", aws_budget_create, required_policy(supports_json=True, mutates_state=True)),
            (
                "set-limit",
                aws_budget_set_limit,
                required_policy(supports_json=True, mutates_state=True),
            ),
        ],
    )
    register_group_commands(
        registry,
        "aws/s3",
        "Read-only S3 object sharing helpers.",
        [
            (
                "presign",
                aws_s3_presign,
                required_policy(supports_json=True),
            ),
        ],
    )
    register_group_commands(
        registry,
        "aws/validate",
        "Read-only AWS permission and quota validation.",
        [
            (
                "permissions",
                aws_validate_permissions,
                required_policy(supports_json=True),
            ),
            (
                "quotas",
                aws_validate_quotas,
                required_policy(supports_json=True),
            ),
            ("all", aws_validate_all, required_policy(supports_json=True)),
        ],
    )
    register_group_commands(
        registry,
        "aws/audit",
        "Cached, throttled, read-only AWS API call attribution.",
        [
            (
                "api-calls",
                aws_audit_api_calls,
                required_policy(supports_json=True, long_running=True),
            ),
            (
                "cost-resources",
                aws_audit_cost_resources,
                required_policy(supports_json=True, long_running=True),
            ),
        ],
    )
    register_group_commands(
        registry,
        "create-request",
        "Strict current-schema cluster create request and admission evidence.",
        [
            (
                "render",
                create_request_render,
                required_policy(supports_json=True, mutates_state=True),
            ),
            (
                "prepare",
                create_request_prepare,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
        ],
    )
    register_group_commands(
        registry,
        "slurm-accounting",
        "Slurm accounting database helpers.",
        [
            ("health", slurm_accounting_health, required_policy(supports_json=True)),
            ("jobs", slurm_accounting_jobs, required_policy(supports_json=True)),
            (
                "inspect",
                slurm_accounting_inspect,
                required_policy(supports_json=True),
            ),
            (
                "ensure",
                slurm_accounting_ensure,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
            (
                "resize",
                slurm_accounting_resize,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
            (
                "attach",
                slurm_accounting_attach,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
            (
                "recover",
                slurm_accounting_recover,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
        ],
    )
    register_group_commands(
        registry,
        "slurm-accounting/privatelink",
        "TCP-only PrivateLink bridges to existing Slurm accounting databases.",
        [
            (
                "reconcile",
                slurm_accounting_privatelink_reconcile,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
            (
                "ensure",
                slurm_accounting_privatelink_ensure,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
        ],
    )
    register_group_commands(
        registry,
        "cost-reporting",
        "Incremental account cost reporting and explicit inventory setup.",
        [("produce", cost_reporting_produce, required_policy(supports_json=True, long_running=True)),
         ("sources", cost_reporting_sources, required_policy(supports_json=True)),
         ("source-metadata", cost_reporting_source_metadata, required_policy(supports_json=True)),
         ("ensure-inventory", cost_reporting_ensure_inventory, required_policy(supports_json=True, mutates_state=True))],
    )
    register_group_commands(
        registry,
        "cost-centers",
        "Global cost-center registry helpers.",
        [
            ("health", cost_centers_health, required_policy(supports_json=True)),
            (
                "ensure-registry",
                cost_centers_ensure_registry,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
            (
                "create",
                cost_centers_create,
                required_policy(supports_json=True, mutates_state=True),
            ),
            (
                "ensure-active",
                cost_centers_ensure_active,
                required_policy(supports_json=True, mutates_state=True),
            ),
            (
                "edit",
                cost_centers_edit,
                required_policy(supports_json=True, mutates_state=True),
            ),
            (
                "disable",
                cost_centers_disable,
                required_policy(supports_json=True, mutates_state=True),
            ),
            ("inspect-active", cost_centers_inspect_active, REQUIRED_JSON),
            ("show", cost_centers_show, REQUIRED_JSON),
            ("list", cost_centers_list, REQUIRED_JSON),
            ("usage", cost_centers_usage, REQUIRED_JSON),
            (
                "put-usage",
                cost_centers_put_usage,
                required_policy(supports_json=True, mutates_state=True),
            ),
            (
                "refresh-usage",
                cost_centers_refresh_usage,
                required_policy(
                    supports_json=True,
                    mutates_state=True,
                    long_running=True,
                ),
            ),
            (
                "ensure-cur-export",
                cost_centers_ensure_cur_export,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
        ],
    )
    register_group_commands(
        registry,
        "cost-controls",
        "Read-only cluster-budget and cost-center status.",
        [
            (
                "status",
                cost_controls_status_command,
                required_policy(supports_json=True),
            ),
        ],
    )
    register_group_commands(
        registry,
        "cluster",
        "ParallelCluster inspection helpers.",
        [
            ("list", cluster_list, REQUIRED_JSON),
            ("jobs", cluster_jobs, REQUIRED_JSON),
            ("monitor", cluster_monitor, required_policy(supports_json=True, long_running=True)),
            ("describe", cluster_describe, REQUIRED_JSON),
            ("inspect", cluster_inspect, REQUIRED_JSON),
            (
                "max-count",
                cluster_max_count,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
            (
                "exclude-instance-types",
                cluster_exclude_instance_types,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
            (
                "update-queues",
                cluster_update_queues,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
            ("wait", cluster_wait, REQUIRED_LONG_RUNNING),
            ("wait-sequencing-inputs", cluster_wait_sequencing_inputs,
             required_policy(supports_json=True, mutates_state=True, long_running=True)),
            (
                "compute-fleet",
                cluster_compute_fleet,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
            (
                "tags",
                cluster_tags,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
            (
                "repair-linked-fsx-tags",
                cluster_repair_linked_fsx_tags,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
        ],
    )
    register_group_commands(
        registry,
        "headnode",
        "Headnode bootstrap and shell-context helpers.",
        [
            ("init", headnode_init, REQUIRED_MUTATING_INTERACTIVE),
            (
                "connect",
                headnode_connect,
                required_policy(supports_json=True, interactive=True),
            ),
            ("info", headnode_info, REQUIRED_JSON),
            (
                "run",
                headnode_run,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
            ("jobs", headnode_jobs, required_policy()),
            ("system-info", headnode_system_info, REQUIRED_JSON),
            ("fsx-usage", headnode_fsx_usage, REQUIRED_JSON),
            ("analysis-roots", headnode_analysis_roots, REQUIRED_JSON),
            ("dayoa-controllers", headnode_dayoa_controllers, REQUIRED_JSON),
            ("scheduler-snapshot", headnode_scheduler_snapshot, REQUIRED_JSON),
            ("runtime-identity", headnode_runtime_identity, REQUIRED_JSON),
            (
                "controller-evidence",
                headnode_controller_evidence,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
            (
                "dayoa-controller-action",
                headnode_dayoa_controller_action,
                required_policy(supports_json=True, mutates_state=True),
            ),
            (
                "slurm-job-action",
                headnode_slurm_job_action,
                required_policy(supports_json=True, mutates_state=True),
            ),
            (
                "slurm-drain",
                headnode_slurm_drain,
                required_policy(supports_json=True, mutates_state=True),
            ),
            ("upload", headnode_upload, required_policy(supports_json=True, long_running=True)),
            ("download", headnode_download, required_policy(supports_json=True, long_running=True)),
            ("configure", headnode_configure, REQUIRED_MUTATING_LONG_RUNNING),
            ("configure-dragen", headnode_configure_dragen, REQUIRED_MUTATING_LONG_RUNNING),
        ],
    )
    register_group_commands(
        registry,
        "samples",
        "Sample staging helpers.",
        [
            ("stage", samples_stage, REQUIRED_MUTATING_LONG_RUNNING),
            (
                "materialize-cg-slim",
                samples_materialize_cg_slim,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
            ("run", samples_run, REQUIRED_MUTATING_LONG_RUNNING),
        ],
    )
    register_group_commands(
        registry,
        "identities",
        "Provider-neutral local manifest identity receipts; never contacts an identity service.",
        [
            ("validate", identities_validate, REQUIRED_JSON),
            ("plan", identities_plan, REQUIRED_JSON),
            (
                "apply",
                identities_apply,
                required_policy(supports_json=True, mutates_state=True),
            ),
            ("status", identities_status, REQUIRED_JSON),
            (
                "evidence",
                identities_evidence,
                required_policy(supports_json=True, mutates_state=True),
            ),
        ],
    )
    register_group_commands(
        registry,
        "overview",
        "Typed read-only regional operational snapshots.",
        [
            (
                "snapshot",
                overview_snapshot_command,
                required_policy(supports_json=True, long_running=True),
            ),
        ],
    )
    register_group_commands(
        registry,
        "prompt",
        "Private cached DYEC status for opt-in shell prompts.",
        [
            (
                "configure",
                prompt_configure_command,
                required_policy(supports_json=True, mutates_state=True),
            ),
            (
                "refresh",
                prompt_refresh_command,
                required_policy(
                    supports_json=True,
                    mutates_state=True,
                    long_running=True,
                ),
            ),
        ],
    )
    from daylily_ec.results_operations_cli import (
        results_drain, results_resume, tests_results_cache_release, workflow_release_cache,
    )

    register_group_commands(
        registry,
        "workflow",
        "Headnode workflow helpers.",
        [
            ("release-cache", workflow_release_cache, required_policy(supports_json=True, mutates_state=True)),
            ("results-drain", results_drain, required_policy(supports_json=True, mutates_state=True)),
            ("results-resume", results_resume, required_policy(supports_json=True, mutates_state=True)),
            ("launch", workflow_launch, required_policy(supports_json=True, mutates_state=True, long_running=True)),
            ("status", workflow_status, REQUIRED_JSON),
            ("reconcile-launch", workflow_reconcile_launch, REQUIRED_JSON),
            ("repair-cost-context", workflow_repair_cost_context,
             required_policy(supports_json=True, mutates_state=True, long_running=True)),
            ("reconcile-failed-attempt", workflow_reconcile_failed_attempt,
             required_policy(supports_json=True, mutates_state=True)),
            ("logs", workflow_logs, required_policy()),
            (
                "collect-benchmarks",
                workflow_collect_benchmarks,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
            ("benchmark-report", workflow_benchmark_report, REQUIRED_JSON),
            ("stop", workflow_stop, required_policy(supports_json=True, mutates_state=True)),
        ],
    )
    register_group_commands(
        registry,
        "repositories",
        "Repository catalog and blessed analysis command helpers.",
        [
            ("commands", repositories_commands, EXEMPT_JSON),
            (
                "deploy-key-secret-status",
                repositories_deploy_key_secret_status,
                REQUIRED_JSON,
            ),
        ],
    )
    register_group_commands(
        registry,
        "catalog",
        "Command-catalog discovery, rendering, and quick-launch helpers.",
        [
            ("list", catalog_list, EXEMPT_JSON),
            ("show", catalog_show, EXEMPT_JSON),
            ("campaign-check", catalog_campaign_check, REQUIRED_JSON),

            ("alternatives", catalog_alternatives, EXEMPT_JSON),
            ("validation-compare", catalog_validation_compare, REQUIRED_JSON),
            (
                "prepare-inputs", catalog_prepare_inputs,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
            ("render", catalog_render, EXEMPT_JSON),
            (
                "launch",
                catalog_launch,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
            (
                "quick-launch",
                catalog_launch,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
        ],
    )
    register_group_commands(
        registry,
        "tests",
        "Local and cluster prep-test helpers.",
        [
            ("pytest", tests_pytest, REQUIRED_LONG_RUNNING),
            (
                "command-catalog",
                tests_command_catalog,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
            (
                "results-cache-release",
                tests_results_cache_release,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
            (
                "command-catalog-performance",
                tests_command_catalog_performance,
                EXEMPT_JSON,
            ),
        ],
    )
    register_group_commands(
        registry,
        "exports",
        "Explicit FSx output DRA export helpers.",
        [
            ("history", exports_history, required_policy(supports_json=True)),
            ("prepare", exports_prepare, required_policy(supports_json=True, mutates_state=True)),
            ("recover-failed-claim", exports_recover_failed_claim, required_policy(supports_json=True, mutates_state=True)),

            ("status", exports_status, required_policy(supports_json=True, mutates_state=True)),
            ("changes", exports_changes, required_policy(supports_json=True)),
            (
                "preflight",
                exports_preflight,
                required_policy(supports_json=True),
            ),
            (
                "inspect",
                exports_inspect,
                required_policy(supports_json=True, mutates_state=True),
            ),
            (
                "reconcile-directory-metadata",
                exports_reconcile_directory_metadata,
                required_policy(supports_json=True, mutates_state=True, long_running=True),

            ),
            (
                "attach",
                exports_attach,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
            (
                "run",
                exports_run,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
            (
                "transfer",
                exports_transfer,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
            (
                "cleanup",
                exports_cleanup,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
            (
                "detach",
                exports_detach,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
        ],
    )
    register_group_commands(
        registry,
        "runtime-cache",
        "DRA-only preservation of cluster-scoped runtime caches.",
        [
            (
                "export",
                runtime_cache_export,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
        ],
    )
    register_group_commands(
        registry,
        "mounts",
        "FSx run-directory mount helpers.",
        [
            ("list", mounts_list, REQUIRED_JSON),
            ("admission", mounts_admission, REQUIRED_JSON),
            (
                "create",
                mounts_create,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
            ("describe", mounts_describe, REQUIRED_JSON),
            (
                "delete",
                mounts_delete,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
            ("verify", mounts_verify, required_policy(supports_json=True, long_running=True)),
            (
                "release-cache",
                mounts_release_cache,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
            (
                "release-staging-cache",
                mounts_release_staging_cache,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
        ],
    )
    register_group_commands(
        registry,
        "mount",
        "Run-directory mount aliases.",
        [
            (
                "rundir",
                mount_rundir,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            )
        ],
    )
    register_group_commands(
        registry,
        "state",
        "Local Daylily state inspection helpers.",
        [
            ("list", state_list, EXEMPT_JSON),
            ("show", state_show, EXEMPT_JSON),
            ("recover-create", state_recover_create, required_policy(supports_json=True, mutates_state=True)),
            ("finalize-accounting", state_finalize_accounting, required_policy(supports_json=True, mutates_state=True)),
        ],
    )
    register_group_commands(
        registry,
        "shell",
        "Opt-in shell integration generated from the active DYEC runtime.",
        [("init", shell_init_command, required_policy())],
    )
    register_group_commands(
        registry,
        "theme",
        "DYEC-local semantic color themes.",
        [
            ("list", theme_list_command, required_policy()),
            ("preview", theme_preview_command, required_policy()),
            (
                "set",
                theme_set_command,
                required_policy(mutates_state=True),
            ),
        ],
    )
    register_group_commands(
        registry,
        "theme/terminal",
        "Explicit supported-terminal background tinting.",
        [
            (
                "apply",
                theme_terminal_apply_command,
                required_policy(mutates_state=True, interactive=True),
            ),
            (
                "restore",
                theme_terminal_restore_command,
                required_policy(mutates_state=True, interactive=True),
            ),
        ],
    )
    register_group_commands(
        registry,
        "analysis",
        "Analysis-root visit logging and ownership guards.",
        [
            (
                "status",
                analysis_status,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
            (
                "snapshot-artifacts",
                analysis_snapshot_artifacts,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
            (
                "snapshot-inputs",
                analysis_snapshot_inputs,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
            ("visit", analysis_visit, required_policy(supports_json=True, mutates_state=True)),
            ("guard", analysis_guard, required_policy(mutates_state=True)),
        ],
    )
    register_group_commands(
        registry,
        "command",
        "Command-family progress and artifact inspection.",
        [
            (
                "sample-stats",
                command_sample_stats,
                required_policy(supports_json=True, mutates_state=True, long_running=True),
            ),
        ],
    )
    register_group_commands(
        registry,
        "analysis/lock",
        "Analysis-root write-lock helpers.",
        [
            ("status", analysis_lock_status, required_policy(supports_json=True)),
            (
                "acquire",
                analysis_lock_acquire,
                required_policy(supports_json=True, mutates_state=True),
            ),
            (
                "release",
                analysis_lock_release,
                required_policy(supports_json=True, mutates_state=True),
            ),
            (
                "heartbeat",
                analysis_lock_heartbeat,
                required_policy(supports_json=True, mutates_state=True),
            ),
            (
                "takeover",
                analysis_lock_takeover,
                required_policy(supports_json=True, mutates_state=True),
            ),
        ],
    )
    from daylily_ec.fsx_cli import register as register_fsx

    register_fsx(registry)
    from daylily_ec.collection_snapshot_cli import register as register_collection_snapshot
    register_collection_snapshot(registry)
    from daylily_ec.regional_admission_cli import register as register_regional_admission
    register_regional_admission(registry)
    register_group_commands(registry, "billing-cache", "Shared paid billing-read safeguards.", [
        ("initialize", billing_cache_initialize, required_policy(supports_json=True, mutates_state=True)),
        ("status", billing_cache_status, EXEMPT_JSON),
    ])
    alphabetize_registry(registry)


class _AlphabeticalTyperGroup(typer.core.TyperGroup):
    """Render command and subgroup names in one deterministic alphabetic order."""

    def list_commands(self, ctx: click.Context) -> list[str]:
        return sorted(
            super().list_commands(ctx),
            key=lambda command_name: (command_name.casefold(), command_name),
        )


class _AlphabeticalCliCoreRootGroup(_CliCoreRootGroup):
    """Preserve cli-core-yo runtime bootstrapping while sorting root help."""

    def list_commands(self, ctx: click.Context) -> list[str]:
        return sorted(
            super().list_commands(ctx),
            key=lambda command_name: (command_name.casefold(), command_name),
        )


def _install_alphabetical_help_order(target_app: typer.Typer) -> None:
    """Apply the help-order renderer to the root and every nested command group."""
    target_app.info.cls = _AlphabeticalCliCoreRootGroup

    def _install_nested(typer_app: typer.Typer) -> None:
        for group_info in typer_app.registered_groups:
            nested_app = group_info.typer_instance
            if nested_app is None:
                raise RuntimeError("DYEC command group is missing its Typer application.")
            nested_app.info.cls = _AlphabeticalTyperGroup
            _install_nested(nested_app)

    _install_nested(target_app)


def _build_cli_app() -> typer.Typer:
    target_app = create_app(spec)
    _install_alphabetical_help_order(target_app)
    _install_dayec_version_option(target_app)
    return target_app


app = _build_cli_app()


def _run_cli(argv: Optional[List[str]] = None) -> int:
    """Run the CLI and preserve command callback integer return codes."""
    _reset_cli_core_runtime()
    from daylily_ec.version_policy import reset_version_policy
    reset_version_policy()
    args = list(argv if argv is not None else sys.argv[1:])
    prior_strict = os.environ.get("DYEC_STRICT_VERSION_CHECKS")
    try:
        cli_app = _build_cli_app()
        result = cli_app(args, standalone_mode=False)
        return result if isinstance(result, int) else 0
    except click.exceptions.NoArgsIsHelpError:
        return 0
    except click.ClickException as exc:
        exc.show(file=sys.stderr)
        return exc.exit_code
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 0
    except CliCoreYoError as exc:
        output.error(str(exc))
        return exc.exit_code
    except KeyboardInterrupt:
        return 130
    except Exception as exc:  # pragma: no cover - exercised only on unexpected failures
        if os.environ.get("CLI_CORE_YO_DEBUG") == "1":
            traceback.print_exc(file=sys.stderr)
        output.error(f"Unexpected error: {exc}")
        return 1
    finally:
        if prior_strict is None:
            os.environ.pop("DYEC_STRICT_VERSION_CHECKS", None)
        else:
            os.environ["DYEC_STRICT_VERSION_CHECKS"] = prior_strict


def main() -> None:
    raise SystemExit(_run_cli())


if __name__ == "__main__":
    main()
