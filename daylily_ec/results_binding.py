"""The startup FSx results association owned by one ParallelCluster generation."""

from __future__ import annotations

import json
import re
from pathlib import Path

from daylily_ec.site_settings import results_bucket

HEADNODE_CLUSTER_CONFIG_PATH = Path("/opt/parallelcluster/shared/cluster-config.yaml")

RESULTS_STORAGE_TAG = "dyec:analysis-results-storage"
RESULTS_STORAGE_MODE = "mirror-v1"
RESULTS_BINDING_SCHEMA = "dyec.analysis_results_binding.v1"
RESULTS_BINDING_PATH = Path("/etc/daylily/analysis-results-binding.json")
RESULTS_S3_PREFIX = "derived/analysis_results"
RESULTS_DRA_NAME = "analysis-results"
RESULTS_EVENTS = ("NEW", "CHANGED", "DELETED")
RESULTS_MODES = ("bidirectional", "export-only")


def results_paths(cluster_name: str) -> tuple[str, str]:
    if not isinstance(cluster_name, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9-]*", cluster_name):
        raise ValueError("An exact ParallelCluster cluster name is required for the results DRA.")
    return (f"/analysis_results/{cluster_name}/",
            f"s3://{results_bucket()}/{RESULTS_S3_PREFIX}/{cluster_name}/")


def validate_sync_mode(mode: str) -> str:
    if mode not in RESULTS_MODES:
        raise ValueError("Analysis results sync mode must be bidirectional or export-only.")
    return mode


def configured_sync_mode(cfg, override: str | None = None) -> str:
    """Allow only the declared default or explicit config/CLI values."""
    item = cfg.ephemeral_cluster.config.get("analysis_results_sync_mode")
    if override is not None:
        return validate_sync_mode(override)
    if item is None:
        return "bidirectional"
    return validate_sync_mode(item.set_value or item.default_value)


def results_create_intent(cluster_name: str, mode: str, allow_nonempty: bool) -> dict:
    _, destination = results_paths(cluster_name)
    if type(allow_nonempty) is not bool:
        raise ValueError("Results prefix override must be a boolean.")
    return {"cluster_name": cluster_name, "s3_uri": destination, "sync_mode": validate_sync_mode(mode),
            "allow_nonempty": allow_nonempty}


def resolve_results_intent(cfg, *, cluster_name: str, mode: str | None, allow_nonempty: bool) -> dict:
    sealed = cfg.results_prefix_admission
    expected = results_create_intent(cluster_name, configured_sync_mode(cfg, mode), allow_nonempty)
    if sealed is None:
        return expected
    if sealed["allow_nonempty"] and not allow_nonempty:
        expected["allow_nonempty"] = True
    if sealed != expected:
        raise ValueError("Results destination or policy conflicts with the sealed create request.")
    return expected


def results_substitutions(cluster_name: str, mode: str) -> dict[str, str]:
    path, uri = results_paths(cluster_name)
    validate_sync_mode(mode)
    return {
        "REGSUB_ANALYSIS_RESULTS_FSX_PATH": path,
        "REGSUB_ANALYSIS_RESULTS_S3_URI": uri,
        "REGSUB_ANALYSIS_RESULTS_IMPORT_POLICY": (
            "\n      AutoImportPolicy: [NEW, CHANGED, DELETED]" if mode == "bidirectional" else ""
        ),
    }


def admit_results_prefix(s3, *, cluster_name: str, region: str, mode: str, allow_nonempty: bool) -> dict:
    """Bounded inspection of only the exact cluster prefix. Never write a probe."""
    _, uri = results_paths(cluster_name)
    bucket = uri.split("/", 3)[2]
    validate_sync_mode(mode)
    if mode == "bidirectional":
        location = s3.get_bucket_location(Bucket=bucket)["LocationConstraint"]
        bucket_region = "us-east-1" if location is None else "eu-west-1" if location == "EU" else location
        if bucket_region != region:
            raise ValueError(f"Bidirectional results DRA requires {uri} in {region}; found {bucket_region}.")
    prefix = f"{RESULTS_S3_PREFIX}/{cluster_name}/"
    page = s3.list_objects_v2(Bucket=bucket, Prefix=prefix, MaxKeys=2)
    occupied = any(row["Key"] != prefix + ".hold" for row in page.get("Contents", ())) or page["IsTruncated"]
    if occupied and not allow_nonempty:
        raise ValueError(f"Results prefix {uri} already contains objects beyond its exact .hold file. "
                         "Use --allow-nonempty-analysis-results-prefix for this create only.")
    return {"s3_uri": uri, "allow_nonempty": allow_nonempty, "had_existing_results": occupied}


def binding_from_association(*, cluster_name: str, region: str, association: dict) -> dict:
    path, uri = results_paths(cluster_name)
    if (association.get("Lifecycle") != "AVAILABLE"
            or str(association.get("FileSystemPath", "")).rstrip("/") + "/" != path
            or str(association.get("DataRepositoryPath", "")).rstrip("/") + "/" != uri
            or association.get("BatchImportMetaDataOnCreate") is not True):
        raise ValueError("Results DRA identity, initial import policy, or lifecycle does not match.")
    s3 = association.get("S3") or {}
    imports = (s3.get("AutoImportPolicy") or {}).get("Events") or []
    exports = (s3.get("AutoExportPolicy") or {}).get("Events") or []
    if (set(exports) != set(RESULTS_EVENTS) or imports and set(imports) != set(RESULTS_EVENTS)):
        raise ValueError("Results DRA event policy does not match an allowed results sync mode.")
    binding = {
        "schema_version": RESULTS_BINDING_SCHEMA, "cluster_name": cluster_name, "region": region,
        "fsx_file_system_id": association["FileSystemId"], "association_id": association["AssociationId"],
        "fsx_path": "/fsx" + path, "s3_uri": uri, "sync_mode": "bidirectional" if imports else "export-only",
        "auto_import_events": list(RESULTS_EVENTS) if imports else [], "auto_export_events": list(RESULTS_EVENTS),
    }
    return validate_results_binding(binding)


