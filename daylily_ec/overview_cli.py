"""CLI callbacks for overview, cost-control, prompt, and shell command groups."""

from __future__ import annotations

import json
from typing import Optional

import click
import typer
from cli_core_yo import output
from cli_core_yo.runtime import get_context

from daylily_ec.cli_context import context_option


def _json_mode() -> bool:
    try:
        return bool(get_context().json_mode)
    except (AttributeError, RuntimeError):
        return False


def _emit(payload: dict[str, object], text: str | None = None) -> None:
    if _json_mode():
        output.emit_json(payload)
    else:
        typer.echo(text if text is not None else json.dumps(payload, indent=2, sort_keys=True))


def _bounded_failure(*, schema_version: str, error_code: str, message: str) -> None:
    payload = {
        "schema_version": schema_version,
        "ok": False,
        "error_code": error_code,
        "message": message,
    }
    if _json_mode():
        output.emit_json(payload)
    else:
        click.echo(message, err=True)
    raise typer.Exit(1)


def overview_snapshot_command(
    profile: Optional[str] = context_option(  # noqa: UP045 - Python 3.9 support
        "aws_profile",
        None,
        "--profile",
        help="Exact AWS CLI profile.",
        required=True,
    ),
    region: Optional[str] = context_option(  # noqa: UP045 - Python 3.9 support
        "aws_region",
        None,
        "--region",
        help="One exact AWS region; no region discovery is performed.",
        required=True,
    ),
) -> None:
    """Return a typed read-only cluster, compute, burn, and alert snapshot."""

    from daylily_ec.overview import OVERVIEW_SNAPSHOT_SCHEMA, build_overview_snapshot

    try:
        payload = build_overview_snapshot(profile=str(profile), region=str(region))
    except Exception:  # noqa: BLE001 - provider diagnostics must remain bounded
        _bounded_failure(
            schema_version=OVERVIEW_SNAPSHOT_SCHEMA,
            error_code="overview_snapshot_unavailable",
            message="The exact regional overview snapshot could not be constructed.",
        )
    _emit(payload)


def cost_controls_status_command(
    cluster: str = typer.Option(..., "--cluster", help="Exact ParallelCluster name."),
    cluster_budget_name: str = typer.Option(
        ...,
        "--cluster-budget-name",
        help="Exact AWS Budget name; must equal the cluster name.",
    ),
    cost_center: str = typer.Option(
        ...,
        "--cost-center",
        help="Exact cost-center registry name.",
    ),
    profile: Optional[str] = context_option(  # noqa: UP045 - Python 3.9 support
        "aws_profile",
        None,
        "--profile",
        help="Exact AWS CLI profile.",
        required=True,
    ),
    region: Optional[str] = context_option(  # noqa: UP045 - Python 3.9 support
        "aws_region",
        None,
        "--region",
        help="Exact cluster and AWS Budget region.",
        required=True,
    ),
) -> None:
    """Inspect one cluster budget and cost center without mutating either."""

    from daylily_ec.cost_controls import (
        COST_CONTROL_STATUS_SCHEMA,
        CostControlStatusError,
        collect_cost_control_status,
    )

    try:
        payload = collect_cost_control_status(
            profile=str(profile),
            region=str(region),
            cluster=cluster,
            cluster_budget_name=cluster_budget_name,
            cost_center_name=cost_center,
        )
    except CostControlStatusError as exc:
        raise typer.BadParameter(str(exc)) from exc
    except Exception:  # noqa: BLE001 - provider diagnostics must remain bounded
        _bounded_failure(
            schema_version=COST_CONTROL_STATUS_SCHEMA,
            error_code="cost_control_status_unavailable",
            message="The exact cost-control status could not be constructed.",
        )
    _emit(payload)


def prompt_configure_command(
    profile: str = typer.Option(..., "--profile", help="Exact AWS CLI profile."),
    region: str = typer.Option(
        ..., "--region", help="One exact AWS region; repeat the command to add another."
    ),
    label: str = typer.Option(..., "--label", help="Short explicit display label."),
) -> None:
    """Add or update one region in the ordered private prompt configuration."""

    from daylily_ec.prompt_status import PromptStatusError, configure_prompt_region

    try:
        payload = configure_prompt_region(profile=profile, region=region, label=label)
    except PromptStatusError as exc:
        raise typer.BadParameter(str(exc)) from exc
    _emit(payload, f"Configured {label} -> {profile}/{region} in {payload['path']}")


def prompt_refresh_command() -> None:
    """Refresh the private prompt cache from explicitly configured regions."""

    from daylily_ec.prompt_status import (
        PromptRefreshLocked,
        PromptStatusError,
        refresh_prompt_cache,
    )

    try:
        payload = refresh_prompt_cache()
    except PromptRefreshLocked:
        _emit(
            {
                "schema_version": "dyec.prompt.refresh.v1",
                "ok": True,
                "status": "already_running",
            },
            "A DYEC prompt refresh is already running.",
        )
        return
    except PromptStatusError as exc:
        raise typer.BadParameter(str(exc)) from exc
    _emit(payload, f"Refreshed {len(payload['regions'])} region(s) in {payload['cache_path']}")


def shell_init_command(
    shell: str = typer.Argument(..., help="Shell name: zsh or bash."),
    prompt: bool = typer.Option(
        False,
        "--prompt",
        help="Emit the opt-in DYEC pre-prompt integration.",
    ),
) -> None:
    """Emit shell code; evaluate it explicitly to install the DYEC prompt hook."""

    from daylily_ec.prompt_status import PromptStatusError, render_shell_init

    if _json_mode():
        raise typer.BadParameter("shell init emits shell code and does not support --json")
    try:
        rendered = render_shell_init(shell, prompt=prompt)
    except PromptStatusError as exc:
        raise typer.BadParameter(str(exc)) from exc
    typer.echo(rendered, nl=False)


__all__ = [
    "cost_controls_status_command",
    "overview_snapshot_command",
    "prompt_configure_command",
    "prompt_refresh_command",
    "shell_init_command",
]
