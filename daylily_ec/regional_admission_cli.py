"""Public native regional create admission inspection and exact reconciliation."""
from __future__ import annotations
import json
import re
import typer
from cli_core_yo import output
from cli_core_yo.runtime import get_context
from daylily_ec._registry_v2 import register_group_commands, required_policy
from daylily_ec.aws.context import AWSContext
from daylily_ec.aws import regional_admission as admission
from daylily_ec.pcluster.runner import list_clusters
from daylily_ec.native_errors import exception_detail


def _context(profile, region, account_id):
    if not profile or not region or not re.fullmatch(r"\d{12}", account_id):
        raise ValueError("explicit profile, target region and account binding are required")
    context = AWSContext.build_region(region, profile=profile)
    if context.account_id != account_id:
        raise ValueError("regional admission caller account does not match")
    return context


def _emit(payload):
    if get_context().json_mode:
        output.emit_json({"ok": True, **payload})
    else:
        typer.echo(json.dumps(payload, indent=2, sort_keys=True))


def _failure(operation, exc):
    payload = {"schema_version": admission.SCHEMA, "ok": False, "operation": operation,
               "error": "Native exact regional admission operation failed closed; reservations remain held.",
               "error_detail": exception_detail(exc)}
    if get_context().json_mode:
        output.emit_json(payload)
    else:
        typer.echo(f"{payload['error']} {payload['error_detail']}", err=True)
    raise typer.Exit(2)


def inspect(
    profile: str = typer.Option(..., "--profile"),
    region: str = typer.Option(..., "--region"),
    account_id: str = typer.Option(..., "--account-id"),
):
    """Read the shared provider/pending union; never reserve, create or release."""
    try:
        context = _context(profile, region, account_id)
        payload = admission.inspect(context, lambda: list_clusters(region, profile=profile))
    except Exception as exc:
        _failure("inspect", exc)
    _emit(payload)


def reconcile_deleted(
    profile: str = typer.Option(..., "--profile"),
    region: str = typer.Option(..., "--region"),
    account_id: str = typer.Option(..., "--account-id"),
    cluster_name: str = typer.Option(..., "--cluster-name"),
    reservation_id: str = typer.Option(..., "--reservation-id"),
    expected_stack_arn: str = typer.Option(..., "--expected-stack-arn"),
):
    """Release one reservation only after exact native full stack deletion proof."""
    try:
        context = _context(profile, region, account_id)
        payload = admission.reconcile_deleted(
            context, lambda: list_clusters(region, profile=profile),
            cluster_name=cluster_name, reservation_id=reservation_id,
            expected_stack_arn=expected_stack_arn,
        )
    except Exception as exc:
        _failure("reconcile_deleted", exc)
    _emit(payload)


def register(registry):
    policy = required_policy(supports_json=True)
    register_group_commands(registry, "admission/regional", "Shared native account/region cluster admission.", [
        ("inspect", inspect, policy), ("reconcile-deleted", reconcile_deleted, policy),
    ])