def validate_results_binding(binding: dict) -> dict:
    if not isinstance(binding, dict) or binding.get("schema_version") != RESULTS_BINDING_SCHEMA:
        raise ValueError("Missing or invalid analysis results binding schema.")
    path, uri = results_paths(binding.get("cluster_name"))
    mode = validate_sync_mode(binding.get("sync_mode"))
    if (binding.get("fsx_path") != "/fsx" + path or binding.get("s3_uri") != uri
            or not re.fullmatch(r"fs-[0-9a-f]+", str(binding.get("fsx_file_system_id") or ""))
            or not re.fullmatch(r"dra-[0-9a-f]+", str(binding.get("association_id") or ""))
            or not re.fullmatch(r"[a-z][a-z0-9-]+-[0-9]+", str(binding.get("region") or ""))
            or binding.get("auto_export_events") != list(RESULTS_EVENTS)
            or binding.get("auto_import_events") != (list(RESULTS_EVENTS) if mode == "bidirectional" else [])):
        raise ValueError("Invalid or inconsistent analysis results generation binding.")
    return binding


def resolve_results_binding(fsx, *, fsx_id: str, cluster_name: str, region: str, sync_mode: str,
                            association_id: str | None = None) -> dict:
    """Read provider-assigned association identity after ParallelCluster completes."""
    path, _ = results_paths(cluster_name)
    from daylily_ec.run_mounts import describe_data_repository_associations, wait_for_association
    from daylily_ec.sequencing_data import SEQUENCING_WAIT_SECONDS

    if association_id is not None:
        rows = describe_data_repository_associations(fsx, association_ids=[association_id])
    else:
        rows = describe_data_repository_associations(
            fsx, filters=[{"Name": "file-system-id", "Values": [fsx_id]}],
        )
    matches = [row for row in rows if row.get("FileSystemPath", "").rstrip("/") + "/" == path]
    if len(matches) != 1:
        raise ValueError(f"Expected one results DRA at {path} on {fsx_id}; found {len(matches)}.")
    association = matches[0]
    if association.get("Lifecycle") in {"CREATING", "UPDATING"}:
        association = wait_for_association(fsx, association["AssociationId"], target_lifecycles=["AVAILABLE"],
                                           timeout_seconds=SEQUENCING_WAIT_SECONDS)
    binding = binding_from_association(cluster_name=cluster_name, region=region, association=association)
    if (binding["fsx_file_system_id"] != fsx_id or binding["sync_mode"] != sync_mode
            or (association_id is not None and binding["association_id"] != association_id)):
        raise ValueError("Provider results DRA differs from the selected filesystem or sync mode.")
    return binding


def await_initial_results_import(fsx, binding: dict) -> str:
    """An explicit import of existing results must finish before controllers can write."""
    import time
    from daylily_ec.sequencing_data import SEQUENCING_WAIT_SECONDS

    deadline = time.monotonic() + SEQUENCING_WAIT_SECONDS
    while True:
        response = fsx.describe_data_repository_tasks(Filters=[
            {"Name": "file-system-id", "Values": [binding["fsx_file_system_id"]]},
            {"Name": "data-repository-association-id", "Values": [binding["association_id"]]},
        ])
        imports = [task for task in response["DataRepositoryTasks"]
                   if task["Type"] == "IMPORT_METADATA_FROM_REPOSITORY"]
        if len(imports) > 1 or response.get("NextToken"):
            raise ValueError("Initial results metadata import task identity is ambiguous.")
        if imports:
            task = imports[0]
            if task["Lifecycle"] == "SUCCEEDED":
                return task["TaskId"]
            if task["Lifecycle"] in {"FAILED", "CANCELED"}:
                raise ValueError(f"Initial results metadata import failed: {task}")
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Initial results metadata import pending on {binding['association_id']}.")
        time.sleep(15)


def load_headnode_results_binding() -> dict:
    return validate_results_binding(json.loads(RESULTS_BINDING_PATH.read_text(encoding="utf-8")))


def headnode_binding_for_config(global_daylily_section: dict) -> dict | None:
    """Select only the generation explicitly installed by cluster bootstrap."""
    mode = global_daylily_section.get("analysis_results_storage")
    if mode is None:
        if HEADNODE_CLUSTER_CONFIG_PATH.exists():
            import yaml
            cluster_config = yaml.safe_load(HEADNODE_CLUSTER_CONFIG_PATH.read_text(encoding="utf-8"))
            tags = {tag["Key"]: tag["Value"] for tag in cluster_config.get("Tags", [])}
            if RESULTS_STORAGE_TAG in tags:
                raise ValueError("Headnode global config lacks the cluster's declared results generation.")
        if RESULTS_BINDING_PATH.exists():
            raise ValueError("Results DRA binding exists but headnode config lacks its generation.")
        return None
    if mode != RESULTS_STORAGE_MODE:
        raise ValueError(f"Unsupported headnode analysis results generation: {mode!r}")
    binding = load_headnode_results_binding()
    if global_daylily_section.get("analysis_root", "").rstrip("/") + "/" != binding["fsx_path"]:
        raise ValueError("Configured headnode analysis root differs from its installed DRA binding.")
    return binding
