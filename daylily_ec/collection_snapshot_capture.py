"""Bounded exact-namespace metadata capture for typed collection preservation."""
from __future__ import annotations
import inspect
import json
import os
from daylily_ec import export_inventory as inventory
from daylily_ec.aws.ssm import run_shell
from daylily_ec.headnode_control import _remote_python_script

ROOT = "/fsx/analysis_results"
MAX_BYTES = inventory.MAX_MANIFEST_BYTES
MARKER = "__DYEC_COLLECTION_METADATA__="


def require_native_success(result):
    if result.response_code != 0 or result.status != "Success":
        raise RuntimeError(f"native metadata command failed: status={result.status}, response_code={result.response_code}, stderr={result.stderr}")


def capture_status_documents(root: str, entries: list[dict]) -> dict:
    """Read only actual canonical status members, never follow any path link."""
    rows = {row["path"]: row for row in entries}
    documents = {}
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    for path, row in rows.items():
        parts = path.split("/")
        if len(parts) != 4 or parts[-2:] != ["daylily-omics-analysis", "status.json"]:
            continue
        if row["kind"] != "file" or row["size"] > MAX_BYTES:
            raise RuntimeError("canonical execution status must be an actual bounded regular file")
        fd = os.open("/", flags)
        try:
            for component in root.strip("/").split("/") + parts[:-1]:
                child = os.open(component, flags, dir_fd=fd)
                os.close(fd)
                fd = child
            status_fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
            with os.fdopen(status_fd, "rb") as handle:
                content = handle.read(MAX_BYTES + 1)
            if len(content) != row["size"]:
                raise RuntimeError("canonical execution status changed during capture")
            documents[path] = json.loads(content)
        finally:
            os.close(fd)
    return documents


def build_capture_script(*, mount_name: str, remote_user: str) -> str:
    # Reuse the existing descriptor walker and its finite bounds/noatime/links
    # semantics. No history exclusion and no regular payload body hashing.
    functions = [inventory._safe_path, inventory.entries_digest, inventory.validate_source_mount,
                 inventory.read_source_mount, inventory._validate_history_directory,
                 inventory._validate_visit_directory, inventory.scan_entries, capture_status_documents]
    body = "import base64,gzip,hashlib,json,os,re,stat,subprocess,time\n"
    body += f"InventoryError=RuntimeError\nMAX_BYTES={MAX_BYTES}\nMAX_ENTRIES={inventory.MAX_ENTRIES}\nMAX_SCAN_SECONDS={inventory.MAX_SCAN_SECONDS}\n"
    body += f"HISTORY_DIR={inventory.HISTORY_DIR!r}\nHISTORY_SCHEMA={inventory.HISTORY_SCHEMA!r}\n"
    body += "\n".join(inspect.getsource(function) for function in functions)
    body += f"\nmount={{}}\nentries=scan_entries({ROOT!r},{mount_name!r},mount_record=mount,exclude_export_history=False)\n"
    body += f"documents=capture_status_documents({ROOT!r},entries)\n"
    body += "payload=json.dumps({'entries':entries,'mount':mount,'status_documents':documents},sort_keys=True,separators=(',',':')).encode()\n"
    body += f"if len(payload)>{MAX_BYTES}: raise RuntimeError('collection metadata manifest bound exceeded')\n"
    body += f"print({MARKER!r}+payload.decode())\n"
    return _remote_python_script(body, remote_user=remote_user)


def collect(*, instance_id: str, region: str, profile: str, mount_name: str,
            remote_user: str = "ubuntu") -> dict:
    # run_shell owns the existing lossless compressed/chunked transport.
    result = run_shell(instance_id, region, build_capture_script(mount_name=mount_name,
                       remote_user=remote_user), profile=profile,
                       as_user=remote_user, timeout=inventory.SOURCE_PROBE_TIMEOUT_SECONDS,
                       comment="DYEC declared analysis_results preservation metadata")
    require_native_success(result)
    markers = [line[len(MARKER):] for line in result.stdout.splitlines() if line.startswith(MARKER)]
    if len(markers) != 1 or len(markers[0].encode()) > MAX_BYTES:
        raise RuntimeError("complete bounded collection metadata payload missing/invalid")
    return json.loads(markers[0])
