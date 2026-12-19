"""Public FSx telemetry commands. Read-only by default; no automatic profiling."""
from __future__ import annotations

import json
from pathlib import Path
from typing import List, Optional
from datetime import datetime

import typer
from cli_core_yo import output
from cli_core_yo.runtime import get_context

from daylily_ec import fsx_telemetry as telemetry
from daylily_ec._registry_v2 import register_group_commands, required_policy


def validate_output(output_file):
    if not output_file:
        return
    path = Path(output_file).expanduser()
    resolved = path.resolve()
    if resolved == Path("/fsx/analysis_results") or Path("/fsx/analysis_results") in resolved.parents:
        raise typer.BadParameter("save locally, or use an analysis-lock-guarded caller to persist stdout in an analysis root")
    if path.exists() or path.is_symlink():
        raise typer.BadParameter("output file already exists; choose a fresh receipt path")
    if not path.parent.is_dir():
        raise typer.BadParameter("output parent directory must already exist")


def emit(payload, output_file):
    validate_output(output_file)
    if output_file:
        path = Path(output_file).expanduser()
        with path.open("x", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True, allow_nan=False)
            handle.write("\n")
    if get_context().json_mode:
        output.emit_json(payload)
        return
    identity = payload.get("identity", {})
    typer.echo(f"FSx {identity.get('filesystem_id', 'NA')}  cluster={identity.get('cluster', 'NA')}  health={payload.get('health', {}).get('status', 'UNKNOWN')}")
    if "start_utc" in payload:
        typer.echo(f"Window {payload['start_utc']} to {payload['end_utc']} | buckets={payload['period_seconds']}s | shared filesystem context")
    rows = payload.get("metrics", {}).get("series", [])
    if rows:
        typer.echo(f"{'METRIC':43} {'TARGET':20} {'STAT/UNIT':16} {'LATEST':>13} {'RATE/s':>13} {'COVERAGE':>9}")
        for row in rows:
            rate = row["points"][-1]["per_second"] if row["points"] else None
            value = row["latest_value"]
            target = ','.join(d['Name'] + '=' + d['Value'] for d in row['dimensions'] if d['Name'] != 'FileSystemId') or 'filesystem'
            typer.echo(f"{row['metric']:43} {target:20} {row['statistic'] + '/' + row['unit']:16} {str(value if value is not None else 'NA'):>13} {str(round(rate, 2) if rate is not None else 'NA'):>13} {row['coverage_fraction']:>8.1%}")
            typer.echo(f"  Latest bucket: {row['latest_bucket_utc'] or 'NA'}")
        typer.echo("Rates use bytes/s or operations/s. Missing buckets are not zero; gauges are not summed.")
    typer.echo(f"Metric coverage: {payload.get('metrics', {}).get('measurement_status', 'not requested')}")
    for row in payload.get("clients", []):
        typer.echo(f"Client {row['instance_id']}: {row.get('health', 'UNKNOWN')} | {row.get('measurement_status')} | {','.join(row.get('reasons', []))}")
        for state in row.get("import_states", []):
            typer.echo(f"  {state['source']}: {state['state']}")
        if payload.get("operation") == "profiling_inspect":
            typer.echo(json.dumps(row.get("profiling", {"measurement_status": "unavailable"}), indent=2))
    for finding in payload.get("health", {}).get("findings", []):
        typer.echo(json.dumps(finding))
    if "profiling" in payload:
        typer.echo(json.dumps(payload["profiling"], indent=2))
    if output_file:
        typer.echo(f"Saved receipt: {output_file}")


def run(**kwargs):
    output_file = kwargs.pop("output_file")
    # Refuse an existing destination before making provider requests.
    validate_output(output_file)
    try:
        payload = telemetry.collect(**kwargs)
        emit(payload, output_file)
        if payload["metrics"]["measurement_status"] == "unavailable":
            raise typer.Exit(2)
        return payload
    except (ValueError, OSError) as exc:
        raise typer.BadParameter(str(exc)) from exc


def stats(
    cluster: str = typer.Option(..., "--cluster"),
    profile: str = typer.Option(..., "--profile"),
    region: str = typer.Option(..., "--region"),
    filesystem_id: Optional[str] = typer.Option(None, "--filesystem-id"),
    window: str = typer.Option("30m", "--window"),
    period: int = typer.Option(60, "--period", help="CloudWatch bucket seconds."),
    output_file: Optional[str] = typer.Option(None, "--output-file"),
):
    """Recent CloudWatch throughput, operations, capacity and metadata context."""
    run(cluster=cluster, profile=profile, region=region, filesystem_id=filesystem_id,
        window=window, start=None, end=None, period=period, instance_ids=[], include_clients=False, output_file=output_file)


