"""Bounded read-only FSx observations; no per-rule attribution is inferred."""
from __future__ import annotations

import json
import math
import re
import shlex
from datetime import datetime, timedelta, timezone
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

from botocore.exceptions import BotoCoreError, ClientError

from daylily_ec.aws.context import AWSContext
from daylily_ec.aws.ssm import run_shell

SCHEMA = "dyec.fsx.telemetry.v1"
UTC = timezone.utc
# Metric -> (statistic, unit). Rates are derived only from Sum counters.
METRICS = {
    **{name: ("Sum", "Bytes") for name in (
        "DataReadBytes", "DataWriteBytes", "DiskReadBytes", "DiskWriteBytes",
        "NetworkSentBytes", "NetworkReceivedBytes")},
    **{name: ("Sum", "Count") for name in (
        "DataReadOperations", "DataWriteOperations", "MetadataOperations",
        "DiskReadOperations", "DiskWriteOperations", "FileCreateOperations",
        "FileOpenOperations", "FileDeleteOperations", "StatOperations", "RenameOperations")},
    **{name: ("Maximum", "Percent") for name in (
        "NetworkThroughputUtilization", "FileServerDiskThroughputUtilization",
        "DiskIopsUtilization", "CPUUtilization", "StorageCapacityUtilization",
        "StorageCapacityUtilizationWithCachedWrites")},
    "ClientConnections": ("Average", "Count"),
    "FreeDataStorageCapacity": ("Minimum", "Bytes"),
    "LogicalDiskUsage": ("Average", "Bytes"),
    "PhysicalDiskUsage": ("Average", "Bytes"),
    "AgeOfOldestQueuedMessage": ("Maximum", "Seconds"),
}


