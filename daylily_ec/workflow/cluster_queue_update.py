"""Exact, previewed NVMe queue expansion without replacing cluster storage."""

from __future__ import annotations

import ast
import copy
import hashlib
import json
import re
import time
from pathlib import Path
from urllib.parse import urlparse

import yaml

from daylily_ec.aws.spot_pricing import apply_spot_prices
from daylily_ec.pcluster.backport import load_operational_backport
from daylily_ec.pcluster.runner import update_cluster
from daylily_ec.results_binding import RESULTS_STORAGE_MODE
from daylily_ec.workflow.cluster_max_count import (
    MAX_CONFIGURATION_BYTES,
    STABLE_SOURCE_STATES,
    UPDATE_PROGRESS_STATES,
    _compute_resources,
    _describe,
    _utc_now,
    download_cluster_configuration,
)
from daylily_ec.workflow.compute_fleet import probe_cluster_idle
from daylily_ec.workflow.cpu_queue_handoff import preserve_fsx, probe_empty_cpu_queues

SCHEMA = "dyec.cluster_queue_update.v1"


class ClusterQueueUpdateError(RuntimeError):
    """The supplied expansion or current provider state failed an exact gate."""


def _queues(configuration: dict) -> dict:
    _compute_resources(configuration)
    queues = configuration["Scheduling"]["SlurmQueues"]
    result = {queue["Name"]: queue for queue in queues}
    if len(result) != len(queues):
        raise ClusterQueueUpdateError("Duplicate Slurm queue names are prohibited.")
    return result


def _without_maximum(queue: dict) -> dict:
    result = copy.deepcopy(queue)
    for resource in result["ComputeResources"]:
        resource.pop("MaxCount", None)
    return result


def _cpu_handoff_actions(queue: dict, script_uri: str, ami: str, name: str) -> dict:
    actions = queue.get("CustomActions", {})
    base = actions.get("OnNodeConfigured", {})
    if (set(actions) != {"OnNodeConfigured"} or set(base) != {"Script", "Args"}
            or not str(base["Script"]).endswith("/post_install_rhel8_dragen.sh")
            or base["Args"][4:] not in (["cpu"], ["cpu", RESULTS_STORAGE_MODE])
            or queue.get("Image", {}).get("CustomAmi") != ami):
        raise ClusterQueueUpdateError("CPU handoff requires the exact existing qualified CPU bootstrap and AMI.")
    return {
        "OnNodeStart": {"Script": script_uri, "Args": ["prepare", ami, name]},
        "OnNodeConfigured": {"Sequence": [copy.deepcopy(base),
            {"Script": script_uri, "Args": ["verify", ami, name]}]},
    }


def _qualify_cpu_handoff_script(uri: str, expected_sha256: str, profile: str, region: str) -> dict:
    import boto3

    parsed = urlparse(uri)
    if (parsed.scheme != "s3" or not parsed.netloc or parsed.params or parsed.query or parsed.fragment
            or not re.fullmatch(r"/[A-Za-z0-9._/-]+/releases/sha256-[0-9a-f]{64}/prepare_rhel8_cpu_nvme.sh", parsed.path)
            or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256)):
        raise ClusterQueueUpdateError("Supply an immutable CPU handoff S3 release URI and exact script SHA256.")
    s3 = boto3.Session(profile_name=profile, region_name=region).client("s3")
    response = s3.get_object(Bucket=parsed.netloc, Key=parsed.path[1:])
    try:
        body = response["Body"].read(256_001)
    finally:
        response["Body"].close()
    if (not body or len(body) > 256_000 or len(body) != response["ContentLength"]
            or hashlib.sha256(body).hexdigest() != expected_sha256):
        raise ClusterQueueUpdateError("CPU handoff S3 bytes differ from the reviewed bounded script.")
    return {"script_s3_uri": uri, "sha256": expected_sha256, "bytes": len(body)}


