"""Bounded, metadata-only inspection of pending analysis export changes."""

from __future__ import annotations

import json
import inspect
from datetime import datetime, timezone

from daylily_ec.export_attempts import EXCLUSION_POLICY, HISTORY_DIR, HISTORY_SCHEMA
from daylily_ec.export_inventory import _validate_history_directory, _validate_visit_directory
from daylily_ec.headnode_observability import _script
from daylily_ec.workflow.export_data import analysis_headnode_path, normalize_export_source_path

MARKER = "__DYEC_EXPORT_CHANGES_V1__="


def build_export_changes_script(source_path: str, *, since: str, max_entries: int) -> str:
    root = analysis_headnode_path(normalize_export_source_path(source_path)).rstrip("/")
    if len(root.split("/")) != 5:
        raise ValueError("changes requires one exact full analysis directory")
    stamp = datetime.fromisoformat(since.replace("Z", "+00:00"))
    if stamp.tzinfo is None or stamp > datetime.now(timezone.utc):
        raise ValueError("since must be a timezone-aware past export start time")
    if isinstance(max_entries, bool) or not 1 <= max_entries <= 100000:
        raise ValueError("max_entries must be between 1 and 100000")
    parameters = repr({"root": root, "since_ns": int(stamp.timestamp() * 1e9), "max_entries": max_entries})
    controls = (f"HISTORY_DIR = {HISTORY_DIR!r}\nHISTORY_SCHEMA = {HISTORY_SCHEMA!r}\n"
                f"EXCLUSION_POLICY = {EXCLUSION_POLICY!r}\nInventoryError = RuntimeError\n"
                + inspect.getsource(_validate_history_directory) + "\n"
                + inspect.getsource(_validate_visit_directory) + "\n")
    return _script("P = " + parameters + "\n" + controls + r'''
import datetime, json, os, re, stat, subprocess, time
from pathlib import Path
root = Path(P['root'])
if root.is_symlink() or not root.is_dir() or root.resolve() != root:
    raise SystemExit('Exact analysis source is missing or traverses a symlink')
if not (root / 'daylily-omics-analysis').is_dir():
    raise SystemExit('Analysis source has no DayOA capsule')
control_exclusion = None
if os.path.lexists(root / HISTORY_DIR):
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _validate_history_directory(fd)
        _validate_visit_directory(fd)
    finally:
        os.close(fd)
    control_exclusion = EXCLUSION_POLICY
started = time.monotonic()
count = 0
files = 0
changed = 0
examples = []
pending = []
directories = []
def mark(path, reason):
    global changed
    changed += 1
    if len(examples) < 20:
        examples.append({'path': str(path.relative_to(root)), 'reason': reason})
def inspect_files():
    global files
    if not pending:
        return
    result = subprocess.run(['sudo', '-n', 'lfs', 'hsm_state', *[str(p) for p in pending]], capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise RuntimeError('Lustre export-state inspection failed: ' + result.stderr[-1000:])
    lines = result.stdout.splitlines()
    if len(lines) != len(pending):
        raise RuntimeError('Incomplete Lustre export-state response')
    for path, line in zip(pending, lines):
        if not line.startswith(str(path) + ':') or not re.search(r'\(0x[0-9a-fA-F]+\)', line):
            raise RuntimeError('Lustre export-state path or format mismatch')
        states = set(re.findall(r'[a-z_]+', line.rsplit(')', 1)[-1].lower()))
        if 'lost' in states:
            raise RuntimeError('Lustre reports lost archive data')
        if 'archived' not in states or 'dirty' in states:
            mark(path, 'not_exported' if 'archived' not in states else 'modified')
        files += 1
    pending.clear()
stack = [root]
while stack:
    directory = stack.pop()
    before = directory.lstat()
    if not stat.S_ISDIR(before.st_mode) or directory.resolve() != directory:
        raise RuntimeError('Analysis directory changed or traverses a symlink')
    directories.append((directory, before.st_mtime_ns, before.st_ctime_ns))
    with os.scandir(directory) as entries:
        for entry in entries:
            count += 1
            if count > P['max_entries'] or time.monotonic() - started > 240:
                raise RuntimeError('Analysis export inspection limit exceeded; no negative result is available')
            path = Path(entry.path)
            relative = str(path.relative_to(root))
            if control_exclusion is not None and relative in (HISTORY_DIR, '.dayoa_agent/visits'):
                continue
            if any(c in str(path) for c in '\r\n\x00'):
                raise RuntimeError('Analysis contains an unsupported path')
            info = entry.stat(follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                if info.st_dev != before.st_dev:
                    raise RuntimeError('Nested filesystem in analysis source')
                stack.append(path)
                if max(info.st_mtime_ns, info.st_ctime_ns) >= P['since_ns']:
                    mark(path, 'directory_metadata_changed_since_export_started')
            elif stat.S_ISREG(info.st_mode):
                pending.append(path)
                if len(pending) >= 64:
                    inspect_files()
            elif stat.S_ISLNK(info.st_mode):
                if max(info.st_mtime_ns, info.st_ctime_ns) >= P['since_ns']:
                    mark(path, 'symlink_changed_since_export_started')
            else:
                raise RuntimeError('Unsupported special file in analysis source')
inspect_files()
for directory, mtime, ctime in directories:
    current = directory.stat()
    if (current.st_mtime_ns, current.st_ctime_ns) != (mtime, ctime):
        raise RuntimeError('Analysis changed during inspection; check again')
print('__DYEC_EXPORT_CHANGES_V1__=' + json.dumps({
    'schema_version': 'dyec.exports.changes.scan.v1', 'ok': True,
    'read_only': True, 'mutation_attempted': False, 'complete': True,
    'headnode_path': str(root) + '/', 'observed_at': datetime.datetime.now(datetime.timezone.utc).isoformat(),
    'scanned_entries': count, 'file_count': files, 'changed_count': changed,
    'has_new_results': changed > 0, 'examples': examples,
    'export_history_exclusion': control_exclusion,
    'full_root_preservation_verified': False,
    'method': 'lustre_archive_state_and_metadata_since_export_start'
}))
''')


def parse_export_changes_output(output: str) -> dict:
    matches = [line[len(MARKER):] for line in output.splitlines() if line.startswith(MARKER)]
    if len(matches) != 1:
        raise ValueError("Export change inspection receipt is missing or ambiguous")
    payload = json.loads(matches[0])
    if (payload.get("schema_version") != "dyec.exports.changes.scan.v1"
            or payload.get("complete") is not True
            or type(payload.get("has_new_results")) is not bool):
        raise ValueError("Incomplete export change inspection receipt")
    return payload
