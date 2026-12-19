"""Bounded native-capsule evidence for the existing read-only export inspector."""

from __future__ import annotations

import base64
import hashlib
import inspect
import json
import os
import re
import stat
import subprocess
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from urllib.parse import urlparse

from daylily_ec.export_attempts import AUDIT_VISIT_PATH, EXCLUSION_POLICY, HISTORY_DIR, HISTORY_SCHEMA

SCHEMA = "dyec.exports.native_inventory.v1"
SCAN_SCHEMA = "dyec.exports.native_inventory.scan.v1"
SCHEMA_WITH_HISTORY = "dyec.exports.native_inventory.v2"
SCAN_SCHEMA_WITH_HISTORY = "dyec.exports.native_inventory.scan.v2"
COLLECTION_SCHEMA = "dyec.exports.analysis_results_inventory.v1"
MARKER = "__DYEC_NATIVE_INVENTORY__="
# Complete native RNA capsules exceed the former 100k metadata-only ceiling.
# Fixed finite bounds apply equally to supplied manifests and both fresh scans.
MAX_ENTRIES = 1000000
MAX_MANIFEST_BYTES = 512 * 1024 * 1024
MAX_SCAN_SECONDS = 1200
SOURCE_PROBE_TIMEOUT_SECONDS = MAX_SCAN_SECONDS + 60
# Include the existing bounded report/ancestor allowance at 1000 objects/page.
MAX_S3_LISTING_PAGES = (MAX_ENTRIES + 1000 + 999) // 1000
S3_VERIFICATION_WORKERS = 8
ENTRY_FIELDS = {"path", "kind", "size", "mode", "uid", "gid", "atime_ns", "mtime_ns",
                "ctime_ns", "dev", "ino", "nlink", "target_b64"}


class InventoryError(ValueError):
    """Complete native export evidence could not be established."""


def entries_digest(entries: list[dict]) -> str:
    return hashlib.sha256(json.dumps(entries, sort_keys=True, separators=(",", ":"),
                                    ensure_ascii=True).encode()).hexdigest()


def _safe_path(path: str) -> None:
    if not isinstance(path, str) or not path or any(ord(c) < 32 for c in path):
        raise InventoryError("unsafe native inventory path")
    try:
        path.encode("utf-8")
    except UnicodeError as exc:
        raise InventoryError("non-UTF-8 native inventory path") from exc
    if path != "." and any(p in {"", ".", ".."} for p in path.split("/")):
        raise InventoryError("native inventory path must be relative and canonical")
    if path.split("/")[0] == "_daylily_monitor":
        raise InventoryError("native inventory collides with reserved export report namespace")


def validate_source_mount(mount: dict, expected_mount_name: str | None = None) -> dict:
    if (not isinstance(mount, dict) or set(mount) != {"source", "fstype", "options"}
            or not all(isinstance(mount[k], str) and mount[k] for k in mount)
            or mount["fstype"] != "lustre"):
        raise InventoryError("native inventory requires explicit Lustre source mount metadata")
    if expected_mount_name is not None and not mount["source"].endswith(":/" + expected_mount_name):
        raise InventoryError("source root does not match supplied FSx Lustre mount")
    options = set(mount["options"].split(","))
    if "noatime" not in options or options & {"atime", "relatime", "strictatime", "diratime"}:
        raise InventoryError("native inventory requires explicit noatime mount; no atime-mode fallback")
    return mount


def read_source_mount(root: str, expected_mount_name: str) -> dict:
    result = subprocess.run(["findmnt", "--json", "--target", root, "--output", "SOURCE,FSTYPE,OPTIONS"],
                            capture_output=True, text=True, check=True, timeout=30)
    mounts = json.loads(result.stdout)["filesystems"]
    if not isinstance(mounts, list) or len(mounts) != 1:
        raise InventoryError("native inventory requires one exact source mount")
    return validate_source_mount(mounts[0], expected_mount_name)


