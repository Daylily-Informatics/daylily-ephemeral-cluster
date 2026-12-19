"""Read-only prompt-toolkit/Rich cockpit for typed DYEC overview snapshots."""

from __future__ import annotations

import asyncio
import json
import math
import sys
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from threading import Lock, RLock
from typing import Any, Callable, Protocol

import click
from prompt_toolkit import ANSI, Application
from prompt_toolkit.application import get_app
from prompt_toolkit.clipboard import InMemoryClipboard
from prompt_toolkit.input import Input
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import Layout, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.output import Output
from rich import box
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from daylily_ec.cli_context import context_option
from daylily_ec.presentation import DyecPresentation
from daylily_ec.themes import ThemeError, load_selected_theme

OVERVIEW_SCHEMA = "dyec.overview.snapshot.v1"
DEFAULT_REFRESH_SECONDS = 5 * 60
MAX_SNAPSHOT_BYTES = 16 * 1024 * 1024
COCKPIT_KEYS = frozenset({"r", "c", "j", "?", "q"})
_VIEWS = frozenset({"overview", "commands", "json", "help"})
_FRESHNESS_STATES = frozenset({"fresh", "stale", "unknown"})
_ALERT_SEVERITIES = frozenset({"info", "warning", "critical"})
_COST_COMPONENTS = (
    "ec2_headnode",
    "ec2_compute",
    "ebs",
    "fsx",
    "public_ipv4",
)
_COST_EXCLUSIONS = ("s3", "data_transfer", "nat", "cur_delayed_costs")


class CockpitError(ValueError):
    """Raised when the cockpit's read-only input or runtime contract is invalid."""


class SnapshotSource(Protocol):
    """Read-only provider boundary; collection remains owned by ``overview``."""

    def read(self) -> Mapping[str, Any]:
        """Return the initial typed overview snapshot."""

    def refresh(self) -> Mapping[str, Any]:
        """Return a newly observed typed overview snapshot without mutation."""


@dataclass(frozen=True)
class FunctionSnapshotSource:
    """Use one explicit read-only callable for initial and refreshed snapshots."""

    fetch: Callable[[], Mapping[str, Any]]

    def read(self) -> Mapping[str, Any]:
        return self.fetch()

    def refresh(self) -> Mapping[str, Any]:
        return self.fetch()


@dataclass(frozen=True)
class JsonFileSnapshotSource:
    """Reload one exact JSON file on every read and refresh."""

    path: Path

    def read(self) -> Mapping[str, Any]:
        return load_snapshot_json(self.path)

    def refresh(self) -> Mapping[str, Any]:
        return load_snapshot_json(self.path)


def _mapping(value: Any, *, field: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping) or not all(isinstance(key, str) for key in value):
        raise CockpitError(f"{field} must be a string-keyed mapping.")
    return value


def _require_fields(value: Mapping[str, Any], *, field: str, keys: set[str]) -> None:
    missing = sorted(keys - set(value))
    if missing:
        raise CockpitError(f"{field} is missing required fields: {', '.join(missing)}.")


