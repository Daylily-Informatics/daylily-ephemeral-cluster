"""Typed as-is preservation of the entire declared analysis-results collection.

This is not an analysis execution/export contract. All existing payload nodes,
including audit/history records, are included; this operation's control state
lives outside the payload. No provider or filesystem deletion is supported.
"""
from __future__ import annotations
import fcntl
import hashlib
import json
import os
import re
import uuid
from pathlib import Path
from urllib.parse import urlparse
from datetime import datetime, timezone

from daylily_ec import versioning
from daylily_ec import export_inventory as inv
from daylily_ec.collection_snapshot_capture import collect
from daylily_ec.execution_status import validate_execution_status
from daylily_ec.native_errors import exception_detail
from daylily_ec.aws.context import AWSContext
from daylily_ec.pcluster.runner import describe_cluster
from daylily_ec.run_mounts import (association_is_active, describe_data_repository_associations,
                                  paths_overlap, validate_dra_compatible_file_system, wait_for_association,
                                  wait_for_deleted_association)
from daylily_ec.workflow.delete_cluster import _configured_fsx_ids, find_fsx_associations
from daylily_ec.workflow.export_data import _list_export_tasks, await_export_task, detach_export_dra, require_manual_export_compatible
from daylily_ec.export_attempts import export_interrupt_guard
from botocore.exceptions import ClientError

SCHEMA = "dyec.exports.analysis_results_snapshot.v1"
KIND = "cluster_analysis_results_snapshot"
SOURCE = "/fsx/analysis_results"
API_SOURCE = "/analysis_results/"


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def snapshot_identity(*, profile, region, account_id, cluster_name, fsx_file_system_id, destination_s3_uri):
    if (not profile or not re.fullmatch(r"\d{12}", account_id)
            or not re.fullmatch(r"[a-z][a-z0-9-]{4,59}", cluster_name)
            or not re.fullmatch(r"fs-(?:[a-f0-9]{8}|[a-f0-9]{17})", fsx_file_system_id)):
        raise ValueError("explicit exact account/profile/cluster/FSx identities are required")
    parsed = urlparse(destination_s3_uri)
    suffix = f"/{cluster_name}/cluster-preservation/{fsx_file_system_id}/analysis_results/"
    if (parsed.scheme != "s3" or not parsed.netloc or parsed.query or parsed.fragment
            or not parsed.path.endswith(suffix) or "//" in parsed.path
            or any(p in {".", ".."} for p in parsed.path.split("/"))):
        raise ValueError("snapshot destination must end in exact cluster/cluster-preservation/FSx/analysis_results/")
    return dict(profile=profile, region=region, account_id=account_id, cluster_name=cluster_name,
                fsx_file_system_id=fsx_file_system_id, source_path=SOURCE,
                destination_s3_uri=destination_s3_uri)


def manifest_for(identity, captured):
    manifest = {"schema_version": inv.COLLECTION_SCHEMA, "cluster_name": identity["cluster_name"],
                "fsx_file_system_id": identity["fsx_file_system_id"], "source_path": API_SOURCE,
                "destination_s3_uri": identity["destination_s3_uri"],
                "entries": captured["entries"], "mount": captured["mount"]}
    return inv.validate_manifest(manifest, cluster=identity["cluster_name"],
             fsx_id=identity["fsx_file_system_id"], source=API_SOURCE,
             destination=identity["destination_s3_uri"])


def classify_roots(manifest, status_documents, *, from_s3=False):
    rows = {row["path"]: row for row in manifest["entries"]}
    roots = []
    root_prefixes = []
    for path, row in rows.items():
        parts = path.split("/")
        if len(parts) != 2 or row["kind"] != "directory":
            continue
        owner, analysis_id = parts
        source = SOURCE + "/" + path
        dayoa = path + "/daylily-omics-analysis"
        child = rows.get(dayoa)
        dayoa_root = source + "/daylily-omics-analysis" if child and child["kind"] == "directory" else None
        status_path = dayoa + "/status.json"
        evidence = {"required": False, "reason": "NO_EXECUTION_STATUS; as-is data only"}
        classification = "NO_EXECUTION_STATUS"
        if status_path in rows:
            if not dayoa_root or rows[status_path]["kind"] != "file" or status_path not in status_documents:
                raise ValueError("existing canonical status cannot be downgraded or traversed through links")
            status = validate_execution_status(status_documents[status_path], analysis_root=source, repo_path=dayoa_root)
            classification = "VALID_V2"
            evidence = {"schema_version": status["schema_version"], "analysis_root": source,
                        "repo_path": dayoa_root, "attempt_count": len(status["attempts"]),
                        "latest_attempt_id": status["attempts"][-1]["attempt_id"] if status["attempts"] else None,
                        "canonical_status": status, "validated": True,
                        "s3_uri": manifest["destination_s3_uri"] + status_path if from_s3 else None}
        roots.append(dict(owner=owner, analysis_id=analysis_id, source_path=source, dayoa_root=dayoa_root,
                          status_classification=classification, status_evidence=evidence))
        root_prefixes.append(path + "/")
    global_entries = [row for path, row in rows.items()
                      if not any(path == prefix[:-1] or path.startswith(prefix) for prefix in root_prefixes)]
    return sorted(roots, key=lambda row: row["source_path"]), global_entries