def validate_manifest(payload: dict, *, cluster: str, fsx_id: str, source: str,
                      destination: str) -> dict:
    collection = isinstance(payload, dict) and payload.get("schema_version") == COLLECTION_SCHEMA
    excludes_history = isinstance(payload, dict) and payload.get("schema_version") == SCHEMA_WITH_HISTORY
    expected = {"schema_version": COLLECTION_SCHEMA if collection else SCHEMA_WITH_HISTORY if excludes_history else SCHEMA, "cluster_name": cluster,
                "fsx_file_system_id": fsx_id, "source_path": source,
                "destination_s3_uri": destination}
    if excludes_history:
        expected["export_history_exclusion"] = EXCLUSION_POLICY
    if not isinstance(payload, dict) or set(payload) != set(expected) | {"entries", "mount"}:
        raise InventoryError("native inventory manifest fields are invalid")
    if any(payload[k] != v for k, v in expected.items()):
        raise InventoryError("native inventory root/FSx/destination identity mismatch")
    if collection and source != "/analysis_results/":
        raise InventoryError("collection inventory requires the exact entire analysis_results namespace")
    if not collection and len(source.strip("/").split("/")) != 3:
        raise InventoryError("native inventory requires one exact full analysis root")
    validate_source_mount(payload["mount"])
    entries = payload["entries"]
    if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_ENTRIES:
        raise InventoryError("native inventory entry limit exceeded or inventory empty")
    rows = {}
    kinds = {"file": stat.S_IFREG, "directory": stat.S_IFDIR, "symlink": stat.S_IFLNK}
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != ENTRY_FIELDS:
            raise InventoryError("native inventory entry fields are invalid")
        path = entry["path"]
        _safe_path(path)
        if excludes_history and (path.split("/")[0] == HISTORY_DIR
                or path == AUDIT_VISIT_PATH or path.startswith(AUDIT_VISIT_PATH + "/")):
            raise InventoryError("mutable export history is outside the declared payload snapshot")
        if path in rows:
            raise InventoryError("duplicate native inventory path")
        if not isinstance(entry["kind"], str) or entry["kind"] not in kinds:
            raise InventoryError("unsupported native inventory node type")
        for field in ENTRY_FIELDS - {"path", "kind", "target_b64"}:
            if type(entry[field]) is not int or entry[field] < 0:
                raise InventoryError("native inventory numeric metadata is invalid")
        if stat.S_IFMT(entry["mode"]) != kinds[entry["kind"]] or entry["nlink"] < 1:
            raise InventoryError("native inventory mode/type/link count mismatch")
        if entry["kind"] == "symlink":
            try:
                target = base64.b64decode(entry["target_b64"], validate=True)
            except (ValueError, TypeError) as exc:
                raise InventoryError("invalid symlink target bytes") from exc
            if (not target or len(target) > 16384 or b"\0" in target
                    or base64.b64encode(target).decode() != entry["target_b64"]
                    or entry["size"] != len(target)):
                raise InventoryError("invalid symlink target length/encoding")
        elif entry["target_b64"] is not None:
            raise InventoryError("non-symlink entry carries a target")
        rows[path] = entry
    if entries != sorted(entries, key=lambda row: row["path"]):
        raise InventoryError("native inventory entries must be sorted by path")
    if "." not in rows or rows["."]["kind"] != "directory":
        raise InventoryError("native inventory must include root directory metadata")
    for path in rows:
        if path != ".":
            parent = path.rpartition("/")[0] or "."
            if parent not in rows or rows[parent]["kind"] != "directory":
                raise InventoryError("native inventory has a missing/non-directory parent")
    return payload


def validate_snapshot_pair(pre: dict, post: dict) -> list[dict]:
    """Record bounded observed export metadata evolution without altering either snapshot."""
    if {k: v for k, v in pre.items() if k != "entries"} != {k: v for k, v in post.items() if k != "entries"}:
        raise InventoryError("pre/post native inventory identity/mount mismatch")
    if [r["path"] for r in pre["entries"]] != [r["path"] for r in post["entries"]]:
        raise InventoryError("pre/post native inventory paths differ")
    changes = []
    for before, after in zip(pre["entries"], post["entries"]):
        allowed = {"ctime_ns"}
        if before["kind"] == after["kind"] == "directory":
            allowed |= {"atime_ns", "size"}
        fields = {k: {"pre": before[k], "post": after[k]} for k in sorted(ENTRY_FIELDS) if before[k] != after[k]}
        forbidden = set(fields) - allowed
        if forbidden:
            raise InventoryError("pre/post native inventory forbidden changes at "
                                 + json.dumps(after["path"], ensure_ascii=True) + ": " + ",".join(sorted(forbidden)))
        if fields:
            changes.append({"path": after["path"], "fields": fields})
    return changes