def validate_queue_expansion(source: dict, target: dict, selected: list[str],
                             max_count: int, source_count: int, target_count: int,
                             template_queue: str, cpu_handoff_script_uri: str | None = None) -> list[dict]:
    """Permit selected NVMe queues, exact optional handoff, and explicit MaxCount."""
    if not selected or len(selected) != len(set(selected)):
        raise ClusterQueueUpdateError("Supply distinct explicit --queue names.")
    if any(not re.fullmatch(r"i(96|128|192|384)nvme", name) for name in selected):
        raise ClusterQueueUpdateError("Queue expansion accepts explicit 96/128/192/384 NVMe CPU queues.")
    if max_count < 1 or source_count < 1 or target_count < 1:
        raise ClusterQueueUpdateError("Resource counts and MaxCount must be positive.")
    before, after = _queues(source), _queues(target)
    ami = source.get("Image", {}).get("CustomAmi")
    if cpu_handoff_script_uri and (source.get("Image", {}).get("Os") != "almalinux8" or not ami):
        raise ClusterQueueUpdateError("The CPU handoff is limited to an explicit qualified AlmaLinux AMI.")
    if template_queue not in before or template_queue not in selected:
        raise ClusterQueueUpdateError("The explicit template queue must be an existing selected NVMe queue.")
    scaffold = copy.deepcopy(before[template_queue])
    scaffold.pop("Name")
    scaffold.pop("ComputeResources")
    protected_before, protected_after = copy.deepcopy(source), copy.deepcopy(target)
    protected_before["Scheduling"].pop("SlurmQueues")
    protected_after["Scheduling"].pop("SlurmQueues")
    if protected_before != protected_after:
        raise ClusterQueueUpdateError("Only SlurmQueues may change; head, FSx, networking and other settings must match.")
    if len(_compute_resources(source)) != source_count or len(_compute_resources(target)) != target_count:
        raise ClusterQueueUpdateError("Source or target compute-resource count differs from the explicit fence.")
    if not set(before).issubset(after) or not set(selected).issubset(after):
        raise ClusterQueueUpdateError("Existing queues cannot be removed and every selected queue must exist.")
    if set(after) - set(before) - set(selected):
        raise ClusterQueueUpdateError("An added queue was not explicitly selected.")
    for name, queue in before.items():
        if name not in selected and _without_maximum(queue) != _without_maximum(after[name]):
            raise ClusterQueueUpdateError(f"Unselected queue {name} changed beyond MaxCount.")
        old_settings, new_settings = copy.deepcopy(queue), copy.deepcopy(after[name])
        old_settings.pop("ComputeResources")
        new_settings.pop("ComputeResources")
        if cpu_handoff_script_uri and name in selected:
            expected = _cpu_handoff_actions(queue, cpu_handoff_script_uri, ami, name)
            if new_settings.get("CustomActions") != expected:
                raise ClusterQueueUpdateError("Selected CPU actions differ from the exact prepare/base/verify handoff.")
            new_settings["CustomActions"] = copy.deepcopy(old_settings["CustomActions"])
        if old_settings != new_settings:
            raise ClusterQueueUpdateError("Existing queue bootstrap, IAM, image and network settings must remain unchanged.")
        old_resources = {r["Name"]: r for r in queue["ComputeResources"]}
        new_resources = {r["Name"]: r for r in after[name]["ComputeResources"]}
        if not set(old_resources).issubset(new_resources):
            raise ClusterQueueUpdateError(f"Existing compute resources cannot be removed from {name}.")
        for resource, old in old_resources.items():
            new = new_resources[resource]
            if old.get("MinCount", 0) != new.get("MinCount", 0):
                raise ClusterQueueUpdateError("Existing MinCount values must remain unchanged.")
            old_fixed, new_fixed = copy.deepcopy(old), copy.deepcopy(new)
            for key in ("Instances", "MaxCount", "SpotPrice"):
                old_fixed.pop(key, None)
                new_fixed.pop(key, None)
            if old_fixed != new_fixed:
                raise ClusterQueueUpdateError("Existing resource settings may change only instances, MaxCount and SpotPrice.")
            old_types = {v["InstanceType"] for v in old.get("Instances", [])}
            new_types = {v["InstanceType"] for v in new.get("Instances", [])}
            if not old_types.issubset(new_types):
                raise ClusterQueueUpdateError("Queue expansion cannot remove existing instance eligibility.")
    changes = []
    for name, queue in after.items():
        if name not in before:
            settings = copy.deepcopy(queue)
            settings.pop("Name")
            settings.pop("ComputeResources")
            if cpu_handoff_script_uri:
                expected = _cpu_handoff_actions(before[template_queue], cpu_handoff_script_uri, ami, name)
                if settings.get("CustomActions") != expected:
                    raise ClusterQueueUpdateError("New CPU actions differ from the explicit prepare/base/verify handoff.")
                settings["CustomActions"] = copy.deepcopy(scaffold["CustomActions"])
            if settings != scaffold:
                raise ClusterQueueUpdateError("New queue settings must match the explicit existing template queue.")
        for resource in queue["ComputeResources"]:
            if resource.get("MaxCount") != max_count:
                raise ClusterQueueUpdateError("Every target compute resource must have the requested MaxCount.")
            existing = name in before and any(r["Name"] == resource["Name"] for r in before[name]["ComputeResources"])
            if not existing and resource.get("MinCount", 0) != 0:
                raise ClusterQueueUpdateError("New resources require MinCount 0.")
        if name in selected:
            if queue.get("CapacityType") != "SPOT":
                raise ClusterQueueUpdateError("Selected CPU/NVMe queues must retain SPOT capacity.")
            if any(not isinstance(r.get("Instances"), list) or not r["Instances"] for r in queue["ComputeResources"]):
                raise ClusterQueueUpdateError("Every selected resource requires an explicit nonempty Instances list.")
            if queue.get("ComputeSettings", {}).get("LocalStorage", {}).get("EphemeralVolume", {}).get("MountDir") != "/scratch":
                raise ClusterQueueUpdateError(f"NVMe queue {name} must mount local storage at /scratch.")
            changes.append({"queue": name, "added": name not in before,
                            "cpu_nvme_handoff": bool(cpu_handoff_script_uri),
                            "resources": [r["Name"] for r in queue["ComputeResources"]]})
    return changes


