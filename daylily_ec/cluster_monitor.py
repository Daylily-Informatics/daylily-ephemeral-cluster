"""Read-only, stacked multi-cluster monitoring primitives."""

from __future__ import annotations

import json
import re
import sys
from collections import Counter
from collections.abc import Iterable
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Lock, Thread
from typing import Any, Callable

MONITOR_TYPES = frozenset({"cluster", "headnode", "controller", "jobs", "au"})
ACTIVITIES = frozenset({"active", "inactive", "all"})
OUTPUT_MODES = frozenset({"ascii", "ansi", "table", "json", "fancy", "html-server"})
FRAME_SCHEMA = "dyec.cluster.monitor.v1"
AU_MARKER = "__DYEC_AU_INVENTORY_V1__="
JOBS_MARKER = "__DYEC_CLUSTER_MONITOR_JOBS_V1__="
HTML_SERVER_HOST = "127.0.0.1"
_DURATION_RE = re.compile(r"^([1-9][0-9]*)([smh])$")
SQUEUE_PIPE_FORMAT = "%i|%P|%C|%t|%N|%c|%T|%m|%M|%D|%j"


class ClusterMonitorError(ValueError):
    """Raised when a monitor request or typed monitor receipt is invalid."""


def parse_frequency(value: str) -> float:
    match = _DURATION_RE.fullmatch(str(value or "").strip())
    if match is None:
        raise ClusterMonitorError("--frequency must be a positive duration such as 510s, 5m, or 1h")
    amount = int(match.group(1))
    return float(amount * {"s": 1, "m": 60, "h": 3600}[match.group(2)])