class Journal:
    """Local private durable state outside the frozen payload; no hidden retry."""
    def __init__(self, directory, identity, attempt_id):
        self.directory = Path(directory).expanduser().resolve()
        if str(self.directory) == SOURCE or str(self.directory).startswith(SOURCE + "/"):
            raise ValueError("snapshot control directory must be outside the preservation payload")
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if (self.directory / "snapshot.lock").is_symlink() or (self.directory / "snapshot.json").is_symlink():
            raise ValueError("snapshot control files must not be symlinks")
        self.lock = (self.directory / "snapshot.lock").open("a+")
        fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.path = self.directory / "snapshot.json"
        if attempt_id is not None and str(uuid.UUID(attempt_id)) != attempt_id:
            self.lock.close()
            raise ValueError("snapshot attempt must be a canonical actual operational UUID")
        if self.path.exists():
            self.state = json.loads(self.path.read_text())
            if self.state.get("identity") != identity or self.state.get("attempt_id") != attempt_id:
                self.lock.close()
                raise ValueError("retained snapshot requires its exact identity and explicit attempt ID")
        else:
            self.state = {"identity": identity, "attempt_id": attempt_id or str(uuid.uuid4()), "phase": "NEW",
                          "events": [], "association_id": None, "task_id": None}
            self.save("NEW")

    def save(self, phase=None, **fields):
        self.state.update(fields)
        if phase:
            self.state["phase"] = phase
        self.state["events"].append({"phase": self.state["phase"], "at": datetime.now(timezone.utc).isoformat()})
        raw = encode(self.state)
        temporary = self.directory / "snapshot.json.tmp"
        with temporary.open("wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, self.path)

    def artifact(self, name, payload):
        path = self.directory / name
        if path.is_symlink():
            raise ValueError("snapshot manifest control file must not be a symlink")
        raw = encode(payload)
        with path.open("wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        return str(path), hashlib.sha256(raw).hexdigest()

    def close(self):
        self.lock.close()


class NativeRuntime:
    def __init__(self, identity, timeout_seconds):
        self.identity, self.timeout = identity, timeout_seconds
        i = identity
        self.context = AWSContext.build_region(i["region"], profile=i["profile"])
        if self.context.account_id != i["account_id"]:
            raise ValueError("snapshot caller account does not match the explicit target")
        description = describe_cluster(i["cluster_name"], i["region"], profile=i["profile"])
        if not description.success:
            raise ValueError("exact snapshot cluster description unavailable")
        details = description.json_body
        stack = str(details.get("cloudformationStackArn") or "")
        if (details.get("clusterName") != i["cluster_name"]
                or not stack.startswith(f"arn:aws:cloudformation:{i['region']}:{i['account_id']}:stack/{i['cluster_name']}/")):
            raise ValueError("snapshot cluster/account/region/stack binding mismatch")
        self.instance_id = (details.get("headNode") or {}).get("instanceId")
        if not self.instance_id:
            raise ValueError("snapshot requires the bound cluster headnode")
        self.fsx, self.s3 = self.context.client("fsx"), self.context.client("s3")
        rows = self.fsx.describe_file_systems(FileSystemIds=[i["fsx_file_system_id"]]).get("FileSystems", [])
        if len(rows) != 1 or rows[0].get("FileSystemId") != i["fsx_file_system_id"]:
            raise ValueError("exact snapshot FSx response does not match")
        filesystem = rows[0]
        expected_arn = f"arn:aws:fsx:{i['region']}:{i['account_id']}:file-system/{i['fsx_file_system_id']}"
        if filesystem.get("ResourceARN") != expected_arn:
            raise ValueError("snapshot FSx account/region identity mismatch")
        validate_dra_compatible_file_system(filesystem)
        owned = set(find_fsx_associations(self.fsx, i["cluster_name"])) | set(_configured_fsx_ids(details))
        if i["fsx_file_system_id"] not in owned:
            raise ValueError("snapshot FSx is not bound to the exact cluster configuration or ownership tags")
        self.mount_name = (filesystem.get("LustreConfiguration") or {}).get("MountName")
        if not re.fullmatch(r"[A-Za-z0-9_-]+", str(self.mount_name or "")):
            raise ValueError("snapshot FSx Lustre mount identity unavailable")

    def capture(self):
        return collect(instance_id=self.instance_id, region=self.identity["region"],
                       profile=self.identity["profile"], mount_name=self.mount_name)

    def preflight(self):
        i = self.identity
        for association in describe_data_repository_associations(self.fsx,
                filters=[{"Name": "file-system-id", "Values": [i["fsx_file_system_id"]]}]):
            require_manual_export_compatible(association)
            if association_is_active(association) and (paths_overlap(str(association.get("FileSystemPath") or "/"), API_SOURCE)
                    or paths_overlap(str(association.get("DataRepositoryPath") or ""), i["destination_s3_uri"])):
                raise ValueError("collection snapshot overlaps a protected existing DRA")
        if any(row.get("Lifecycle") not in {"SUCCEEDED", "FAILED", "CANCELED"}
               for row in _list_export_tasks(self.fsx, fsx_file_system_id=i["fsx_file_system_id"])):
            raise ValueError("active/unknown repository task blocks snapshot; no cancellation is supported")
        parsed = urlparse(i["destination_s3_uri"])
        result = self.s3.list_objects_v2(Bucket=parsed.netloc, Prefix=parsed.path.lstrip("/"),
                                        MaxKeys=1, ExpectedBucketOwner=i["account_id"])
        if result.get("Contents") or result.get("IsTruncated") is not False:
            raise ValueError("snapshot requires a new empty exact destination prefix")

    def attach(self, attempt_id):
        i = self.identity
        response = self.fsx.create_data_repository_association(
            FileSystemId=i["fsx_file_system_id"], FileSystemPath=API_SOURCE,
            DataRepositoryPath=i["destination_s3_uri"], BatchImportMetaDataOnCreate=False,
            ClientRequestToken=str(uuid.uuid5(uuid.UUID(attempt_id), "association")),
            Tags=[{"Key": "daylily:purpose", "Value": KIND}, {"Key": "Name", "Value": i["cluster_name"]},
                  {"Key": "dyec:snapshot-attempt", "Value": attempt_id}])
        association = response.get("Association") or {}
        if (association.get("FileSystemId") != i["fsx_file_system_id"]
                or association.get("FileSystemPath") != API_SOURCE
                or association.get("DataRepositoryPath") != i["destination_s3_uri"]
                or not association.get("AssociationId")):
            raise ValueError("created snapshot association binding is unknown; reconcile before retry")
        return association["AssociationId"]

    def wait_association(self, association_id):
        return wait_for_association(self.fsx, association_id, target_lifecycles={"AVAILABLE"}, timeout_seconds=self.timeout)

    def submit(self, attempt_id, report_path):
        response = self.fsx.create_data_repository_task(FileSystemId=self.identity["fsx_file_system_id"],
            Type="EXPORT_TO_REPOSITORY", Paths=[API_SOURCE], ClientRequestToken=str(uuid.uuid5(uuid.UUID(attempt_id), "task")),
            Report={"Enabled": True, "Path": report_path, "Format": "REPORT_CSV_20191124", "Scope": "FAILED_FILES_ONLY"})
        task = response.get("DataRepositoryTask") or {}
        self.validate_task(task)
        return task["TaskId"]

    def validate_task(self, task):
        if (not task.get("TaskId") or task.get("FileSystemId") != self.identity["fsx_file_system_id"]
                or task.get("Paths") != [API_SOURCE] or task.get("Type") != "EXPORT_TO_REPOSITORY"):
            raise ValueError("snapshot task binding invalid/unknown; no replacement task")

    def wait_task(self, task_id):
        def observe(task):
            self.validate_task(task)
            if task["TaskId"] != task_id:
                raise ValueError("snapshot task identity changed")
        task = await_export_task(self.fsx, task_id, timeout_seconds=self.timeout, on_observed=observe)
        observe(task)
        if task.get("Lifecycle") != "SUCCEEDED":
            raise ValueError("snapshot native task did not succeed")
        return task

    def put_metadata(self, key, payload):
        parsed = urlparse(self.identity["destination_s3_uri"])
        raw = encode(payload)
        self.s3.put_object(Bucket=parsed.netloc, Key=key, Body=raw, ContentType="application/json",
                           ExpectedBucketOwner=self.identity["account_id"])
        return len(raw)

    def status_documents(self, manifest):
        parsed = urlparse(self.identity["destination_s3_uri"])
        documents = {}
        for row in manifest["entries"]:
            parts = row["path"].split("/")
            if len(parts) == 4 and parts[-2:] == ["daylily-omics-analysis", "status.json"]:
                response = self.s3.get_object(Bucket=parsed.netloc, Key=parsed.path.lstrip("/") + row["path"],
                                              ExpectedBucketOwner=self.identity["account_id"])
                body = response["Body"]
                try:
                    raw = body.read(inv.MAX_MANIFEST_BYTES + 1)
                finally:
                    body.close()
                if len(raw) != row["size"]:
                    raise ValueError("exported canonical status size mismatch")
                documents[row["path"]] = json.loads(raw)
        return documents

    def verify(self, before, after, report_path, metadata_objects):
        return inv.verify_s3_inventory(self.s3, after, report_path=report_path,
            mapped_root_representation="dra-prefix", pre_export_inventory=before,
            collection_metadata_objects=metadata_objects)

    def detach(self, association_id):
        result = detach_export_dra(association_id=association_id, region=self.identity["region"],
            profile=self.identity["profile"], wait=True, timeout_seconds=self.timeout,
            fsx_client=self.fsx, delete_data_in_file_system=False)
        if result.get("detach_lifecycle") != "DELETED" or result.get("delete_data_in_file_system") is not False:
            raise ValueError("snapshot preserving detach did not complete")
        return result

    def reconcile_pending(self, state, report_path):
        """Read the exact known intent after real interruption; never resubmit."""
        phase = state["phase"]
        if phase == "ASSOCIATION_SUBMITTING":
            matches = []
            for row in describe_data_repository_associations(self.fsx, filters=[{
                    "Name": "file-system-id", "Values": [self.identity["fsx_file_system_id"]]}]):
                tags = {tag.get("Key"): tag.get("Value") for tag in row.get("Tags", [])}
                if (row.get("FileSystemId") == self.identity["fsx_file_system_id"]
                        and row.get("FileSystemPath") == API_SOURCE
                        and row.get("DataRepositoryPath") == self.identity["destination_s3_uri"]
                        and tags.get("dyec:snapshot-attempt") == state["attempt_id"]
                        and tags.get("daylily:purpose") == KIND):
                    matches.append(row)
            if len(matches) == 1:
                return "ASSOCIATION_ATTACHED", {"association_id": matches[0]["AssociationId"]}
        elif phase == "TASK_SUBMITTING":
            matches = [row for row in _list_export_tasks(self.fsx, fsx_file_system_id=self.identity["fsx_file_system_id"])
                       if row.get("Type") == "EXPORT_TO_REPOSITORY" and row.get("Paths") == [API_SOURCE]
                       and (row.get("Report") or {}).get("Path") == report_path]
            if len(matches) == 1:
                self.validate_task(matches[0])
                return "TASK_SUBMITTED", {"task_id": matches[0]["TaskId"]}
        elif phase == "DETACH_SUBMITTING":
            try:
                rows = self.fsx.describe_data_repository_associations(AssociationIds=[state["association_id"]]).get("Associations", [])
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") not in {"DataRepositoryAssociationNotFound", "ResourceNotFoundException"}:
                    raise
                rows = []
            if not rows:
                return "DETACHED", {"detached": True}
            if len(rows) == 1 and rows[0].get("AssociationId") == state["association_id"] and rows[0].get("Lifecycle") in {"DELETING", "DELETED"}:
                wait_for_deleted_association(self.fsx, state["association_id"], fallback_association=rows[0], timeout_seconds=self.timeout)
                return "DETACHED", {"detached": True}
        elif phase in {"METADATA_SUBMITTING", "FINAL_RECEIPT_SUBMITTING"}:
            key = state["metadata_submitting_key"] if phase == "METADATA_SUBMITTING" else state["pending_receipt"]["receipt_s3_uri"].split("/", 3)[3]
            parsed = urlparse(self.identity["destination_s3_uri"])
            response = self.s3.get_object(Bucket=parsed.netloc, Key=key, ExpectedBucketOwner=self.identity["account_id"])
            body = response["Body"]
            try:
                raw = body.read(inv.MAX_MANIFEST_BYTES + 1)
            finally:
                body.close()
            if phase == "FINAL_RECEIPT_SUBMITTING":
                if raw == encode(state["pending_receipt"]):
                    return "SUCCEEDED", {"receipt": state["pending_receipt"]}
            else:
                if key.endswith("manifest-before.json"):
                    expected, _ = inv.load_manifest(Path(state["manifest_before_path"]), state["manifest_before_sha256"])
                elif key.endswith("manifest-after.json"):
                    expected, _ = inv.load_manifest(Path(state["manifest_after_path"]), state["manifest_after_sha256"])
                else:
                    expected = {"schema_version": SCHEMA, "kind": KIND, **state["identity"], "attempt_id": state["attempt_id"]}
                if raw == encode(expected):
                    written = {**state.get("metadata_written", {}), key: len(raw)}
                    return "METADATA_WRITTEN", {"metadata_written": written}
        raise ValueError("exact prior submission outcome remains unknown/ambiguous; no replay or replacement")


@export_interrupt_guard
def run_snapshot(*, identity, output_dir, attempt_id=None, dry_run=False, timeout_seconds=7200, runtime=None):
    base = {"schema_version": SCHEMA, "kind": KIND, **identity,
            "source_preserved": True, "fsx_delete_requested": False, "s3_delete_requested": False,
            "dyec_version": versioning.get_version(), "registration": {"performed": False, "owner": "Ursa"}}
    if dry_run:
        backend = runtime or NativeRuntime(identity, timeout_seconds)
        backend.preflight()
        return {**base, "ok": True, "status": "PLANNED", "dry_run": True, "provider_mutation": False,
                "manifest_complete": False, "manifest_state": "NOT_PERFORMED; execution captures required pre/post pair",
                "roots": None, "global_entries": None, "classification_state": "NOT_PERFORMED"}
    journal = Journal(output_dir, identity, attempt_id)
    try:
        state = journal.state
        if state["phase"] == "SUCCEEDED":
            return state["receipt"]
        backend = runtime or NativeRuntime(identity, timeout_seconds)
        before = None
        after = None
        attempt = state["attempt_id"]
        control_prefix = urlparse(identity["destination_s3_uri"]).path.lstrip("/") + f"_daylily_monitor/fsx-export/{attempt}/snapshot-metadata/"
        report_path = identity["destination_s3_uri"] + f"_daylily_monitor/fsx-export/{attempt}/export-report/"
        if state["phase"].endswith("_SUBMITTING"):
            phase, fields = backend.reconcile_pending(state, report_path)
            journal.save(phase, **fields)
            if phase == "SUCCEEDED":
                return state["receipt"]
        fresh = state["phase"] == "NEW"
        if fresh:
            backend.preflight()
            captured = backend.capture()
            before = manifest_for(identity, captured)
            roots, global_entries = classify_roots(before, captured["status_documents"])
            path, sha = journal.artifact("manifest-before.json", before)
            journal.save("PREPARED", manifest_before_path=path, manifest_before_sha256=sha,
                         roots=roots, global_entries=global_entries)
        if before is None:
            before, _ = inv.load_manifest(Path(state["manifest_before_path"]), state["manifest_before_sha256"])
        if not state.get("association_id"):
            if not fresh:
                backend.preflight()
            journal.save("ASSOCIATION_SUBMITTING")
            association_id = backend.attach(attempt)
            journal.save("ASSOCIATION_ATTACHED", association_id=association_id)
        if not state.get("detached"):
            backend.wait_association(state["association_id"])
        if not state.get("task_id"):
            journal.save("TASK_SUBMITTING")
            task_id = backend.submit(attempt, report_path)
            journal.save("TASK_SUBMITTED", task_id=task_id)
        if not state.get("provider_task_succeeded"):
            backend.wait_task(state["task_id"])
            journal.save("TASK_SUCCEEDED", provider_task_succeeded=True)
        if not state.get("manifest_after_path"):
            captured = backend.capture()
            after = manifest_for(identity, captured)
            inv.validate_snapshot_pair(before, after)
            classify_roots(after, captured["status_documents"])
            path, sha = journal.artifact("manifest-after.json", after)
            journal.save("POST_CAPTURED", manifest_after_path=path, manifest_after_sha256=sha)
        if after is None:
            after, _ = inv.load_manifest(Path(state["manifest_after_path"]), state["manifest_after_sha256"])
        if not state.get("metadata_objects"):
            metadata_objects = dict(state.get("metadata_written") or {})
            for name, value in [("manifest-before.json", before), ("manifest-after.json", after),
                                ("operation-intent.json", {"schema_version": SCHEMA, "kind": KIND, **state["identity"], "attempt_id": attempt})]:
                if control_prefix + name in metadata_objects:
                    continue
                journal.save("METADATA_SUBMITTING", metadata_submitting_key=control_prefix + name)
                size = backend.put_metadata(control_prefix + name, value)
                metadata_objects[control_prefix + name] = size
                journal.save("METADATA_WRITTEN", metadata_written=dict(metadata_objects))
            journal.save("METADATA_DURABLE", metadata_objects=metadata_objects)
        if not state.get("verified"):
            evidence = backend.verify(before, after, report_path, state["metadata_objects"])
            if evidence.get("complete") is not True or evidence.get("verified") is not True:
                raise ValueError("existing required native POSIX/S3 preservation gate is incomplete")
            evidence.update(root_metadata_durable_preservation_verified=True,
                            dual_snapshot_durable_preservation_verified=True,
                            directory_timestamp_durable_preservation_verified=True,
                            paired_source_inventory_verified=True, noatime_verified=True,
                            full_root_preservation_verified=True)
            evidence["mapped_root"].update(source_metadata_verified=True,
                                           durable_metadata_retention_verified=True)
            roots, global_entries = classify_roots(after, backend.status_documents(after), from_s3=True)
            journal.save("VERIFIED", verified=True, native_evidence=evidence, roots=roots, global_entries=global_entries)
        if not state.get("detached"):
            journal.save("DETACH_SUBMITTING")
            backend.detach(state["association_id"])
            journal.save("DETACHED", detached=True)
        metadata_root = identity["destination_s3_uri"].split("/", 3)[0:3]
        metadata_base = "/".join(metadata_root) + "/"
        result = {**base, "ok": True, "status": "SUCCEEDED", "dry_run": False,
                  "attempt_id": attempt, "association_id": state["association_id"], "task_id": state["task_id"],
                  "detached": True, "roots": state["roots"], "global_entries": state["global_entries"],
                  "evidence": {"complete": True, "verified": True,
                    "manifest_before_sha256": state["manifest_before_sha256"], "manifest_after_sha256": state["manifest_after_sha256"],
                    "pair_verified": True, "s3_verified": True, "metadata_verified": True,
                    "manifest_before_s3_uri": metadata_base + control_prefix + "manifest-before.json",
                    "manifest_after_s3_uri": metadata_base + control_prefix + "manifest-after.json",
                    "all_payload_nodes_included": True, "payload_exclusions": [],
                    "native_preservation": state["native_evidence"],
                    "atomic_filesystem_snapshot": False, "execution_completion_certificate": False},
                  "receipt_s3_uri": metadata_base + control_prefix + "snapshot-receipt.json"}
        journal.save("FINAL_RECEIPT_SUBMITTING", pending_receipt=result)
        backend.put_metadata(control_prefix + "snapshot-receipt.json", result)
        journal.save("SUCCEEDED", receipt=result)
        return result
    except (Exception, KeyboardInterrupt) as exc:
        result = {**base, "ok": False, "status": "BLOCKED", "attempt_id": journal.state["attempt_id"],
                  "association_id": journal.state.get("association_id"), "task_id": journal.state.get("task_id"),
                  "phase": journal.state["phase"], "detached": journal.state.get("detached", False),
                  "evidence": {"complete": False, "verified": False}, "error_detail": exception_detail(exc),
                  "control_journal": str(journal.path), "source_preserved": True}
        journal.save(error=result["error_detail"])
        return result
    finally:
        journal.close()