def load_manifest(path: Path, expected_sha256: str) -> tuple[dict, str]:
    if re.fullmatch(r"[0-9a-f]{64}", expected_sha256 or "") is None:
        raise InventoryError("expected inventory digest must be lowercase SHA-256")
    if path.is_symlink() or not path.is_file():
        raise InventoryError("native inventory must be a regular local file")
    with path.open("rb") as handle:
        raw = handle.read(MAX_MANIFEST_BYTES + 1)
    if len(raw) > MAX_MANIFEST_BYTES:
        raise InventoryError("native inventory exceeds manifest byte limit")
    actual = hashlib.sha256(raw).hexdigest()
    if actual != expected_sha256:
        raise InventoryError("native inventory manifest SHA-256 mismatch")
    try:
        # Reject duplicate JSON keys rather than silently accepting the last.
        def pairs(items):
            result = {}
            for key, value in items:
                if key in result:
                    raise InventoryError("duplicate native inventory JSON field")
                result[key] = value
            return result
        return json.loads(raw.decode("utf-8"), object_pairs_hook=pairs), actual
    except (ValueError, UnicodeError) as exc:
        raise InventoryError(f"invalid native inventory JSON: {exc}") from exc


def _validate_history_directory(parent_fd: int) -> None:
    """Only the native-owned fixed two-file namespace may be excluded."""
    try:
        fd = os.open(HISTORY_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
        try:
            if set(os.listdir(fd)) != {"schema.json", "events.jsonl"}:
                raise InventoryError("foreign or incomplete export-history namespace")
            marker_fd = os.open("schema.json", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
            with os.fdopen(marker_fd, "r", encoding="utf-8") as handle:
                if json.loads(handle.read(4097)) != {"schema_version": HISTORY_SCHEMA}:
                    raise InventoryError("export-history owner marker mismatch")
            info = os.stat("events.jsonl", dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):
                raise InventoryError("unsafe export-history journal")
        finally:
            os.close(fd)
    except OSError as exc:
        raise InventoryError("native history must be initialized before the payload snapshot") from exc


def _validate_visit_directory(parent_fd: int) -> None:
    """The separate native read/export visit stream is also mutable audit data."""
    owner_fd = os.open(".dayoa_agent", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
    try:
        visits_fd = os.open("visits", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=owner_fd)
        try:
            for name in os.listdir(visits_fd):
                if re.fullmatch(r"[0-9]{8}\.jsonl", name) is None:
                    raise InventoryError("foreign data in reserved native visit-log namespace")
                if not stat.S_ISREG(os.stat(name, dir_fd=visits_fd, follow_symlinks=False).st_mode):
                    raise InventoryError("unsafe native visit-log entry")
        finally:
            os.close(visits_fd)
    finally:
        os.close(owner_fd)


def scan_entries(root: str, expected_mount_name: str | None = None, *, mount_record: dict | None = None,
                 exclude_export_history: bool = False) -> list[dict]:
    """Use directory descriptors; never follow links or read regular file bodies."""
    started = time.monotonic()
    if not isinstance(root, str) or not root.startswith("/") or any(
        part in {"", ".", ".."} for part in root.strip("/").split("/")
    ):
        raise InventoryError("source root must be an exact canonical absolute path")
    mount_before = read_source_mount(root, expected_mount_name) if expected_mount_name is not None else None
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for component in root.strip("/").split("/"):
            try:
                child = os.open(component, flags, dir_fd=fd)
            except OSError as exc:
                raise InventoryError("source root is inaccessible or traverses a symlink") from exc
            os.close(fd)
            fd = child
        root_dev = os.fstat(fd).st_dev
        if exclude_export_history:
            _validate_history_directory(fd)
            _validate_visit_directory(fd)
        entries = []
        visited = 1

        def metadata(path, info, target=None):
            _safe_path(path)
            kind = ("directory" if stat.S_ISDIR(info.st_mode) else "file"
                    if stat.S_ISREG(info.st_mode) else "symlink" if stat.S_ISLNK(info.st_mode) else None)
            if kind is None:
                raise InventoryError("unsupported special node in native source")
            return {"path": path, "kind": kind, "size": info.st_size, "mode": info.st_mode,
                    "uid": info.st_uid, "gid": info.st_gid, "atime_ns": info.st_atime_ns,
                    "mtime_ns": info.st_mtime_ns, "ctime_ns": info.st_ctime_ns,
                    "dev": info.st_dev, "ino": info.st_ino, "nlink": info.st_nlink,
                    "target_b64": base64.b64encode(target).decode() if target is not None else None}

        def stable(info):
            return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid,
                    info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink)

        def walk(directory_fd, relative, depth):
            nonlocal visited
            if depth > 64 or time.monotonic() - started > MAX_SCAN_SECONDS:
                raise InventoryError("native inventory scan bound exceeded")
            before = os.fstat(directory_fd)
            if before.st_dev != root_dev:
                raise InventoryError("nested filesystem in native source")
            checks = []
            with os.scandir(directory_fd) as children:
                for child in children:
                    if exclude_export_history and relative == "." and child.name == HISTORY_DIR:
                        continue
                    if exclude_export_history and relative == ".dayoa_agent" and child.name == "visits":
                        continue
                    visited += 1
                    if visited > MAX_ENTRIES or time.monotonic() - started > MAX_SCAN_SECONDS:
                        raise InventoryError("native inventory scan bound exceeded")
                    path = child.name if relative == "." else relative + "/" + child.name
                    _safe_path(path)
                    info = os.stat(child.name, dir_fd=directory_fd, follow_symlinks=False)
                    if info.st_dev != root_dev:
                        raise InventoryError("nested filesystem in native source")
                    if stat.S_ISDIR(info.st_mode):
                        child_fd = os.open(child.name, flags, dir_fd=directory_fd)
                        try:
                            if stable(os.fstat(child_fd)) != stable(info):
                                raise InventoryError("native source directory changed")
                            walk(child_fd, path, depth + 1)
                        finally:
                            os.close(child_fd)
                        info_after = os.stat(child.name, dir_fd=directory_fd, follow_symlinks=False)
                        if stable(info) != stable(info_after):
                            raise InventoryError("native source directory changed")
                        info = info_after
                    else:
                        target = os.readlink(os.fsencode(child.name), dir_fd=directory_fd) if stat.S_ISLNK(info.st_mode) else None
                        info_after = os.stat(child.name, dir_fd=directory_fd, follow_symlinks=False)
                        if stable(info) != stable(info_after):
                            raise InventoryError("native source entry changed")
                        info = info_after
                        entries.append(metadata(path, info, target))
                    checks.append((child.name, stable(info)))
            for name, previous in checks:
                if stable(os.stat(name, dir_fd=directory_fd, follow_symlinks=False)) != previous:
                    raise InventoryError("native source changed during inventory")
            after = os.fstat(directory_fd)
            if stable(before) != stable(after):
                raise InventoryError("native source directory changed during inventory")
            entries.append(metadata(relative, after))
        walk(fd, ".", 0)
        if len(entries) > MAX_ENTRIES:
            raise InventoryError("native inventory entry limit exceeded")
        if mount_before is not None:
            if read_source_mount(root, expected_mount_name) != mount_before:
                raise InventoryError("native source mount changed during inventory")
            if mount_record is not None:
                mount_record.update(mount_before)
        return sorted(entries, key=lambda row: row["path"])
    finally:
        os.close(fd)


def build_scan_script(root: str, mount_name: str, *, exclude_export_history: bool = False,
                      remote_user: str = "ubuntu") -> str:
    if re.fullmatch(r"[A-Za-z0-9_-]+", mount_name or "") is None:
        raise InventoryError("FSx Lustre mount identity is missing/invalid")
    from daylily_ec.workflow.export_data import analysis_headnode_path, normalize_export_source_path
    exact_root = analysis_headnode_path(normalize_export_source_path(root)).rstrip("/")
    from daylily_ec.headnode_control import _remote_python_script
    return _remote_python_script("import base64, hashlib, json, os, re, stat, subprocess, time\n"
                   "InventoryError = RuntimeError\n"
                   + f"HISTORY_DIR = {HISTORY_DIR!r}\nHISTORY_SCHEMA = {HISTORY_SCHEMA!r}\n"
                   f"MAX_ENTRIES = {MAX_ENTRIES}\nMAX_SCAN_SECONDS = {MAX_SCAN_SECONDS}\n"
                   + inspect.getsource(_safe_path) + "\n" + inspect.getsource(entries_digest)
                   + "\n" + inspect.getsource(validate_source_mount) + "\n" + inspect.getsource(read_source_mount)
                   + "\n" + inspect.getsource(_validate_history_directory)
                   + "\n" + inspect.getsource(_validate_visit_directory) + "\n" + inspect.getsource(scan_entries)
                   + f"\nmount = {{}}\nentries = scan_entries({exact_root!r}, {mount_name!r}, mount_record=mount, exclude_export_history={exclude_export_history!r})\n"
                   + f"print({MARKER!r} + json.dumps({{'schema_version': {(SCAN_SCHEMA_WITH_HISTORY if exclude_export_history else SCAN_SCHEMA)!r}, "
                   f"'root': {exact_root!r}, 'mount_name': {mount_name!r}, 'complete': True, "
                   "'mount': mount, 'entry_count': len(entries), 'entries_sha256': entries_digest(entries), "
                   f"'export_history_exclusion': {EXCLUSION_POLICY if exclude_export_history else None!r}}}))\n",
                   remote_user=remote_user)


def parse_scan_output(output: str) -> dict:
    rows = [line[len(MARKER):] for line in output.splitlines() if line.startswith(MARKER)]
    if len(rows) != 1:
        raise InventoryError("native source inventory receipt missing/ambiguous")
    payload = json.loads(rows[0])
    if (payload.get("schema_version") not in {SCAN_SCHEMA, SCAN_SCHEMA_WITH_HISTORY} or payload.get("complete") is not True
            or type(payload.get("entry_count")) is not int or not 1 <= payload["entry_count"] <= MAX_ENTRIES
            or re.fullmatch(r"[0-9a-f]{64}", str(payload.get("entries_sha256", ""))) is None):
        raise InventoryError("native source inventory is incomplete")
    validate_source_mount(payload.get("mount"))
    expected_policy = EXCLUSION_POLICY if payload["schema_version"] == SCAN_SCHEMA_WITH_HISTORY else None
    if payload.get("export_history_exclusion") != expected_policy:
        raise InventoryError("native source scan exclusion policy mismatch")
    return payload


def compare_scan(scan: dict, manifest: dict, mount_name: str) -> None:
    root = "/fsx" + manifest["source_path"].rstrip("/")
    validate_source_mount(scan.get("mount"), mount_name)
    if scan.get("export_history_exclusion") != manifest.get("export_history_exclusion"):
        raise InventoryError("source scan and supplied snapshot have different control-plane exclusions")
    if (scan.get("root") != root or scan.get("mount_name") != mount_name
            or scan.get("complete") is not True or scan.get("entry_count") != len(manifest["entries"])
            or scan.get("entries_sha256") != entries_digest(manifest["entries"])
            or scan.get("mount") != manifest["mount"]):
        raise InventoryError("fresh complete source inventory differs from supplied native manifest")


def _verify_s3_objects(worker, items) -> None:
    """Keep at most eight independent checks outstanding; join on all exits."""
    iterator = iter(items)
    with ThreadPoolExecutor(max_workers=S3_VERIFICATION_WORKERS, thread_name_prefix="dyec-export-inspect") as pool:
        pending = set()
        try:
            for _ in range(S3_VERIFICATION_WORKERS):
                item = next(iterator, None)
                if item is None:
                    break
                pending.add(pool.submit(worker, *item))
            while pending:
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                # Observe every completed result before scheduling any replacement.
                failure = None
                for future in done:
                    try:
                        future.result()
                    except Exception as exc:
                        failure = failure or exc
                if failure is not None:
                    raise failure
                pending.difference_update(done)
                for _ in done:
                    item = next(iterator, None)
                    if item is not None:
                        pending.add(pool.submit(worker, *item))
        finally:
            for future in pending:
                future.cancel()
            # The context joins running workers; no requests outlive inspection.


def verify_s3_inventory(client, manifest: dict, *, report_path: str,
                        mapped_root_representation: str | None = None,
                        pre_export_inventory: dict | None = None,
                        directory_metadata_plan: list | None = None,
                        collection_metadata_objects: dict | None = None) -> dict:
    if mapped_root_representation not in {None, "dra-prefix"}:
        raise InventoryError("mapped root representation must be explicit dra-prefix or unspecified")
    snapshot_changes = validate_snapshot_pair(pre_export_inventory, manifest) if pre_export_inventory is not None else None
    pre_rows = {row["path"]: row for row in pre_export_inventory["entries"]} if pre_export_inventory is not None else {}
    directory_atimes = {}
    directory_timestamp_observations = {}
    directory_timestamp_warnings = {}
    planned_directories = {}
    parsed = urlparse(manifest["destination_s3_uri"])
    bucket, prefix = parsed.netloc, parsed.path.lstrip("/")
    report = urlparse(report_path)
    report_prefix = report.path.lstrip("/")
    metadata_objects = collection_metadata_objects or {}
    if metadata_objects and (manifest.get("schema_version") != COLLECTION_SCHEMA
            or manifest.get("source_path") != "/analysis_results/"
            or any(not key.startswith(prefix + "_daylily_monitor/fsx-export/")
                   or "/snapshot-metadata/" not in key for key in metadata_objects)):
        raise InventoryError("durable collection metadata is outside its declared typed scope")
    if report.netloc != bucket or not report_prefix.startswith(prefix + "_daylily_monitor/fsx-export/"):
        raise InventoryError("native inventory task report identity mismatch")
    _safe_path("report/" + report_prefix[len(prefix):].rstrip("/"))
    ancestors = set()
    part = report_prefix.rstrip("/")
    while part.startswith(prefix) and part != prefix.rstrip("/"):
        ancestors.add(part + "/")
        part = part.rpartition("/")[0]
    expected = {}
    history_objects = {}
    for entry in manifest["entries"]:
        if entry["path"] == "." and mapped_root_representation == "dra-prefix":
            continue  # The boundary stays in source scans/digest and receipt, not the S3 child keyset.
        key = prefix if entry["path"] == "." else prefix + entry["path"]
        if entry["kind"] == "directory" and not key.endswith("/"):
            key += "/"
        if len(key.encode("utf-8")) > 1024:
            raise InventoryError("native inventory S3 key exceeds 1024 bytes")
        expected[key] = entry

    def listing():
        history_objects.clear()
        objects, token = {}, None
        tokens = set()
        for _ in range(MAX_S3_LISTING_PAGES):
            request = {"Bucket": bucket, "Prefix": prefix, "MaxKeys": 1000}
            if token:
                request["ContinuationToken"] = token
            response = client.list_objects_v2(**request)
            if type(response.get("IsTruncated")) is not bool:
                raise InventoryError("native destination listing completeness is malformed")
            contents = response.get("Contents", [])
            if not isinstance(contents, list):
                raise InventoryError("malformed native destination object listing")
            for item in contents:
                if not isinstance(item, dict):
                    raise InventoryError("malformed native destination object listing")
                key, size, etag = item.get("Key"), item.get("Size"), item.get("ETag")
                if (not isinstance(key, str) or not key.startswith(prefix) or key in objects
                        or type(size) is not int or size < 0 or not isinstance(etag, str) or not etag):
                    raise InventoryError("malformed native destination object listing")
                relative = key[len(prefix):].rstrip("/")
                if relative:
                    _safe_path("receipt/" + relative)
                if len(key.encode("utf-8")) > 1024:
                    raise InventoryError("native destination key exceeds 1024 bytes")
                if (manifest.get("export_history_exclusion") == EXCLUSION_POLICY
                        and (relative.split("/")[0] == HISTORY_DIR
                             or relative == AUDIT_VISIT_PATH or relative.startswith(AUDIT_VISIT_PATH + "/"))):
                    if key in history_objects:
                        raise InventoryError("duplicate export-history destination object")
                    history_objects[key] = (size, etag)
                    continue
                objects[key] = (size, etag)
                if len(objects) > MAX_ENTRIES + 1000:
                    raise InventoryError("native destination object bound exceeded")
            if response.get("IsTruncated") is not True:
                return objects
            next_token = response.get("NextContinuationToken")
            if not isinstance(next_token, str) or not next_token or next_token in tokens:
                raise InventoryError("native destination listing truncated without fresh token")
            tokens.add(next_token)
            token = next_token
        raise InventoryError("native destination listing page bound exceeded")

    objects = listing()
    if mapped_root_representation == "dra-prefix" and prefix in objects:
        raise InventoryError("dra-prefix representation rejects an unexpected root object")
    reports = {key for key in objects if key.startswith(report_prefix) or key in ancestors}
    if set(objects) - reports - set(metadata_objects) != set(expected):
        raise InventoryError("native destination has missing/extra inventory objects")
    if any(key not in objects or objects[key][0] != size for key, size in metadata_objects.items()):
        raise InventoryError("durable collection metadata object missing or wrong size")
    def mismatch(entry, message, fields):
        raise InventoryError(message + " at " + json.dumps(entry["path"], ensure_ascii=True)
                             + ": " + ",".join(sorted(fields)))

    def verify_head(key, entry, *, second_pass=False):
        response = client.head_object(Bucket=bucket, Key=key)
        size, etag = objects[key]
        expected_size = 0 if entry["kind"] == "directory" else entry["size"]
        if (type(response.get("ContentLength")) is not int or response["ContentLength"] != expected_size
                or size != expected_size or response.get("ETag") != etag):
            mismatch(entry, "native destination size/object identity mismatch", ["size/ETag"])
        metadata = response.get("Metadata", {})
        metadata_field = "file-permissions"
        try:
            mode = int(metadata["file-permissions"], 8)
            metadata_field = "file-owner"
            uid = int(metadata["file-owner"])
            metadata_field = "file-group"
            gid = int(metadata["file-group"])
            def nanos(value):
                return int(value[:-2]) if value.endswith("ns") else int(value) * 1000000
            metadata_field = "file-atime"
            atime = nanos(metadata["file-atime"])
            metadata_field = "file-mtime"
            mtime = nanos(metadata["file-mtime"])
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            raise InventoryError("missing/invalid supported S3 POSIX metadata at "
                                 + json.dumps(entry["path"], ensure_ascii=True) + ": " + metadata_field) from exc
        observed = {"mode": mode, "uid": uid, "gid": gid, "atime_ns": atime, "mtime_ns": mtime}
        differences = {field for field, value in observed.items() if value != entry[field]}
        if metadata.get("user-agent") != "aws-fsx-lustre":
            differences.add("user-agent")
        if entry["kind"] == "directory":
            timestamps = {"atime_ns": atime, "mtime_ns": mtime}
            if second_pass:
                if directory_timestamp_observations.get(entry["path"]) != timestamps:
                    mismatch(entry, "native directory timestamps changed between HEAD passes", timestamps)
            else:
                directory_timestamp_observations[entry["path"]] = timestamps
        if pre_export_inventory is not None and entry["kind"] == "directory":
            pre_atime, post_atime = pre_rows[entry["path"]]["atime_ns"], entry["atime_ns"]
            if atime in {pre_atime, post_atime}:
                differences.discard("atime_ns")
                selection = ("pre_and_post" if pre_atime == post_atime else "pre" if atime == pre_atime else "post")
                mapping = {"path": entry["path"], "pre_atime_ns": pre_atime,
                           "post_atime_ns": post_atime, "observed_atime_ns": atime, "selection": selection}
                if second_pass:
                    if directory_atimes.get(entry["path"]) != mapping:
                        mismatch(entry, "native directory atime changed between HEAD passes", ["atime_ns"])
                else:
                    directory_atimes[entry["path"]] = mapping
        if (differences and entry["kind"] == "directory" and directory_metadata_plan is not None
                and differences <= {"atime_ns", "mtime_ns"}):
            candidate = {
                "path": entry["path"], "bucket": bucket, "key": key, "etag": etag,
                "last_modified": response["LastModified"].isoformat(),
                "metadata_before": dict(metadata),
                "metadata_after": {**metadata, "file-atime": str(entry["atime_ns"]) + "ns",
                                   "file-mtime": str(entry["mtime_ns"]) + "ns"},
                "copy_properties": {field: (value.isoformat() if hasattr(value, "isoformat") else value)
                                    for field, value in response.items() if field in {
                                        "CacheControl", "ContentDisposition", "ContentEncoding", "ContentLanguage",
                                        "ContentType", "Expires", "WebsiteRedirectLocation", "StorageClass",
                                        "ServerSideEncryption", "SSEKMSKeyId", "BucketKeyEnabled",
                                        "ObjectLockMode", "ObjectLockRetainUntilDate", "ObjectLockLegalHoldStatus"}},
            }
            if second_pass:
                if planned_directories.get(key) != candidate:
                    mismatch(entry, "directory object changed while planning metadata reconciliation", differences)
            else:
                planned_directories[key] = candidate
            differences = set()
        elif differences and entry["kind"] == "directory" and differences <= {"atime_ns", "mtime_ns"}:
            # Existing FSx-linked S3 directory timestamps can precede the retained
            # source snapshot. Preserve the exact discrepancy; payload, identity,
            # ownership, mode and both source scans remain mandatory checks.
            if not second_pass:
                directory_timestamp_warnings[entry["path"]] = {
                    "code": "DIRECTORY_TIMESTAMP_MISMATCH",
                    "path": entry["path"], "fields": sorted(differences),
                    "expected": {field: entry[field] for field in sorted(differences)},
                    "observed": {field: observed[field] for field in sorted(differences)},
                    "message": "Existing S3 directory timestamps differ from the retained source inventory.",
                    "restore_metadata_from": "native_inventory_manifest",
                }
            differences = set()
        if differences:
            mismatch(entry, "native destination supported POSIX metadata/type mismatch", differences)
        return etag

    def verify_initial(key, entry):
        etag = verify_head(key, entry)
        if entry["kind"] == "symlink":
            body = client.get_object(Bucket=bucket, Key=key, IfMatch=etag).get("Body")
            try:
                target = body.read(entry["size"] + 1)
            finally:
                if hasattr(body, "close"):
                    body.close()
            if target != base64.b64decode(entry["target_b64"]):
                mismatch(entry, "native destination symlink target bytes mismatch", ["target_bytes"])
    _verify_s3_objects(verify_initial, expected.items())
    if objects != listing():
        raise InventoryError("native destination changed during verification")
    _verify_s3_objects(lambda key, entry: verify_head(key, entry, second_pass=True), expected.items())
    if directory_metadata_plan is not None:
        directory_metadata_plan.extend(sorted(planned_directories.values(), key=lambda row: row["path"]))
    files = [row for row in manifest["entries"] if row["kind"] == "file"]
    warnings = sorted(directory_timestamp_warnings.values(), key=lambda row: row["path"])
    return {"required": True, "verified": directory_metadata_plan is None,
            "schema_version": "dyec.exports.native_inventory.evidence.v1",
            "complete": directory_metadata_plan is None,
            "warnings": warnings,
            "directory_timestamp_warning_count": len(warnings),
            "directory_timestamps_match_inventory": not warnings and not planned_directories,
            "directory_timestamp_durable_preservation_required": bool(warnings),
            "directory_timestamp_durable_preservation_verified": None,
            **({"directory_metadata_reconciliation_planned": True,
                "directory_metadata_update_count": len(planned_directories),
                "strict_preservation_verified": False} if directory_metadata_plan is not None else {}),
            "s3_uri": manifest["destination_s3_uri"], "entry_count": len(expected),
            "source_entry_count": len(manifest["entries"]), "verified_s3_entry_count": len(expected),
            "root_metadata_dra_exported": mapped_root_representation is None,
            "root_metadata_restore_required": mapped_root_representation == "dra-prefix",
            "root_metadata_durable_preservation_required": mapped_root_representation == "dra-prefix",
            "root_metadata_durable_preservation_verified": None,
            "mapped_root": {
                "representation": mapped_root_representation or "s3-object",
                "stat": dict(next(row for row in manifest["entries"] if row["path"] == ".")),
                "source_metadata_verified": False,
                "s3_object_verified": mapped_root_representation is None,
                "metadata_dra_exported": mapped_root_representation is None,
                "metadata_restored": False,
                "metadata_restoration_required": mapped_root_representation == "dra-prefix",
                "durable_metadata_retention_verified": None,
                "metadata_evidence": "supplied_manifest_and_inspection_receipt",
            },
            "object_count": len(objects), "verified_regular_file_bytes": sum(row["size"] for row in files),
            "head_request_count": 2 * len(expected),
            "s3_verification_workers": S3_VERIFICATION_WORKERS,
            "symlink_get_request_count": sum(row["kind"] == "symlink" for row in manifest["entries"]),
            "symlink_count": sum(row["kind"] == "symlink" for row in manifest["entries"]),
            "report_object_count": len(reports), "task_report_prefix": report_path,
            "hardlink_path_count": sum(row["nlink"] > 1 for row in files),
            "hardlinks_flattened": True, "identical_posix_topology": False,
            "regular_file_content_hashes_verified": False, "acl_xattr_fidelity_verified": False,
            "export_history_exclusion": manifest.get("export_history_exclusion"),
            "export_history_object_count": len(history_objects), "journal_s3_copy_verified": False,
            "full_root_preservation_verified": False,
            "setuid_fidelity_verified": False, "setuid_entry_count": sum(bool(row["mode"] & stat.S_ISUID) for row in manifest["entries"]),
            "external_symlink_targets_verified": False, "native_workflow_terminal_verified": False,
            **({"metadata_snapshot_contract": "explicit_pre_post_directory_atime",
                "atomic_posix_snapshot_verified": False,
                "source_metadata_differences_recorded": snapshot_changes,
                "directory_atime_mapping": sorted(directory_atimes.values(), key=lambda row: row["path"]),
                "directory_atime_mapping_sha256": entries_digest(sorted(directory_atimes.values(), key=lambda row: row["path"])),
                "directory_atime_restore_snapshot": "post_export",
                "dual_snapshot_durable_preservation_required": True,
                "dual_snapshot_durable_preservation_verified": None}
               if pre_export_inventory is not None else {})}