def _qualify_shapes(configuration: dict, selected: list[str], profile: str, region: str) -> list[dict]:
    import boto3

    ec2 = boto3.Session(profile_name=profile, region_name=region).client("ec2")
    queues = _queues(configuration)
    names = sorted({row["InstanceType"] for name in selected
                    for resource in queues[name]["ComputeResources"] for row in resource["Instances"]})
    metadata = {}
    for offset in range(0, len(names), 100):
        response = ec2.describe_instance_types(InstanceTypes=names[offset:offset + 100])
        if response.get("NextToken"):
            raise ClusterQueueUpdateError("Unexpected paginated instance-type qualification response.")
        metadata.update({row["InstanceType"]: row for row in response["InstanceTypes"]})
    if set(metadata) != set(names):
        raise ClusterQueueUpdateError("Instance-type qualification returned incomplete metadata.")
    qualified = []
    for name in selected:
        expected = int(re.fullmatch(r"i(96|128|192|384)nvme", name).group(1))
        for resource in queues[name]["ComputeResources"]:
            for row in resource["Instances"]:
                info = metadata[row["InstanceType"]]
                if (info["VCpuInfo"]["DefaultVCpus"] != expected
                        or not info.get("InstanceStorageSupported")
                        or info.get("InstanceStorageInfo", {}).get("NvmeSupport") not in {"required", "supported"}
                        or info.get("GpuInfo") or info.get("FpgaInfo")
                        or "x86_64" not in info["ProcessorInfo"]["SupportedArchitectures"]):
                    raise ClusterQueueUpdateError(f"{name}/{row['InstanceType']} is not the requested CPU/NVMe shape.")
                qualified.append({"queue": name, "resource": resource["Name"], "instance_type": row["InstanceType"],
                                  "vcpus": expected, "memory_mib": info["MemoryInfo"]["SizeInMiB"],
                                  "storage_gb": info["InstanceStorageInfo"]["TotalSizeInGB"]})
    return qualified