def parse_datetime(value: str, *, field: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ClusterMonitorError(f"{field} must be a timezone-aware ISO-8601 datetime") from exc
    if parsed.tzinfo is None:
        raise ClusterMonitorError(f"{field} must be timezone-aware")
    return parsed.astimezone(timezone.utc)


def resolve_window(
    start: str | None, end: str | None, *, now: datetime | None = None
) -> tuple[datetime, datetime]:
    observed_now = now or datetime.now(timezone.utc)
    resolved_end = parse_datetime(end, field="--end-datetime") if end else observed_now
    resolved_start = (
        parse_datetime(start, field="--start-datetime")
        if start
        else resolved_end - timedelta(hours=24)
    )
    if resolved_start > resolved_end:
        raise ClusterMonitorError("--start-datetime must not be after --end-datetime")
    return resolved_start, resolved_end


def overlaps_window(
    started_at: str | None,
    completed_at: str | None,
    *,
    start: datetime,
    end: datetime,
    now: datetime | None = None,
) -> bool:
    if not started_at:
        return False
    try:
        interval_start = parse_datetime(started_at, field="receipt started_at")
        interval_end = (
            parse_datetime(completed_at, field="receipt completed_at")
            if completed_at
            else (now or datetime.now(timezone.utc))
        )
    except ClusterMonitorError:
        return False
    return interval_start <= end and interval_end >= start


def validate_request(
    *,
    monitor_type: str,
    activity: str,
    start: str | None,
    end: str | None,
    output_mode: str,
    output_target: str,
    json_mode: bool,
    server_port: int | None,
) -> str:
    if monitor_type not in MONITOR_TYPES:
        raise ClusterMonitorError(
            f"--monitor-type must be one of: {', '.join(sorted(MONITOR_TYPES))}"
        )
    if activity not in ACTIVITIES:
        raise ClusterMonitorError("--activity must be active, inactive, or all")
    if monitor_type in {"cluster", "headnode"} and (activity != "active" or start or end):
        raise ClusterMonitorError(
            "--activity and datetime filters are valid only for controller, jobs, and au monitoring"
        )
    if output_mode not in OUTPUT_MODES:
        raise ClusterMonitorError(
            f"--output-mode must be one of: {', '.join(sorted(OUTPUT_MODES))}"
        )
    if json_mode and output_mode not in {"ascii", "json"}:
        raise ClusterMonitorError("--json can only be combined with --output-mode json")
    resolved_output_mode = "json" if json_mode else output_mode
    if server_port is not None and resolved_output_mode != "html-server":
        raise ClusterMonitorError("--server-port is valid only with --output-mode html-server")
    if resolved_output_mode == "html-server":
        if output_target != "STDOUT":
            raise ClusterMonitorError("--output-mode html-server requires --output STDOUT")
        if server_port is None:
            raise ClusterMonitorError("--output-mode html-server requires an explicit --server-port")
        if isinstance(server_port, bool) or not isinstance(server_port, int) or not 1024 <= server_port <= 65535:
            raise ClusterMonitorError("--server-port must be a non-root port from 1024 through 65535")
    if resolved_output_mode in {"ansi", "fancy"} and (
        output_target != "STDOUT" or not sys.stdout.isatty()
    ):
        raise ClusterMonitorError(
            f"--output-mode {resolved_output_mode} requires interactive STDOUT"
        )
    return resolved_output_mode


def _safe_dt(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return parse_datetime(value, field="remote timestamp").isoformat().replace("+00:00", "Z")
    except ClusterMonitorError:
        return None


def build_au_inventory_script(
    *,
    active_roots: Iterable[str],
    activity: str,
    start: datetime,
    end: datetime,
) -> str:
    """Build one complete remote collector for source-manifest AU inventory."""
    roots = sorted(
        {str(root) for root in active_roots if str(root).startswith("/fsx/analysis_results/")}
    )
    return f"""set -euo pipefail
python3 - <<'PY'
import csv, datetime, json, os
from pathlib import Path

MARKER={AU_MARKER!r}
ROOT=Path('/fsx/analysis_results')
ACTIVE_ROOTS=set({roots!r})
ACTIVITY={activity!r}
START={start.isoformat().replace('+00:00','Z')!r}
END={end.isoformat().replace('+00:00','Z')!r}

def parse_time(value):
    if not isinstance(value, str): return None
    try: return datetime.datetime.fromisoformat(value.replace('Z','+00:00')).astimezone(datetime.timezone.utc)
    except ValueError: return None

window_start=parse_time(START); window_end=parse_time(END); now=datetime.datetime.now(datetime.timezone.utc)
def overlaps(started, completed):
    first=parse_time(started)
    last=parse_time(completed) if completed else now
    return first is not None and first <= window_end and last >= window_start

def read_rows(path):
    with path.open(newline='', encoding='utf-8-sig') as handle:
        return list(csv.DictReader(handle, delimiter='\\t'))

errors=[]; scanned=0; rows=[]
if ROOT.is_dir() and not ROOT.is_symlink():
    for owner in sorted(ROOT.iterdir(), key=lambda p:p.name):
        if not owner.is_dir() or owner.is_symlink(): continue
        for analysis in sorted(owner.iterdir(), key=lambda p:p.name):
            if not analysis.is_dir() or analysis.is_symlink(): continue
            scanned += 1
            repo=analysis/'daylily-omics-analysis'; config=repo/'config'
            if not repo.is_dir() or not config.is_dir(): continue
            root=str(analysis); active=root in ACTIVE_ROOTS
            if ACTIVITY == 'active' and not active: continue
            if ACTIVITY == 'inactive' and active: continue
            status=repo/'status.json'; started=completed=controller_state=None
            if status.is_file():
                try:
                    payload=json.loads(status.read_text(encoding='utf-8'))
                    attempts=payload.get('attempts')
                    attempt=attempts[-1] if isinstance(attempts,list) and attempts else {{}}
                    controller=attempt.get('controller') if isinstance(attempt,dict) else {{}}
                    started=attempt.get('started_at') if isinstance(attempt,dict) else None
                    completed=attempt.get('completed_at') if isinstance(attempt,dict) else None
                    controller_state=controller.get('state') if isinstance(controller,dict) else None
                except (OSError, ValueError, json.JSONDecodeError): errors.append({{'analysis_root':root,'error':'invalid_status_receipt'}})
            if not overlaps(started, completed): continue
            try:
                units=read_rows(config/'analysis_units.tsv')
                inputs=read_rows(config/'analysis_unit_inputs.tsv')
                sequencing=read_rows(config/'sequencing_inputs.tsv')
            except (OSError, UnicodeError, csv.Error):
                errors.append({{'analysis_root':root,'error':'missing_or_invalid_manifest'}}); continue
            library_by_input={{str(r.get('SEQUENCING_INPUT_UID') or ''):str(r.get('LIBRARY_ID') or '') for r in sequencing}}
            libraries_by_au={{}}
            for record in inputs:
                au=str(record.get('ANALYSIS_UNIT_UID') or '')
                lib=library_by_input.get(str(record.get('SEQUENCING_INPUT_UID') or ''),'')
                if au and lib: libraries_by_au.setdefault(au,set()).add(lib)
            for unit in units:
                au=str(unit.get('ANALYSIS_UNIT_UID') or ''); sample=str(unit.get('SAMPLEID') or '')
                if not au or not sample:
                    errors.append({{'analysis_root':root,'error':'invalid_analysis_unit_identity'}}); continue
                rows.append({{'analysis_root':root,'analysis_unit_uid':au,'sample':sample,'libraries':sorted(libraries_by_au.get(au,set())),'active':active,'controller_state':controller_state,'started_at':started,'completed_at':completed}})
payload={{'schema_version':'dyec.headnode.au_inventory.v1','ok':True,'observed_at':now.isoformat().replace('+00:00','Z'),'activity':ACTIVITY,'window':{{'start':START,'end':END}},'analysis_count_scanned':scanned,'rows':rows,'errors':errors}}
print(MARKER+json.dumps(payload,sort_keys=True,separators=(',',':')))
PY
"""


def parse_au_inventory(stdout: str) -> dict[str, Any]:
    matches = [
        line[len(AU_MARKER) :] for line in str(stdout).splitlines() if line.startswith(AU_MARKER)
    ]
    if len(matches) != 1:
        raise ClusterMonitorError("AU inventory must contain exactly one typed receipt")
    try:
        payload = json.loads(matches[0])
    except json.JSONDecodeError as exc:
        raise ClusterMonitorError("AU inventory receipt is malformed JSON") from exc
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version") != "dyec.headnode.au_inventory.v1"
    ):
        raise ClusterMonitorError("AU inventory receipt schema is invalid")
    if not isinstance(payload.get("rows"), list) or not isinstance(payload.get("errors"), list):
        raise ClusterMonitorError("AU inventory receipt rows are invalid")
    for row in payload["rows"]:
        if not isinstance(row, dict) or not all(
            isinstance(row.get(key), str) and row[key]
            for key in ("analysis_root", "analysis_unit_uid", "sample")
        ):
            raise ClusterMonitorError("AU inventory row lacks source-derived identity")
        if not isinstance(row.get("libraries"), list) or not all(
            isinstance(item, str) and item for item in row["libraries"]
        ):
            raise ClusterMonitorError("AU inventory row has invalid libraries")
    return payload


def build_jobs_inventory_script(
    *,
    activity: str,
    start: datetime,
    end: datetime,
) -> str:
    """Build a complete active-plus-accounting Slurm observation receipt."""
    return f"""set -euo pipefail
python3 - <<'PY'
import datetime, json, subprocess
MARKER={JOBS_MARKER!r}; ACTIVITY={activity!r}; START={start.isoformat().replace('+00:00','Z')!r}; END={end.isoformat().replace('+00:00','Z')!r}
def run(argv):
    try:
        result=subprocess.run(argv,capture_output=True,text=True,timeout=30,check=False)
        return result.stdout.splitlines(), result.returncode
    except (OSError, subprocess.SubprocessError): return [],127
queue,queue_rc=run(['squeue','--noheader','--format={SQUEUE_PIPE_FORMAT}'])
nodes,nodes_rc=run(['sinfo','--noheader','--format=%N|%T|%C'])
if ACTIVITY == 'active': accounting,acct_rc=[],0
else: accounting,acct_rc=run(['sacct','--noheader','--parsable2','--allocations','--starttime',START,'--endtime',END,'--format=JobIDRaw,State,Start,End,JobName,Partition,AllocCPUS,Nodelist'])
active=[]
for line in queue:
    parts=line.split('|',10)
    if len(parts)==11 and parts[0]: active.append({{'job_id':parts[0],'partition':parts[1],'cpus':parts[2],'state':parts[3],'nodes':parts[4],'cpus_per_task':parts[5],'state_long':parts[6],'memory':parts[7],'elapsed':parts[8],'node_count':parts[9],'name':parts[10]}})
inactive=[]
for line in accounting:
    parts=line.split('|',7)
    if len(parts)==8 and parts[0] and parts[2] and parts[3]: inactive.append({{'job_id':parts[0],'state':parts[1],'started_at':parts[2],'completed_at':parts[3],'name':parts[4],'partition':parts[5],'cpus':parts[6],'nodes':parts[7]}})
if ACTIVITY=='active': selected=list(active)
elif ACTIVITY=='inactive': selected=list(inactive)
else: selected=list(active)+[row for row in inactive if row['job_id'] not in {{item['job_id'] for item in active}}]
jobs=selected
active_jobs=list(active)
node_rows=[{{'name':line.split('|',2)[0],'state':line.split('|',2)[1],'cpu':line.split('|',2)[2]}} for line in nodes if len(line.split('|',2))==3]
payload={{'schema_version':'dyec.cluster.monitor.jobs.v1','ok':queue_rc==0 and nodes_rc==0,'observed_at':datetime.datetime.now(datetime.timezone.utc).isoformat().replace('+00:00','Z'),'activity':ACTIVITY,'window':{{'start':START,'end':END}},'jobs':jobs,'active_jobs':active_jobs,'nodes':node_rows,'accounting_available':acct_rc==0,'errors':[] if queue_rc==0 and nodes_rc==0 else ['scheduler_command_unavailable']}}
print(MARKER+json.dumps(payload,sort_keys=True,separators=(',',':')))
PY
"""


def parse_jobs_inventory(stdout: str) -> dict[str, Any]:
    matches = [
        line[len(JOBS_MARKER) :]
        for line in str(stdout).splitlines()
        if line.startswith(JOBS_MARKER)
    ]
    if len(matches) != 1:
        raise ClusterMonitorError("jobs inventory must contain exactly one typed receipt")
    try:
        payload = json.loads(matches[0])
    except json.JSONDecodeError as exc:
        raise ClusterMonitorError("jobs inventory receipt is malformed JSON") from exc
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version") != "dyec.cluster.monitor.jobs.v1"
    ):
        raise ClusterMonitorError("jobs inventory receipt schema is invalid")
    if not isinstance(payload.get("jobs"), list):
        raise ClusterMonitorError("jobs inventory receipt jobs are invalid")
    if not isinstance(payload.get("active_jobs"), list) or not isinstance(
        payload.get("nodes"), list
    ):
        raise ClusterMonitorError("jobs inventory receipt detail lists are invalid")
    return payload


