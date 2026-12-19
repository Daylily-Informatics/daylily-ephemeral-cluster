"""Direct analysis-directory FSx DRA export workflow."""

from __future__ import annotations

import dataclasses
import json
import logging
import re
import shlex
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Dict, Mapping, Optional
from urllib.parse import urlparse

import boto3
import yaml
from botocore.exceptions import BotoCoreError, ClientError

from daylily_ec import ui
from daylily_ec.versioning import get_version
from daylily_ec.analysis_identity import validate_analysis_segment
from daylily_ec.export_attempts import export_interrupt_guard, native_export_scope

from daylily_ec.execution_status import (
    STATUS_FILENAME as EXECUTION_STATUS_FILENAME,
)
from daylily_ec.execution_status import (
    STATUS_SCHEMA_VERSION as EXECUTION_STATUS_SCHEMA_VERSION,
)
from daylily_ec.execution_status import (
    ExecutionStatusError,
    validate_execution_status,
)
from daylily_ec.run_mounts import (
    RunMountError,
    association_is_active,
    describe_data_repository_associations,
    describe_fsx_file_system,
    normalize_s3_uri,
    paths_overlap,
    resolve_fsx_file_system_id,
    validate_dra_compatible_file_system,
    wait_for_association,
    wait_for_deleted_association,
)

LOGGER = logging.getLogger("daylily.export_fsx")

ANALYSIS_EXPORT_ROOT = "/analysis_results/"
HEADNODE_ANALYSIS_EXPORT_ROOT = "/fsx/analysis_results/"
STATUS_FILENAME = "fsx_export.yaml"
EXPORT_SCHEMA_VERSION = 7
EXPORT_PURPOSE_TAG = "output-export"
EXPORT_INSPECTION_SCHEMA = "dyec.exports.inspect.v1"
POLL_INTERVAL_SECONDS = 30
ANALYSIS_EXPORT_KIND = "analysis"
RUNTIME_CACHE_EXPORT_KIND = "runtime_cache"
RUNTIME_ASSET_EXPORT_KIND = "runtime_asset"
SHARED_REFERENCE_EXPORT_KIND = "shared_reference"
EXPORT_KINDS = frozenset(
    {
        ANALYSIS_EXPORT_KIND,
        RUNTIME_ASSET_EXPORT_KIND,
        RUNTIME_CACHE_EXPORT_KIND,
        SHARED_REFERENCE_EXPORT_KIND,
    }
)
MAX_DESTINATION_EVIDENCE_PAGES = 1000
SHARED_REFERENCE_STAGE_MARKER = "DYEC_SHARED_REFERENCE_STAGE"
NEW_DESTINATION_POLICY = "new"
UPDATE_EXISTING_DESTINATION_POLICY = "update-existing"
DESTINATION_POLICIES = frozenset(
    {NEW_DESTINATION_POLICY, UPDATE_EXISTING_DESTINATION_POLICY}
)


class ExportError(RuntimeError):
    """Raised when an explicit FSx DRA export cannot complete."""


class ExportDraCreateError(ExportError):
    """Retain whether the dispatched association request was definitively rejected."""

    def __init__(self, error: Exception) -> None:
        self.provider_error = (error.response.get("Error") or {}) if isinstance(error, ClientError) else {}
        self.submission_state = (
            "rejected" if self.provider_error.get("Code") == "BadRequest"
            and self.provider_error.get("Message") == "You have reached the maximum allowed DRAs for this filesystem."
            else "unknown"
        )
        super().__init__(f"Unable to create export data repository association: {error}")


@dataclasses.dataclass
class ExportOptions:
    cluster_name: Optional[str]
    fsx_file_system_id: Optional[str]
    source_path: str
    destination_s3_uri: str
    region: str
    profile: Optional[str]
    output_dir: Path
    destination_analysis_id: Optional[str] = None
    wait: bool = True
    timeout_seconds: int = 3600
    delete_data_in_file_system: bool = False
    export_kind: str = ANALYSIS_EXPORT_KIND
    destination_policy: str = NEW_DESTINATION_POLICY
    attempt_id: Optional[str] = None


@dataclasses.dataclass(frozen=True)
class ExportDraRecord:
    analysis_dir: str
    cluster_name: Optional[str]
    region: str
    fsx_file_system_id: str
    file_system_path: str
    headnode_path: str
    destination_s3_uri: str
    association_id: str
    lifecycle: str
    destination_policy: Optional[str] = None
    destination_was_empty: Optional[bool] = None
    s3_delete_requested: bool = False

    def to_payload(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)


def validate_destination_policy(
    destination_policy: str,
    *,
    export_kind: str = ANALYSIS_EXPORT_KIND,
) -> str:
    """Require one explicit non-destructive destination policy.

    Updating an existing destination is limited to ordinary analysis exports.
    Runtime assets, runtime caches, and shared references remain immutable
    fresh-prefix contracts.
    """

    policy = str(destination_policy or "").strip()
    if policy not in DESTINATION_POLICIES:
        raise ExportError(
            "destination_policy must be exactly one of "
            f"{sorted(DESTINATION_POLICIES)!r}; S3 delete, mirror, and two-way "
            "synchronization modes are not supported"
        )
    if policy == UPDATE_EXISTING_DESTINATION_POLICY and export_kind != ANALYSIS_EXPORT_KIND:
        raise ExportError(
            "destination_policy=update-existing is supported only for analysis exports; "
            "runtime assets, runtime caches, and shared references require a new prefix"
        )
    return policy


def validate_runtime_asset_export_source(source_path: str) -> str:
    """Require one immutable runtime asset beneath the aligned staging root."""

    normalized = normalize_export_source_path(source_path)
    suffix = normalized[len(ANALYSIS_EXPORT_ROOT) :].strip("/")
    parts = suffix.split("/")
    if len(parts) != 3 or parts[:2] != ["runtime_assets", "cached_envs"]:
        raise ExportError(
            "runtime_asset exports require exactly "
            "/fsx/analysis_results/runtime_assets/cached_envs/<asset>"
        )
    validate_analysis_segment(parts[2], field_name="runtime_asset")
    return normalized


def configure_logging(verbose: bool) -> None:
    """Configure workflow logging for export operations."""
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(message)s")


def _create_session(region: str, profile: Optional[str]):
    session_kwargs: Dict[str, str] = {"region_name": region}
    if profile:
        session_kwargs["profile_name"] = profile
    return boto3.Session(**session_kwargs)


def _safe_analysis_dir(candidate: str) -> str:
    parts = [part for part in str(candidate or "").strip("/").split("/") if part]
    if len(parts) != 2:
        raise ExportError("source_path must include <executing_entity>/<analysis_id>.")
    entity = validate_analysis_segment(parts[0], field_name="executing_entity")
    analysis_id = validate_analysis_segment(parts[1], field_name="analysis_id")
    return f"{entity}/{analysis_id}"


def analysis_headnode_path(source_path: str) -> str:
    normalized = normalize_export_source_path(source_path)
    suffix = normalized[len(ANALYSIS_EXPORT_ROOT) :]
    return f"{HEADNODE_ANALYSIS_EXPORT_ROOT}{suffix}"


def analysis_dir_from_source_path(source_path: str) -> str:
    normalized = normalize_export_source_path(source_path)
    suffix = normalized[len(ANALYSIS_EXPORT_ROOT) :].strip("/")
    return _safe_analysis_dir("/".join(suffix.split("/")[:2]))


def normalize_export_source_path(source_path: str) -> str:
    raw = str(source_path or "").strip()
    if not raw:
        raise ExportError("source_path is required.")
    if raw.startswith("/fsx/run_dir_mounts/") or raw == "/fsx/run_dir_mounts":
        raise ExportError("Run-directory mounts are read-oriented inputs, not export sources.")
    if raw.startswith("/fsx/data/") or raw == "/fsx/data":
        raise ExportError("Legacy /fsx/data is not an export source.")
    for role_root in (
        "/fsx/sequencing_run_data",
        "/fsx/references",
        "/fsx/control_data",
        "/fsx/staging",
    ):
        if raw == role_root or raw.startswith(f"{role_root}/"):
            raise ExportError(f"{role_root} is not an export source.")
    if raw.startswith("/fsx/exports/") or raw == "/fsx/exports":
        raise ExportError("The /fsx/exports staging namespace is not supported.")
    if raw.startswith(HEADNODE_ANALYSIS_EXPORT_ROOT):
        raw = ANALYSIS_EXPORT_ROOT + raw[len(HEADNODE_ANALYSIS_EXPORT_ROOT) :]
    elif raw.startswith("/fsx/"):
        raise ExportError(
            "source_path must be under /fsx/analysis_results/<executing_entity>/<analysis_id>."
        )
    if raw.startswith("/run_dir_mounts/"):
        raise ExportError("Run-directory mounts are read-oriented inputs, not export sources.")
    if raw.startswith("/data/") or raw == "/data":
        raise ExportError("Legacy /data is not an export source.")
    for role_root in ("/sequencing_run_data", "/references", "/control_data", "/staging"):
        if raw == role_root or raw.startswith(f"{role_root}/"):
            raise ExportError(f"{role_root} is not an export source.")
    if raw.startswith("/exports/") or raw == "/exports":
        raise ExportError("The /fsx/exports staging namespace is not supported.")
    if not raw.startswith("/"):
        raise ExportError("source_path must be an absolute FSx path.")
    if "//" in raw:
        raise ExportError("source_path must not contain duplicate slashes.")
    raw_parts = raw.strip("/").split("/")
    if any(part in {".", ".."} for part in raw_parts):
        raise ExportError("source_path must not contain '.' or '..' components.")
    parts = PurePosixPath(raw).parts
    normalized = "/" + "/".join(part for part in parts if part != "/")
    if not normalized.startswith(ANALYSIS_EXPORT_ROOT):
        raise ExportError(
            "source_path must be under /analysis_results/<executing_entity>/<analysis_id>."
        )
    suffix = normalized[len(ANALYSIS_EXPORT_ROOT) :].strip("/")
    source_parts = suffix.split("/")
    if len(source_parts) < 2:
        raise ExportError("source_path must include <executing_entity>/<analysis_id>.")
    _safe_analysis_dir("/".join(source_parts[:2]))
    for index, part in enumerate(source_parts[2:], start=1):
        validate_analysis_segment(part, field_name=f"nested_source_component_{index}")
    return normalized.rstrip("/") + "/"


def _allowed_export_destination_suffixes(
    *,
    source_path: str,
    cluster_name: Optional[str] = None,
    destination_analysis_id: Optional[str] = None,
) -> list[str]:
    normalized_source = normalize_export_source_path(source_path)
    source_suffix = normalized_source[len(ANALYSIS_EXPORT_ROOT) :]
    source_parts = source_suffix.rstrip("/").split("/")
    if (
        len(source_parts) == 3
        and source_parts[:2] == ["runtime_assets", "cached_envs"]
    ):
        # Runtime assets use the established standalone runtime-bucket layout,
        # not the reference-bucket layout used by their aligned FSx staging
        # path. Keep this exact so an export cannot drift into a second prefix.
        return [f"cached_envs/{source_parts[2]}/"]
    analysis_dir = "/".join(source_parts[:2])
    nested_suffix = "/".join(source_parts[2:])
    nested_tail = f"{nested_suffix}/" if nested_suffix else ""
    suffixes = [source_suffix]
    if cluster_name:
        cluster_segment = validate_analysis_segment(cluster_name, field_name="cluster_name")
        analysis_id = analysis_dir.split("/", 1)[1]
        cluster_suffix = f"{cluster_segment}/{analysis_id}/{nested_tail}"
        if cluster_suffix not in suffixes:
            suffixes.append(cluster_suffix)
        if destination_analysis_id:
            destination_segment = validate_analysis_segment(
                destination_analysis_id,
                field_name="destination_analysis_id",
            )
            if nested_suffix:
                source_leaf = source_parts[-1]
                package_suffix = (
                    f"{cluster_segment}/{destination_segment}/{source_leaf}/"
                )
                if package_suffix not in suffixes:
                    suffixes.append(package_suffix)
            destination_suffix = (
                f"{cluster_segment}/analysis_results/{destination_segment}/{nested_tail}"
            )
            if destination_suffix not in suffixes:
                suffixes.append(destination_suffix)
    elif destination_analysis_id:
        raise ExportError(
            "cluster_name is required when destination_analysis_id is provided"
        )
    return suffixes


