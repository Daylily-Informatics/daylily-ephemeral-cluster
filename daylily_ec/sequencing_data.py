"""Explicit startup sequencing-source binding and prefix-relative projection."""

from __future__ import annotations

from pathlib import PurePosixPath
from urllib.parse import urlsplit

SEQUENCING_FSX_PATH = "/sequencing_run_data/"
SEQUENCING_ROOT = "/fsx/sequencing_run_data"
SEQUENCING_DRA_NAME = "sequencing-run-data"
SEQUENCING_WAIT_SECONDS = 7200
SEQUENCING_PRIVATE_ROOT = "/run/daylily-sequencing-private/data"


def normalize_sequencing_uri(value: str) -> str:
    parsed = urlsplit(value.strip())
    if (parsed.scheme != "s3" or not parsed.netloc or parsed.query or parsed.fragment
            or any(c.isspace() for c in parsed.netloc)
            or any(c in value for c in "\r\n\0")
            or any(p in {".", ".."} for p in parsed.path.split("/"))
            or "//" in parsed.path):
        raise ValueError(f"Sequencing input must be an explicit canonical s3:// URI: {value!r}")
    return f"s3://{parsed.netloc}{parsed.path.rstrip('/')}/"


def sequencing_path(s3_uri: str, *, source_s3_uri: str) -> str:
    """Project an exact key beneath the supplied source; never infer a run/vendor."""
    root = normalize_sequencing_uri(source_s3_uri)
    uri = normalize_sequencing_uri(s3_uri).rstrip("/")
    if not uri.startswith(root):
        raise ValueError(f"Sequencing object {s3_uri!r} is outside configured source {root!r}")
    relative = uri[len(root):]
    if not relative:
        raise ValueError("Sequencing input must name a path below the source root.")
    return str(PurePosixPath(SEQUENCING_ROOT) / relative)


def resolve_sequencing_source(cfg, *, override: str | None = None, non_interactive: bool) -> str:
    """Require an explicit source from the operator or the create configuration."""
    import typer
    from daylily_ec.config.models import Triplet

    triplet = cfg.ephemeral_cluster.config.get("sequencing_data_s3_uri")
    if override is not None:
        value = override
    elif triplet is not None and triplet.set_value:
        value = triplet.set_value
    elif triplet is not None and triplet.default_value:
        value = triplet.default_value
    elif non_interactive:
        raise ValueError("Supply --sequencing-data-s3-uri or set sequencing_data_s3_uri in the create configuration.")
    else:
        value = typer.prompt("Sequencing data input S3 URI")
    value = normalize_sequencing_uri(value)
    cfg.ephemeral_cluster.config["sequencing_data_s3_uri"] = Triplet(
        action="USESETVALUE", default_value="", set_value=value,
    )
    return value


def validate_sequencing_association(association: dict, *, source_s3_uri: str) -> None:
    s3 = association.get("S3") or {}
    if (association.get("FileSystemPath") != SEQUENCING_FSX_PATH
            or normalize_sequencing_uri(association.get("DataRepositoryPath", "")) != normalize_sequencing_uri(source_s3_uri)
            or association.get("BatchImportMetaDataOnCreate") is not True
            or set((s3.get("AutoImportPolicy") or {}).get("Events") or []) != {"NEW", "CHANGED"}
            or (s3.get("AutoExportPolicy") or {}).get("Events")):
        raise ValueError("Sequencing DRA does not match the configured import-only binding.")