def iso(value):
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def utc_time(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamps require a UTC offset or Z")
    return parsed.astimezone(UTC)


def time_window(window, start, end, period, now=None):
    now = now or datetime.now(UTC)
    if period < 60 or period > 3600 or period % 60:
        raise ValueError("period must be a multiple of 60 seconds, between 60 and 3600")
    if window is not None:
        if start or end:
            raise ValueError("use a window OR explicit start/end, not both")
        match = re.fullmatch(r"([1-9][0-9]*)(m|h|d)", window)
        if not match:
            raise ValueError("window must be a positive integer followed by m, h or d")
        seconds = int(match[1]) * {"m": 60, "h": 3600, "d": 86400}[match[2]]
        finish = datetime.fromtimestamp(int(now.timestamp()) // period * period, UTC)
        begin = finish - timedelta(seconds=seconds)
    else:
        if not start or not end:
            raise ValueError("history requires explicit start and end")
        begin, finish = utc_time(start), utc_time(end)
    if not begin < finish <= now or begin < now - timedelta(days=14):
        raise ValueError("window must be ordered, in the past, and within the last 14 days")
    if int(begin.timestamp()) % period or int(finish.timestamp()) % period or begin.microsecond or finish.microsecond:
        raise ValueError("start/end must align with period boundaries; partial buckets are not prorated")
    if (finish - begin).total_seconds() / period > 1440:
        raise ValueError("at most 1440 buckets per series; increase period or narrow the window")
    return begin, finish


def resolve(context, cluster, filesystem_id=None):
    resources = context.client("cloudformation").describe_stack_resources(StackName=cluster)["StackResources"]
    ids = [r["PhysicalResourceId"] for r in resources if r.get("ResourceType") == "AWS::FSx::FileSystem"]
    if len(ids) != 1:
        raise ValueError("cluster must own exactly one FSx filesystem; identity unavailable or ambiguous")
    if filesystem_id and filesystem_id != ids[0]:
        raise ValueError("explicit filesystem ID does not match the cluster-owned filesystem")
    filesystems = context.client("fsx").describe_file_systems(FileSystemIds=ids)["FileSystems"]
    if len(filesystems) != 1 or filesystems[0].get("FileSystemType") != "LUSTRE":
        raise ValueError("expected exactly one cluster-owned Lustre filesystem")
    fs = filesystems[0]
    lustre = fs.get("LustreConfiguration", {})
    if not lustre.get("MountName"):
        raise ValueError("FSx mount identity unavailable")
    return {
        "filesystem_id": ids[0], "cluster": cluster,
        "lifecycle": fs.get("Lifecycle"), "mount_name": lustre["MountName"],
        "deployment_type": lustre.get("DeploymentType"), "storage_type": fs.get("StorageType"),
        "storage_capacity_gib": fs.get("StorageCapacity"),
        "per_unit_throughput_mib_s": lustre.get("PerUnitStorageThroughput"),
        "metadata_configuration": lustre.get("MetadataConfiguration"),
    }


def collect_metrics(client, identity, begin, finish, period):
    fsid = identity["filesystem_id"]
    series = {}
    token = None
    api_messages = []
    for _ in range(20):
        params = dict(Namespace="AWS/FSx", Dimensions=[{"Name": "FileSystemId", "Value": fsid}])
        if token:
            params["NextToken"] = token
        page = client.list_metrics(**params)
        for metric in page.get("Metrics", []):
            name = metric["MetricName"]
            dimensions = sorted(metric.get("Dimensions", []), key=lambda d: d["Name"])
            if name not in METRICS or {d["Name"]: d["Value"] for d in dimensions}.get("FileSystemId") != fsid:
                continue
            key = (name, tuple((d["Name"], d["Value"]) for d in dimensions))
            series[key] = (name, dimensions)
        if len(series) > 200:
            raise ValueError("more than 200 metric series; collection is bounded and refuses truncation")
        token = page.get("NextToken")
        if not token:
            break
    else:
        raise ValueError("FSx metric enumeration exceeded 20 pages")
    queries, records = [], []
    for i, (name, dimensions) in enumerate(sorted(series.values(), key=lambda x: (x[0], str(x[1])))):
        stat, unit = METRICS[name]
        identifier = f"m{i}"
        queries.append({"Id": identifier, "MetricStat": {"Metric": {
            "Namespace": "AWS/FSx", "MetricName": name, "Dimensions": dimensions},
            "Period": period, "Stat": stat}, "ReturnData": True})
        records.append({"id": identifier, "metric": name, "dimensions": dimensions,
                        "statistic": stat, "unit": unit, "scope": "filesystem_context",
                        "points": {}, "api_statuses": [], "messages": []})
    by_id = {r["id"]: r for r in records}
    token = None
    if queries:
        for _ in range(20):
            params = dict(MetricDataQueries=queries, StartTime=begin, EndTime=finish,
                          ScanBy="TimestampAscending", MaxDatapoints=100000)
            if token:
                params["NextToken"] = token
            page = client.get_metric_data(**params)
            api_messages.extend(page.get("Messages", []))
            for item in page.get("MetricDataResults", []):
                row = by_id[item["Id"]]
                row["api_statuses"].append(item.get("StatusCode"))
                row["messages"].extend(item.get("Messages", []))
                if len(item.get("Timestamps", [])) != len(item.get("Values", [])):
                    raise ValueError("CloudWatch returned mismatched timestamps and values")
                for ts, value in zip(item.get("Timestamps", []), item.get("Values", [])):
                    if not math.isfinite(value):
                        raise ValueError("CloudWatch returned a non-finite value")
                    if begin <= ts < finish:
                        if int(ts.timestamp()) % period:
                            raise ValueError("CloudWatch bucket is not aligned to the requested period")
                        key = iso(ts)
                        if key in row["points"] and row["points"][key] != value:
                            raise ValueError("CloudWatch returned conflicting duplicate buckets")
                        row["points"][key] = value
            token = page.get("NextToken")
            if not token:
                break
        else:
            raise ValueError("CloudWatch retrieval exceeded 20 pages; no truncated success")
    expected = int((finish - begin).total_seconds() / period)
    for row in records:
        values = [row["points"][t] for t in sorted(row["points"])]
        complete = len(values) == expected and not row["messages"] and set(row["api_statuses"]) == {"Complete"}
        row.update(expected_buckets=expected, observed_buckets=len(values),
                   coverage_fraction=len(values) / expected,
                   measurement_status="complete" if complete else "partial" if values else "unavailable",
                   latest_value=values[-1] if values else None,
                   latest_bucket_utc=max(row["points"]) if values else None,
                   window_min=min(values) if values else None,
                   window_max=max(values) if values else None,
                   window_total=sum(values) if complete and row["statistic"] == "Sum" else None)
        row["points"] = [{"start_utc": ts, "value": value,
                          "per_second": value / period if row["statistic"] == "Sum" else None}
                         for ts, value in sorted(row["points"].items())]
    present = {row["metric"] for row in records}
    return {"series": records, "metrics_not_advertised": sorted(set(METRICS) - present),
            "series_count": len(records), "scope": "filesystem_context", "api_messages": api_messages,
            "measurement_status": "complete" if records and not api_messages and all(r["measurement_status"] == "complete" for r in records) else "partial" if any(r["points"] for r in records) else "unavailable",
            "not_advertised_reason": "not exposed for this filesystem or not recently published; never interpreted as zero"}


def selected_instances(context, cluster, instance_ids):
    filters = [{"Name": "tag:parallelcluster:cluster-name", "Values": [cluster]},
               {"Name": "instance-state-name", "Values": ["running"]}]
    if not instance_ids:
        filters.append({"Name": "tag:parallelcluster:node-type", "Values": ["HeadNode"]})
    if len(set(instance_ids)) > 32:
        raise ValueError("at most 32 explicit instance IDs")
    kwargs = {"Filters": filters}
    if instance_ids:
        kwargs["InstanceIds"] = list(dict.fromkeys(instance_ids))
    instances = [i for page in context.client("ec2").get_paginator("describe_instances").paginate(**kwargs)
                 for r in page["Reservations"] for i in r["Instances"]]
    if (instance_ids and {i["InstanceId"] for i in instances} != set(instance_ids)) or (not instance_ids and len(instances) != 1):
        raise ValueError("selected running instances do not match the exact cluster ownership")
    return instances


def collect_clients(context, identity, instances, profile, region):
    probe = Path(__file__).with_name("fsx_node_probe.py").read_text()
    script = "python3 - " + shlex.quote(identity["mount_name"]) + " <<'DYEC_FSX_PROBE'\n" + probe + "\nDYEC_FSX_PROBE\n"
    def observe_instance(instance):
        iid = instance["InstanceId"]
        result = None
        try:
            result = run_shell(iid, region, script, profile=profile, as_user="ubuntu", timeout=120,
                               comment="DYEC read-only FSx client and profiling observation")
            if result.response_code != 0 or result.status != "Success":
                raise ValueError("client probe returned nonzero")
            lines = result.stdout.splitlines()
            begin_marker, end_marker = "DYEC_FSX_CLIENT_V1_BEGIN", "DYEC_FSX_CLIENT_V1_END"
            if lines.count(begin_marker) != 1 or lines.count(end_marker) != 1:
                raise ValueError("missing or ambiguous client payload framing")
            begin, end = lines.index(begin_marker), lines.index(end_marker)
            if end != begin + 2:
                raise ValueError("expected exactly one framed JSON payload line")
            observation = json.loads(lines[begin + 1])
            if observation.get("schema") != "dyec.fsx.client.v1":
                raise ValueError("unexpected client observation schema")
            return {"instance_id": iid, **observation,
                    "ssm_command_id": result.command_id,
                    "transport_preamble_lines": begin,
                    "transport_postamble_lines": len(lines) - end - 1}
        except Exception as exc:
            return {"instance_id": iid, "measurement_status": "unavailable",
                    "health": "UNKNOWN", "reasons": [type(exc).__name__ + ": client observation unavailable"],
                    "error_detail": str(exc)[:1000],
                    "ssm_command_id": result.command_id if result is not None else None,
                    "transport_stdout_excerpt": result.stdout[:2000] if result is not None else None,
                    "transport_stderr_excerpt": result.stderr[:2000] if result is not None else None}
    with ThreadPoolExecutor(max_workers=4) as pool:
        return list(pool.map(observe_instance, instances))


def health(identity, metrics, clients, *, client_only=False):
    findings = []
    if identity["lifecycle"] != "AVAILABLE":
        findings.append({"kind": "filesystem_lifecycle", "severity": "warning", "value": identity["lifecycle"]})
    for row in metrics.get("series", []):
        if row["unit"] == "Percent" and row["window_max"] is not None and row["window_max"] >= 90:
            findings.append({"kind": "capacity_pressure", "severity": "warning", "metric": row["metric"],
                             "dimensions": row["dimensions"], "maximum_percent": row["window_max"],
                             "threshold_percent": 90, "scope": "requested_history_window"})
    for row in clients:
        if row.get("health") == "DEGRADED":
            findings.append({"kind": "client_health", "severity": "warning", "instance_id": row["instance_id"],
                             "reasons": row.get("reasons", [])})
    complete = (client_only or metrics.get("measurement_status") == "complete") and clients and all(r.get("health") == "NO_OBSERVED_FAULT" for r in clients)
    return {"status": "DEGRADED" if findings else "NO_OBSERVED_FAULT" if complete else "UNKNOWN",
            "findings": findings, "scope": "selected clients only" if client_only else "selected clients and requested CloudWatch window only",
            "telemetry_available_is_not_health": True}


def collect(*, cluster, profile, region, filesystem_id, window, start, end, period, instance_ids, include_clients):
    begin, finish = time_window(window, start, end, period)
    context = AWSContext.build_region(region, profile=profile)
    identity = resolve(context, cluster, filesystem_id)
    try:
        metrics = collect_metrics(context.client("cloudwatch"), identity, begin, finish, period)
    except (BotoCoreError, ClientError) as exc:
        metrics = {"series": [], "measurement_status": "unavailable", "scope": "filesystem_context",
                   "error_type": type(exc).__name__, "reason": "CloudWatch request failed; no values inferred"}
    clients = collect_clients(context, identity, selected_instances(context, cluster, instance_ids), profile, region) if include_clients else []
    return {"schema": SCHEMA, "collected_at_utc": iso(datetime.now(UTC)), "profile": profile,
            "region": region, "identity": identity, "start_utc": iso(begin), "end_utc": iso(finish),
            "period_seconds": period, "metrics": metrics, "clients": clients,
            "health": health(identity, metrics, clients)}