def summarize_states(items: Iterable[dict[str, Any]], key: str = "state") -> dict[str, int]:
    return dict(sorted(Counter(str(item.get(key) or "UNKNOWN") for item in items).items()))


def _humanize_key(value: Any) -> str:
    """Return a stable operator-facing label for a typed receipt key."""

    words = str(value).replace("_", " ").replace("-", " ").split()
    abbreviations = {"AU", "AWS", "CPU", "FSX", "ID", "S3"}
    return " ".join(
        word.upper() if word.upper() in abbreviations else word.capitalize()
        for word in words
    )


def _human_scalar(value: Any) -> str:
    if value is True:
        return "yes"
    if value is False:
        return "no"
    if value is None:
        return "none"
    return str(value)


def _human_inline(value: Any) -> str:
    """Format a typed value compactly without emitting JSON syntax."""

    if isinstance(value, dict):
        if not value:
            return "none"
        return ", ".join(
            f"{str(key).replace('_', ' ')}={_human_inline(item)}"
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        )
    if isinstance(value, (list, tuple, set)):
        if not value:
            return "none"
        return ", ".join(_human_inline(item) for item in value)
    return _human_scalar(value)


def _human_detail_lines(value: Any, *, indent: int) -> list[str]:
    """Render a nested typed value as readable indented text."""

    prefix = " " * indent
    if isinstance(value, dict):
        if not value:
            return [prefix + "none"]
        lines: list[str] = []
        for key, item in sorted(value.items(), key=lambda pair: str(pair[0])):
            label = _humanize_key(key)
            if isinstance(item, dict):
                if item:
                    lines.append(f"{prefix}{label}:")
                    lines.extend(_human_detail_lines(item, indent=indent + 2))
                else:
                    lines.append(f"{prefix}{label}: none")
            elif isinstance(item, (list, tuple, set)) and any(
                isinstance(entry, (dict, list, tuple, set)) for entry in item
            ):
                if not item:
                    lines.append(f"{prefix}{label}: none")
                else:
                    lines.append(f"{prefix}{label}:")
                    lines.extend(_human_detail_lines(item, indent=indent + 2))
            else:
                lines.append(f"{prefix}{label}: {_human_inline(item)}")
        return lines
    if isinstance(value, (list, tuple, set)):
        if not value:
            return [prefix + "none"]
        lines = []
        for item in value:
            if isinstance(item, (dict, list, tuple, set)):
                lines.append(prefix + "-")
                lines.extend(_human_detail_lines(item, indent=indent + 2))
            else:
                lines.append(f"{prefix}- {_human_scalar(item)}")
        return lines
    return [prefix + _human_scalar(value)]