def validate_export_destination_s3_uri(
    destination_s3_uri: str,
    *,
    source_path: str,
    cluster_name: Optional[str] = None,
    destination_analysis_id: Optional[str] = None,
    export_kind: str = ANALYSIS_EXPORT_KIND,
) -> str:
    destination = normalize_s3_uri(destination_s3_uri)
    parsed = urlparse(destination)
    key = parsed.path.lstrip("/")
    normalized_source = normalize_export_source_path(source_path)
    if export_kind == SHARED_REFERENCE_EXPORT_KIND:
        source_parts = (
            normalized_source[len(ANALYSIS_EXPORT_ROOT) :].rstrip("/").split("/")
        )
        if len(source_parts) != 2:
            raise ExportError(
                "shared-reference exports require one complete top-level "
                "/fsx/analysis_results/<executing_entity>/<resource_id> root"
            )
        resource_id = validate_analysis_segment(
            source_parts[1], field_name="shared_reference_resource_id"
        )
        destination_parts = [part for part in key.rstrip("/").split("/") if part]
        if len(destination_parts) < 2:
            raise ExportError(
                "shared-reference destination_s3_uri must include a namespace and resource id"
            )
        for index, part in enumerate(destination_parts, start=1):
            validate_analysis_segment(
                part, field_name=f"shared_reference_destination_component_{index}"
            )
        if destination_parts[-1] != resource_id:
            raise ExportError(
                "shared-reference destination leaf must exactly match source resource id "
                f"{resource_id!r}; got {destination_parts[-1]!r}"
            )
        return destination
    if export_kind not in EXPORT_KINDS:
        raise ExportError(
            f"unsupported export kind: {export_kind!r}; expected one of {sorted(EXPORT_KINDS)!r}"
        )
    expected_keys = _allowed_export_destination_suffixes(
        source_path=source_path,
        cluster_name=cluster_name,
        destination_analysis_id=destination_analysis_id,
    )
    source_parts = normalized_source[len(ANALYSIS_EXPORT_ROOT) :].rstrip("/").split("/")
    is_runtime_asset = (
        len(source_parts) == 3
        and source_parts[:2] == ["runtime_assets", "cached_envs"]
    )
    destination_matches = (
        key == expected_keys[0]
        if is_runtime_asset
        else any(key.endswith(expected_key) for expected_key in expected_keys)
    )
    if not destination_matches:
        raise ExportError(
            "destination_s3_uri must end with one of "
            f"{expected_keys!r}; got s3://{parsed.netloc}/{key}"
        )
    return destination


def clone_status_evidence_s3_uri(
    *,
    source_path: str,
    destination_s3_uri: str,
    cluster_name: Optional[str] = None,
    destination_analysis_id: Optional[str] = None,
) -> str:
    """Return the one v2 status object that a full analysis export must retain.

    This deliberately accepts only a complete analysis-root export.  A nested
    export cannot honestly claim to contain the clone-root execution record.
    """

    normalized_source = normalize_export_source_path(source_path)
    analysis_dir = analysis_dir_from_source_path(normalized_source)
    expected_source = f"{ANALYSIS_EXPORT_ROOT}{analysis_dir}/"
    if normalized_source != expected_source:
        raise ExportError(
            "clone-status evidence requires the complete analysis directory, not a nested export"
        )
    destination = validate_export_destination_s3_uri(
        destination_s3_uri,
        source_path=normalized_source,
        cluster_name=cluster_name,
        destination_analysis_id=destination_analysis_id,
    )
    return f"{destination}daylily-omics-analysis/{EXECUTION_STATUS_FILENAME}"