def _text(value: Any, *, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CockpitError(f"{field} must be a non-empty string.")
    return value


def _timestamp(value: Any, *, field: str) -> str:
    rendered = _text(value, field=field)
    try:
        parsed = datetime.fromisoformat(rendered.replace("Z", "+00:00"))
    except ValueError as exc:
        raise CockpitError(f"{field} must be a timezone-aware ISO-8601 timestamp.") from exc
    if parsed.tzinfo is None:
        raise CockpitError(f"{field} must be a timezone-aware ISO-8601 timestamp.")
    parsed.astimezone(timezone.utc)
    return rendered


def _nullable_count(value: Any, *, field: str) -> None:
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise CockpitError(f"{field} must be a non-negative integer or null.")


def _nullable_decimal_string(value: Any, *, field: str) -> None:
    if value is None:
        return
    if not isinstance(value, str):
        raise CockpitError(f"{field} must be a non-negative decimal string or null.")
    try:
        parsed = Decimal(value)
    except InvalidOperation as exc:
        raise CockpitError(f"{field} must be a non-negative decimal string or null.") from exc
    if not parsed.is_finite() or parsed < 0:
        raise CockpitError(f"{field} must be a non-negative decimal string or null.")


def validate_cockpit_snapshot(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate the stable cockpit subset of ``dyec.overview.snapshot.v1``.

    Extra top-level, region, and section fields are retained verbatim so newer
    overview producers remain inspectable through the JSON view.  The cockpit
    does not reproduce Agent A's AWS collection or section-specific validation.
    """

    from daylily_ec.overview import OverviewSnapshotError, validate_overview_snapshot

    try:
        canonical = validate_overview_snapshot(payload)
    except OverviewSnapshotError as exc:
        raise CockpitError(f"snapshot violates {OVERVIEW_SCHEMA}: {exc}") from exc
    data = _mapping(canonical, field="snapshot")
    _require_fields(
        data,
        field="snapshot",
        keys={"schema_version", "ok", "status", "observed_at", "profile", "regions"},
    )
    if data.get("schema_version") != OVERVIEW_SCHEMA:
        raise CockpitError(f"snapshot.schema_version must be {OVERVIEW_SCHEMA!r}.")
    if not isinstance(data.get("ok"), bool):
        raise CockpitError("snapshot.ok must be a boolean.")
    if data.get("status") not in {"complete", "incomplete"}:
        raise CockpitError("snapshot.status must be complete or incomplete.")
    _timestamp(data.get("observed_at"), field="snapshot.observed_at")
    _text(data.get("profile"), field="snapshot.profile")
    regions = data.get("regions")
    if not isinstance(regions, list) or not regions:
        raise CockpitError("snapshot.regions must be a non-empty ordered list.")

    seen_labels: set[str] = set()
    seen_regions: set[str] = set()
    for index, raw_region in enumerate(regions):
        prefix = f"snapshot.regions[{index}]"
        region = _mapping(raw_region, field=prefix)
        _require_fields(
            region,
            field=prefix,
            keys={
                "label",
                "region",
                "observed_at",
                "freshness",
                "complete",
                "reason_codes",
                "source_command",
                "metrics",
                "alerts",
            },
        )
        label = _text(region.get("label"), field=f"{prefix}.label")
        region_name = _text(region.get("region"), field=f"{prefix}.region")
        if label in seen_labels:
            raise CockpitError(f"{prefix}.label duplicates configured label {label!r}.")
        if region_name in seen_regions:
            raise CockpitError(f"{prefix}.region duplicates configured region {region_name!r}.")
        seen_labels.add(label)
        seen_regions.add(region_name)
        _timestamp(region.get("observed_at"), field=f"{prefix}.observed_at")
        _text(region.get("source_command"), field=f"{prefix}.source_command")
        if not isinstance(region.get("complete"), bool):
            raise CockpitError(f"{prefix}.complete must be a boolean.")

        reason_codes = region.get("reason_codes")
        if (
            not isinstance(reason_codes, list)
            or not all(isinstance(item, str) and item for item in reason_codes)
            or reason_codes != sorted(set(reason_codes))
        ):
            raise CockpitError(f"{prefix}.reason_codes must be unique sorted strings.")

        freshness = _mapping(region.get("freshness"), field=f"{prefix}.freshness")
        _require_fields(
            freshness,
            field=f"{prefix}.freshness",
            keys={"status", "age_seconds", "maximum_age_seconds"},
        )
        if freshness.get("status") not in _FRESHNESS_STATES:
            raise CockpitError(f"{prefix}.freshness.status must be fresh, stale, or unknown.")
        for field in ("age_seconds", "maximum_age_seconds"):
            value = freshness.get(field)
            if value is not None and (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
                or value < 0
            ):
                raise CockpitError(
                    f"{prefix}.freshness.{field} must be a non-negative number or null."
                )

        metrics = _mapping(region.get("metrics"), field=f"{prefix}.metrics")
        _require_fields(
            metrics,
            field=f"{prefix}.metrics",
            keys={
                "active_clusters",
                "live_compute_nodes",
                "cluster_burn_hourly_usd",
                "currency",
                "components",
                "exclusions",
            },
        )
        _nullable_count(metrics.get("active_clusters"), field=f"{prefix}.metrics.active_clusters")
        _nullable_count(
            metrics.get("live_compute_nodes"),
            field=f"{prefix}.metrics.live_compute_nodes",
        )
        _nullable_decimal_string(
            metrics.get("cluster_burn_hourly_usd"),
            field=f"{prefix}.metrics.cluster_burn_hourly_usd",
        )
        if metrics.get("currency") != "USD":
            raise CockpitError(f"{prefix}.metrics.currency must be 'USD'.")
        components = _mapping(metrics.get("components"), field=f"{prefix}.metrics.components")
        _require_fields(
            components,
            field=f"{prefix}.metrics.components",
            keys=set(_COST_COMPONENTS),
        )
        for component in _COST_COMPONENTS:
            _nullable_decimal_string(
                components[component], field=f"{prefix}.metrics.components.{component}"
            )
        exclusions = metrics.get("exclusions")
        if exclusions != list(_COST_EXCLUSIONS):
            raise CockpitError(f"{prefix}.metrics.exclusions must be {list(_COST_EXCLUSIONS)!r}.")

        alerts = region.get("alerts")
        if not isinstance(alerts, list):
            raise CockpitError(f"{prefix}.alerts must be a list.")
        for alert_index, raw_alert in enumerate(alerts):
            alert_prefix = f"{prefix}.alerts[{alert_index}]"
            alert = _mapping(raw_alert, field=alert_prefix)
            _require_fields(
                alert,
                field=alert_prefix,
                keys={"code", "severity", "message", "source_command"},
            )
            _text(alert.get("code"), field=f"{alert_prefix}.code")
            if alert.get("severity") not in _ALERT_SEVERITIES:
                raise CockpitError(f"{alert_prefix}.severity must be info, warning, or critical.")
            _text(alert.get("message"), field=f"{alert_prefix}.message")
            _text(alert.get("source_command"), field=f"{alert_prefix}.source_command")

    try:
        # Round-trip to detach producer-owned objects and prove the JSON view is exact JSON.
        detached = json.loads(json.dumps(data, ensure_ascii=False))
    except (TypeError, ValueError) as exc:
        raise CockpitError("snapshot must contain only JSON-serializable values.") from exc
    if not isinstance(detached, dict):  # Kept explicit for the typed consumer boundary.
        raise CockpitError("snapshot must serialize to one JSON object.")
    return detached


def load_snapshot_json(path: str | Path) -> dict[str, Any]:
    """Load and validate one exact, bounded, non-symlink JSON snapshot."""

    exact_path = Path(path)
    if exact_path.is_symlink() or not exact_path.is_file():
        raise CockpitError(f"Snapshot must be an existing regular JSON file: {exact_path}")
    try:
        size = exact_path.stat().st_size
        if size > MAX_SNAPSHOT_BYTES:
            raise CockpitError(
                f"Snapshot exceeds the {MAX_SNAPSHOT_BYTES}-byte limit: {exact_path}"
            )
        payload = json.loads(exact_path.read_text(encoding="utf-8"))
    except UnicodeError as exc:
        raise CockpitError(f"Snapshot must be UTF-8 JSON: {exact_path}") from exc
    except json.JSONDecodeError as exc:
        raise CockpitError(f"Invalid snapshot JSON in {exact_path}: {exc}") from exc
    except OSError as exc:
        raise CockpitError(f"Unable to read snapshot {exact_path}: {exc}") from exc
    return validate_cockpit_snapshot(_mapping(payload, field="snapshot"))


def _count_text(value: Any) -> str:
    return "?" if value is None else str(value)


def _burn_text(value: Any) -> str:
    return "?" if value is None else f"${value}/h"


def _severity_role(severity: str) -> str:
    return {"info": "accent", "warning": "warning", "critical": "error"}[severity]


def _overview_renderables(
    snapshot: Mapping[str, Any], presentation: DyecPresentation
) -> list[object]:
    header = Text()
    header.append("DYEC cockpit", style="dyec.accent")
    header.append(f"  profile={snapshot['profile']}  observed={snapshot['observed_at']}")
    status_role = "ok" if snapshot["status"] == "complete" else "warning"
    header.append(f"  {str(snapshot['status']).upper()}", style=f"dyec.{status_role}")

    table = Table(
        box=box.ROUNDED,
        border_style="dyec.border",
        header_style="dyec.accent",
        expand=True,
        show_lines=False,
    )
    table.add_column("Region", no_wrap=True)
    table.add_column("Clusters", justify="right", no_wrap=True)
    table.add_column("Compute", justify="right", no_wrap=True)
    table.add_column("Cluster burn/hour", justify="right", no_wrap=True)
    table.add_column("Freshness", no_wrap=True)
    table.add_column("Alerts")

    alert_details: list[Text] = []
    for region in snapshot["regions"]:
        metrics = region["metrics"]
        freshness = region["freshness"]["status"]
        freshness_role = "ok" if freshness == "fresh" else "stale"
        alerts = region["alerts"]
        if alerts:
            alert_summary = Text()
            for index, alert in enumerate(alerts):
                if index:
                    alert_summary.append(" | ")
                alert_summary.append(
                    alert["code"], style=f"dyec.{_severity_role(alert['severity'])}"
                )
                detail = Text()
                detail.append(f"{region['label']} {alert['code']}: ", style="dyec.warning")
                detail.append(alert["message"])
                alert_details.append(detail)
        else:
            alert_summary = Text("OK", style="dyec.ok")
        table.add_row(
            Text(region["label"], style="dyec.accent"),
            _count_text(metrics["active_clusters"]),
            _count_text(metrics["live_compute_nodes"]),
            _burn_text(metrics["cluster_burn_hourly_usd"]),
            Text(freshness.upper(), style=f"dyec.{freshness_role}"),
            alert_summary,
        )

    renderables: list[object] = [header, table]
    if alert_details:
        renderables.append(
            Panel(
                Text("\n").join(alert_details),
                title="Alerts",
                border_style="dyec.warning",
            )
        )
    return renderables


def _source_commands(snapshot: Mapping[str, Any]) -> list[str]:
    """Collect every distinct provenance command in stable JSON traversal order."""

    commands: list[str] = []

    def visit(value: Any) -> None:
        if isinstance(value, Mapping):
            command = value.get("source_command")
            if isinstance(command, str) and command and command not in commands:
                commands.append(command)
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    visit(snapshot)
    return commands


def _commands_renderable(snapshot: Mapping[str, Any]) -> Panel:
    content = Text()
    for index, command in enumerate(_source_commands(snapshot)):
        if index:
            content.append("\n")
        content.append(command)
    return Panel(content, title="Exact source commands", border_style="dyec.accent")


def _json_renderable(snapshot: Mapping[str, Any]) -> Panel:
    return Panel(
        Text(json.dumps(snapshot, indent=2, sort_keys=True, ensure_ascii=False)),
        title=f"Source JSON — {OVERVIEW_SCHEMA}",
        border_style="dyec.accent",
    )


def _help_renderable() -> Panel:
    return Panel(
        Text(
            "r  refresh read-only state\n"
            "c  show exact source commands and copy them to the cockpit clipboard\n"
            "j  show the complete typed source JSON\n"
            "?  show this help\n"
            "q  quit\n\n"
            "The cockpit has no AWS or workflow mutation keybindings."
        ),
        title="DYEC cockpit keys",
        border_style="dyec.accent",
    )


class CockpitController:
    """Thread-safe state and view transitions for the read-only cockpit."""

    def __init__(self, source: SnapshotSource, presentation: DyecPresentation) -> None:
        self.source = source
        self.presentation = presentation
        self._state_lock = RLock()
        self._refresh_lock = Lock()
        self._snapshot = validate_cockpit_snapshot(source.read())
        self._view = "overview"
        self._message = "Read-only state loaded."

    @property
    def snapshot(self) -> dict[str, Any]:
        with self._state_lock:
            return deepcopy(self._snapshot)

    @property
    def view(self) -> str:
        with self._state_lock:
            return self._view

    @property
    def message(self) -> str:
        with self._state_lock:
            return self._message

    def set_view(self, view: str) -> None:
        if view not in _VIEWS:
            raise CockpitError(f"Unknown cockpit view: {view}")
        with self._state_lock:
            self._view = view

    def source_commands_text(self) -> str:
        """Return every distinct exact command visible in configured region order."""

        with self._state_lock:
            snapshot = deepcopy(self._snapshot)
        return "\n".join(_source_commands(snapshot))

    def show_commands(self, *, clipboard: Any | None = None) -> None:
        command_text = self.source_commands_text()
        if clipboard is not None:
            clipboard.set_text(command_text)
            message = "Exact source commands copied to the cockpit clipboard."
        else:
            message = "Showing exact source commands."
        with self._state_lock:
            self._view = "commands"
            self._message = message

    def show_json(self) -> None:
        with self._state_lock:
            self._view = "json"
            self._message = f"Showing complete {OVERVIEW_SCHEMA} JSON."

    def show_help(self) -> None:
        with self._state_lock:
            self._view = "help"
            self._message = "Showing read-only key bindings."

    def refresh(self, *, show_overview: bool = False) -> bool:
        """Refresh once; preserve and visibly mark the last snapshot on failure."""

        if not self._refresh_lock.acquire(blocking=False):
            with self._state_lock:
                self._message = "Refresh already in progress."
            return False
        try:
            try:
                snapshot = validate_cockpit_snapshot(self.source.refresh())
            # A provider can surface SDK/runtime errors that do not share one
            # base type. Keeping the last timestamped snapshot is deliberate
            # and the failure is rendered prominently, never hidden.
            except Exception as exc:  # noqa: BLE001
                with self._state_lock:
                    self._message = f"REFRESH FAILED; showing prior snapshot: {exc}"
                return False
            with self._state_lock:
                self._snapshot = snapshot
                if show_overview:
                    self._view = "overview"
                self._message = f"Read-only state refreshed at {snapshot['observed_at']}."
            return True
        finally:
            self._refresh_lock.release()

    def render(self, *, width: int = 100) -> str:
        with self._state_lock:
            snapshot = deepcopy(self._snapshot)
            view = self._view
            message = self._message
        if view == "overview":
            renderables = _overview_renderables(snapshot, self.presentation)
        elif view == "commands":
            renderables = [_commands_renderable(snapshot)]
        elif view == "json":
            renderables = [_json_renderable(snapshot)]
        else:
            renderables = [_help_renderable()]
        footer_role = "error" if message.startswith("REFRESH FAILED") else "muted"
        footer = Text()
        footer.append(message + "\n", style=f"dyec.{footer_role}")
        footer.append("[r] refresh  [c] commands  [j] JSON  [?] help  [q] quit")
        return self.presentation.render(*renderables, footer, width=width)


async def _refresh_and_invalidate(
    controller: CockpitController,
    application: Application[Any],
    *,
    show_overview: bool,
) -> None:
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, lambda: controller.refresh(show_overview=show_overview))
    application.invalidate()


async def _automatic_refresh_loop(
    controller: CockpitController,
    application: Application[Any],
    *,
    refresh_interval_seconds: float,
) -> None:
    while True:
        await asyncio.sleep(refresh_interval_seconds)
        await _refresh_and_invalidate(controller, application, show_overview=False)


def build_cockpit_key_bindings(controller: CockpitController) -> KeyBindings:
    """Build exactly the five frozen, read-only cockpit bindings."""

    bindings = KeyBindings()

    @bindings.add("r")
    def _refresh(event: Any) -> None:
        event.app.create_background_task(
            _refresh_and_invalidate(controller, event.app, show_overview=True)
        )

    @bindings.add("c")
    def _commands(event: Any) -> None:
        controller.show_commands(clipboard=event.app.clipboard)
        event.app.invalidate()

    @bindings.add("j")
    def _json(event: Any) -> None:
        controller.show_json()
        event.app.invalidate()

    @bindings.add("?")
    def _help(event: Any) -> None:
        controller.show_help()
        event.app.invalidate()

    @bindings.add("q")
    def _quit(event: Any) -> None:
        event.app.exit(result=None)

    return bindings


def build_cockpit_application(
    controller: CockpitController,
    *,
    refresh_interval_seconds: float = DEFAULT_REFRESH_SECONDS,
    input: Input | None = None,
    output: Output | None = None,
) -> Application[None]:
    """Construct the full-screen application without starting it."""

    if (
        isinstance(refresh_interval_seconds, bool)
        or not isinstance(refresh_interval_seconds, (int, float))
        or not math.isfinite(float(refresh_interval_seconds))
        or refresh_interval_seconds <= 0
    ):
        raise CockpitError("Cockpit refresh interval must be a positive number of seconds.")

    def content() -> ANSI:
        try:
            width = get_app().output.get_size().columns
        except (AttributeError, RuntimeError):
            width = 100
        return ANSI(controller.render(width=max(40, width)))

    application: Application[None] = Application(
        layout=Layout(
            Window(
                content=FormattedTextControl(text=content, focusable=False),
                wrap_lines=False,
                always_hide_cursor=True,
            )
        ),
        key_bindings=build_cockpit_key_bindings(controller),
        clipboard=InMemoryClipboard(),
        style=controller.presentation.prompt_toolkit_style(),
        full_screen=True,
        mouse_support=False,
        input=input,
        output=output,
        refresh_interval=1.0,
    )
    application._dyec_refresh_interval_seconds = float(refresh_interval_seconds)  # type: ignore[attr-defined]
    return application


def run_cockpit(
    source: SnapshotSource,
    *,
    presentation: DyecPresentation | None = None,
    refresh_interval_seconds: float = DEFAULT_REFRESH_SECONDS,
    input: Input | None = None,
    output: Output | None = None,
) -> None:
    """Run a read-only cockpit against one explicit snapshot provider."""

    resolved_presentation = presentation or DyecPresentation(load_selected_theme())
    controller = CockpitController(source, resolved_presentation)
    application = build_cockpit_application(
        controller,
        refresh_interval_seconds=refresh_interval_seconds,
        input=input,
        output=output,
    )

    def start_refresh_loop() -> None:
        application.create_background_task(
            _automatic_refresh_loop(
                controller,
                application,
                refresh_interval_seconds=float(refresh_interval_seconds),
            )
        )

    application.run(pre_run=start_refresh_loop)


def overview_snapshot_source(*, profile: str, region: str) -> FunctionSnapshotSource:
    """Bind the cockpit to Agent A's public read-only overview collector."""

    def fetch() -> Mapping[str, Any]:
        try:
            from daylily_ec.overview import build_overview_snapshot
        except ImportError as exc:  # The integration branch must supply Agent A's module.
            raise CockpitError(
                "The DYEC overview snapshot provider is unavailable; integration is incomplete."
            ) from exc
        return _mapping(
            build_overview_snapshot(profile=profile, region=region),
            field="overview provider result",
        )

    return FunctionSnapshotSource(fetch=fetch)


def cockpit_command(
    profile: str | None = context_option(
        "aws_profile", None, "--profile", required=True, help="AWS CLI profile."
    ),
    region: str | None = context_option(
        "aws_region", None, "--region", required=True, help="One configured AWS region."
    ),
) -> None:
    """Open the read-only DYEC cockpit for one explicitly selected region."""

    if not profile or not region:
        raise click.MissingParameter(param_type="option", param_hint="--profile and --region")
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise click.UsageError("dyec cockpit requires interactive stdin and stdout TTYs.")
    try:
        run_cockpit(overview_snapshot_source(profile=profile, region=region))
    except (CockpitError, ThemeError, OSError) as exc:
        raise click.UsageError(str(exc)) from exc