def wait_sequencing_association(client, *, file_system_id: str, source_s3_uri: str,
                               receipt_path=None, status_callback=None, timeout_seconds=SEQUENCING_WAIT_SECONDS,
                               expected_association_id=None, expected_stack_arn=None):
    """Read the owning DRA lifecycle; retain the last response even on timeout."""
    import json
    import time
    from pathlib import Path
    started = time.monotonic()
    while True:
        response = client.describe_data_repository_associations(
            Filters=[{"Name": "file-system-id", "Values": [file_system_id]}],
        )
        rows = [a for a in response.get("Associations", []) if a.get("FileSystemPath") == SEQUENCING_FSX_PATH]
        if len(rows) != 1:
            raise ValueError(f"Expected exactly one sequencing DRA on {file_system_id}; found {len(rows)}")
        row = rows[0]
        validate_sequencing_association(row, source_s3_uri=source_s3_uri)
        if expected_association_id is not None and row.get("AssociationId") != expected_association_id:
            raise ValueError("Sequencing association changed from the explicitly selected identity")
        if expected_stack_arn is not None:
            tags = {item["Key"]: item["Value"] for item in row.get("Tags", [])}
            if tags.get("aws:cloudformation:stack-id") != expected_stack_arn:
                raise ValueError("Sequencing association belongs to another cluster generation")
        if row.get("FileSystemId") != file_system_id:
            raise ValueError("Sequencing association filesystem identity mismatch")
        state = row.get("Lifecycle")
        task = None
        if state == "AVAILABLE":
            task_response = client.describe_data_repository_tasks(Filters=[
                {"Name": "file-system-id", "Values": [file_system_id]},
                {"Name": "data-repository-association-id", "Values": [row["AssociationId"]]},
            ])
            tasks = [item for item in task_response.get("DataRepositoryTasks", [])
                     if item.get("Type") == "IMPORT_METADATA_FROM_REPOSITORY"]
            if task_response.get("NextToken") or len(tasks) > 1:
                raise ValueError("Initial sequencing import task is ambiguous; preserve the DRA and inspect its tasks")
            task = tasks[0] if tasks else None
        import_state = task.get("Lifecycle") if task else "PENDING_VISIBILITY"
        receipt = {
            "schema_version": "dyec.sequencing_input_readiness.v1",
            "source_s3_uri": normalize_sequencing_uri(source_s3_uri),
            "association": row,
            "initial_import_task": task,
            "initial_import_status": import_state,
        }
        if receipt_path:
            Path(receipt_path).write_text(json.dumps(receipt, indent=2, default=str) + "\n")
        if status_callback:
            status_callback(f"Sequencing DRA {row['AssociationId']}: {state}; initial metadata import: {import_state}; no hydration")
        if state in {"FAILED", "MISCONFIGURED", "DELETING", "DELETED"}:
            raise RuntimeError(f"Sequencing DRA failed: {row}")
        if task and (import_state in {"FAILED", "CANCELED", "CANCELING"}
                     or (task.get("Status") or {}).get("FailedCount", 0)):
            raise RuntimeError(f"Initial sequencing metadata import failed: {task}")
        if state == "AVAILABLE" and import_state == "SUCCEEDED":
            if task.get("FileSystemId") != file_system_id:
                raise ValueError("Initial import task filesystem identity mismatch")
            return row
        if time.monotonic() - started >= timeout_seconds:
            raise TimeoutError(f"Sequencing DRA {row['AssociationId']} remains {state}, import {import_state}; preserve it and inspect the receipt.")
        time.sleep(30)


def wait_cluster_sequencing_inputs(*, profile: str, region: str, cluster: str,
                                  stack_arn: str, file_system_id: str, association_id: str,
                                  source_s3_uri: str, receipt_path,
                                  timeout_seconds=SEQUENCING_WAIT_SECONDS, status_callback=None) -> dict:
    """Reobserve an existing startup import through a public, read-only AWS path.

    The caller supplies every resource fence and a new local receipt path. No
    DRA, import task, cluster or remote filesystem contents are created/changed.
    """
    from pathlib import Path
    from daylily_ec.aws.context import AWSContext
    from daylily_ec.pcluster.runner import describe_cluster
    from daylily_ec.run_mounts import describe_fsx_file_system

    if timeout_seconds < 2400:
        raise ValueError("Allow at least 2400 seconds for startup DRA/import observation")
    source = normalize_sequencing_uri(source_s3_uri)
    path = Path(receipt_path).expanduser()
    if path.is_symlink() or path.exists() or not path.parent.is_dir():
        raise ValueError("Supply a new receipt file in an existing directory; original receipts are preserved")
    aws = AWSContext.build_region(region, profile=profile)
    if f":{aws.account_id}:stack/{cluster}/" not in stack_arn:
        raise ValueError("Explicit stack ARN does not match account and cluster")
    described = describe_cluster(cluster, region, profile=profile)
    if (not described.success or described.json_body.get("cloudformationStackArn") != stack_arn
            or described.json_body.get("clusterStatus") not in {"CREATE_COMPLETE", "UPDATE_COMPLETE"}):
        raise ValueError("Exact cluster generation must be in a stable completed state")
    client = aws.client("fsx")
    filesystem = describe_fsx_file_system(client, file_system_id)
    tags = {item["Key"]: item["Value"] for item in filesystem.get("Tags", [])}
    if tags.get("parallelcluster:cluster-name") != cluster:
        raise ValueError("Explicit filesystem does not match the selected cluster")
    # Reserve this observation's output without overwriting a failed receipt.
    with path.open("x", encoding="utf-8") as handle:
        handle.write("{}\n")
    row = wait_sequencing_association(
        client, file_system_id=file_system_id, source_s3_uri=source,
        receipt_path=path, timeout_seconds=timeout_seconds, status_callback=status_callback,
        expected_association_id=association_id, expected_stack_arn=stack_arn,
    )
    return {"schema_version": "dyec.cluster.sequencing_readiness.v1", "ok": True,
            "profile": profile, "region": region, "cluster": cluster,
            "stack_arn": stack_arn, "file_system_id": file_system_id,
            "association_id": row["AssociationId"], "initial_import_status": "SUCCEEDED",
            "receipt_file": str(path.resolve()), "aws_modified": False, "hydrated": False}