def describe(
    profile: str = typer.Option(..., "--profile"),
    region: str = typer.Option(..., "--region"),
    account_id: str = typer.Option(..., "--account-id", help="Exact expected AWS account."),
    filesystem_id: str = typer.Option(..., "--filesystem-id", help="Exact FSx ID; no cluster lookup."),
    output_file: Optional[str] = typer.Option(None, "--output-file"),
):
    """Read exact filesystem presence/lifecycle even after its cluster is gone."""
    from daylily_ec.aws.fsx_describe import SCHEMA, describe_exact_fsx
    from daylily_ec.native_errors import exception_detail
    validate_output(output_file)
    try:
        payload = describe_exact_fsx(profile=profile, region=region,
                                     account_id=account_id, filesystem_id=filesystem_id)
    except Exception as exc:
        failure = {"schema_version": SCHEMA, "ok": False, "operation": "describe",
                   "state": "UNKNOWN", "exists": None, "read_only": True,
                   "profile": profile, "region": region, "account_id": account_id,
                   "filesystem_id": filesystem_id,
                   "error": "Exact identity-bound provider read failed; absence is not established.",
                   "error_detail": exception_detail(exc)}
        if get_context().json_mode:
            output.emit_json(failure)
        else:
            typer.echo(f"{failure['error']} {failure['error_detail']}", err=True)
        raise typer.Exit(2)
    if output_file:
        with Path(output_file).expanduser().open("x", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
    if get_context().json_mode:
        output.emit_json(payload)
    else:
        typer.echo(f"FSx {filesystem_id}: {payload['state']} in {account_id}/{region}")


def history(
    cluster: str = typer.Option(..., "--cluster"),
    profile: str = typer.Option(..., "--profile"),
    region: str = typer.Option(..., "--region"),
    start: str = typer.Option(..., "--start", help="Inclusive timestamp with UTC offset, aligned to period."),
    end: str = typer.Option(..., "--end", help="Exclusive timestamp with UTC offset, aligned to period."),
    period: int = typer.Option(300, "--period"),
    filesystem_id: Optional[str] = typer.Option(None, "--filesystem-id"),
    output_file: Optional[str] = typer.Option(None, "--output-file"),
):
    """Preserve exact historical buckets and coverage; at most 14 days / 1440 buckets."""
    run(cluster=cluster, profile=profile, region=region, filesystem_id=filesystem_id,
        window=None, start=start, end=end, period=period, instance_ids=[], include_clients=False, output_file=output_file)


def expand(
    profile: str = typer.Option(..., "--profile"),
    region: str = typer.Option(..., "--region"),
    account_id: str = typer.Option(..., "--account-id", help="Exact expected AWS account."),
    filesystem_id: str = typer.Option(..., "--filesystem-id", help="Exact Lustre FSx ID."),
    storage_capacity_gib: int = typer.Option(..., "--storage-capacity-gib", min=1, help="Desired total capacity in GiB, not an increment."),
    client_request_token: str = typer.Option(..., "--client-request-token", help="Stable token for this exact native expansion request."),
    output_file: Optional[str] = typer.Option(None, "--output-file"),
):
    """Request a Lustre capacity increase; keep native asynchronous outcome distinct."""
    from daylily_ec.aws.fsx_expand import SCHEMA, expand_exact_fsx
    from daylily_ec.native_errors import exception_detail

    validate_output(output_file)
    try:
        payload = expand_exact_fsx(
            profile=profile, region=region, account_id=account_id, filesystem_id=filesystem_id,
            storage_capacity_gib=storage_capacity_gib, client_request_token=client_request_token,
        )
    except Exception as exc:
        failure = {"schema_version": SCHEMA, "ok": False, "operation": "expand",
                   "status": "ERROR", "profile": profile, "region": region,
                   "account_id": account_id, "filesystem_id": filesystem_id,
                   "requested_capacity_gib": storage_capacity_gib,
                   "client_request_token": client_request_token,
                   "error_detail": exception_detail(exc)}
        if get_context().json_mode:
            output.emit_json(failure)
        else:
            typer.echo(f"FSx expansion failed: {failure['error_detail']}", err=True)
        raise typer.Exit(2)
    # AWS administrative action timestamps are datetime values.
    payload = json.loads(json.dumps(payload, default=str))
    if get_context().json_mode:
        output.emit_json(payload)
    else:
        typer.echo(f"FSx {filesystem_id}: {payload['status']} — {payload['previous_capacity_gib']} → {storage_capacity_gib} GiB")
    if output_file:
        with Path(output_file).expanduser().open("x", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")


def health(
    cluster: str = typer.Option(..., "--cluster"),
    profile: str = typer.Option(..., "--profile"),
    region: str = typer.Option(..., "--region"),
    instance_id: List[str] = typer.Option([], "--instance-id", help="Repeat for explicit running cluster members; omitted selects the exact headnode."),
    window: str = typer.Option("30m", "--window"),
    period: int = typer.Option(60, "--period"),
    filesystem_id: Optional[str] = typer.Option(None, "--filesystem-id"),
    output_file: Optional[str] = typer.Option(None, "--output-file"),
):
    """Observe selected clients and filesystem context without changing mounts or jobs."""
    payload = run(cluster=cluster, profile=profile, region=region, filesystem_id=filesystem_id,
                  window=window, start=None, end=None, period=period, instance_ids=instance_id,
                  include_clients=True, output_file=output_file)
    if payload["health"]["status"] != "NO_OBSERVED_FAULT":
        raise typer.Exit(2)


def clients(
    cluster: str = typer.Option(..., "--cluster"),
    profile: str = typer.Option(..., "--profile"),
    region: str = typer.Option(..., "--region"),
    instance_id: List[str] = typer.Option([], "--instance-id"),
    output_file: Optional[str] = typer.Option(None, "--output-file"),
):
    """One bounded client/mount, job, blocked-process and Slurm capability snapshot."""
    payload = client_payload(cluster, profile, region, instance_id, output_file)
    emit(payload, output_file)
    if payload["health"]["status"] != "NO_OBSERVED_FAULT":
        raise typer.Exit(2)


def client_payload(cluster, profile, region, instance_id, output_file):
    validate_output(output_file)
    context = telemetry.AWSContext.build_region(region, profile=profile)
    identity = telemetry.resolve(context, cluster)
    observations = telemetry.collect_clients(context, identity, telemetry.selected_instances(context, cluster, instance_id), profile, region)
    return {"schema": telemetry.SCHEMA, "identity": identity, "clients": observations,
            "profile": profile, "region": region, "collected_at_utc": telemetry.iso(datetime.now(telemetry.UTC)),
            "health": telemetry.health(identity, {}, observations, client_only=True)}


def profiling_inspect(
    cluster: str = typer.Option(..., "--cluster"),
    profile: str = typer.Option(..., "--profile"),
    region: str = typer.Option(..., "--region"),
    instance_id: List[str] = typer.Option([], "--instance-id"),
    output_file: Optional[str] = typer.Option(None, "--output-file"),
):
    """Report deployed accounting settings and plugin files on selected nodes."""
    payload = client_payload(cluster, profile, region, instance_id, output_file)
    payload["operation"] = "profiling_inspect"
    for row in payload["clients"]:
        observed = row.setdefault("profiling", {})
        plugins = observed.get("plugins", [])
        missing = [name for name in ("acct_gather_filesystem_lustre.so", "acct_gather_profile_hdf5.so")
                   if not any(Path(item.get("path", "")).name == name and item.get("present") is True
                              for item in plugins)]
        observed["activation_readiness"] = {
            "status": "BLOCKED" if missing else "PREREQUISITES_NOT_VERIFIED",
            "missing_or_unobserved_plugins": missing,
            "scope": "selected_node_only",
            "remaining_requirements": ["Verify shared profile directory permissions and capacity on every participating node.",
                                       "Deploy through the owning ParallelCluster configuration with an explicit rollout and rollback plan."],
            "activation_performed": False,
        }
    emit(payload, output_file)
    if any(row.get("profiling", {}).get("measurement_status") != "complete" for row in payload["clients"]):
        raise typer.Exit(2)


def diagnose(
    cluster: str = typer.Option(..., "--cluster"),
    profile: str = typer.Option(..., "--profile"),
    region: str = typer.Option(..., "--region"),
    output_file: str = typer.Option(..., "--output-file", help="Fresh local JSON diagnostic receipt path."),
    instance_id: List[str] = typer.Option([], "--instance-id"),
    window: str = typer.Option("30m", "--window"),
    period: int = typer.Option(60, "--period"),
):
    """Save a bounded cloud/client diagnostic bundle, including accessible recent kernel events."""
    payload = run(cluster=cluster, profile=profile, region=region, filesystem_id=None,
                  window=window, start=None, end=None, period=period, instance_ids=instance_id,
                  include_clients=True, output_file=output_file)
    if payload["health"]["status"] != "NO_OBSERVED_FAULT":
        raise typer.Exit(2)


def profiling_plan(
    backend: str = typer.Option(..., "--backend", help="Explicit supported backend: hdf5."),
    shared_directory: str = typer.Option(..., "--shared-directory", help="Dedicated absolute shared profiling directory; capacity/access must be verified before activation."),
    frequency: int = typer.Option(300, "--frequency", help="Filesystem sample interval in seconds; minimum five minutes."),
    output_file: Optional[str] = typer.Option(None, "--output-file"),
):
    """Emit a reviewable optional Slurm profiling configuration; never activate it."""
    if backend != "hdf5" or frequency < 300 or frequency > 3600:
        raise typer.BadParameter("backend must be hdf5; frequency must be 300..3600 seconds")
    if not shared_directory.startswith("/") or any(c in shared_directory for c in "\r\n\t #") or ".." in Path(shared_directory).parts:
        raise typer.BadParameter("shared directory must be an explicit absolute path without whitespace, # or traversal")
    payload = {"schema": "dyec.fsx.profiling_plan.v1", "status": "PLAN_ONLY", "activation_performed": False,
               "profiling": {"backend": backend, "datasets": ["Reads", "ReadMB", "Writes", "WriteMB"],
                  "scope": "node-wide mounted Lustre counters associated with a job interval; not exclusive per-rule FSx I/O",
                  "slurm_conf_settings": {"AcctGatherFilesystemType": "acct_gather_filesystem/lustre", "AcctGatherProfileType": "acct_gather_profile/hdf5"},
                  "filesystem_frequency_seconds": frequency,
                  "frequency_instruction": "Set filesystem=" + str(frequency) + " in JobAcctGatherFrequency; preserve existing task/energy/network frequencies.",
                  "acct_gather_conf_settings": {"ProfileHDF5Dir": shared_directory, "ProfileHDF5Default": "None"},
                  "job_opt_in_instruction": "After infrastructure readiness and deployment, request Lustre profiling explicitly using the deployed sbatch --profile option. Do not add submission flags when profiling is unavailable.",
                  "activation_requirements": ["Inspect the deployed Slurm version and compiled plugins on head and compute nodes.", "Verify dedicated directory ownership, shared visibility, capacity and retention policy.", "Integrate through the owning ParallelCluster/Slurm deployment configuration, preserving existing settings.", "Schedule explicit daemon configuration rollout; do not edit a running controller or auto-restart Slurm.", "Record rollback configuration and measure observation overhead under separately authorized validation."]}}
    emit(payload, output_file)


def network(
    cluster: str = typer.Option(..., "--cluster", help="Exact ParallelCluster name."),
    region: str = typer.Option(..., "--region", help="Exact AWS region."),
    profile: Optional[str] = typer.Option(None, "--profile"),
    filesystem_id: Optional[str] = typer.Option(None, "--filesystem-id", help="Explicit FSx ID for externally attached storage."),
    repair: bool = typer.Option(False, "--repair", help="Add missing scoped rules to unambiguous stack-owned groups and verify readback."),
    output_file: Optional[str] = typer.Option(None, "--output-file"),
):
    """Inspect all TCP Lustre directions for instances and future launch templates."""
    from daylily_ec.aws.fsx_network import ensure_cluster
    validate_output(output_file)
    try:
        payload = ensure_cluster(cluster=cluster, region=region, profile=profile,
                                 filesystem_id=filesystem_id, repair=repair)
    except Exception as exc:
        raise typer.BadParameter(f"FSx network observation/repair failed: {exc}") from exc
    if output_file:
        with Path(output_file).expanduser().open("x") as handle:
            json.dump(payload, handle, indent=2, default=str)
            handle.write("\n")
    if get_context().json_mode:
        output.emit_json(payload)
    else:
        typer.echo(f"FSx TCP network {payload['status']}: {cluster}; {len(payload['gaps'])} initial gaps; {len(payload['changes'])} rules added")
        typer.echo(payload["scope"])
        for gap in payload["gaps"]:
            typer.echo(json.dumps(gap))
    if payload["status"] != "PASS":
        raise typer.Exit(2)


def register(registry):
    from daylily_ec.fsx_node_health_cli import register as register_node_health
    policy = required_policy(supports_json=True, long_running=True)
    register_group_commands(registry, "fsx", "Bounded FSx statistics, history and selected-client health.", [
        ("describe", describe, required_policy(supports_json=True)),
        ("expand", expand, required_policy(supports_json=True, mutates_state=True)),
        ("stats", stats, policy), ("history", history, policy), ("health", health, policy),
        ("clients", clients, policy), ("diagnose", diagnose, policy),
        ("network", network, policy),
    ])
    register_group_commands(registry, "fsx/profiling", "Optional profiling inspection and explicit configuration planning.", [
        ("inspect", profiling_inspect, policy), ("plan", profiling_plan, required_policy(supports_json=True)),
    ])
    register_node_health(registry)