def _entry_summary(entry: dict[str, Any]) -> str:
    if entry.get("status") != "OK":
        return f"Error={entry.get('error', 'unknown monitoring failure')}"
    payload = entry.get("payload") or {}
    summary = payload.get("summary", payload) if isinstance(payload, dict) else payload
    if isinstance(summary, dict):
        if not summary:
            return "No summary fields"
        return "; ".join(
            f"{_humanize_key(key)}={_human_inline(value)}"
            for key, value in sorted(summary.items(), key=lambda pair: str(pair[0]))
        )
    return _human_inline(summary)


def _truncate(value: str, *, limit: int) -> str:
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 3)] + "..."


def _render_detail_frame(
    frame: dict[str, Any],
    *,
    detail_level: str,
    title_renderer: Callable[[str, str], str],
) -> str:
    lines = [f"DYEC cluster monitor | {frame['monitor_type']} | {frame['observed_at']}"]
    lines.append("=" * 78)
    for entry in frame["clusters"]:
        name = entry["cluster"]
        status = entry.get("status", "OK")
        title = f"[{status}] {name}"
        lines.append(title_renderer(status, title))
        payload = entry.get("payload") or {}
        if status != "OK":
            lines.append(f"  error: {entry.get('error','unknown monitoring failure')}")
            continue
        summary = payload.get("summary", payload) if isinstance(payload, dict) else payload
        if detail_level == "summary":
            lines.extend(_human_detail_lines(summary, indent=2))
        else:
            lines.append("  Summary:")
            lines.extend(_human_detail_lines(summary, indent=4))
            if isinstance(payload, dict):
                detail = {key: value for key, value in payload.items() if key != "summary"}
                if detail:
                    lines.append("  Details:")
                    lines.extend(_human_detail_lines(detail, indent=4))
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def render_ascii_frame(frame: dict[str, Any], *, detail_level: str) -> str:
    """Render a plain, stable text frame with no terminal escape sequences."""

    return _render_detail_frame(
        frame,
        detail_level=detail_level,
        title_renderer=lambda _status, title: title,
    )


