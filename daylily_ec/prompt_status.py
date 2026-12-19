"""Explicit-region prompt configuration, cache refresh, and shell integration."""

from __future__ import annotations

import copy
import fcntl
import json
import os
import shlex
import stat
import sys
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import yaml

from daylily_ec.overview import (
    OVERVIEW_FRESH_SECONDS,
    build_overview_snapshot,
    build_unavailable_overview_snapshot,
    merge_overview_snapshots,
    validate_overview_snapshot,
)

PROMPT_CONFIG_SCHEMA = "dyec.prompt.config.v1"
PROMPT_PRESENTATION_SCHEMA = "dyec.prompt.presentation.v1"
PROMPT_REFRESH_SECONDS = 900
PROMPT_CONFIG_FILENAME = "prompt-v1.yaml"
PROMPT_CACHE_FILENAME = "prompt-v1.json"


class PromptStatusError(ValueError):
    """Raised when prompt configuration or cache state is invalid."""


class PromptRefreshLocked(PromptStatusError):
    """Raised when another prompt refresh owns the single-writer lock."""


@dataclass(frozen=True)
class PromptRegion:
    profile: str
    region: str
    label: str

    def to_dict(self) -> dict[str, str]:
        return {"profile": self.profile, "region": self.region, "label": self.label}


def _xdg_path(env_name: str, default_suffix: str, filename: str) -> Path:
    root = os.environ.get(env_name, "").strip()
    base = Path(root).expanduser() if root else Path.home() / default_suffix
    return base / "daylily" / filename


def prompt_config_path() -> Path:
    return _xdg_path("XDG_CONFIG_HOME", ".config", PROMPT_CONFIG_FILENAME)


def prompt_cache_path() -> Path:
    return _xdg_path("XDG_CACHE_HOME", ".cache", PROMPT_CACHE_FILENAME)


def prompt_lock_path(cache_path: Path | None = None) -> Path:
    target = cache_path or prompt_cache_path()
    return target.with_name(f".{target.name}.lock")


def _safe_regular_file(path: Path, *, required: bool) -> bool:
    if path.is_symlink():
        raise PromptStatusError(f"{path} must not be a symbolic link.")
    if not path.exists():
        if required:
            raise PromptStatusError(f"Required prompt file does not exist: {path}")
        return False
    if not path.is_file():
        raise PromptStatusError(f"{path} must be a regular file.")
    return True


def _private_mode(path: Path) -> None:
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        raise PromptStatusError(f"{path} must not grant group or other permissions.")


def _atomic_write(path: Path, text: str) -> None:
    if path.is_symlink():
        raise PromptStatusError(f"{path} must not be a symbolic link.")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, stat.S_IMODE(path.parent.stat().st_mode) & ~0o077)
    except OSError:
        pass
    descriptor, raw_temporary = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent, text=True
    )
    temporary = Path(raw_temporary)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        os.chmod(path, 0o600)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def _identity(value: str, *, field: str, maximum: int = 128) -> str:
    resolved = str(value or "").strip()
    if not resolved or len(resolved) > maximum or any(char in resolved for char in "\r\n\x00"):
        raise PromptStatusError(f"Prompt {field} must be a non-empty bounded string.")
    return resolved


def _region_entry(*, profile: str, region: str, label: str) -> PromptRegion:
    resolved_profile = _identity(profile, field="profile")
    resolved_region = _identity(region, field="region")
    resolved_label = _identity(label, field="label", maximum=24)
    if "::" in resolved_label:
        raise PromptStatusError("Prompt label must omit '::'.")
    return PromptRegion(resolved_profile, resolved_region, resolved_label)


