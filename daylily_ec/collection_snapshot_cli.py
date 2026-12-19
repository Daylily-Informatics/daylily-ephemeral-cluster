"""Public typed full-collection preservation; ordinary analysis exports unchanged."""
from pathlib import Path
import json
import typer
from cli_core_yo import output
from cli_core_yo.runtime import get_context
from daylily_ec._registry_v2 import register_group_commands, required_policy
from daylily_ec.collection_snapshot import SCHEMA, KIND, run_snapshot, snapshot_identity
from daylily_ec.native_errors import exception_detail


def snapshot_analysis_results(
    profile: str = typer.Option(..., "--profile"),
    region: str = typer.Option(..., "--region"),
    account_id: str = typer.Option(..., "--account-id"),
    cluster_name: str = typer.Option(..., "--cluster-name"),
    fsx_file_system_id: str = typer.Option(..., "--fsx-file-system-id"),
    destination_s3_uri: str = typer.Option(..., "--destination-s3-uri"),
    output_dir: Path = typer.Option(..., "--output-dir", help="Private durable controls outside /fsx/analysis_results."),
    attempt_id: str = typer.Option(None, "--attempt-id", help="Exact retained native attempt; never an invented replacement."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Identity/mapping preflight only; does not capture an extra full manifest."),
    timeout_seconds: int = typer.Option(7200, "--timeout-seconds", min=1),
):
    """Preserve the entire analysis-results namespace with complete native evidence."""
    try:
        identity = snapshot_identity(profile=profile, region=region, account_id=account_id,
            cluster_name=cluster_name, fsx_file_system_id=fsx_file_system_id,
            destination_s3_uri=destination_s3_uri)
        payload = run_snapshot(identity=identity, output_dir=output_dir,
            attempt_id=attempt_id, dry_run=dry_run, timeout_seconds=timeout_seconds)
    except Exception as exc:
        payload = {"schema_version": SCHEMA, "kind": KIND, "ok": False, "status": "BLOCKED",
                   "evidence": {"complete": False, "verified": False},
                   "error_detail": exception_detail(exc)}
    if get_context().json_mode:
        output.emit_json(payload)
    else:
        typer.echo(json.dumps(payload, indent=2, sort_keys=True))
    if payload.get("status") not in {"SUCCEEDED", "PLANNED"}:
        raise typer.Exit(1)


def register(registry):
    register_group_commands(registry, "exports", "Explicit FSx output DRA export helpers.", [
        ("snapshot-analysis-results", snapshot_analysis_results,
         required_policy(supports_json=True, long_running=True, mutates_state=True)),
    ])