def _ansi(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m"


def _status_color(status: str) -> str:
    return "1;32" if status == "OK" else "1;31"


def render_ansi_frame(frame: dict[str, Any], *, detail_level: str) -> str:
    """Render the detailed frame with real ANSI status colors."""

    return _render_detail_frame(
        frame,
        detail_level=detail_level,
        title_renderer=lambda status, title: _ansi(_status_color(status), title),
    )


def _render_table(headers: tuple[str, ...], rows: Iterable[tuple[str, ...]]) -> str:
    normalized_rows = [tuple(str(value) for value in row) for row in rows]
    widths = [len(header) for header in headers]
    for row in normalized_rows:
        for index, value in enumerate(row):
            widths[index] = max(widths[index], len(value))

    def border() -> str:
        return "+" + "+".join("-" * (width + 2) for width in widths) + "+"

    def row(values: tuple[str, ...]) -> str:
        return "|" + "|".join(
            f" {value.ljust(widths[index])} " for index, value in enumerate(values)
        ) + "|"

    lines = [border(), row(headers), border()]
    lines.extend(row(item) for item in normalized_rows)
    lines.append(border())
    return "\n".join(lines) + "\n"


def _render_sq_jobs_table(frame: dict[str, Any]) -> str | None:
    """Render complete active jobs in the exact field order used by ``sq``."""

    if frame.get("activity") != "active":
        return None

    errors: list[str] = []
    job_rows: list[tuple[str, ...]] = []
    for entry in frame["clusters"]:
        cluster = str(entry.get("cluster", "UNKNOWN"))
        status = str(entry.get("status", "UNKNOWN"))
        if status != "OK":
            errors.append(f"[{status}] {cluster}: {_entry_summary(entry)}")
            continue
        payload = entry.get("payload") or {}
        sq_rows = payload.get("jobs") if isinstance(payload, dict) else None
        if not isinstance(sq_rows, list):
            return None
        for job in sq_rows:
            if not isinstance(job, dict):
                return None
            job_rows.append(
                (
                    cluster,
                    str(job.get("job_id", "")),
                    str(job.get("partition", "")),
                    str(job.get("cpus", "")),
                    str(job.get("state", "")),
                    str(job.get("nodes", "")),
                    str(job.get("cpus_per_task", "")),
                    str(job.get("state_long", "")),
                    str(job.get("memory", "")),
                    str(job.get("elapsed", "")),
                    str(job.get("node_count", "")),
                    str(job.get("name", "")),
                )
            )
    heading = f"DYEC cluster monitor | {frame['monitor_type']} | {frame['observed_at']}\n"
    error_text = "".join(f"{message}\n" for message in errors)
    return heading + error_text + _render_table(
        (
            "CLUSTER",
            "JOBID",
            "PARTITION",
            "CPUS",
            "ST",
            "NODELIST",
            "MIN_CPUS",
            "STATE",
            "MIN_MEMORY",
            "TIME",
            "NODES",
            "NAME",
        ),
        job_rows,
    )


def render_table_frame(frame: dict[str, Any], *, detail_level: str) -> str:
    """Render one compact, plain-text row for each selected cluster."""

    if frame.get("monitor_type") == "jobs" and detail_level == "high":
        sq_table = _render_sq_jobs_table(frame)
        if sq_table is not None:
            return sq_table
    rows = []
    for entry in frame["clusters"]:
        summary = _entry_summary(entry)
        if detail_level == "high":
            summary = _truncate(summary, limit=120)
        else:
            summary = _truncate(summary, limit=72)
        rows.append(
            (
                str(entry.get("cluster", "UNKNOWN")),
                str(entry.get("status", "UNKNOWN")),
                summary,
            )
        )
    heading = f"DYEC cluster monitor | {frame['monitor_type']} | {frame['observed_at']}\n"
    return heading + _render_table(("CLUSTER", "STATUS", "SUMMARY"), rows)


def render_fancy_frame(frame: dict[str, Any], *, detail_level: str) -> str:
    """Render an ANSI-colored ASCII dashboard suitable for an interactive terminal."""

    width = 78
    interior = width - 4
    title = f"DYEC {frame['monitor_type']} monitor | {frame['observed_at']}"
    lines = ["+" + "-" * (width - 2) + "+"]
    lines.append("| " + _ansi("1;36", _truncate(title, limit=interior).ljust(interior)) + " |")
    lines.append("+" + "-" * (width - 2) + "+")
    for entry in frame["clusters"]:
        name = str(entry.get("cluster", "UNKNOWN"))
        status = str(entry.get("status", "UNKNOWN"))
        summary = _truncate(_entry_summary(entry), limit=interior)
        label = f"{status}: {name}"
        lines.append("| " + _ansi(_status_color(status), _truncate(label, limit=interior).ljust(interior)) + " |")
        lines.append("| " + summary.ljust(interior) + " |")
        if detail_level == "high" and status == "OK":
            payload = entry.get("payload") or {}
            detail_payload = (
                {key: value for key, value in payload.items() if key != "summary"}
                if isinstance(payload, dict)
                else payload
            )
            detail = _truncate(_human_inline(detail_payload), limit=interior)
            lines.append("| " + detail.ljust(interior) + " |")
        lines.append("+" + "-" * (width - 2) + "+")
    return "\n".join(lines) + "\n"


def render_frame(
    frame: dict[str, Any], *, detail_level: str, output_mode: str = "ascii"
) -> str:
    """Render a typed monitor frame in one requested local presentation mode."""

    if (
        output_mode in {"ascii", "ansi", "table", "fancy"}
        and frame.get("monitor_type") == "jobs"
        and detail_level == "high"
    ):
        sq_table = _render_sq_jobs_table(frame)
        if sq_table is not None:
            return sq_table
    if output_mode == "ascii":
        return render_ascii_frame(frame, detail_level=detail_level)
    if output_mode == "ansi":
        return render_ansi_frame(frame, detail_level=detail_level)
    if output_mode == "table":
        return render_table_frame(frame, detail_level=detail_level)
    if output_mode == "json":
        return json.dumps(frame, indent=2, sort_keys=True, default=str) + "\n"
    if output_mode == "fancy":
        return render_fancy_frame(frame, detail_level=detail_level)
    raise ClusterMonitorError(f"unsupported local render mode: {output_mode}")


class MonitorHtmlFrameStore:
    """Thread-safe, in-memory source for the localhost monitor dashboard."""

    def __init__(self, frame: dict[str, Any]) -> None:
        self._lock = Lock()
        self._frame = deepcopy(frame)

    def replace(self, frame: dict[str, Any]) -> None:
        with self._lock:
            self._frame = deepcopy(frame)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return deepcopy(self._frame)


def render_monitor_html_page() -> str:
    """Return a self-contained page that polls the local typed-frame endpoint."""

    return """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DYEC Cluster Monitor</title>
<style>
:root { color-scheme: dark; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
body { background: #111827; color: #e5e7eb; margin: 0; padding: 1.25rem; }
header { display: flex; justify-content: space-between; gap: 1rem; flex-wrap: wrap; }
h1 { font-size: 1.2rem; margin: 0; } #state { color: #9ca3af; }
#cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(22rem, 1fr)); gap: 1rem; margin: 1rem 0; }
.card { background: #1f2937; border: 1px solid #4b5563; border-radius: .45rem; padding: 1rem; }
.ok { border-color: #22c55e; } .error { border-color: #ef4444; }
.status { font-weight: 700; } .ok .status { color: #4ade80; } .error .status { color: #f87171; }
.summary { display: grid; grid-template-columns: max-content 1fr; gap: .45rem .8rem; margin: 1rem 0 0; }
.summary dt { color: #9ca3af; } .summary dd { margin: 0; overflow-wrap: anywhere; }
pre { overflow: auto; background: #030712; border: 1px solid #374151; border-radius: .45rem; padding: 1rem; }
#jobs-table-panel { margin: 1rem 0; }
.job-table-wrap { overflow: auto; max-height: 70vh; background: #030712; border: 1px solid #374151; border-radius: .45rem; }
table { border-collapse: collapse; min-width: 100%; white-space: nowrap; }
th, td { border-bottom: 1px solid #374151; padding: .55rem .7rem; text-align: left; }
th { background: #1f2937; color: #9ca3af; position: sticky; top: 0; }
tr:last-child td { border-bottom: 0; }
.job-table-meta { color: #9ca3af; margin: .4rem 0 .7rem; }
</style>
</head>
<body>
<header><h1>DYEC Cluster Monitor</h1><div id="state">Waiting for monitor data...</div></header>
<main id="cards"></main>
<section id="jobs-table-panel" hidden></section>
<details><summary>Typed monitor frame</summary><pre id="raw"></pre></details>
<script>
const element = (tag, className, text) => {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
};
const humanizeKey = key => String(key).replaceAll('_', ' ').replaceAll('-', ' ').replace(/\\b\\w/g, letter => letter.toUpperCase());
function compact(value) {
  if (value === true) return 'yes';
  if (value === false) return 'no';
  if (value === null || value === undefined) return 'none';
  if (Array.isArray(value)) return value.length ? value.map(compact).join(', ') : 'none';
  if (typeof value === 'object') {
    const entries = Object.entries(value);
    return entries.length ? entries.map(([key, item]) => `${String(key).replaceAll('_', ' ')}=${compact(item)}`).join(', ') : 'none';
  }
  return String(value);
}
function appendSummary(card, value) {
  const summary = element('dl', 'summary');
  if (value && typeof value === 'object' && !Array.isArray(value)) {
    for (const [key, item] of Object.entries(value)) {
      summary.append(element('dt', '', humanizeKey(key)));
      summary.append(element('dd', '', compact(item)));
    }
  } else {
    summary.append(element('dt', '', 'Summary'));
    summary.append(element('dd', '', compact(value)));
  }
  card.append(summary);
}
const SQ_COLUMNS = [
  ['CLUSTER', null], ['JOBID', 'job_id'], ['PARTITION', 'partition'],
  ['CPUS', 'cpus'], ['ST', 'state'], ['NODELIST', 'nodes'],
  ['MIN_CPUS', 'cpus_per_task'], ['STATE', 'state_long'],
  ['MIN_MEMORY', 'memory'], ['TIME', 'elapsed'], ['NODES', 'node_count'],
  ['NAME', 'name'],
];
function appendJobsTable(frame) {
  const panel = document.getElementById('jobs-table-panel');
  panel.replaceChildren();
  panel.hidden = true;
  if (frame.monitor_type !== 'jobs' || frame.activity !== 'active') return;
  const rows = [];
  for (const cluster of frame.clusters || []) {
    if (cluster.status !== 'OK') continue;
    const jobs = (cluster.payload || {}).jobs;
    if (!Array.isArray(jobs)) continue;
    for (const job of jobs) rows.push([cluster.cluster || 'UNKNOWN', job || {}]);
  }
  const heading = element('h2', '', 'Full active sq table');
  const meta = element('p', 'job-table-meta', `${rows.length} row${rows.length === 1 ? '' : 's'}; complete active result, scroll to inspect every row.`);
  const wrap = element('div', 'job-table-wrap');
  const table = element('table', '');
  const thead = element('thead', '');
  const header = element('tr', '');
  for (const [label] of SQ_COLUMNS) header.append(element('th', '', label));
  thead.append(header);
  const tbody = element('tbody', '');
  for (const [cluster, job] of rows) {
    const row = element('tr', '');
    for (const [, key] of SQ_COLUMNS) row.append(element('td', '', key === null ? cluster : String(job[key] ?? '')));
    tbody.append(row);
  }
  table.append(thead, tbody);
  wrap.append(table);
  panel.append(heading, meta, wrap);
  panel.hidden = false;
}
function render(frame) {
  document.getElementById('state').textContent = `Updated ${frame.observed_at || 'unknown'} | ${frame.ok ? 'OK' : 'ERROR'}`;
  const cards = document.getElementById('cards');
  cards.replaceChildren();
  for (const cluster of frame.clusters || []) {
    const isOk = cluster.status === 'OK';
    const card = element('section', `card ${isOk ? 'ok' : 'error'}`);
    card.append(element('div', 'status', `${cluster.status || 'UNKNOWN'} | ${cluster.cluster || 'UNKNOWN'}`));
    const value = isOk ? ((cluster.payload || {}).summary || cluster.payload || {}) : {error: cluster.error || 'unknown monitoring failure'};
    appendSummary(card, value);
    cards.append(card);
  }
  appendJobsTable(frame);
  document.getElementById('raw').textContent = JSON.stringify(frame, null, 2);
}
async function refresh() {
  try {
    const response = await fetch('/api/frame', {cache: 'no-store'});
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    render(await response.json());
  } catch (error) {
    document.getElementById('state').textContent = `Dashboard request failed: ${error.message}`;
  }
}
refresh();
setInterval(refresh, 2000);
</script>
</body>
</html>
"""


def create_monitor_html_server(
    *, frame_store: MonitorHtmlFrameStore, port: int
) -> ThreadingHTTPServer:
    """Create a loopback-only monitor server without starting its request loop."""

    class MonitorHtmlHandler(BaseHTTPRequestHandler):
        def _send(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'",
            )
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/":
                self._send(200, "text/html; charset=utf-8", render_monitor_html_page().encode("utf-8"))
                return
            if path == "/api/frame":
                body = json.dumps(
                    frame_store.snapshot(), sort_keys=True, default=str
                ).encode("utf-8")
                self._send(200, "application/json; charset=utf-8", body)
                return
            self._send(404, "text/plain; charset=utf-8", b"not found\n")

        def log_message(self, _format: str, *args: object) -> None:
            return

    try:
        server = ThreadingHTTPServer((HTML_SERVER_HOST, port), MonitorHtmlHandler)
    except OSError as exc:
        raise ClusterMonitorError(
            f"unable to listen on http://{HTML_SERVER_HOST}:{port}: {exc}"
        ) from exc
    server.daemon_threads = True
    return server


def _html_refresh_error(previous: dict[str, Any], error: Exception) -> dict[str, Any]:
    frame = deepcopy(previous)
    frame["ok"] = False
    frame["observed_at"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    frame["clusters"] = [
        {
            "cluster": "monitor-refresh",
            "status": "ERROR",
            "error": str(error),
            "payload": None,
        }
    ]
    return frame


def serve_monitor_html_dashboard(
    *,
    initial_frame: dict[str, Any],
    refresh_frame: Callable[[], dict[str, Any]],
    frequency_seconds: float,
    port: int,
    announce: Callable[[str], None],
) -> None:
    """Serve a cached monitor frame on loopback and refresh it at the requested cadence."""

    frame_store = MonitorHtmlFrameStore(initial_frame)
    server = create_monitor_html_server(frame_store=frame_store, port=port)
    stop = Event()

    def refresh_loop() -> None:
        while not stop.wait(frequency_seconds):
            try:
                frame_store.replace(refresh_frame())
            except Exception as exc:  # noqa: BLE001 - retain an explicit dashboard error frame
                frame_store.replace(_html_refresh_error(frame_store.snapshot(), exc))

    worker = Thread(target=refresh_loop, name="dyec-monitor-html-refresh", daemon=True)
    worker.start()
    announce(
        f"DYEC monitor dashboard: http://{HTML_SERVER_HOST}:{port}/ "
        f"(refreshes monitor data every {int(frequency_seconds)}s; Ctrl-C stops it)"
    )
    server.timeout = 0.5
    try:
        while True:
            server.handle_request()
    except KeyboardInterrupt:
        announce("DYEC monitor dashboard stopped.")
    finally:
        stop.set()
        server.server_close()
        worker.join(timeout=2)