def load_prompt_config(path: Path | None = None) -> tuple[PromptRegion, ...]:
    target = path or prompt_config_path()
    if not _safe_regular_file(target, required=True):
        raise AssertionError("unreachable")
    _private_mode(target)
    try:
        payload = yaml.safe_load(target.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise PromptStatusError(f"Unable to read strict prompt configuration: {target}") from exc
    if not isinstance(payload, dict) or payload.get("schema_version") != PROMPT_CONFIG_SCHEMA:
        raise PromptStatusError(
            f"Prompt configuration schema_version must be {PROMPT_CONFIG_SCHEMA!r}."
        )
    if set(payload) != {"schema_version", "regions"}:
        raise PromptStatusError("Prompt configuration contains unsupported fields.")
    raw_regions = payload.get("regions")
    if not isinstance(raw_regions, list) or not raw_regions:
        raise PromptStatusError("Prompt configuration regions must be a non-empty ordered list.")
    regions: list[PromptRegion] = []
    seen_regions: set[str] = set()
    seen_labels: set[str] = set()
    for raw in raw_regions:
        if not isinstance(raw, dict) or set(raw) != {"profile", "region", "label"}:
            raise PromptStatusError(
                "Each prompt region must contain only profile, region, and label."
            )
        entry = _region_entry(profile=raw["profile"], region=raw["region"], label=raw["label"])
        if entry.region in seen_regions or entry.label in seen_labels:
            raise PromptStatusError("Prompt region and label values must each be unique.")
        seen_regions.add(entry.region)
        seen_labels.add(entry.label)
        regions.append(entry)
    return tuple(regions)


def configure_prompt_region(
    *,
    profile: str,
    region: str,
    label: str,
    path: Path | None = None,
) -> dict[str, Any]:
    """Add or update one explicit region while preserving stored order."""

    target = path or prompt_config_path()
    entry = _region_entry(profile=profile, region=region, label=label)
    if _safe_regular_file(target, required=False):
        regions = list(load_prompt_config(target))
    else:
        regions = []
    for existing in regions:
        if existing.label == entry.label and existing.region != entry.region:
            raise PromptStatusError(
                f"Prompt label {entry.label!r} is already assigned to region {existing.region!r}."
            )
    replacement = next(
        (index for index, existing in enumerate(regions) if existing.region == entry.region),
        None,
    )
    if replacement is None:
        regions.append(entry)
    else:
        regions[replacement] = entry
    payload = {
        "schema_version": PROMPT_CONFIG_SCHEMA,
        "regions": [item.to_dict() for item in regions],
    }
    _atomic_write(target, yaml.safe_dump(payload, sort_keys=False))
    return {**payload, "path": str(target)}


def _parse_observed_at(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _with_current_freshness(
    payload: Mapping[str, Any],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        raise PromptStatusError("Prompt freshness time must include a timezone.")
    current = current.astimezone(timezone.utc)
    result = copy.deepcopy(validate_overview_snapshot(payload))
    for region in result["regions"]:
        observed = _parse_observed_at(region.get("observed_at"))
        if observed is None:
            status, age_seconds = "unknown", None
        else:
            age_seconds = max(0, int((current - observed).total_seconds()))
            status = "fresh" if age_seconds < PROMPT_REFRESH_SECONDS else "stale"
        region["freshness"] = {
            "status": status,
            "age_seconds": age_seconds,
            "maximum_age_seconds": PROMPT_REFRESH_SECONDS,
        }
        for section in region.get("sections", {}).values():
            if not isinstance(section, dict):
                continue
            section_observed = _parse_observed_at(section.get("observed_at"))
            if section_observed is None:
                section_status, section_age = "unknown", None
            else:
                section_age = max(0, int((current - section_observed).total_seconds()))
                section_status = "fresh" if section_age < OVERVIEW_FRESH_SECONDS else "stale"
            section["freshness"] = {
                "status": section_status,
                "age_seconds": section_age,
                "maximum_age_seconds": OVERVIEW_FRESH_SECONDS,
            }
    return result


def load_prompt_cache(
    path: Path | None = None,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    target = path or prompt_cache_path()
    if not _safe_regular_file(target, required=True):
        raise AssertionError("unreachable")
    _private_mode(target)
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PromptStatusError(f"Unable to read strict prompt cache: {target}") from exc
    refreshed = _with_current_freshness(payload, now=now)
    _cached_prompt_theme(refreshed)
    return refreshed


def _cached_prompt_theme(payload: Mapping[str, Any]):
    """Return the strict theme snapshot embedded by ``prompt refresh``."""

    from daylily_ec.themes import ThemeError, theme_from_payload

    presentation = payload.get("prompt_presentation")
    if not isinstance(presentation, dict) or set(presentation) != {
        "schema_version",
        "theme",
    }:
        raise PromptStatusError("Prompt cache is missing its exact prompt_presentation snapshot.")
    if presentation.get("schema_version") != PROMPT_PRESENTATION_SCHEMA:
        raise PromptStatusError(
            f"Prompt presentation schema_version must be {PROMPT_PRESENTATION_SCHEMA!r}."
        )
    try:
        return theme_from_payload(presentation.get("theme"))
    except ThemeError as exc:
        raise PromptStatusError("Prompt cache contains an invalid theme snapshot.") from exc


def prompt_refresh_due(
    path: Path | None = None,
    *,
    config_path: Path | None = None,
    now: datetime | None = None,
) -> bool:
    """Return whether the local cache needs refresh; this never performs I/O beyond disk."""

    target = path or prompt_cache_path()
    if not _safe_regular_file(target, required=False):
        return True
    try:
        payload = load_prompt_cache(target, now=now)
        configured = load_prompt_config(config_path)
    except PromptStatusError:
        return True
    cached_identity = [
        (row.get("source_command"), row.get("region"), row.get("label"))
        for row in payload["regions"]
    ]
    configured_identity = [
        (
            shlex.join(
                (
                    "dyec",
                    "--json",
                    "overview",
                    "snapshot",
                    "--profile",
                    row.profile,
                    "--region",
                    row.region,
                )
            ),
            row.region,
            row.label,
        )
        for row in configured
    ]
    if cached_identity != configured_identity:
        return True
    return any(row["freshness"]["status"] != "fresh" for row in payload["regions"])


def _unavailable_snapshot(entry: PromptRegion, now: datetime) -> dict[str, Any]:
    return build_unavailable_overview_snapshot(
        profile=entry.profile,
        region=entry.region,
        label=entry.label,
        reason_code="overview_collection_unavailable",
        now=now,
    )


def refresh_prompt_cache(
    *,
    config_path: Path | None = None,
    cache_path: Path | None = None,
    collect_snapshot: Callable[..., dict[str, Any]] = build_overview_snapshot,
    load_theme: Callable[[], Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Collect configured regions and atomically replace the single prompt cache."""

    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        raise PromptStatusError("Prompt refresh time must include a timezone.")
    current = current.astimezone(timezone.utc)
    configured = load_prompt_config(config_path)
    target = cache_path or prompt_cache_path()
    lock_target = prompt_lock_path(target)
    lock_target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if lock_target.is_symlink():
        raise PromptStatusError(f"{lock_target} must not be a symbolic link.")
    descriptor = os.open(lock_target, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        os.fchmod(descriptor, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise PromptRefreshLocked("Another DYEC prompt refresh is already running.") from exc
        if load_theme is None:
            from daylily_ec.themes import load_selected_theme

            load_theme = load_selected_theme
        theme = load_theme()
        snapshots: list[dict[str, Any]] = []
        for entry in configured:
            try:
                snapshot = collect_snapshot(
                    profile=entry.profile,
                    region=entry.region,
                    label=entry.label,
                    now=current,
                )
                snapshot = validate_overview_snapshot(snapshot)
            except Exception:  # noqa: BLE001 - persist bounded unknown state, not provider text
                snapshot = _unavailable_snapshot(entry, current)
            snapshots.append(snapshot)
        merged = merge_overview_snapshots(snapshots, observed_at=current)
        merged["prompt_presentation"] = {
            "schema_version": PROMPT_PRESENTATION_SCHEMA,
            "theme": theme.to_dict(),
        }
        _cached_prompt_theme(merged)
        _atomic_write(
            target,
            json.dumps(merged, indent=2, sort_keys=True, separators=(",", ": ")) + "\n",
        )
        return {**merged, "cache_path": str(target)}
    finally:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


def _money(value: Any) -> str:
    if not isinstance(value, str):
        return "?"
    try:
        parsed = Decimal(value)
    except (InvalidOperation, ValueError):
        return "?"
    if not parsed.is_finite() or parsed < 0:
        return "?"
    try:
        rendered = format(parsed.quantize(Decimal("0.01")), "f").rstrip("0").rstrip(".")
    except InvalidOperation:
        return "?"
    return rendered or "0"


def _age(age_seconds: Any) -> str:
    if isinstance(age_seconds, bool) or not isinstance(age_seconds, int) or age_seconds < 0:
        return "?"
    minutes = age_seconds // 60
    if minutes < 60:
        return f"{minutes}m"
    hours, remainder = divmod(minutes, 60)
    return f"{hours}h{remainder:02d}m"


def render_prompt_text(
    payload: Mapping[str, Any],
    *,
    now: datetime | None = None,
    styled: bool = False,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Render only validated local snapshot data; this function has no network path."""

    current = _with_current_freshness(payload, now=now)
    lines: list[str] = []
    styled_lines: list[Any] = []
    presentation = None
    if styled:
        from rich.text import Text

        from daylily_ec.presentation import DyecPresentation

        presentation = DyecPresentation(_cached_prompt_theme(current), environ=environ)
    for row in current["regions"]:
        metrics = row["metrics"]
        clusters = metrics.get("active_clusters")
        compute = metrics.get("live_compute_nodes")
        cluster_text = str(clusters) if isinstance(clusters, int) else "?"
        compute_text = str(compute) if isinstance(compute, int) else "?"
        alert_rows = [
            alert for alert in row["alerts"] if isinstance(alert, dict) and alert.get("message")
        ]
        alert_messages = [str(alert["message"]) for alert in alert_rows]
        if row["freshness"]["status"] != "fresh":
            alert_messages.append(row["freshness"]["status"].upper())
        if not alert_messages:
            alert_messages = ["OK"]
        plain_line = (
            f"{row['label']}::{cluster_text}::{compute_text}::"
            f"${_money(metrics.get('cluster_burn_hourly_usd'))}/h::"
            f"[{' | '.join(alert_messages)}]  "
            f"\u21bb {_age(row['freshness'].get('age_seconds'))}"
        )
        lines.append(plain_line)
        if presentation is not None:
            line = Text()
            line.append(str(row["label"]), style="dyec.accent")
            line.append("::", style="dyec.muted")
            line.append(cluster_text, style="dyec.foreground")
            line.append("::", style="dyec.muted")
            line.append(compute_text, style="dyec.foreground")
            line.append("::", style="dyec.muted")
            line.append(
                f"${_money(metrics.get('cluster_burn_hourly_usd'))}/h",
                style="dyec.accent",
            )
            line.append("::[", style="dyec.muted")
            if alert_rows:
                for index, alert in enumerate(alert_rows):
                    if index:
                        line.append(" | ", style="dyec.muted")
                    role = {
                        "critical": "error",
                        "warning": "warning",
                        "info": "accent",
                    }.get(str(alert.get("severity")), "foreground")
                    line.append(str(alert["message"]), style=f"dyec.{role}")
            else:
                line.append("OK", style="dyec.ok")
            if row["freshness"]["status"] != "fresh":
                if alert_rows:
                    line.append(" | ", style="dyec.muted")
                line.append(
                    str(row["freshness"]["status"]).upper(),
                    style="dyec.stale",
                )
            line.append("]  ", style="dyec.muted")
            line.append(
                f"\u21bb {_age(row['freshness'].get('age_seconds'))}",
                style="dyec.muted",
            )
            styled_lines.append(line)
    if presentation is not None:
        combined = Text()
        for index, line in enumerate(styled_lines):
            if index:
                combined.append("\n")
            combined.append_text(line)
        return presentation.render(combined, width=4096).rstrip("\n")
    return "\n".join(lines)


def render_cached_prompt(
    path: Path | None = None,
    *,
    now: datetime | None = None,
    styled: bool = False,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Read and render the private local cache, returning blank before first refresh."""

    target = path or prompt_cache_path()
    if not _safe_regular_file(target, required=False):
        return ""
    return render_prompt_text(
        load_prompt_cache(target, now=now),
        now=now,
        styled=styled,
        environ=environ,
    )


def _shell_paths(
    *,
    python_executable: str | None,
    dyec_executable: str | None,
) -> tuple[str, str]:
    python_path = Path(python_executable or sys.executable)
    dyec_path = Path(dyec_executable or "")
    if not python_path.is_absolute() or not python_path.is_file():
        raise PromptStatusError("Shell integration requires an exact Python executable path.")
    if not dyec_path.is_absolute() or not dyec_path.is_file():
        raise PromptStatusError("Shell integration requires an exact DYEC executable path.")
    return shlex.quote(str(python_path)), shlex.quote(str(dyec_path))


def render_shell_init(
    shell: str,
    *,
    prompt: bool,
    python_executable: str | None = None,
    dyec_executable: str | None = None,
) -> str:
    """Return opt-in hook code that preserves existing prompt hooks and never waits on AWS."""

    resolved_shell = str(shell or "").strip().lower()
    if resolved_shell not in {"zsh", "bash"}:
        raise PromptStatusError("Shell must be exactly 'zsh' or 'bash'.")
    if not prompt:
        raise PromptStatusError("--prompt is required; no other shell integration is defined.")
    if dyec_executable is None:
        import shutil

        dyec_executable = shutil.which("dyec")
    python_path, dyec_path = _shell_paths(
        python_executable=python_executable,
        dyec_executable=dyec_executable,
    )
    due_code = (
        "from daylily_ec.prompt_status import prompt_refresh_due; "
        "raise SystemExit(0 if prompt_refresh_due() else 1)"
    )
    render_code = (
        "from daylily_ec.prompt_status import render_cached_prompt; "
        "value=render_cached_prompt(styled=True); print(value) if value else None"
    )
    background = (
        f"({dyec_path} prompt refresh >/dev/null 2>&1 &!)"
        if resolved_shell == "zsh"
        else f"({dyec_path} prompt refresh >/dev/null 2>&1 &)"
    )
    common = f"""# DYEC prompt-v1: local render plus stale-only asynchronous refresh
__dyec_prompt_render() {{
  command {python_path} -c {shlex.quote(render_code)} 2>/dev/null
}}
__dyec_prompt_refresh_due() {{
  command {python_path} -c {shlex.quote(due_code)} >/dev/null 2>&1
}}
__dyec_prompt_precmd() {{
  local __dyec_status
  __dyec_status="$(__dyec_prompt_render)"
  if [ -n "$__dyec_status" ]; then
    printf '%s\\n' "$__dyec_status"
  fi
  if __dyec_prompt_refresh_due; then
    {background}
  fi
}}
"""
    if resolved_shell == "zsh":
        return common + """autoload -Uz add-zsh-hook
if (( ${precmd_functions[(Ie)__dyec_prompt_precmd]} == 0 )); then
  add-zsh-hook precmd __dyec_prompt_precmd
fi
"""
    return common + """case "$(declare -p PROMPT_COMMAND 2>/dev/null)" in
  "declare -a"*)
    if [[ ! " ${PROMPT_COMMAND[*]} " =~ " __dyec_prompt_precmd " ]]; then
      PROMPT_COMMAND+=(__dyec_prompt_precmd)
    fi
    ;;
  *)
    case ";${PROMPT_COMMAND// /};" in
      *";__dyec_prompt_precmd;"*) ;;
      *) PROMPT_COMMAND="${PROMPT_COMMAND:+$PROMPT_COMMAND; }__dyec_prompt_precmd" ;;
    esac
    ;;
esac
"""


__all__ = [
    "PROMPT_CACHE_FILENAME",
    "PROMPT_CONFIG_FILENAME",
    "PROMPT_CONFIG_SCHEMA",
    "PROMPT_PRESENTATION_SCHEMA",
    "PROMPT_REFRESH_SECONDS",
    "PromptRefreshLocked",
    "PromptRegion",
    "PromptStatusError",
    "configure_prompt_region",
    "load_prompt_cache",
    "load_prompt_config",
    "prompt_cache_path",
    "prompt_config_path",
    "prompt_refresh_due",
    "refresh_prompt_cache",
    "render_cached_prompt",
    "render_prompt_text",
    "render_shell_init",
]