def verify_exported_clone_status_v2_evidence(
    s3_client: Any,
    *,
    source_path: str,
    destination_s3_uri: str,
    cluster_name: Optional[str] = None,
    destination_analysis_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Read and validate the exported canonical v2 record without mutation."""

    status_s3_uri = clone_status_evidence_s3_uri(
        source_path=source_path,
        destination_s3_uri=destination_s3_uri,
        cluster_name=cluster_name,
        destination_analysis_id=destination_analysis_id,
    )
    parsed = urlparse(status_s3_uri)
    bucket = parsed.netloc
    key = parsed.path.lstrip("/")
    try:
        response = s3_client.get_object(Bucket=bucket, Key=key)
        body = response.get("Body")
        if body is None or not hasattr(body, "read"):
            raise ExportError("S3 clone-status evidence object has no readable body")
        raw_bytes = body.read()
    except (BotoCoreError, ClientError, OSError) as exc:
        raise ExportError(
            "Unable to read exported clone-resident status v2 evidence "
            f"at {status_s3_uri}: {exc}"
        ) from exc
    if not isinstance(raw_bytes, bytes):
        raise ExportError("S3 clone-status evidence body must be bytes")
    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ExportError(
            f"Exported clone-resident status v2 is not valid JSON: {status_s3_uri}"
        ) from exc
    normalized_source = normalize_export_source_path(source_path)
    analysis_root = analysis_headnode_path(normalized_source).rstrip("/")
    repo_path = f"{analysis_root}/daylily-omics-analysis"
    try:
        validated = validate_execution_status(
            payload,
            repo_path=repo_path,
            analysis_root=analysis_root,
        )
    except ExecutionStatusError as exc:
        raise ExportError(
            f"Exported clone-resident status v2 is invalid at {status_s3_uri}: {exc}"
        ) from exc
    attempts = validated["attempts"]
    if not attempts:
        raise ExportError(
            "Exported clone-resident status v2 contains no retained execution attempts: "
            f"{status_s3_uri}"
        )
    return {
        "required": True,
        "verified": True,
        "s3_uri": status_s3_uri,
        "schema_version": EXECUTION_STATUS_SCHEMA_VERSION,
        "attempt_count": len(attempts),
        "latest_attempt_id": attempts[-1]["attempt_id"],
    }


def verify_exported_destination_evidence(
    s3_client: Any,
    *,
    source_path: str,
    destination_s3_uri: str,
    cluster_name: Optional[str] = None,
    destination_analysis_id: Optional[str] = None,
    export_kind: str = ANALYSIS_EXPORT_KIND,
) -> Dict[str, Any]:
    """Return bounded, exact-prefix evidence for a completed DRA export.

    This verification stays inside DYEC so callers never substitute their own
    S3 listing logic for the public export receipt. It fails closed if a
    bounded listing cannot prove the complete destination is non-empty.
    """

    destination = validate_export_destination_s3_uri(
        destination_s3_uri,
        source_path=source_path,
        cluster_name=cluster_name,
        destination_analysis_id=destination_analysis_id,
        export_kind=export_kind,
    )
    parsed = urlparse(destination)
    bucket = parsed.netloc
    prefix = parsed.path.lstrip("/")
    continuation_token: str | None = None
    object_count = 0
    total_bytes = 0
    list_request_count = 0
    try:
        for _page in range(MAX_DESTINATION_EVIDENCE_PAGES):
            request: Dict[str, Any] = {"Bucket": bucket, "Prefix": prefix, "MaxKeys": 1000}
            if continuation_token is not None:
                request["ContinuationToken"] = continuation_token
            response = s3_client.list_objects_v2(**request)
            list_request_count += 1
            contents = response.get("Contents") or []
            if not isinstance(contents, list):
                raise ExportError("S3 export destination listing returned malformed contents")
            for item in contents:
                if not isinstance(item, dict):
                    raise ExportError("S3 export destination listing returned malformed object rows")
                size = item.get("Size")
                if isinstance(size, bool) or not isinstance(size, int) or size < 0:
                    raise ExportError("S3 export destination listing returned an invalid object size")
                object_count += 1
                total_bytes += size
            if response.get("IsTruncated") is not True:
                break
            continuation_token = str(response.get("NextContinuationToken") or "").strip()
            if not continuation_token:
                raise ExportError("S3 export destination listing was truncated without a token")
        else:
            raise ExportError(
                "S3 export destination exceeds the bounded verification page limit"
            )
    except (BotoCoreError, ClientError, OSError) as exc:
        raise ExportError(
            f"Unable to verify exported S3 destination {destination}: {exc}"
        ) from exc
    if object_count < 1:
        raise ExportError(f"Exported S3 destination contains no objects: {destination}")
    return {
        "required": True,
        "verified": True,
        "schema_version": "dyec.export.destination_evidence.v1",
        "s3_uri": destination,
        "list_request_count": list_request_count,
        "object_count": object_count,
        "total_bytes": total_bytes,
        "max_page_limit": MAX_DESTINATION_EVIDENCE_PAGES,
    }


def resolve_launch_export_destination_s3_uri(
    destination_s3_uri: str,
    *,
    source_path: str,
    cluster_name: Optional[str] = None,
    destination_analysis_id: Optional[str] = None,
) -> str:
    """Resolve a workflow launch auto-export destination.

    The workflow launcher accepts either a full destination or an export root. When an
    export root is supplied, append <cluster>/<analysis_id>/ before handing the value
    to the headnode/export workflow.
    """

    destination = normalize_s3_uri(destination_s3_uri)
    parsed = urlparse(destination)
    key = parsed.path.lstrip("/")
    expected_keys = _allowed_export_destination_suffixes(
        source_path=source_path,
        cluster_name=cluster_name,
        destination_analysis_id=destination_analysis_id,
    )
    if any(key.endswith(expected_key) for expected_key in expected_keys):
        return validate_export_destination_s3_uri(
            destination,
            source_path=source_path,
            cluster_name=cluster_name,
            destination_analysis_id=destination_analysis_id,
        )
    if not cluster_name:
        raise ExportError(
            "--cluster is required when --export-destination-s3-uri is an export root "
            "instead of a full <executing_entity>/<analysis_id>/ destination."
        )
    normalized_source = normalize_export_source_path(source_path)
    source_parts = normalized_source[len(ANALYSIS_EXPORT_ROOT) :].rstrip("/").split("/")
    analysis_id = source_parts[1]
    nested_suffix = "/".join(source_parts[2:])
    nested_tail = f"{nested_suffix}/" if nested_suffix else ""
    cluster_segment = validate_analysis_segment(cluster_name, field_name="cluster_name")
    return validate_export_destination_s3_uri(
        f"{destination}{cluster_segment}/{analysis_id}/{nested_tail}",
        source_path=source_path,
        cluster_name=cluster_name,
        destination_analysis_id=destination_analysis_id,
    )


def inspect_s3_destination_admission(
    client: Any,
    destination_s3_uri: str,
    *,
    destination_policy: str,
    source_path: str,
    cluster_name: Optional[str] = None,
    destination_analysis_id: Optional[str] = None,
    export_kind: str = ANALYSIS_EXPORT_KIND,
) -> tuple[str, Dict[str, Any]]:
    """Inspect one exact S3 prefix and enforce its non-destructive admission policy."""

    policy = validate_destination_policy(destination_policy, export_kind=export_kind)
    destination = validate_export_destination_s3_uri(
        destination_s3_uri,
        source_path=source_path,
        cluster_name=cluster_name,
        destination_analysis_id=destination_analysis_id,
        export_kind=export_kind,
    )
    parsed = urlparse(destination)
    bucket = parsed.netloc
    prefix = parsed.path.lstrip("/")
    try:
        response = client.list_objects_v2(Bucket=bucket, Prefix=prefix, MaxKeys=1)
    except (BotoCoreError, ClientError) as exc:
        raise ExportError(f"Unable to inspect S3 destination prefix {destination}: {exc}") from exc
    raw_key_count = response.get("KeyCount", 0)
    if isinstance(raw_key_count, bool) or not isinstance(raw_key_count, int):
        raise ExportError(
            f"S3 destination prefix inspection returned an invalid KeyCount: {destination}"
        )
    if raw_key_count < 0 or raw_key_count > 1:
        raise ExportError(
            f"S3 destination prefix inspection returned an out-of-range KeyCount: {destination}"
        )
    destination_empty = raw_key_count == 0
    if policy == NEW_DESTINATION_POLICY and not destination_empty:
        raise ExportError(f"S3 destination prefix is not empty: {destination}")
    return destination, {
        "schema_version": "dyec.export.destination_admission.v1",
        "destination_policy": policy,
        "destination_empty": destination_empty,
        "observation_max_keys": 1,
        "observed_key_count": raw_key_count,
        "s3_delete_requested": False,
        "s3_delete_supported": False,
        "deleted_fsx_files_leave_s3_objects_untouched": True,
    }


def validate_s3_destination_prefix_empty(
    client: Any,
    destination_s3_uri: str,
    *,
    source_path: str,
    cluster_name: Optional[str] = None,
    destination_analysis_id: Optional[str] = None,
    export_kind: str = ANALYSIS_EXPORT_KIND,
) -> str:
    """Preserve the historical fail-closed fresh-prefix validator."""

    destination, _evidence = inspect_s3_destination_admission(
        client,
        destination_s3_uri,
        destination_policy=NEW_DESTINATION_POLICY,
        source_path=source_path,
        cluster_name=cluster_name,
        destination_analysis_id=destination_analysis_id,
        export_kind=export_kind,
    )
    return destination


def resolve_export_fsx_id(
    client: Any,
    *,
    cluster_name: Optional[str],
    fsx_file_system_id: Optional[str],
) -> str:
    if fsx_file_system_id:
        return str(fsx_file_system_id).strip()
    if not cluster_name:
        raise ExportError("Provide --cluster or --fsx-file-system-id.")
    return resolve_fsx_file_system_id(client, cluster_name)


def _parse_inspection_timestamp(value: str, *, field_name: str) -> datetime:
    raw = str(value or "").strip()
    if raw.endswith("Z"):
        raw = f"{raw[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ExportError(f"{field_name} must be an ISO-8601 timestamp with timezone") from exc
    if parsed.tzinfo is None:
        raise ExportError(f"{field_name} must include a timezone")
    return parsed.astimezone(timezone.utc)


def _utc_iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _task_timestamp(task: Mapping[str, Any], field: str) -> datetime:
    value = task.get(field)
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ExportError(f"FSx export task is missing timezone-aware {field}")
    return value.astimezone(timezone.utc)


def _list_export_tasks(client: Any, *, fsx_file_system_id: str) -> list[Dict[str, Any]]:
    request: Dict[str, Any] = {
        "Filters": [{"Name": "file-system-id", "Values": [fsx_file_system_id]}],
        "MaxResults": 100,
    }
    tasks: list[Dict[str, Any]] = []
    while True:
        try:
            response = client.describe_data_repository_tasks(**request)
        except (BotoCoreError, ClientError) as exc:
            raise ExportError(f"Unable to inspect FSx data repository tasks: {exc}") from exc
        rows = response.get("DataRepositoryTasks") or []
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ExportError("FSx data repository task inventory is malformed")
        tasks.extend(rows)
        next_token = str(response.get("NextToken") or "").strip()
        if not next_token:
            return tasks
        request["NextToken"] = next_token


def _lookup_cloudtrail_events(
    client: Any,
    *,
    event_name: str,
    started_after: datetime,
    started_before: datetime,
) -> list[Dict[str, Any]]:
    request: Dict[str, Any] = {
        "LookupAttributes": [
            {"AttributeKey": "EventName", "AttributeValue": event_name}
        ],
        "StartTime": started_after,
        "EndTime": started_before,
        "MaxResults": 50,
    }
    events: list[Dict[str, Any]] = []
    for _page in range(20):
        try:
            response = client.lookup_events(**request)
        except (BotoCoreError, ClientError) as exc:
            raise ExportError(f"Unable to inspect CloudTrail {event_name} events: {exc}") from exc
        rows = response.get("Events") or []
        if not isinstance(rows, list):
            raise ExportError(f"CloudTrail {event_name} inventory is malformed")
        for row in rows:
            if not isinstance(row, Mapping):
                raise ExportError(f"CloudTrail {event_name} inventory contains a malformed row")
            raw_event = row.get("CloudTrailEvent")
            if not isinstance(raw_event, str):
                raise ExportError(f"CloudTrail {event_name} row has no event document")
            try:
                document = json.loads(raw_event)
            except json.JSONDecodeError as exc:
                raise ExportError(f"CloudTrail {event_name} event document is invalid") from exc
            if not isinstance(document, dict):
                raise ExportError(f"CloudTrail {event_name} event document is not an object")
            if (
                document.get("eventSource") != "fsx.amazonaws.com"
                or document.get("eventName") != event_name
                or document.get("errorCode") is not None
                or document.get("errorMessage") is not None
            ):
                continue
            event_time = _parse_inspection_timestamp(
                str(document.get("eventTime") or ""),
                field_name=f"CloudTrail {event_name} eventTime",
            )
            if not started_after <= event_time <= started_before:
                continue
            document["_event_id"] = str(row.get("EventId") or document.get("eventID") or "")
            document["_event_time"] = event_time
            events.append(document)
        next_token = str(response.get("NextToken") or "").strip()
        if not next_token:
            return events
        request["NextToken"] = next_token
    raise ExportError(f"CloudTrail {event_name} inspection exceeded the bounded page limit")


def _request_mapping(event: Mapping[str, Any], *, event_name: str) -> Mapping[str, Any]:
    request = event.get("requestParameters")
    if not isinstance(request, Mapping):
        raise ExportError(f"CloudTrail {event_name} event has no request parameters")
    return request


def _response_mapping(event: Mapping[str, Any], *, event_name: str) -> Mapping[str, Any]:
    response = event.get("responseElements")
    if not isinstance(response, Mapping):
        raise ExportError(f"CloudTrail {event_name} event has no response elements")
    return response


def _event_identity(event: Mapping[str, Any]) -> tuple[str, str]:
    identity = event.get("userIdentity")
    if not isinstance(identity, Mapping):
        raise ExportError("CloudTrail FSx event has no user identity")
    principal_id = str(identity.get("principalId") or "").strip()
    account_id = str(event.get("recipientAccountId") or "").strip()
    if not principal_id or not account_id:
        raise ExportError("CloudTrail FSx event has incomplete caller identity")
    return principal_id, account_id


def _event_receipt(event: Mapping[str, Any]) -> Dict[str, Any]:
    event_time = event.get("_event_time")
    if not isinstance(event_time, datetime):
        raise ExportError("CloudTrail FSx event has no parsed event time")
    event_id = str(event.get("_event_id") or "").strip()
    request_id = str(event.get("requestID") or "").strip()
    if not event_id or not request_id:
        raise ExportError("CloudTrail FSx event has incomplete immutable identifiers")
    return {
        "event_id": event_id,
        "request_id": request_id,
        "event_time": _utc_iso(event_time),
    }


def inspect_completed_export(
    *,
    cluster_name: str,
    fsx_file_system_id: str,
    source_path: str,
    destination_s3_uri: str,
    destination_analysis_id: str,
    started_after: str,
    started_before: str,
    region: str,
    profile: Optional[str],
    fsx_client: Optional[Any] = None,
    cloudtrail_client: Optional[Any] = None,
    s3_client: Optional[Any] = None,
    native_inventory: Optional[Dict[str, Any]] = None,
    native_inventory_sha256: Optional[str] = None,
    source_inventory_probe: Optional[Any] = None,
    verification_phase: str = "detached",
    mapped_root_representation: Optional[str] = None,
    pre_export_inventory: Optional[Dict[str, Any]] = None,
    pre_export_inventory_sha256: Optional[str] = None,
    directory_metadata_plan: Optional[list] = None,
    expected_task_id: Optional[str] = None,
    expected_association_id: Optional[str] = None,
    association_started_after: Optional[str] = None,
    association_started_before: Optional[str] = None,
) -> Dict[str, Any]:
    """Prove one completed transfer using only read-only provider and S3 calls."""

    normalized_cluster = str(cluster_name or "").strip()
    normalized_fsx_id = str(fsx_file_system_id or "").strip()
    if not normalized_cluster:
        raise ExportError("cluster_name is required for completed export inspection")
    if not normalized_fsx_id:
        raise ExportError("fsx_file_system_id is required for completed export inspection")
    normalized_source = normalize_export_source_path(source_path)
    if verification_phase not in {"attached", "detached"}:
        raise ExportError("verification_phase must be attached or detached")
    if verification_phase == "attached" and native_inventory is None:
        raise ExportError("Attached inspection requires explicit native inventory evidence")
    if directory_metadata_plan is not None and (native_inventory is None or verification_phase != "attached"):
        raise ExportError("Directory metadata planning requires explicit native inventory and attached output DRA")
    if expected_task_id is not None and re.fullmatch(r"task-[0-9a-f]{17}", expected_task_id) is None:
        raise ExportError("Expected FSx task ID is invalid")
    if mapped_root_representation is not None:
        if native_inventory is None or mapped_root_representation != "dra-prefix":
            raise ExportError("Mapped root representation requires native inventory and explicit dra-prefix")
    normalized_destination = validate_export_destination_s3_uri(
        destination_s3_uri,
        source_path=normalized_source,
        cluster_name=normalized_cluster,
        destination_analysis_id=destination_analysis_id,
    )
    if native_inventory is not None:
        from daylily_ec.export_inventory import validate_manifest

        validate_manifest(native_inventory, cluster=normalized_cluster, fsx_id=normalized_fsx_id,
                          source=normalized_source, destination=normalized_destination)
        if (not callable(source_inventory_probe)
                or re.fullmatch(r"[0-9a-f]{64}", native_inventory_sha256 or "") is None):
            raise ExportError("Native inspection requires supplied digest and fresh source probe")
    elif native_inventory_sha256 is not None or source_inventory_probe is not None:
        raise ExportError("Native inventory options require a supplied manifest")
    if pre_export_inventory is not None or pre_export_inventory_sha256 is not None:
        from daylily_ec.export_inventory import validate_manifest, validate_snapshot_pair
        if (native_inventory is None or pre_export_inventory is None
                or re.fullmatch(r"[0-9a-f]{64}", pre_export_inventory_sha256 or "") is None):
            raise ExportError("Dual snapshots require native post inventory and paired explicit pre inventory/digest")
        validate_manifest(pre_export_inventory, cluster=normalized_cluster, fsx_id=normalized_fsx_id,
                          source=normalized_source, destination=normalized_destination)
        validate_snapshot_pair(pre_export_inventory, native_inventory)
    after = _parse_inspection_timestamp(started_after, field_name="started_after")
    before = _parse_inspection_timestamp(started_before, field_name="started_before")
    if before <= after:
        raise ExportError("started_before must be later than started_after")
    if before - after > timedelta(hours=6):
        raise ExportError("completed export inspection window must not exceed six hours")
    if before > datetime.now(timezone.utc) + timedelta(minutes=5):
        raise ExportError("started_before must not be in the future")
    association_options = (expected_association_id, association_started_after, association_started_before)
    retained_association = any(value is not None for value in association_options)
    association_after, association_before = after, before
    if retained_association:
        if not all(isinstance(value, str) and value for value in association_options):
            raise ExportError("Retained association inspection requires its exact ID and both creation-window bounds")
        if re.fullmatch(r"dra-[0-9a-f]{17}", expected_association_id) is None:
            raise ExportError("Expected FSx association ID is invalid")
        if expected_task_id is None:
            raise ExportError("Retained association inspection requires an explicit exact task ID")
        association_after = _parse_inspection_timestamp(
            association_started_after, field_name="association_started_after")
        association_before = _parse_inspection_timestamp(
            association_started_before, field_name="association_started_before")
        if association_before <= association_after:
            raise ExportError("association_started_before must be later than association_started_after")
        if association_before - association_after > timedelta(hours=6):
            raise ExportError("association creation inspection window must not exceed six hours")
        if association_before > datetime.now(timezone.utc) + timedelta(minutes=5):
            raise ExportError("association_started_before must not be in the future")

    session = None
    if fsx_client is None or cloudtrail_client is None or s3_client is None:
        session = _create_session(region, profile)
    fsx = fsx_client or session.client("fsx")
    cloudtrail = cloudtrail_client or session.client("cloudtrail")
    s3 = s3_client or session.client("s3")

    matching_tasks: list[Dict[str, Any]] = []
    for task in _list_export_tasks(fsx, fsx_file_system_id=normalized_fsx_id):
        paths = task.get("Paths")
        if (directory_metadata_plan is not None
                and str(task.get("Type") or "").upper() == "EXPORT_TO_REPOSITORY"
                and str(task.get("Lifecycle") or "").upper() in {"PENDING", "EXECUTING"}):
            if not isinstance(paths, list) or not paths or any(
                normalized_source.startswith(normalize_export_source_path(path))
                or normalize_export_source_path(path).startswith(normalized_source) for path in paths
            ):
                raise ExportError("Directory metadata reconciliation is blocked by an active overlapping export task")
        if (
            task.get("FileSystemId") != normalized_fsx_id
            or str(task.get("Type") or "").upper() != "EXPORT_TO_REPOSITORY"
            or str(task.get("Lifecycle") or "").upper() != "SUCCEEDED"
            or not isinstance(paths, list)
            or paths != [normalized_source]
        ):
            continue
        creation_time = _task_timestamp(task, "CreationTime")
        end_time = _task_timestamp(task, "EndTime")
        if not (after <= creation_time <= end_time <= before):
            continue
        report = task.get("Report")
        if not isinstance(report, Mapping):
            continue
        report_path = str(report.get("Path") or "").strip()
        expected_report_root = f"{normalized_destination}_daylily_monitor/fsx-export/"
        if (
            report.get("Enabled") is not True
            or report.get("Format") != "REPORT_CSV_20191124"
            or report.get("Scope") != "FAILED_FILES_ONLY"
            or not report_path.startswith(expected_report_root)
            or not report_path.endswith("/export-report/")
        ):
            continue
        if expected_task_id is None or task.get("TaskId") == expected_task_id:
            matching_tasks.append(task)
    if len(matching_tasks) != 1:
        raise ExportError(
            "completed export inspection requires exactly one successful FSx task in the window"
        )
    task = matching_tasks[0]
    if retained_association and association_before > _task_timestamp(task, "CreationTime"):
        raise ExportError("Retained association creation window must end no later than the selected task creation")
    if native_inventory is not None:
        task_status = task.get("Status") or {}
        if not isinstance(task_status, Mapping):
            raise ExportError("Native export task status is malformed")
        failed_count = task_status.get("FailedCount", 0)
        if type(failed_count) is not int or failed_count != 0:
            raise ExportError("Native export task reports failed files")
    task_id = str(task.get("TaskId") or "").strip()
    if not task_id:
        raise ExportError("completed export inspection task has no task id")
    task_report = task.get("Report")
    if not isinstance(task_report, Mapping):
        raise ExportError("completed export inspection task has no report")
    report_path = str(task_report.get("Path") or "").strip()

    create_association_events = _lookup_cloudtrail_events(
        cloudtrail,
        event_name="CreateDataRepositoryAssociation",
        started_after=association_after,
        started_before=association_before,
    )
    matching_association_events: list[Dict[str, Any]] = []
    expected_name_tag = analysis_dir_from_source_path(normalized_source)
    for event in create_association_events:
        request = _request_mapping(event, event_name="CreateDataRepositoryAssociation")
        raw_tags = request.get("tags")
        tag_rows = raw_tags if isinstance(raw_tags, list) else []
        tags = {
            str(item.get("key") or ""): str(item.get("value") or "")
            for item in tag_rows
            if isinstance(item, Mapping)
        }
        try:
            event_destination = normalize_s3_uri(
                str(request.get("dataRepositoryPath") or "")
            )
        except RunMountError:
            continue
        if (
            request.get("fileSystemId") != normalized_fsx_id
            or request.get("fileSystemPath") != normalized_source
            or event_destination != normalized_destination
            or request.get("batchImportMetaDataOnCreate") is not False
            or tags.get("daylily:purpose") != EXPORT_PURPOSE_TAG
            or tags.get("Name") != expected_name_tag
        ):
            continue
        response = _response_mapping(event, event_name="CreateDataRepositoryAssociation")
        association = response.get("association")
        if not isinstance(association, Mapping):
            continue
        association_id = str(association.get("associationId") or "").strip()
        if not association_id:
            continue
        if expected_association_id is not None and association_id != expected_association_id:
            continue
        event["_association_id"] = association_id
        matching_association_events.append(event)
    if len(matching_association_events) != 1:
        raise ExportError(
            "completed export inspection requires exactly one matching DRA creation event"
        )
    association_event = matching_association_events[0]
    association_id = str(association_event["_association_id"])

    create_task_events = _lookup_cloudtrail_events(
        cloudtrail,
        event_name="CreateDataRepositoryTask",
        started_after=after,
        started_before=before,
    )
    matching_task_events: list[Dict[str, Any]] = []
    for event in create_task_events:
        request = _request_mapping(event, event_name="CreateDataRepositoryTask")
        response = _response_mapping(event, event_name="CreateDataRepositoryTask")
        response_task = response.get("dataRepositoryTask")
        request_report = request.get("report")
        try:
            event_report_path = normalize_s3_uri(
                str(request_report.get("path") or "")
                if isinstance(request_report, Mapping)
                else ""
            )
        except RunMountError:
            continue
        if (
            request.get("fileSystemId") != normalized_fsx_id
            or str(request.get("type") or "").upper() != "EXPORT_TO_REPOSITORY"
            or request.get("paths") != [normalized_source]
            or not isinstance(request_report, Mapping)
            or event_report_path != normalize_s3_uri(report_path)
            or not isinstance(response_task, Mapping)
            or response_task.get("taskId") != task_id
        ):
            continue
        matching_task_events.append(event)
    if len(matching_task_events) != 1:
        raise ExportError(
            "completed export inspection requires exactly one matching task creation event"
        )
    task_event = matching_task_events[0]

    delete_events = _lookup_cloudtrail_events(
        cloudtrail,
        event_name="DeleteDataRepositoryAssociation",
        started_after=after,
        started_before=before,
    ) if verification_phase == "detached" else []
    matching_delete_events = [
        event
        for event in delete_events
        if (
            (request := _request_mapping(
                event,
                event_name="DeleteDataRepositoryAssociation",
            )).get("associationId")
            == association_id
            and request.get("deleteDataInFileSystem") is False
        )
    ]
    if verification_phase == "detached" and len(matching_delete_events) != 1:
        raise ExportError(
            "completed export inspection requires exactly one preserving DRA deletion event"
        )
    delete_event = matching_delete_events[0] if verification_phase == "detached" else None

    event_times = [
        association_event.get("_event_time"),
        task_event.get("_event_time"),
    ]
    if delete_event is not None:
        event_times.append(delete_event.get("_event_time"))
    if any(not isinstance(value, datetime) for value in event_times):
        raise ExportError("completed export inspection event timeline is incomplete")
    if event_times != sorted(event_times):
        raise ExportError("completed export inspection event timeline is out of order")
    identities = {
        _event_identity(association_event),
        _event_identity(task_event),
    }
    if delete_event is not None:
        identities.add(_event_identity(delete_event))
    if len(identities) != 1:
        raise ExportError("completed export inspection events have different caller identities")

    try:
        association_response = fsx.describe_data_repository_associations(
            AssociationIds=[association_id]
        )
    except ClientError as exc:
        code = str((exc.response.get("Error") or {}).get("Code") or "")
        if code != "DataRepositoryAssociationNotFound":
            raise ExportError(f"Unable to confirm detached export DRA: {exc}") from exc
        association_response = {"Associations": []}
    except BotoCoreError as exc:
        raise ExportError(f"Unable to confirm detached export DRA: {exc}") from exc
    associations = association_response.get("Associations") or []
    if verification_phase == "detached":
        if associations:
            raise ExportError("completed export inspection found the output DRA still present")
    elif (not isinstance(associations, list) or len(associations) != 1
          or not isinstance(associations[0], Mapping)
          or associations[0].get("AssociationId") != association_id
          or associations[0].get("FileSystemId") != normalized_fsx_id
          or associations[0].get("FileSystemPath") != normalized_source
          or associations[0].get("DataRepositoryPath") != normalized_destination
          or associations[0].get("Lifecycle") != "AVAILABLE"):
        raise ExportError("Attached native inspection requires the exact available output DRA")
    if directory_metadata_plan is not None:
        s3_policy = associations[0].get("S3") or {}
        if any((s3_policy.get(policy) or {}).get("Events")
               for policy in ("AutoImportPolicy", "AutoExportPolicy")):
            raise ExportError("Directory metadata reconciliation requires inactive DRA auto-import/export policies")

    if native_inventory is not None:
        from daylily_ec.export_inventory import compare_scan, verify_s3_inventory

        filesystem = describe_fsx_file_system(fsx, normalized_fsx_id)
        if filesystem.get("FileSystemId") != normalized_fsx_id:
            raise ExportError("Native source FSx describe identity mismatch")
        validate_dra_compatible_file_system(filesystem)
        mount_name = str((filesystem.get("LustreConfiguration") or {}).get("MountName") or "")
        if not mount_name:
            raise ExportError("Native source verification requires exact FSx Lustre mount name")
        scan_before = source_inventory_probe(mount_name)
        compare_scan(scan_before, native_inventory, mount_name)
        destination_evidence = verify_s3_inventory(
            s3, native_inventory, report_path=report_path,
            mapped_root_representation=mapped_root_representation,
            pre_export_inventory=pre_export_inventory,
            directory_metadata_plan=directory_metadata_plan,
        )
        compare_scan(source_inventory_probe(mount_name), native_inventory, mount_name)
        destination_evidence["manifest_sha256"] = native_inventory_sha256
        if pre_export_inventory is not None:
            destination_evidence["pre_export_manifest_sha256"] = pre_export_inventory_sha256
            destination_evidence["post_export_manifest_sha256"] = native_inventory_sha256
        destination_evidence["mapped_root"]["manifest_sha256"] = native_inventory_sha256
        destination_evidence["mapped_root"]["source_metadata_verified"] = True
        destination_evidence["fresh_source_inventory_verified"] = True
        destination_evidence["source_mount"] = scan_before["mount"]
        destination_evidence["noatime_verified"] = True
        clone_status_evidence = {"required": False, "verified": False,
                                 "reason": "native_inventory_has_no_DayOA_status_claim"}
    else:
        clone_status_evidence = verify_exported_clone_status_v2_evidence(
            s3,
            source_path=normalized_source,
            destination_s3_uri=normalized_destination,
            cluster_name=normalized_cluster,
            destination_analysis_id=destination_analysis_id,
        )
        destination_evidence = verify_exported_destination_evidence(
            s3,
            source_path=normalized_source,
            destination_s3_uri=normalized_destination,
            cluster_name=normalized_cluster,
            destination_analysis_id=destination_analysis_id,
        )
    return {
        "schema_version": EXPORT_INSPECTION_SCHEMA,
        "ok": True,
        "operation": "inspect",
        "read_only": True,
        "status": ("directory_metadata_reconciliation_required" if directory_metadata_plan is not None
                   else "success" if verification_phase == "detached" else "verified_pending_detach"),
        "phase": ("metadata_plan" if directory_metadata_plan is not None
                  else "complete" if verification_phase == "detached" else "verified_before_detach"),
        "complete": verification_phase == "detached",
        "verification_phase": verification_phase,
        "cluster_name": normalized_cluster,
        "region": region,
        "fsx_file_system_id": normalized_fsx_id,
        "association_id": association_id,
        "source_path": normalized_source,
        "headnode_path": analysis_headnode_path(normalized_source),
        "destination_s3_uri": normalized_destination,
        "destination_analysis_id": destination_analysis_id,
        "task_id": task_id,
        "task_lifecycle": "SUCCEEDED",
        "report_path": report_path,
        "detached": verification_phase == "detached",
        "detach_lifecycle": "DELETED" if verification_phase == "detached" else "AVAILABLE",
        "delete_data_in_file_system": False,
        "failure_details": {},
        "started_after": _utc_iso(after),
        "started_before": _utc_iso(before),
        **({"retained_association_provenance": {
            "association_id": association_id,
            "started_after": _utc_iso(association_after),
            "started_before": _utc_iso(association_before),
            "create_association": _event_receipt(association_event),
        }} if retained_association else {}),
        "task_created_at": _utc_iso(_task_timestamp(task, "CreationTime")),
        "task_completed_at": _utc_iso(_task_timestamp(task, "EndTime")),
        "cloudtrail": {
            "create_association": _event_receipt(association_event),
            "create_task": _event_receipt(task_event),
            "delete_association": _event_receipt(delete_event) if delete_event is not None else None,
        },
        "clone_status_v2_evidence": clone_status_evidence,
        "destination_s3_evidence": destination_evidence,
        "warnings": destination_evidence.get("warnings", []),
        "evidence_kind": "native_inventory" if native_inventory is not None else "dayoa_status_v2",
        **({"completion_scope": "transport_inventory_inspection", "preservation_acceptance_verified": False}
           if native_inventory is not None else {}),
    }


def require_manual_export_compatible(association: Mapping[str, Any]) -> None:
    events = ((association.get("S3") or {}).get("AutoExportPolicy") or {}).get("Events")
    if events:
        raise ExportError(
            f"FSx automatic export on {association.get('AssociationId')} precludes explicit "
            "EXPORT_TO_REPOSITORY tasks on this filesystem."
        )


def validate_no_overlapping_export_dra(
    client: Any,
    *,
    fsx_file_system_id: str,
    source_path: str,
    destination_s3_uri: Optional[str] = None,
) -> None:
    try:
        associations = describe_data_repository_associations(
            client,
            filters=[{"Name": "file-system-id", "Values": [fsx_file_system_id]}],
        )
    except (BotoCoreError, ClientError, RunMountError) as exc:
        raise ExportError(f"Unable to inspect existing FSx data repository associations: {exc}") from exc
    normalized_source = normalize_export_source_path(source_path)
    normalized_destination = (
        normalize_s3_uri(destination_s3_uri) if destination_s3_uri else None
    )
    for association in associations:
        require_manual_export_compatible(association)
        if not association_is_active(association):
            continue
        association_id = str(association.get("AssociationId") or "unknown")
        existing_path = str(association.get("FileSystemPath") or "")
        if existing_path and paths_overlap(existing_path, normalized_source):
            raise ExportError(
                "source_path overlaps existing FSx data repository association "
                f"{association_id} at {existing_path}."
            )
        existing_repository = str(association.get("DataRepositoryPath") or "")
        if (
            normalized_destination
            and existing_repository
            and paths_overlap(
                normalize_s3_uri(existing_repository),
                normalized_destination,
            )
        ):
            raise ExportError(
                "destination_s3_uri overlaps existing FSx data repository association "
                f"{association_id} at {existing_repository}."
            )


def resolve_shared_reference_dra(
    client: Any,
    *,
    fsx_file_system_id: str,
    destination_s3_uri: str,
) -> Dict[str, Any]:
    """Resolve one existing DRA that maps the requested shared-reference prefix."""

    destination = normalize_s3_uri(destination_s3_uri)
    matches: list[Dict[str, Any]] = []
    for association in describe_data_repository_associations(
        client,
        filters=[{"Name": "file-system-id", "Values": [fsx_file_system_id]}],
    ):
        require_manual_export_compatible(association)
        if not association_is_active(association):
            continue
        repository = normalize_s3_uri(str(association.get("DataRepositoryPath") or ""))
        if not destination.startswith(repository) or destination == repository:
            continue
        file_system_path = str(association.get("FileSystemPath") or "").strip()
        if not file_system_path.startswith("/") or "//" in file_system_path:
            continue
        file_system_path = file_system_path.rstrip("/") + "/"
        relative = destination[len(repository) :]
        target_file_system_path = f"{file_system_path}{relative}".replace("//", "/")
        target_parts = PurePosixPath(target_file_system_path).parts
        if any(part in {".", ".."} for part in target_parts):
            continue
        matches.append(
            {
                "association_id": str(association.get("AssociationId") or ""),
                "association_lifecycle": str(association.get("Lifecycle") or "UNKNOWN"),
                "association_file_system_path": file_system_path,
                "association_data_repository_path": repository,
                "target_file_system_path": target_file_system_path,
                "target_headnode_path": f"/fsx{target_file_system_path}",
            }
        )
    if len(matches) != 1 or not matches[0]["association_id"]:
        raise ExportError(
            "shared-reference export requires exactly one active existing DRA that maps "
            f"the destination prefix; found {len(matches)}"
        )
    return matches[0]


def build_shared_reference_stage_script(*, source_path: str, target_path: str) -> str:
    """Build the fail-closed headnode copy into an existing reference DRA."""

    source = analysis_headnode_path(source_path).rstrip("/")
    target = str(target_path or "").rstrip("/")
    if not target.startswith("/fsx/") or "//" in target:
        raise ExportError("shared-reference target must be one absolute /fsx path")
    if any(part in {".", ".."} for part in PurePosixPath(target).parts):
        raise ExportError("shared-reference target must not contain '.' or '..'")
    incomplete = f"{target}.dyec-incomplete"
    return f"""set -Eeuo pipefail
umask 077
source_path={shlex.quote(source)}
target_path={shlex.quote(target)}
incomplete_path={shlex.quote(incomplete)}

test -d "${{source_path}}"
test ! -e "${{target_path}}"
test ! -e "${{incomplete_path}}"
command -v sudo >/dev/null
sudo -n true
sudo -n install -d -m 0755 "$(dirname -- "${{target_path}}")"
sudo -n cp -a --reflink=auto -- "${{source_path}}" "${{incomplete_path}}"
# Directory inode sizes can change after cp -a on Lustre. Compare payload
# sizes (including symlink targets), independently of directory metadata.
source_bytes="$(find "${{source_path}}" -xdev ! -type d -printf '%s\\n' | awk '{{total += $1}} END {{printf "%.0f", total}}')"
target_bytes="$(sudo -n find "${{incomplete_path}}" -xdev ! -type d -printf '%s\\n' | awk '{{total += $1}} END {{printf "%.0f", total}}')"
source_entries="$(find "${{source_path}}" -xdev -printf '.' | wc -c)"
target_entries="$(sudo -n find "${{incomplete_path}}" -xdev -printf '.' | wc -c)"
test "${{source_bytes}}" = "${{target_bytes}}"
test "${{source_entries}}" = "${{target_entries}}"
sudo -n mv -- "${{incomplete_path}}" "${{target_path}}"
printf '{SHARED_REFERENCE_STAGE_MARKER}\t%s\t%s\t%s\n' \
  "${{target_path}}" "${{target_bytes}}" "${{target_entries}}"
"""


def parse_shared_reference_stage_result(stdout: str) -> Dict[str, Any]:
    matches = [
        line
        for line in str(stdout or "").splitlines()
        if line.startswith(f"{SHARED_REFERENCE_STAGE_MARKER}\t")
    ]
    if len(matches) != 1:
        raise ExportError("shared-reference staging did not emit one terminal result")
    fields = matches[0].split("\t")
    if len(fields) != 4:
        raise ExportError("shared-reference staging result is malformed")
    try:
        byte_count = int(fields[2])
        entry_count = int(fields[3])
    except ValueError as exc:
        raise ExportError("shared-reference staging counts are not integers") from exc
    if byte_count <= 0 or entry_count <= 0:
        raise ExportError("shared-reference staging produced an empty target")
    return {
        "target_headnode_path": fields[1],
        "byte_count": byte_count,
        "entry_count": entry_count,
        "copy_command": "sudo -n cp -a --reflink=auto",
        "content_hashing": False,
    }


def preflight_export(
    *,
    cluster_name: Optional[str],
    fsx_file_system_id: Optional[str],
    source_path: str,
    destination_s3_uri: str,
    region: str,
    profile: Optional[str],
    destination_analysis_id: Optional[str] = None,
    export_kind: str = ANALYSIS_EXPORT_KIND,
    destination_policy: str = NEW_DESTINATION_POLICY,
    fsx_client: Optional[Any] = None,
    s3_client: Optional[Any] = None,
) -> Dict[str, Any]:
    """Read-only validate one exact FSx-to-S3 export mapping."""

    session = None
    if fsx_client is None or s3_client is None:
        session = _create_session(region, profile)
    fsx = fsx_client or session.client("fsx")
    s3 = s3_client or session.client("s3")
    resolved_fsx_id = resolve_export_fsx_id(
        fsx,
        cluster_name=cluster_name,
        fsx_file_system_id=fsx_file_system_id,
    )
    validate_dra_compatible_file_system(describe_fsx_file_system(fsx, resolved_fsx_id))
    normalized_source = normalize_export_source_path(source_path)
    destination = validate_export_destination_s3_uri(
        destination_s3_uri,
        source_path=normalized_source,
        cluster_name=cluster_name,
        destination_analysis_id=destination_analysis_id,
        export_kind=export_kind,
    )
    shared_reference_dra: Dict[str, Any] | None = None
    if export_kind == SHARED_REFERENCE_EXPORT_KIND:
        shared_reference_dra = resolve_shared_reference_dra(
            fsx,
            fsx_file_system_id=resolved_fsx_id,
            destination_s3_uri=destination,
        )
    else:
        validate_no_overlapping_export_dra(
            fsx,
            fsx_file_system_id=resolved_fsx_id,
            source_path=normalized_source,
            destination_s3_uri=destination,
        )
    destination, destination_admission = inspect_s3_destination_admission(
        s3,
        destination,
        destination_policy=destination_policy,
        source_path=normalized_source,
        cluster_name=cluster_name,
        destination_analysis_id=destination_analysis_id,
        export_kind=export_kind,
    )
    payload = {
        "schema_version": "dyec.exports.preflight.v1",
        "ok": True,
        "operation": "preflight",
        "read_only": True,
        "mutation_attempted": False,
        "cluster_name": cluster_name,
        "region": region,
        "fsx_file_system_id": resolved_fsx_id,
        "source_path": normalized_source,
        "headnode_path": analysis_headnode_path(normalized_source),
        "destination_s3_uri": destination,
        "destination_analysis_id": destination_analysis_id,
        "destination_policy": destination_admission["destination_policy"],
        "destination_empty": destination_admission["destination_empty"],
        "destination_admission": destination_admission,
        "s3_delete_requested": False,
        "s3_delete_supported": False,
        "overlapping_dra": False,
        "fsx_dra_compatible": True,
    }
    if export_kind != ANALYSIS_EXPORT_KIND:
        payload["export_kind"] = export_kind
    if shared_reference_dra is not None:
        payload["existing_reference_dra"] = shared_reference_dra
    return payload


def attach_export_dra(
    *,
    cluster_name: Optional[str],
    fsx_file_system_id: Optional[str],
    source_path: str,
    destination_s3_uri: str,
    region: str,
    profile: Optional[str],
    wait: bool,
    timeout_seconds: int,
    destination_analysis_id: Optional[str] = None,
    export_kind: str = ANALYSIS_EXPORT_KIND,
    fsx_client: Optional[Any] = None,
    s3_client: Optional[Any] = None,
    destination_policy: Optional[str] = None,
    on_created: Optional[Callable[[ExportDraRecord], None]] = None,
    on_submitting: Optional[Callable[[], None]] = None,
) -> ExportDraRecord:
    """Create an output DRA directly on an analysis directory without AutoExport."""
    session = None if fsx_client is not None else _create_session(region, profile)
    client = fsx_client or session.client("fsx")
    resolved_fsx_id = resolve_export_fsx_id(
        client,
        cluster_name=cluster_name,
        fsx_file_system_id=fsx_file_system_id,
    )
    validate_dra_compatible_file_system(describe_fsx_file_system(client, resolved_fsx_id))
    file_system_path = normalize_export_source_path(source_path)
    destination = validate_export_destination_s3_uri(
        destination_s3_uri,
        source_path=file_system_path,
        cluster_name=cluster_name,
        destination_analysis_id=destination_analysis_id,
        export_kind=export_kind,
    )
    validate_no_overlapping_export_dra(
        client,
        fsx_file_system_id=resolved_fsx_id,
        source_path=file_system_path,
        destination_s3_uri=destination,
    )
    destination_admission: Optional[Dict[str, Any]] = None
    if destination_policy is not None:
        destination_s3_client = s3_client
        if destination_s3_client is None and session is not None:
            destination_s3_client = session.client("s3")
        if destination_s3_client is None:
            raise ExportError(
                "S3 client is required to enforce the export destination policy before DRA creation."
            )
        # Keep admission directly adjacent to the mutating DRA request. The
        # update-existing policy changes only admission and never adds an S3
        # delete, mirror, prune, or two-way synchronization operation.
        destination, destination_admission = inspect_s3_destination_admission(
            destination_s3_client,
            destination,
            destination_policy=destination_policy,
            source_path=file_system_path,
            cluster_name=cluster_name,
            destination_analysis_id=destination_analysis_id,
            export_kind=export_kind,
        )
    if on_submitting is not None:
        on_submitting()
    try:
        response = client.create_data_repository_association(
            FileSystemId=resolved_fsx_id,
            FileSystemPath=file_system_path,
            DataRepositoryPath=destination,
            BatchImportMetaDataOnCreate=False,
            Tags=[
                {"Key": "daylily:purpose", "Value": EXPORT_PURPOSE_TAG},
                {"Key": "Name", "Value": analysis_dir_from_source_path(file_system_path)},
            ],
        )
    except (BotoCoreError, ClientError) as exc:
        raise ExportDraCreateError(exc) from exc
    association = response.get("Association") or {}
    association_id = str(association.get("AssociationId") or "")
    if not association_id:
        raise ExportError("FSx did not return an export data repository association id.")
    created_record = ExportDraRecord(
        analysis_dir=analysis_dir_from_source_path(file_system_path),
        cluster_name=cluster_name,
        region=region,
        fsx_file_system_id=resolved_fsx_id,
        file_system_path=str(association.get("FileSystemPath") or file_system_path),
        headnode_path=analysis_headnode_path(file_system_path),
        destination_s3_uri=destination,
        association_id=association_id,
        lifecycle=str(association.get("Lifecycle") or "UNKNOWN"),
        destination_policy=(
            destination_admission["destination_policy"]
            if destination_admission is not None
            else None
        ),
        destination_was_empty=(
            destination_admission["destination_empty"]
            if destination_admission is not None
            else None
        ),
    )
    if on_created is not None:
        on_created(created_record)
    if wait:
        association = wait_for_association(
            client,
            association_id,
            target_lifecycles={"AVAILABLE"},
            timeout_seconds=timeout_seconds,
        )
    return ExportDraRecord(
        analysis_dir=analysis_dir_from_source_path(file_system_path),
        cluster_name=cluster_name,
        region=region,
        fsx_file_system_id=resolved_fsx_id,
        file_system_path=str(association.get("FileSystemPath") or file_system_path),
        headnode_path=analysis_headnode_path(file_system_path),
        destination_s3_uri=destination,
        association_id=association_id,
        lifecycle=str(association.get("Lifecycle") or "UNKNOWN"),
        destination_policy=(
            destination_admission["destination_policy"]
            if destination_admission is not None
            else None
        ),
        destination_was_empty=(
            destination_admission["destination_empty"]
            if destination_admission is not None
            else None
        ),
    )


@export_interrupt_guard
def run_export_task(
    *,
    fsx_file_system_id: str,
    source_path: str,
    destination_s3_uri: str,
    cluster_name: Optional[str],
    wait: bool,
    timeout_seconds: int,
    fsx_client: Any,
    destination_analysis_id: Optional[str] = None,
    export_kind: str = ANALYSIS_EXPORT_KIND,
    task_source_path: Optional[str] = None,
    region: Optional[str] = None,
    profile: Optional[str] = None,
    attempt_id: Optional[str] = None,
    history: Any = None,
    workflow_owner_id: Optional[str] = None,
    on_created: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    normalized_source = normalize_export_source_path(source_path)
    destination = validate_export_destination_s3_uri(
        destination_s3_uri,
        source_path=normalized_source,
        cluster_name=cluster_name,
        destination_analysis_id=destination_analysis_id,
        export_kind=export_kind,
    )
    normalized_task_source = normalized_source
    if task_source_path is not None:
        raw_task_source = str(task_source_path).strip()
        if raw_task_source.startswith("/fsx/"):
            raw_task_source = raw_task_source[len("/fsx") :]
        if not raw_task_source.startswith("/") or "//" in raw_task_source:
            raise ExportError("task_source_path must be one absolute FSx path")
        if any(part in {".", ".."} for part in PurePosixPath(raw_task_source).parts):
            raise ExportError("task_source_path must not contain '.' or '..'")
        normalized_task_source = raw_task_source.rstrip("/") + "/"
    if export_kind == ANALYSIS_EXPORT_KIND and not normalized_task_source.startswith(normalized_source):
        raise ExportError("analysis task scope must remain inside the declared source")
    attempt = None
    if export_kind == ANALYSIS_EXPORT_KIND:
        from daylily_ec.export_attempts import open_export_history
        resolved_region = region or getattr(getattr(fsx_client, "meta", None), "region_name", None)
        if not resolved_region:
            raise ExportError("analysis export history requires an explicit provider region")
        history = history or open_export_history(source_path=normalized_source,
            cluster_name=cluster_name, region=resolved_region, profile=profile)
        identity = {"source_path": normalized_source, "destination_s3_uri": destination,
                    "export_kind": export_kind,
                    "selected_scope": {"task_paths": [normalized_task_source],
                                       "manifest_identifiers": None}}
        attempt = history.begin(identity, attempt_id=attempt_id)
        attempt_id = attempt["attempt_id"]
    claim = None
    if history:
        claim = history.claim_submission(attempt_id, fsx_file_system_id,
                                         workflow_owner_id=workflow_owner_id)
        attempt = claim["attempt"]
        if not claim["acquired"] and not claim.get("existing_task"):
            if on_created:
                on_created({"attempt_id": attempt_id, "task_lifecycle": "UNKNOWN",
                            "submission_state": "unknown", "report_path": attempt.get("report_path"),
                            "submission_owned_elsewhere": True})
            raise ExportError("prior task submission has an uncertain outcome or another owner; reconcile it before rerunning")
        report_path = attempt["report_path"]
    else:
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        report_path = f"{destination.rstrip('/')}/_daylily_monitor/fsx-export/{timestamp}/export-report/"
    if attempt and attempt.get("task_id"):
        if attempt.get("fsx_file_system_id") != fsx_file_system_id:
            raise ExportError("retained attempt filesystem differs; no replacement task was submitted")
        if on_created:
            on_created({"task_id": attempt["task_id"], "task_lifecycle": attempt.get("provider_lifecycle") or "UNKNOWN",
                        "submission_state": "accepted", "attempt_id": attempt_id,
                        "report_path": attempt.get("report_path")})
        response = fsx_client.describe_data_repository_tasks(TaskIds=[attempt["task_id"]])
        tasks = response.get("DataRepositoryTasks") or []
        if len(tasks) != 1 or tasks[0].get("TaskId") != attempt["task_id"]:
            raise ExportError("retained export task is unavailable; no replacement task was submitted")
        task = tasks[0]
        report_path = attempt["report_path"]
    else:
        if on_created:
            on_created({"attempt_id": attempt_id, "task_lifecycle": "UNKNOWN",
                        "submission_state": "submitting", "report_path": report_path})
        request = claim["request"] if claim else dict(
            FileSystemId=fsx_file_system_id,
            Type="EXPORT_TO_REPOSITORY",
            Paths=[normalized_task_source],
            Report={
                "Enabled": True,
                "Path": report_path,
                "Format": "REPORT_CSV_20191124",
                "Scope": "FAILED_FILES_ONLY",
            },
        )
        try:
            response = fsx_client.create_data_repository_task(**request)
        except ClientError as exc:
            # A service-side error/timeout can follow acceptance. Preserve the
            # token/report intent and DRA until a real task is reconciled.
            code = str(exc.response.get("Error", {}).get("Code", ""))
            status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)
            uncertain = (status == 408 or status >= 500 or code in {
                "RequestTimeout", "RequestTimeoutException", "InternalError",
                "InternalServerError", "ServiceUnavailable", "PriorRequestNotComplete",
                "IncompatibleParameterError", "IdempotentParameterMismatch", "IdempotentParameterMismatchException",
            })
            if uncertain:
                if on_created:
                    on_created({"task_lifecycle": "UNKNOWN", "submission_state": "unknown"})
                if history:
                    history.event(attempt_id, "submission_unknown", failure_reason=str(exc), terminal=False)
                raise ExportError(f"Unable to establish FSx export submission outcome: {exc}") from exc
            if on_created:
                on_created({"task_lifecycle": "NOT_SUBMITTED", "submission_state": "rejected"})
            if history:
                history.event(attempt_id, "failed", failure_reason=str(exc), terminal=True,
                              submission_state="rejected")
            raise ExportError(f"FSx export request rejected: {exc}") from exc
        except (BotoCoreError, KeyboardInterrupt, SystemExit) as exc:
            if history:
                history.event(attempt_id, "submission_unknown", failure_reason=str(exc), terminal=False)
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            raise ExportError(f"Unable to establish FSx export submission outcome: {exc}") from exc
        task = response.get("DataRepositoryTask") or {}
    task_id = str(task.get("TaskId") or "")
    if not task_id:
        raise ExportError("FSx create_data_repository_task did not return a task id.")
    def payload_for(observed):
        return {
        "task_id": task_id,
        "task_lifecycle": str(observed.get("Lifecycle") or "UNKNOWN"),
        "source_path": normalized_source,
        "task_source_path": normalized_task_source,
        "report_path": report_path,
        "failure_details": observed.get("FailureDetails") or {},
        **({"attempt_id": attempt_id, "export_history_path":
            "/fsx/analysis_results/" + analysis_dir_from_source_path(normalized_source)
            + "/.dyec_export_history/events.jsonl"} if attempt_id else {}),
        }

    def observed_event(observed):
        if (observed.get("FileSystemId") != fsx_file_system_id
                or observed.get("Paths") != [normalized_task_source]):
            raise ExportError("provider export task source/filesystem identity mismatch")
        lifecycle = str(observed.get("Lifecycle") or "UNKNOWN")
        state = {"SUCCEEDED": "provider_succeeded", "FAILED": "provider_failed",
                 "CANCELED": "provider_canceled", "EXECUTING": "running"}.get(lifecycle, "submitted")
        if history:
            fields = {"task_id": task_id, "report_path": report_path,
                      "fsx_file_system_id": fsx_file_system_id,
                      "provider_lifecycle": lifecycle,
                      "failure_reason": observed.get("FailureDetails") or None,
                      "verification": {"provider_task_succeeded": lifecycle == "SUCCEEDED"},
                      "terminal": lifecycle in {"FAILED", "CANCELED"} or
                          (lifecycle == "SUCCEEDED" and not attempt.get("workflow_managed", False))}
            for provider_key, field in [("CreationTime", "task_created_at"), ("StartTime", "task_started_at"),
                                        ("EndTime", "task_completed_at")]:
                value = observed.get(provider_key)
                if isinstance(value, datetime):
                    fields[field] = _utc_iso(value)
            history.event(attempt_id, state, **fields)

    if on_created:
        if (task.get("FileSystemId") != fsx_file_system_id or task.get("Paths") != [normalized_task_source]):
            raise ExportError("provider export task source/filesystem identity mismatch")
        on_created({**payload_for(task), "submission_state": "accepted"})
    observed_event(task)
    try:
        if wait:
            task = await_export_task(fsx_client, task_id, timeout_seconds=timeout_seconds,
                                     on_observed=observed_event)
    except (KeyboardInterrupt, SystemExit, RuntimeError) as exc:
        if history:
            history.event(attempt_id, "interrupted", failure_reason=str(exc) or type(exc).__name__, terminal=False)
        raise
    return payload_for(task)


def await_export_task(
    client: Any,
    task_id: str,
    *,
    timeout_seconds: int,
    on_observed: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    deadline = time.time() + timeout_seconds
    while True:
        try:
            response = client.describe_data_repository_tasks(TaskIds=[task_id])
        except (BotoCoreError, ClientError) as exc:
            raise ExportError(f"Unable to describe FSx export task {task_id}: {exc}") from exc
        tasks = response.get("DataRepositoryTasks", []) or []
        if not tasks:
            raise ExportError(f"Unable to locate export task status: {task_id}")
        task = tasks[0]
        if str(task.get("TaskId") or "") != task_id:
            raise ExportError("FSx export observation task identity mismatch")
        if on_observed:
            on_observed(task)
        lifecycle = str(task.get("Lifecycle") or "")
        LOGGER.info("Task %s status: %s", task_id, lifecycle)
        if lifecycle in {"SUCCEEDED", "FAILED", "CANCELED"}:
            return task
        if time.time() >= deadline:
            raise ExportError(
                f"Timed out waiting for FSx export task {task_id}; "
                f"last lifecycle was {lifecycle or 'UNKNOWN'}."
            )
        time.sleep(POLL_INTERVAL_SECONDS)


def detach_export_dra(
    *,
    association_id: str,
    region: str,
    profile: Optional[str],
    wait: bool,
    timeout_seconds: int,
    fsx_client: Optional[Any] = None,
    allow_absent: bool = False,
    delete_data_in_file_system: bool = False,
) -> Dict[str, Any]:
    client = fsx_client or _create_session(region, profile).client("fsx")
    try:
        response = client.delete_data_repository_association(
            AssociationId=association_id,
            DeleteDataInFileSystem=delete_data_in_file_system,
        )
    except ClientError as exc:
        if allow_absent and _is_association_not_found(exc):
            return {
                "association_id": association_id,
                "detach_lifecycle": "NOT_FOUND",
                "detach_absent": True,
                "delete_data_in_file_system": delete_data_in_file_system,
            }
        raise ExportError(f"Unable to detach export data repository association: {exc}") from exc
    except BotoCoreError as exc:
        raise ExportError(f"Unable to detach export data repository association: {exc}") from exc
    association = response.get("Association") or {}
    if wait:
        association = wait_for_deleted_association(
            client,
            association_id,
            fallback_association=association,
            timeout_seconds=timeout_seconds,
        )
    return {
        "association_id": association_id,
        "detach_lifecycle": str(association.get("Lifecycle") or "UNKNOWN"),
        "delete_data_in_file_system": delete_data_in_file_system,
    }


def cleanup_exported_analysis(
    *,
    cluster_name: str,
    fsx_file_system_id: Optional[str],
    source_path: str,
    destination_s3_uri: str,
    destination_analysis_id: str,
    region: str,
    profile: Optional[str],
    timeout_seconds: int,
    fsx_client: Optional[Any] = None,
) -> Dict[str, Any]:
    """Delete one exact exported analysis directory from FSx, never from S3.

    The caller must invoke this only after its owner-side export and registration
    receipts are durable. The temporary DRA has no auto-export policy, and the
    only destructive request is ``DeleteDataInFileSystem=True`` for the exact
    validated ``/analysis_results/<owner>/<execution>/`` mapping.
    """

    client = fsx_client or _create_session(region, profile).client("fsx")
    normalized_source = normalize_export_source_path(source_path)
    destination = validate_export_destination_s3_uri(
        destination_s3_uri,
        source_path=normalized_source,
        cluster_name=cluster_name,
        destination_analysis_id=destination_analysis_id,
    )
    created: Optional[ExportDraRecord] = None

    def _capture_created(record: ExportDraRecord) -> None:
        nonlocal created
        created = record

    try:
        record = attach_export_dra(
            cluster_name=cluster_name,
            fsx_file_system_id=fsx_file_system_id,
            source_path=normalized_source,
            destination_s3_uri=destination,
            destination_analysis_id=destination_analysis_id,
            region=region,
            profile=profile,
            wait=True,
            timeout_seconds=timeout_seconds,
            fsx_client=client,
            on_created=_capture_created,
        )
    except (BotoCoreError, ClientError, RunMountError, ExportError) as exc:
        rollback = ""
        if created is not None:
            try:
                rollback_payload = detach_export_dra(
                    association_id=created.association_id,
                    region=region,
                    profile=profile,
                    wait=True,
                    timeout_seconds=timeout_seconds,
                    fsx_client=client,
                    allow_absent=True,
                    delete_data_in_file_system=False,
                )
                rollback = (
                    "; temporary DRA was detached without deleting FSx data "
                    f"({rollback_payload['detach_lifecycle']})"
                )
            except (BotoCoreError, ClientError, RunMountError, ExportError) as rollback_exc:
                rollback = (
                    "; temporary DRA safe-detach also failed and requires inspection: "
                    f"{rollback_exc}"
                )
        raise ExportError(f"Unable to attach exact FSx cleanup DRA: {exc}{rollback}") from exc

    if record.file_system_path != normalized_source:
        raise ExportError(
            "FSx cleanup DRA path mismatch: "
            f"expected {normalized_source}, got {record.file_system_path}"
        )
    if record.destination_s3_uri != destination:
        raise ExportError(
            "FSx cleanup DRA destination mismatch: "
            f"expected {destination}, got {record.destination_s3_uri}"
        )

    try:
        response = client.delete_data_repository_association(
            AssociationId=record.association_id,
            DeleteDataInFileSystem=True,
        )
    except (BotoCoreError, ClientError) as exc:
        raise ExportError(
            "Unable to delete exact exported analysis data from FSx: "
            f"{record.file_system_path}: {exc}"
        ) from exc

    response_association_id = str(response.get("AssociationId") or "")
    if response_association_id != record.association_id:
        raise ExportError(
            "FSx cleanup response association mismatch: "
            f"expected {record.association_id}, got {response_association_id or 'missing'}"
        )
    if response.get("DeleteDataInFileSystem") is not True:
        raise ExportError(
            "FSx cleanup response did not confirm DeleteDataInFileSystem=true"
        )
    fallback_association = {
        "AssociationId": response_association_id,
        "Lifecycle": str(response.get("Lifecycle") or "DELETING"),
        "FileSystemId": record.fsx_file_system_id,
        "FileSystemPath": record.file_system_path,
        "DataRepositoryPath": record.destination_s3_uri,
    }
    deleted = wait_for_deleted_association(
        client,
        record.association_id,
        fallback_association=fallback_association,
        timeout_seconds=timeout_seconds,
    )
    lifecycle = str(deleted.get("Lifecycle") or "")
    if lifecycle != "DELETED":
        raise ExportError(
            "FSx cleanup DRA did not reach DELETED: "
            f"{record.association_id} lifecycle={lifecycle or 'UNKNOWN'}"
        )
    return {
        "schema_version": 1,
        "status": "success",
        "cluster_name": cluster_name,
        "region": region,
        "fsx_file_system_id": record.fsx_file_system_id,
        "association_id": record.association_id,
        "source_path": record.file_system_path,
        "headnode_path": record.headnode_path,
        "destination_s3_uri": record.destination_s3_uri,
        "destination_analysis_id": destination_analysis_id,
        "detach_lifecycle": lifecycle,
        "delete_data_in_file_system": True,
        "s3_delete_requested": False,
    }


def _is_association_not_found(exc: ClientError) -> bool:
    code = str((exc.response.get("Error") or {}).get("Code") or "")
    return code == "DataRepositoryAssociationNotFound"


def _write_status(options: ExportOptions, payload: Dict[str, Any]) -> None:
    options.output_dir.mkdir(parents=True, exist_ok=True)
    status_path = options.output_dir / STATUS_FILENAME
    status_path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
    LOGGER.info("Wrote export status to %s", status_path)


def _base_receipt(options: ExportOptions) -> Dict[str, Any]:
    if options.export_kind not in EXPORT_KINDS:
        raise ExportError(
            f"unsupported export kind: {options.export_kind!r}; expected one of {sorted(EXPORT_KINDS)!r}"
        )
    normalized_source = normalize_export_source_path(options.source_path)
    destination_policy = validate_destination_policy(
        options.destination_policy,
        export_kind=options.export_kind,
    )
    if options.export_kind == RUNTIME_ASSET_EXPORT_KIND:
        validate_runtime_asset_export_source(normalized_source)
        if options.delete_data_in_file_system:
            raise ExportError(
                "runtime_asset exports must retain staged FSx data for verification"
            )
    if options.export_kind == SHARED_REFERENCE_EXPORT_KIND:
        if not options.cluster_name:
            raise ExportError("shared-reference exports require --cluster")
        if options.delete_data_in_file_system:
            raise ExportError(
                "shared-reference exports must retain source FSx data for verification"
            )
        if options.destination_analysis_id:
            raise ExportError(
                "shared-reference exports do not accept destination_analysis_id"
            )
    destination_s3_uri = validate_export_destination_s3_uri(
        options.destination_s3_uri,
        source_path=normalized_source,
        cluster_name=options.cluster_name,
        destination_analysis_id=options.destination_analysis_id,
        export_kind=options.export_kind,
    )
    headnode_path = analysis_headnode_path(normalized_source)
    if options.export_kind == ANALYSIS_EXPORT_KIND:
        analysis_root = Path("/fsx/analysis_results") / analysis_dir_from_source_path(normalized_source)
        output_path = options.output_dir.expanduser().resolve()
        if output_path == analysis_root or analysis_root in output_path.parents:
            raise ExportError("output-dir must be outside the analysis root; use the native control journal for in-root history")
    clone_status_evidence: Dict[str, Any] | None = None
    destination_evidence: Dict[str, Any] | None = None
    if options.export_kind == ANALYSIS_EXPORT_KIND:
        clone_status_evidence = {
            "required": True,
            "verified": False,
            "s3_uri": clone_status_evidence_s3_uri(
                source_path=normalized_source,
                destination_s3_uri=destination_s3_uri,
                cluster_name=options.cluster_name,
                destination_analysis_id=options.destination_analysis_id,
            ),
        }
    if options.export_kind in {
        ANALYSIS_EXPORT_KIND,
        SHARED_REFERENCE_EXPORT_KIND,
    }:
        destination_evidence = {
            "required": True,
            "verified": False,
            "schema_version": "dyec.export.destination_evidence.v1",
            "s3_uri": destination_s3_uri,
        }
    receipt = {
        "fsx_export": {
            "schema_version": EXPORT_SCHEMA_VERSION,
            "export_client_dyec_version": get_version(),
            "export_kind": options.export_kind,
            "status": "started",
            "phase": "attach",
            "cluster_name": options.cluster_name,
            "region": options.region,
            "analysis_dir": analysis_dir_from_source_path(normalized_source),
            "source_path": normalized_source,
            "headnode_path": headnode_path,
            "destination_s3_uri": destination_s3_uri,
            "destination_analysis_id": options.destination_analysis_id,
            "destination_policy": destination_policy,
            "fsx_root": headnode_path,
            "s3_root": destination_s3_uri,
            "detached": False,
            "delete_after_success_requested": options.delete_data_in_file_system,
            "delete_data_in_file_system": False,
            "deletion_dispatched": False,
            "deletion_completed": False,
            "s3_delete_requested": False,
            "s3_delete_supported": False,
            "deleted_fsx_files_leave_s3_objects_untouched": True,
            "failure_details": {},
        }
    }
    if options.export_kind == ANALYSIS_EXPORT_KIND:
        receipt["fsx_export"].update(
            {
                "dayoa_analysis_root": f"{headnode_path}daylily-omics-analysis/",
                "dayoa_s3_root": f"{destination_s3_uri}daylily-omics-analysis/",
            }
        )
    if clone_status_evidence is not None:
        receipt["fsx_export"]["clone_status_v2_evidence"] = clone_status_evidence
    if destination_evidence is not None:
        receipt["fsx_export"]["destination_s3_evidence"] = destination_evidence
    return receipt


def run_shared_reference_export_workflow(options: ExportOptions) -> int:
    """Stage one resource into an existing reference DRA and export it."""

    from daylily_ec.aws.ssm import (
        SsmError,
        resolve_headnode_instance_id,
        run_shell,
        wait_for_ssm_online,
    )

    try:
        receipt = _base_receipt(options)
    except (RuntimeError, RunMountError, ExportError) as exc:
        receipt = {
            "fsx_export": {
                "schema_version": EXPORT_SCHEMA_VERSION,
                "status": "error",
                "phase": "validate",
                "export_kind": SHARED_REFERENCE_EXPORT_KIND,
                "source_path": options.source_path,
                "destination_s3_uri": options.destination_s3_uri,
                "delete_data_in_file_system": False,
                "failure_details": {"message": str(exc)},
            }
        }
        _write_status(options, receipt)
        ui.error_panel("Export failed", str(exc))
        return 1

    session = _create_session(options.region, options.profile)
    fsx = session.client("fsx")
    s3 = session.client("s3")
    try:
        receipt["fsx_export"]["phase"] = "preflight"
        preflight = preflight_export(
            cluster_name=options.cluster_name,
            fsx_file_system_id=options.fsx_file_system_id,
            source_path=options.source_path,
            destination_s3_uri=options.destination_s3_uri,
            destination_analysis_id=None,
            export_kind=SHARED_REFERENCE_EXPORT_KIND,
            region=options.region,
            profile=options.profile,
            fsx_client=fsx,
            s3_client=s3,
        )
        mapping = preflight["existing_reference_dra"]
        receipt["fsx_export"].update(
            {
                "fsx_file_system_id": preflight["fsx_file_system_id"],
                "existing_reference_dra": mapping,
                "association_id": mapping["association_id"],
                "existing_dra_preserved": True,
                "detached": False,
                "detach_not_applicable": True,
            }
        )

        target = resolve_headnode_instance_id(
            str(options.cluster_name),
            options.region,
            profile=options.profile,
        )
        wait_for_ssm_online(
            target.instance_id,
            options.region,
            profile=options.profile,
            timeout=120,
        )
        receipt["fsx_export"]["phase"] = "stage"
        stage_command = run_shell(
            target.instance_id,
            options.region,
            build_shared_reference_stage_script(
                source_path=options.source_path,
                target_path=mapping["target_headnode_path"],
            ),
            profile=options.profile,
            as_user="ubuntu",
            timeout=options.timeout_seconds,
            comment=(
                "DYEC shared-reference stage "
                f"{analysis_dir_from_source_path(options.source_path)}"
            ),
        )
        receipt["fsx_export"]["headnode_instance_id"] = target.instance_id
        receipt["fsx_export"]["stage_ssm_command_id"] = stage_command.command_id
        receipt["fsx_export"]["stage"] = parse_shared_reference_stage_result(
            stage_command.stdout
        )

        repeated = preflight_export(
            cluster_name=options.cluster_name,
            fsx_file_system_id=preflight["fsx_file_system_id"],
            source_path=options.source_path,
            destination_s3_uri=options.destination_s3_uri,
            destination_analysis_id=None,
            export_kind=SHARED_REFERENCE_EXPORT_KIND,
            region=options.region,
            profile=options.profile,
            fsx_client=fsx,
            s3_client=s3,
        )
        if repeated["existing_reference_dra"] != mapping:
            raise ExportError("reference DRA mapping changed after staging")

        receipt["fsx_export"]["phase"] = "run"
        task_payload = run_export_task(
            fsx_file_system_id=preflight["fsx_file_system_id"],
            source_path=options.source_path,
            task_source_path=mapping["target_file_system_path"],
            destination_s3_uri=options.destination_s3_uri,
            cluster_name=options.cluster_name,
            wait=options.wait,
            timeout_seconds=options.timeout_seconds,
            fsx_client=fsx,
            export_kind=SHARED_REFERENCE_EXPORT_KIND,
        )
        receipt["fsx_export"].update(task_payload)
        if task_payload["task_lifecycle"] != "SUCCEEDED":
            raise ExportError(
                "FSx export task ended with lifecycle "
                f"{task_payload['task_lifecycle']}: {task_payload['failure_details']}"
            )
        receipt["fsx_export"]["destination_s3_evidence"] = (
            verify_exported_destination_evidence(
                s3,
                source_path=options.source_path,
                destination_s3_uri=options.destination_s3_uri,
                cluster_name=options.cluster_name,
                export_kind=SHARED_REFERENCE_EXPORT_KIND,
            )
        )
        receipt["fsx_export"].update(
            {
                "status": "success",
                "phase": "complete",
                "failure_details": {},
                "source_fsx_preserved": True,
                "reference_fsx_present": True,
            }
        )
        _write_status(options, receipt)
        ui.success_panel(
            "Shared-reference export complete",
            f"S3: {options.destination_s3_uri}",
        )
        return 0
    except (BotoCoreError, ClientError, RuntimeError, RunMountError, ExportError, SsmError) as exc:
        receipt["fsx_export"].update(
            {
                "status": "error",
                "failure_details": {"message": str(exc)},
            }
        )
        _write_status(options, receipt)
        ui.error_panel("Shared-reference export failed", str(exc))
        return 1


@export_interrupt_guard
def run_export_workflow(options: ExportOptions) -> int:
    """Attach an output DRA, run an explicit FSx export task, detach the DRA."""
    if options.export_kind == SHARED_REFERENCE_EXPORT_KIND:
        return run_shared_reference_export_workflow(options)
    ui.phase("EXPORT")
    ui.step("Preparing direct FSx export DRA")

    try:
        receipt = _base_receipt(options)
    except (RuntimeError, RunMountError, ExportError) as exc:
        receipt = {
            "fsx_export": {
                "schema_version": EXPORT_SCHEMA_VERSION,
                "export_client_dyec_version": get_version(),
                "status": "error",
                "phase": "validate",
                "cluster_name": options.cluster_name,
                "region": options.region,
                "source_path": options.source_path,
                "destination_s3_uri": options.destination_s3_uri,
                "destination_analysis_id": options.destination_analysis_id,
                "destination_policy": options.destination_policy,
                "detached": False,
                "delete_after_success_requested": options.delete_data_in_file_system,
                "delete_data_in_file_system": False,
                "deletion_dispatched": False,
                "deletion_completed": False,
                "s3_delete_requested": False,
                "s3_delete_supported": False,
                "failure_details": {"message": str(exc)},
            }
        }
        _write_status(options, receipt)
        ui.error_panel("Export failed", str(exc))
        return 1
    session = _create_session(options.region, options.profile)
    client = session.client("fsx")
    record: Optional[ExportDraRecord] = None
    task_payload: Dict[str, Any] = {}
    detach_payload: Dict[str, Any] = {}
    rc = 1
    message = ""
    history = None
    attempt = None
    workflow_owner_id = str(uuid.uuid4())
    workflow_claimed = False
    association_submission_state = "not_started"
    deletion_dispatched = False


    def _note_history(state, *, critical=False, **fields):
        nonlocal rc, message
        if history is None or attempt is None or not workflow_claimed:
            return None
        try:
            return history.event(attempt["attempt_id"], state,
                                 expected_workflow_owner_id=workflow_owner_id, **fields)
        except Exception as exc:
            receipt["fsx_export"]["export_history_error"] = str(exc)
            if critical:
                raise ExportError(f"native export history could not be persisted: {exc}") from exc
            rc = rc or 1
            message = message or f"native export history could not be persisted: {exc}"
            receipt["fsx_export"]["status"] = "error"
            return None

    try:
        if options.export_kind == ANALYSIS_EXPORT_KIND:
            from daylily_ec.export_attempts import open_export_history
            source = receipt["fsx_export"]["source_path"]
            history = open_export_history(source_path=source, cluster_name=options.cluster_name,
                                          region=options.region, profile=options.profile)
            attempt = history.begin({"source_path": source,
                "destination_s3_uri": receipt["fsx_export"]["destination_s3_uri"],
                "export_kind": options.export_kind,
                "selected_scope": {"task_paths": [source], "manifest_identifiers": None}},
                attempt_id=options.attempt_id, workflow_managed=True)
            ownership = history.claim_workflow(attempt["attempt_id"], workflow_owner_id)
            if not ownership["acquired"]:
                raise ExportError(ownership["reason"] + "; no workflow/DRA ownership was acquired")
            workflow_claimed = True
            attempt = ownership["attempt"]
            receipt["fsx_export"].update({"attempt_id": attempt["attempt_id"],
                "started_at": attempt["started_at"], "snapshot_exclusion": attempt["snapshot_exclusion"],
                "native_export_scope": native_export_scope(attempt["identity"]),
                "native_export_result": {"state": "not_completed"},
                "snapshot_fidelity_assessment": "not_assessed",
                "export_history_path": "/fsx/analysis_results/" + analysis_dir_from_source_path(source) + "/.dyec_export_history/events.jsonl"})
            _write_status(options, receipt)
        receipt["fsx_export"]["phase"] = "preflight"
        def _capture_association_submission() -> None:
            nonlocal association_submission_state
            _note_history("association_submitting", critical=True, association_submission_state="submitting")
            association_submission_state = "submitting"
            receipt["fsx_export"]["association_submission_state"] = association_submission_state
            _write_status(options, receipt)

        def _capture_created_dra(created_record: ExportDraRecord) -> None:
            nonlocal record, association_submission_state
            record = created_record
            association_submission_state = "accepted"
            receipt["fsx_export"]["association_submission_state"] = association_submission_state
            receipt["fsx_export"].update(created_record.to_payload())
            if history:
                _note_history("dra_attached", critical=True, association_record=created_record.to_payload(), association_submission_state="accepted")

        if attempt and attempt.get("association_record"):
            record = ExportDraRecord(**attempt["association_record"])
            association_submission_state = "accepted"

            if (record.cluster_name != options.cluster_name
                    or (options.fsx_file_system_id and record.fsx_file_system_id != options.fsx_file_system_id)
                    or record.file_system_path != receipt["fsx_export"]["source_path"]
                    or record.destination_s3_uri != receipt["fsx_export"]["destination_s3_uri"]):
                record = None
                raise ExportError("retained association identity differs; no replacement DRA was created")
        else:
            record = attach_export_dra(
            cluster_name=options.cluster_name,
            fsx_file_system_id=options.fsx_file_system_id,
            source_path=options.source_path,
            destination_s3_uri=options.destination_s3_uri,
            region=options.region,
            profile=options.profile,
            wait=options.wait,
            timeout_seconds=options.timeout_seconds,
            destination_analysis_id=options.destination_analysis_id,
            export_kind=options.export_kind,
            fsx_client=client,
            s3_client=session.client("s3"),
            destination_policy=options.destination_policy,
            on_created=_capture_created_dra,
            on_submitting=_capture_association_submission,

            )
        receipt["fsx_export"].update(record.to_payload())
        receipt["fsx_export"]["phase"] = "run"
        ui.info(f"Attached export DRA {record.association_id} at {record.headnode_path}")

        def _capture_created_task(payload):
            task_payload.update(payload)
            receipt["fsx_export"].update(payload)
            _write_status(options, receipt)

        task_payload.update(run_export_task(
            fsx_file_system_id=record.fsx_file_system_id,
            source_path=record.file_system_path,
            destination_s3_uri=record.destination_s3_uri,
            cluster_name=options.cluster_name,
            wait=options.wait,
            timeout_seconds=options.timeout_seconds,
            fsx_client=client,
            destination_analysis_id=options.destination_analysis_id,
            export_kind=options.export_kind,
            region=options.region,
            profile=options.profile,
            history=history,
            workflow_owner_id=workflow_owner_id if workflow_claimed else None,
            attempt_id=attempt["attempt_id"] if attempt else None,
            on_created=_capture_created_task,
        ))
        receipt["fsx_export"].update(task_payload)
        if not options.wait and task_payload["task_lifecycle"] not in {"SUCCEEDED", "FAILED", "CANCELED"}:
            receipt["fsx_export"].update(status="submitted", phase="provider_pending")
            rc = 0
            message = "Export submitted; provider completion and verification are pending"
        elif task_payload["task_lifecycle"] != "SUCCEEDED":
            raise ExportError(
                "FSx export task ended with lifecycle "
                f"{task_payload['task_lifecycle']}: {task_payload['failure_details']}"
            )
        if options.export_kind == ANALYSIS_EXPORT_KIND and task_payload["task_lifecycle"] == "SUCCEEDED":
            receipt["fsx_export"]["clone_status_v2_evidence"] = (
                verify_exported_clone_status_v2_evidence(
                    session.client("s3"),
                    source_path=record.headnode_path,
                    destination_s3_uri=record.destination_s3_uri,
                    cluster_name=record.cluster_name,
                    destination_analysis_id=options.destination_analysis_id,
                )
            )
        if task_payload["task_lifecycle"] == "SUCCEEDED" and options.export_kind in {
            ANALYSIS_EXPORT_KIND,
            SHARED_REFERENCE_EXPORT_KIND,
        }:
            receipt["fsx_export"]["destination_s3_evidence"] = (
                verify_exported_destination_evidence(
                    session.client("s3"),
                    source_path=record.headnode_path,
                    destination_s3_uri=record.destination_s3_uri,
                    cluster_name=record.cluster_name,
                    destination_analysis_id=options.destination_analysis_id,
                    export_kind=options.export_kind,
                )
            )
        if task_payload["task_lifecycle"] == "SUCCEEDED":
            rc = 0
            message = "Export complete"
            receipt["fsx_export"]["verification_scope"] = "clone_status_and_destination_listing"
            if history:
                native_result = {
                    "state": "succeeded",
                    "task_id": task_payload["task_id"],
                    "task_lifecycle": task_payload["task_lifecycle"],
                    "required_evidence": {
                        "clone_status_v2_verified": receipt["fsx_export"]["clone_status_v2_evidence"]["verified"],
                        "destination_s3_verified": receipt["fsx_export"]["destination_s3_evidence"]["verified"],
                    },
                }
                receipt["fsx_export"]["native_export_result"] = native_result
                _note_history("verified", critical=True,
                    verification={"clone_status_v2_verified": True, "destination_listing_verified": True,
                                  "payload_snapshot_verified": False},
                    native_export_scope=receipt["fsx_export"]["native_export_scope"],
                    native_export_result=native_result,
                    snapshot_fidelity_assessment="not_assessed",

                    verification_scope="clone_status_and_destination_listing",
                    clone_status_v2_evidence=receipt["fsx_export"].get("clone_status_v2_evidence"),
                    destination_s3_evidence=receipt["fsx_export"].get("destination_s3_evidence"))
    except (KeyboardInterrupt, SystemExit) as exc:
        rc, message = getattr(exc, "exit_code", 130), str(exc) or type(exc).__name__
        receipt["fsx_export"].update(status="interrupted", failure_details={"message": message})
        if history and attempt:
            _note_history("interrupted", failure_reason=message, terminal=False)
    except (ClientError, BotoCoreError, RuntimeError, RunMountError, ExportError) as exc:
        rc = 1
        message = str(exc)
        if isinstance(exc, ExportDraCreateError):
            association_submission_state = exc.submission_state
            receipt["fsx_export"]["association_submission_state"] = association_submission_state
            receipt["fsx_export"]["association_provider_error"] = exc.provider_error
        receipt["fsx_export"]["status"] = "error"
        failure_details = {"message": message}
        if task_payload.get("failure_details"):
            failure_details["task_failure_details"] = task_payload["failure_details"]
        receipt["fsx_export"]["failure_details"] = failure_details
        if history and attempt:
            uncertain = (task_payload.get("submission_state") in {"submitting", "unknown"}
                         or association_submission_state in {"submitting", "unknown"})
            _note_history("failed", failure_reason=message,
                          association_submission_state=association_submission_state,
                          association_provider_error=getattr(exc, "provider_error", None),
                          terminal=not task_payload.get("task_id") and not uncertain)
        LOGGER.error("FSx export failed: %s", exc)
    finally:
        pending = bool(association_submission_state in {"submitting", "unknown"}
                       or task_payload.get("submission_state") in {"submitting", "unknown"}

                       or (task_payload.get("task_id") and task_payload.get("task_lifecycle")
                           not in {"SUCCEEDED", "FAILED", "CANCELED"}))
        if record is not None and not pending:
            receipt["fsx_export"]["phase"] = "detach"
            try:
                if history and not history.owns_workflow(attempt["attempt_id"], workflow_owner_id)["owned"]:
                    raise ExportError("workflow ownership changed; DRA was retained without cleanup")
                delete_after_success = bool(
                    options.delete_data_in_file_system
                    and rc == 0
                    and task_payload.get("task_lifecycle") == "SUCCEEDED"
                )
                if history and delete_after_success:
                    _note_history("cleanup_requested", critical=True, delete_data_in_file_system=True)
                    receipt["fsx_export"]["status"] = "export_verified_cleanup_pending"
                    _write_status(options, receipt)
                if delete_after_success:
                    # The durable cleanup_requested event fences any unknown
                    # outcome from here; never release its claim by request alone.
                    deletion_dispatched = True
                    receipt["fsx_export"].update(deletion_dispatched=True, delete_data_in_file_system=True)

                detach_payload = detach_export_dra(
                    association_id=record.association_id,
                    region=options.region,
                    profile=options.profile,
                    wait=options.wait,
                    timeout_seconds=options.timeout_seconds,
                    fsx_client=client,
                    allow_absent=True,
                    delete_data_in_file_system=delete_after_success,
                )
                receipt["fsx_export"].update(detach_payload)
                receipt["fsx_export"]["detached"] = True
                receipt["fsx_export"]["deletion_completed"] = bool(
                    delete_after_success and detach_payload.get("detach_lifecycle") == "DELETED"
                )
                if delete_after_success and not receipt["fsx_export"]["deletion_completed"]:
                    pending = True
            except (ClientError, BotoCoreError, RuntimeError, RunMountError, ExportError) as exc:
                rc = 1
                message = str(exc)
                receipt["fsx_export"]["status"] = "error"
                receipt["fsx_export"]["failure_details"] = {"message": message}
                receipt["fsx_export"]["detached"] = False
                if deletion_dispatched:
                    receipt["fsx_export"]["deletion_outcome"] = "unknown"

        if rc == 0 and not pending:
            receipt["fsx_export"]["status"] = "success"
            receipt["fsx_export"]["phase"] = "complete"
        if pending:
            receipt["fsx_export"]["provider_completion_pending"] = True
            receipt["fsx_export"]["detached"] = False
            receipt["fsx_export"]["delete_after_success_requested"] = options.delete_data_in_file_system
            if not deletion_dispatched:
                receipt["fsx_export"]["delete_data_in_file_system"] = False
        if history and attempt and not deletion_dispatched:
            _note_history("completed" if rc == 0 and not pending else
                "interrupted" if rc in {130, 143} else "observer_returned" if pending else "failed", terminal=not pending,
                failure_reason=message if rc else None,
                detached=receipt["fsx_export"].get("detached", False),
                association_submission_state=association_submission_state)
            if workflow_claimed and association_submission_state not in {"submitting", "unknown"}:

                try:
                    history.release_workflow(attempt["attempt_id"], workflow_owner_id,
                                             reason="owning observer returned")
                    receipt["fsx_export"]["workflow_owner_released"] = True
                except Exception as exc:
                    rc, message = 1, str(exc)
                    receipt["fsx_export"].update(status="error", export_history_error=str(exc))
        receipt["fsx_export"]["observer_completed_at"] = datetime.now(timezone.utc).isoformat()
        if rc == 0 and not pending:
            receipt["fsx_export"]["completed_at"] = receipt["fsx_export"]["observer_completed_at"]
        _write_status(options, receipt)

    if rc == 0:
        ui.success_panel(
            "Export submitted" if pending else "Export complete",
            f"Cluster: {options.cluster_name or 'n/a'}\n"
            f"FSx: {receipt['fsx_export']['fsx_file_system_id']}\n"
            f"Source: {receipt['fsx_export']['source_path']}\n"
            f"S3: {receipt['fsx_export']['destination_s3_uri']}\n"
            f"Status file: {options.output_dir / STATUS_FILENAME}",
        )
        return 0

    ui.error_panel("Export failed", message)
    return rc or 1


def shell_copy_hint(record: ExportDraRecord) -> str:
    """Return the analysis directory path exported by *record*."""
    return record.headnode_path
