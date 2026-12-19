"""Exact instance eligibility removals through the public cluster control plane."""

from __future__ import annotations

import ast
import copy
import hashlib
import json
import os
import re
import time
from pathlib import Path

import yaml

from daylily_ec.pcluster.runner import update_cluster
from daylily_ec.workflow.cluster_max_count import (
    ClusterMaxCountError,
    STABLE_SOURCE_STATES,
    UPDATE_PROGRESS_STATES,
    _compute_resources,
    _describe,
    _utc_now,
    download_cluster_configuration,
)

SCHEMA = "dyec.cluster_instance_exclusions.v1"


class InstanceExclusionError(RuntimeError):
    """An exact exclusion cannot proceed safely."""


def build_exclusion_configuration(source: dict, excluded: list[str]) -> tuple[dict, list[dict]]:
    """Remove only exact Instances entries; never remove queues or resources."""
    if not excluded or len(set(excluded)) != len(excluded):
        raise InstanceExclusionError("Supply a non-empty list of distinct exact instance types.")
    if any(not re.fullmatch(r"[a-z][a-z0-9-]*\.[a-z0-9-]+", x) for x in excluded):
        raise InstanceExclusionError("Instance types must be exact names, without wildcards.")
    updated = copy.deepcopy(source)
    changes = []
    found = set()
    try:
        resources = _compute_resources(updated)
    except ClusterMaxCountError as exc:
        raise InstanceExclusionError(str(exc)) from None
    for queue, name, resource in resources:
        if "InstanceType" in resource:
            if resource["InstanceType"] in excluded:
                raise InstanceExclusionError(f"{queue}/{name} has a single excluded InstanceType; cannot empty it.")
            if "Instances" in resource:
                raise InstanceExclusionError(f"{queue}/{name} has ambiguous instance configuration.")
            continue
        entries = resource.get("Instances")
        if not isinstance(entries, list) or not entries or any(
            not isinstance(entry, dict) or not isinstance(entry.get("InstanceType"), str)
            for entry in entries
        ):
            raise InstanceExclusionError(f"{queue}/{name} lacks a valid explicit Instances list.")
        removed = [entry["InstanceType"] for entry in entries if entry["InstanceType"] in excluded]
        if not removed:
            continue
        remaining = [entry for entry in entries if entry["InstanceType"] not in excluded]
        if not remaining:
            raise InstanceExclusionError(f"Exclusion would empty {queue}/{name}; no replacement is inferred.")
        resource["Instances"] = remaining
        found.update(removed)
        changes.append({"queue": queue, "resource": name, "removed": removed,
                        "remaining": [entry["InstanceType"] for entry in remaining]})
    if found != set(excluded):
        raise InstanceExclusionError("Every requested type must occur in the source: missing " + ", ".join(sorted(set(excluded) - found)))
    return updated, changes