def _validate_running_cpu_handoff(source: dict, target: dict, queues: list[str], script_uri: str) -> None:
    if source.get("Scheduling", {}).get("SlurmSettings", {}).get("QueueUpdateStrategy") != "DRAIN":
        raise ClusterQueueUpdateError("Running CPU handoff requires existing unchanged QueueUpdateStrategy DRAIN.")
    before, after = _queues(source), _queues(target)
    if not script_uri or set(before) != set(after) or not set(queues).issubset(before):
        raise ClusterQueueUpdateError("Running handoff cannot add queues or omit the exact CPU script.")
    expected = copy.deepcopy(source)
    ami = source["Image"]["CustomAmi"]
    for queue in expected["Scheduling"]["SlurmQueues"]:
        if queue["Name"] in queues:
            queue["CustomActions"] = _cpu_handoff_actions(before[queue["Name"]], script_uri, ami, queue["Name"])
    if expected != target:
        raise ClusterQueueUpdateError("Running handoff permits only selected CPU bootstrap actions; all other configuration must be exact.")


def run_queue_update(*, cluster: str, region: str, profile: str, configuration: Path,
                     queues: list[str], template_queue: str, max_count: int, expected_source_sha256: str,
                     expected_source_resource_count: int, expected_target_resource_count: int,
                     output_dir: Path, availability_zone: str,
                     pcluster_backport_manifest: Path | None = None,
                     cpu_handoff_script_uri: str | None = None,
                     cpu_handoff_script_sha256: str | None = None,
                     cpu_handoff_drain_running_fleet: bool = False,
                     preserved_fsx_id: str | None = None,
                     preserved_fsx_capacity_gib: int | None = None,
                     expected_update_sha256: str | None = None, apply: bool = False,
                     global_spot_max_cost: float = 9.99, spot_cost_limit_pct: float = 1.70,
                     write_spot_pricing_warn_threshold: float = 8.00,
                     timeout_seconds: int = 5400) -> dict:
    """Preview/apply exact queues, or explicit empty-CPU handoff under existing DRAIN."""
    if not all(value and value == value.strip() for value in (cluster, region, profile)):
        raise ClusterQueueUpdateError("Exact cluster, region and profile are required.")
    if not re.fullmatch(r"[0-9a-f]{64}", expected_source_sha256):
        raise ClusterQueueUpdateError("An exact source configuration SHA256 is required.")
    if apply and not re.fullmatch(r"[0-9a-f]{64}", expected_update_sha256 or ""):
        raise ClusterQueueUpdateError("Apply requires the reviewed resolved update SHA256.")
    if bool(cpu_handoff_script_uri) != bool(cpu_handoff_script_sha256):
        raise ClusterQueueUpdateError("CPU handoff requires both explicit S3 URI and SHA256 options.")
    if cpu_handoff_drain_running_fleet and (not cpu_handoff_script_uri or not preserved_fsx_id or not preserved_fsx_capacity_gib):
        raise ClusterQueueUpdateError("Running CPU handoff requires the explicit script and preserved physical FSx identity/capacity.")
    if not cpu_handoff_drain_running_fleet and (preserved_fsx_id is not None or preserved_fsx_capacity_gib is not None):
        raise ClusterQueueUpdateError("Physical FSx fences are specific to explicit running CPU handoff mode.")
    if not re.fullmatch(re.escape(region) + r"[a-z]", availability_zone) or timeout_seconds < 1:
        raise ClusterQueueUpdateError("Supply an exact availability zone in this region and a positive timeout.")
    content = configuration.expanduser().read_bytes()
    if not content or len(content) > MAX_CONFIGURATION_BYTES:
        raise ClusterQueueUpdateError("Target configuration is empty or oversized.")
    target = yaml.safe_load(content)
    if not isinstance(target, dict) or target.get("Region") != region:
        raise ClusterQueueUpdateError("Target configuration must name the exact region.")
    executable = "pcluster"
    if pcluster_backport_manifest is not None:
        backport = load_operational_backport(pcluster_backport_manifest)
        if (target.get("Image", {}).get("Os") != "almalinux8"
                or region != backport.image_region
                or target["Image"].get("CustomAmi") != backport.image_ami_id
                or target.get("DevSettings", {}).get("Cookbook", {}).get("ChefCookbook") != backport.cookbook_bundle_uri):
            raise ClusterQueueUpdateError("Target differs from the explicitly qualified ParallelCluster backport.")
        executable = str(backport.cli_executable)
    elif target.get("Image", {}).get("Os") == "almalinux8":
        raise ClusterQueueUpdateError("AlmaLinux requires --pcluster-backport-manifest.")
    destination = output_dir.expanduser().resolve()
    if destination.exists() and (not destination.is_dir() or any(destination.iterdir())):
        raise ClusterQueueUpdateError("output_dir must be absent or empty.")
    destination.mkdir(parents=True, exist_ok=True)
    destination.chmod(0o700)
    receipt = {"schema_version": SCHEMA, "ok": False, "cluster": cluster, "region": region,
               "profile": profile, "selected_queues": queues, "template_queue": template_queue, "max_count": max_count,
               "dry_run_only": not apply, "started_at": _utc_now(), "update_submitted": False,
               "submission_started": False, "provider_dry_run_validated": False, "verified": False,
               "cpu_handoff_drain_running_fleet": cpu_handoff_drain_running_fleet}

    def save():
        path = destination / "receipt.json"
        path.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
        path.chmod(0o600)

    def describe():
        return _describe(cluster_name=cluster, region=region, profile=profile, pcluster_executable=executable)

    def provider(name, path, dry_run):
        result = update_cluster(cluster, str(path), region, profile=profile,
                                dry_run=dry_run, executable=executable)
        evidence = destination / name
        evidence.write_text(json.dumps({"success": result.success, "returncode": result.returncode,
                                       "body": result.json_body, "stdout": result.stdout,
                                       "stderr": result.stderr}, indent=2) + "\n")
        evidence.chmod(0o600)
        return result

    try:
        details = describe()
        if details.get("clusterStatus") not in STABLE_SOURCE_STATES:
            raise ClusterQueueUpdateError("The exact cluster is not in a stable update state.")
        source, source_bytes, source_sha = download_cluster_configuration(details)
        if source_sha != expected_source_sha256:
            raise ClusterQueueUpdateError("The live source configuration differs from the reviewed SHA256.")
        changes = validate_queue_expansion(source, target, queues, max_count,
                                          expected_source_resource_count, expected_target_resource_count, template_queue,
                                          cpu_handoff_script_uri)
        if cpu_handoff_drain_running_fleet:
            _validate_running_cpu_handoff(source, target, queues, cpu_handoff_script_uri)
            if details.get("computeFleetStatus") != "RUNNING":
                raise ClusterQueueUpdateError("Explicit running CPU handoff requires a RUNNING fleet.")
            receipt["fsx_before"] = preserve_fsx(profile=profile, region=region, cluster=cluster,
                file_system_id=preserved_fsx_id, capacity_gib=preserved_fsx_capacity_gib)
        receipt.update(source_configuration_sha256=source_sha, initial_cluster_status=details["clusterStatus"],
                       initial_compute_fleet_status=details.get("computeFleetStatus"), changes=changes)
        receipt["qualified_shapes"] = _qualify_shapes(target, queues, profile, region)
        if cpu_handoff_script_uri:
            if pcluster_backport_manifest is None:
                raise ClusterQueueUpdateError("CPU handoff requires the explicit qualified backport manifest.")
            receipt["cpu_nvme_handoff"] = _qualify_cpu_handoff_script(
                cpu_handoff_script_uri, cpu_handoff_script_sha256, profile, region)
        source_path = destination / "source.yaml"
        source_path.write_bytes(source_bytes)
        source_path.chmod(0o600)
        selected = [copy.deepcopy(q) for q in target["Scheduling"]["SlurmQueues"] if q["Name"] in queues]
        if any(r.get("SpotPrice") == "CALCULATE_MAX_SPOT_PRICE" for q in selected for r in q["ComputeResources"]):
            if apply:
                raise ClusterQueueUpdateError("Apply requires resolved preview output, not pricing tokens.")
            price_input, price_output = destination / "pricing-input.yaml", destination / "pricing-output.yaml"
            price_input.write_text(yaml.safe_dump({"Scheduling": {"SlurmQueues": selected}}, sort_keys=False))
            receipt["spot_pricing"] = apply_spot_prices(
                str(price_input), str(price_output), availability_zone, profile=profile,
                global_spot_max_cost=global_spot_max_cost, spot_cost_limit_pct=spot_cost_limit_pct,
                write_spot_pricing_warn_threshold=write_spot_pricing_warn_threshold,
                summary_output_path=destination / "spot-pricing.json")
            priced = _queues(yaml.safe_load(price_output.read_text()))
            target["Scheduling"]["SlurmQueues"] = [priced[q["Name"]] if q["Name"] in priced else q
                                                   for q in target["Scheduling"]["SlurmQueues"]]
            validate_queue_expansion(source, target, queues, max_count,
                                     expected_source_resource_count, expected_target_resource_count, template_queue,
                                     cpu_handoff_script_uri)
        target_path = destination / "update.yaml"
        target_bytes = yaml.safe_dump(target, sort_keys=False).encode()
        target_sha = hashlib.sha256(target_bytes).hexdigest()
        target_path.write_bytes(target_bytes)
        target_path.chmod(0o600)
        receipt.update(update_configuration_sha256=target_sha, update_config_path=str(target_path),
                       expected_source_resource_count=expected_source_resource_count,
                       expected_target_resource_count=expected_target_resource_count)
        save()
        if apply and target_sha != expected_update_sha256:
            raise ClusterQueueUpdateError("Target differs from the exact reviewed resolved update SHA256.")
        baseline = provider("provider-unchanged-source.json", source_path, True)
        if baseline.json_body.get("updateValidationErrors") or (not baseline.success and baseline.message != "No changes found in your cluster configuration."):
            raise ClusterQueueUpdateError("Provider rejected unchanged source; inspect its private receipt.")
        dry = provider("provider-dry-run.json", target_path, True)
        extra = [row for row in dry.json_body.get("changeSet", [])
                 if row not in baseline.json_body.get("changeSet", [])]
        added = {q["Name"]: q for q in target["Scheduling"]["SlurmQueues"]
                 if q["Name"] not in _queues(source)}
        for row in extra:
            parameter = str(row.get("parameter", ""))
            if cpu_handoff_drain_running_fleet and not any(
                    parameter == f"Scheduling.SlurmQueues[{queue}].CustomActions"
                    or parameter.startswith(f"Scheduling.SlurmQueues[{queue}].CustomActions.")
                    for queue in queues):
                raise ClusterQueueUpdateError("Native provider proposes an effect beyond the exact selected CPU bootstrap actions.")
            if parameter.startswith("Scheduling.SlurmQueues["):
                continue
            # ParallelCluster reports a complete new queue at its parent path,
            # with a Python-literal string and currentValue '-'. Bind that
            # native representation to the exact already-validated new queue.
            if parameter == "Scheduling.SlurmQueues" and row.get("currentValue") == "-":
                try:
                    value = ast.literal_eval(row["requestedValue"])
                except (ValueError, SyntaxError, TypeError):
                    raise ClusterQueueUpdateError("Provider returned an invalid new-queue representation.") from None
                if isinstance(value, dict) and value == added.get(value.get("Name")):
                    continue
            raise ClusterQueueUpdateError("Provider proposes an effect outside the exact Slurm queue expansion.")
        receipt["provider_queue_changes"] = extra
        if not dry.success:
            raise ClusterQueueUpdateError("Provider dry run refused; inspect provider-dry-run.json, including any stopped-fleet prerequisite.")
        receipt["provider_dry_run_validated"] = True
        save()
        if apply:
            if not cpu_handoff_drain_running_fleet and details.get("computeFleetStatus") != "STOPPED":
                raise ClusterQueueUpdateError("Apply requires STOPPED compute fleet; this command never stops it.")
            idle = probe_cluster_idle(cluster_name=cluster, region=region, profile=profile,
                                      pcluster_executable=executable, timeout=min(timeout_seconds, 180))
            receipt["idle_proof"] = idle.to_payload()
            if cpu_handoff_drain_running_fleet:
                if not idle.authoritative or idle.controller_count != 0:
                    raise ClusterQueueUpdateError("Running CPU handoff requires an authoritative zero-controller proof.")
                receipt["cpu_queue_proof_before"] = probe_empty_cpu_queues(profile=profile, region=region,
                    cluster=cluster, instance_id=idle.instance_id, queues=queues)
                save()
                if not receipt["cpu_queue_proof_before"]["eligible"]:
                    raise ClusterQueueUpdateError("Selected CPU queues still have jobs or live workers; nothing was updated.")
                receipt["fsx_pre_submit"] = preserve_fsx(profile=profile, region=region, cluster=cluster,
                    file_system_id=preserved_fsx_id, capacity_gib=preserved_fsx_capacity_gib)
            elif not idle.idle:
                raise ClusterQueueUpdateError("Apply requires zero controllers and zero Slurm jobs.")
            recheck = describe()
            current, _, current_sha = download_cluster_configuration(recheck)
            required_fleet = "RUNNING" if cpu_handoff_drain_running_fleet else "STOPPED"
            if (recheck.get("computeFleetStatus") != required_fleet
                    or recheck.get("clusterStatus") != details["clusterStatus"]
                    or current_sha != source_sha or current != source):
                raise ClusterQueueUpdateError("Source or provider lifecycle changed after the preview/idle proof.")
            receipt.update(submission_started=True, submission_started_at=_utc_now())
            save()
            submitted = provider("provider-submit.json", target_path, False)
            if not submitted.success:
                raise ClusterQueueUpdateError("Provider did not confirm acceptance; reconcile live state before any retry.")
            receipt.update(update_submitted=True, submitted_at=_utc_now())
            save()
            started = time.monotonic()
            while True:
                final = describe()
                status = final.get("clusterStatus")
                receipt["final_cluster_status"] = status
                save()
                if status not in UPDATE_PROGRESS_STATES:
                    raise ClusterQueueUpdateError(f"Queue update entered unexpected or failed state {status}.")
                if status == "UPDATE_COMPLETE":
                    actual, _, final_sha = download_cluster_configuration(final)
                    if actual == target:
                        if cpu_handoff_drain_running_fleet:
                            if final.get("computeFleetStatus") != "RUNNING":
                                raise ClusterQueueUpdateError("CPU-only update did not preserve RUNNING fleet state.")
                            receipt["fsx_after"] = preserve_fsx(profile=profile, region=region, cluster=cluster,
                                file_system_id=preserved_fsx_id, capacity_gib=preserved_fsx_capacity_gib)
                            protected = [row["job_id"] for row in receipt["cpu_queue_proof_before"]["all_active_jobs"]]
                            receipt["cpu_queue_proof_after"] = probe_empty_cpu_queues(profile=profile, region=region,
                                cluster=cluster, instance_id=idle.instance_id, queues=queues, protected_job_ids=protected)
                            if not receipt["cpu_queue_proof_after"]["eligible"]:
                                raise ClusterQueueUpdateError("CPU jobs or workers appeared during the scoped handoff update; inspect native receipts.")
                        receipt.update(verified=True, final_configuration_sha256=final_sha)
                        break
                if time.monotonic() - started >= timeout_seconds:
                    raise ClusterQueueUpdateError("Update verification timed out; reconcile this submission, never duplicate it.")
                time.sleep(30)
        receipt.update(ok=True, completed_at=_utc_now())
        save()
        return receipt
    except Exception as exc:
        message = str(exc) if isinstance(exc, (ClusterQueueUpdateError, ValueError)) else "Queue update failed; inspect private receipts and current native state."
        receipt.update(error=message, completed_at=_utc_now())
        save()
        raise ClusterQueueUpdateError(message) from None