def run_instance_exclusions(*, cluster: str, region: str, profile: str,
                            instance_types: list[str], expected_source_sha256: str,
                            output_dir: Path, apply: bool = False,
                            expected_update_sha256: str | None = None,
                            timeout_seconds: int = 5400) -> dict:
    """Prepare or apply one exact removal, preserving provider and verification receipts."""
    if not all(value and value == value.strip() for value in (cluster, region, profile)):
        raise InstanceExclusionError("Explicit cluster, region and profile are required.")
    if not re.fullmatch(r"[0-9a-f]{64}", expected_source_sha256):
        raise InstanceExclusionError("expected_source_sha256 must contain 64 lowercase hex characters.")
    if apply and not expected_update_sha256:
        raise InstanceExclusionError("Apply requires the reviewed update SHA256.")
    destination = output_dir.expanduser().resolve()
    if destination.exists() and (not destination.is_dir() or any(destination.iterdir())):
        raise InstanceExclusionError("output_dir must be absent or empty.")
    destination.mkdir(parents=True, exist_ok=True)
    os.chmod(destination, 0o700)
    receipt = {"schema_version": SCHEMA, "ok": False, "cluster": cluster, "region": region,
               "profile": profile, "instance_types": instance_types, "started_at": _utc_now(),
               "provider_dry_run_validated": False, "update_submitted": False,
               "verified": False, "dry_run_only": not apply}

    def save_receipt():
        path = destination / "receipt.json"
        path.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
        path.chmod(0o600)

    def describe():
        return _describe(cluster_name=cluster, region=region, profile=profile,
                         pcluster_executable="pcluster")

    def save_provider(name, result):
        # Provider output may contain signed URLs. Keep private, never emit it inline.
        path = destination / name
        path.write_text(json.dumps({"success": result.success, "returncode": result.returncode,
                                    "body": result.json_body, "stdout": result.stdout,
                                    "stderr": result.stderr}, indent=2) + "\n")
        path.chmod(0o600)

    try:
        details = describe()
        initial_status = details.get("clusterStatus")
        if apply and details.get("computeFleetStatus") != "STOPPED":
            raise InstanceExclusionError("Live exclusion requires computeFleetStatus STOPPED. Use the separately guarded compute-fleet command after approval.")
        if initial_status not in STABLE_SOURCE_STATES:
            raise InstanceExclusionError(f"Cluster is not stable: {initial_status}.")
        source, source_bytes, source_sha = download_cluster_configuration(details)
        if source_sha != expected_source_sha256:
            raise InstanceExclusionError("Live configuration differs from the exact reviewed source SHA256.")
        updated, changes = build_exclusion_configuration(source, instance_types)
        target_bytes = yaml.safe_dump(updated, sort_keys=False).encode()
        target_sha = hashlib.sha256(target_bytes).hexdigest()
        if apply and target_sha != expected_update_sha256:
            raise InstanceExclusionError("Proposed configuration differs from the reviewed update SHA256.")
        for name, data in (("source.yaml", source_bytes), ("update.yaml", target_bytes)):
            path = destination / name
            path.write_bytes(data)
            path.chmod(0o600)
        receipt.update(source_configuration_sha256=source_sha, update_configuration_sha256=target_sha,
                       initial_cluster_status=initial_status, changes=changes,
                       affected_queues=sorted({row["queue"] for row in changes}),
                       queue_update_strategy=source["Scheduling"]["SlurmSettings"].get("QueueUpdateStrategy"), update_config_path=str(destination / "update.yaml"))
        save_receipt()
        baseline = update_cluster(cluster, str(destination / "source.yaml"), region,
                                  profile=profile, dry_run=True)
        save_provider("provider-unchanged-source.json", baseline)
        baseline_changes = baseline.json_body.get("changeSet", [])
        receipt["unchanged_source_provider_changes"] = baseline_changes
        if baseline.json_body.get("updateValidationErrors") or (not baseline.success and baseline.message != "No changes found in your cluster configuration."):
            raise InstanceExclusionError("Provider rejected the unchanged source configuration; inspect the baseline receipt.")
        dry = update_cluster(cluster, str(destination / "update.yaml"), region,
                             profile=profile, dry_run=True)
        save_provider("provider-dry-run.json", dry)
        # Compare provider changes against an unchanged-source dry run. Duplicate
        # update keys can produce identical phantom changes even for unchanged YAML.
        expected = {(f"Scheduling.SlurmQueues[{r['queue']}].ComputeResources[{r['resource']}].Instances", t)
                    for r in changes for t in r["removed"]}
        actual = set()
        unexpected = []
        for change in dry.json_body.get("changeSet", []):
            if change in baseline_changes:
                continue
            try:
                current = ast.literal_eval(str(change.get("currentValue", "")))
            except (ValueError, SyntaxError):
                current = None
            key = (change.get("parameter"), current.get("InstanceType") if isinstance(current, dict) else None)
            if change.get("requestedValue") == "-" and key in expected:
                actual.add(key)
            else:
                unexpected.append(change)
        receipt["provider_delta_matches_exclusions"] = actual == expected and not unexpected
        save_receipt()
        if not receipt["provider_delta_matches_exclusions"]:
            raise InstanceExclusionError("Provider change set differs from the exact exclusions plus its unchanged-source baseline; inspect receipts.")
        if not dry.success:
            raise InstanceExclusionError(f"Provider dry run rejected the update; inspect {destination / 'provider-dry-run.json'}.")
        receipt["provider_dry_run_validated"] = True
        save_receipt()
        if apply:
            recheck = describe()
            current, _, current_sha = download_cluster_configuration(recheck)
            if recheck.get("computeFleetStatus") != "STOPPED" or recheck.get("clusterStatus") != initial_status or current_sha != source_sha or current != source:
                raise InstanceExclusionError("Cluster configuration or status changed after provider validation.")
            submitted = update_cluster(cluster, str(destination / "update.yaml"), region,
                                       profile=profile, dry_run=False)
            save_provider("provider-submit.json", submitted)
            if not submitted.success:
                raise InstanceExclusionError("Provider did not confirm update acceptance; inspect the submit receipt before retrying.")
            receipt.update(update_submitted=True, submitted_at=_utc_now())
            save_receipt()
            start = time.monotonic()
            while True:
                final = describe()
                status = final.get("clusterStatus")
                receipt["final_cluster_status"] = status
                save_receipt()
                if status not in UPDATE_PROGRESS_STATES:
                    raise InstanceExclusionError(f"Update entered unexpected or failed state {status}.")
                if status == "UPDATE_COMPLETE":
                    actual, _, final_sha = download_cluster_configuration(final)
                    if actual == updated:
                        receipt.update(verified=True, final_configuration_sha256=final_sha)
                        break
                if time.monotonic() - start >= timeout_seconds:
                    raise InstanceExclusionError("Update verification timed out; inspect the live cluster before any retry.")
                time.sleep(30)
        receipt.update(ok=True, completed_at=_utc_now())
        save_receipt()
        return receipt
    except Exception as exc:
        message = str(exc) if isinstance(exc, (InstanceExclusionError, ClusterMaxCountError)) else "Unexpected instance exclusion failure; inspect private receipts and live state before retrying."
        receipt.update(error=message, completed_at=_utc_now())
        save_receipt()
        raise InstanceExclusionError(message) from None
