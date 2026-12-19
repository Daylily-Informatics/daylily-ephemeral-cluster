"""Strict DYEC theme selection and explicit terminal-background tinting."""

from __future__ import annotations

import hashlib
import os
import re
import stat
import sys
import tempfile
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any, TextIO

import click
import typer
import yaml
from rich.columns import Columns
from rich.panel import Panel
from rich.text import Text

from daylily_ec.presentation import (
    SEMANTIC_ROLES,
    DyecPresentation,
    PresentationError,
    SemanticTheme,
    no_color_requested,
)

THEME_SCHEMA = "dyec.theme.v1"
THEME_SELECTION_SCHEMA = "dyec.theme.selection.v1"
DEFAULT_THEME_NAME = "midnight"
MAX_THEME_BYTES = 64 * 1024
_HEX_COLOR = re.compile(r"^#[0-9A-Fa-f]{6}$")
_THEME_NAME = re.compile(r"^[a-z][a-z0-9-]{0,31}$")


class ThemeError(ValueError):
    """Raised when a theme, selection, or terminal contract is invalid."""


def _theme(name: str, **colors: str) -> SemanticTheme:
    return SemanticTheme(name=name, colors=colors)


BUILTIN_THEMES: Mapping[str, SemanticTheme] = MappingProxyType(
    {
        "midnight": _theme(
            "midnight",
            foreground="#E6EDF3",
            background="#0D1117",
            accent="#58A6FF",
            ok="#3FB950",
            warning="#D29922",
            error="#F85149",
            stale="#8B949E",
            muted="#6E7681",
            border="#30363D",
            highlight="#1F6FEB",
        ),
        "daylight": _theme(
            "daylight",
            foreground="#1F2328",
            background="#FFFFFF",
            accent="#0969DA",
            ok="#1A7F37",
            warning="#9A6700",
            error="#CF222E",
            stale="#656D76",
            muted="#8C959F",
            border="#D0D7DE",
            highlight="#DDF4FF",
        ),
        "high-contrast": _theme(
            "high-contrast",
            foreground="#FFFFFF",
            background="#000000",
            accent="#00FFFF",
            ok="#00FF00",
            warning="#FFFF00",
            error="#FF4DFF",
            stale="#D0D0D0",
            muted="#A0A0A0",
            border="#FFFFFF",
            highlight="#005FFF",
        ),
        "mono": _theme(
            "mono",
            foreground="#F2F2F2",
            background="#111111",
            accent="#FFFFFF",
            ok="#E0E0E0",
            warning="#C8C8C8",
            error="#FFFFFF",
            stale="#9A9A9A",
            muted="#777777",
            border="#B0B0B0",
            highlight="#555555",
        ),
    }
)


class _UniqueKeyLoader(yaml.SafeLoader):
    """Safe YAML loader that rejects duplicate mapping keys."""


def _construct_unique_mapping(
    loader: _UniqueKeyLoader, node: yaml.nodes.MappingNode, deep: bool = False
) -> dict[Any, Any]:
    result: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in result:
            raise ThemeError(f"Duplicate YAML key is not allowed: {key}")
        result[key] = loader.construct_object(value_node, deep=deep)
    return result


_UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_unique_mapping,
)


def _strict_mapping(value: Any, *, field: str, keys: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ThemeError(f"{field} must be a mapping.")
    missing = sorted(keys - set(value))
    unknown = sorted(set(value) - keys)
    if missing or unknown:
        details = []
        if missing:
            details.append(f"missing: {', '.join(missing)}")
        if unknown:
            details.append(f"unsupported: {', '.join(unknown)}")
        raise ThemeError(f"{field} has invalid fields ({'; '.join(details)}).")
    return value


def theme_from_payload(payload: Any, *, allow_builtin_name: bool = True) -> SemanticTheme:
    """Validate one strict ``dyec.theme.v1`` mapping."""

    data = _strict_mapping(
        payload,
        field="theme",
        keys={"schema_version", "name", "colors"},
    )
    if data["schema_version"] != THEME_SCHEMA:
        raise ThemeError(f"theme.schema_version must be {THEME_SCHEMA!r}.")
    name = data["name"]
    if not isinstance(name, str) or _THEME_NAME.fullmatch(name) is None:
        raise ThemeError("theme.name must match ^[a-z][a-z0-9-]{0,31}$.")
    if not allow_builtin_name and name in BUILTIN_THEMES:
        raise ThemeError(f"Custom theme name {name!r} collides with a built-in theme.")
    colors = _strict_mapping(
        data["colors"],
        field="theme.colors",
        keys=set(SEMANTIC_ROLES),
    )
    for role in SEMANTIC_ROLES:
        color = colors[role]
        if not isinstance(color, str) or _HEX_COLOR.fullmatch(color) is None:
            raise ThemeError(f"theme.colors.{role} must be a #RRGGBB color.")
    try:
        return SemanticTheme(
            name=name,
            colors={role: colors[role].upper() for role in SEMANTIC_ROLES},
        )
    except PresentationError as exc:  # Defensive boundary for future role changes.
        raise ThemeError(str(exc)) from exc


def _load_yaml_mapping(path: Path, *, label: str) -> tuple[dict[str, Any], bytes]:
    if path.is_symlink() or not path.is_file():
        raise ThemeError(f"{label} must be an existing regular file: {path}")
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise ThemeError(f"Unable to inspect {label} {path}: {exc}") from exc
    if size > MAX_THEME_BYTES:
        raise ThemeError(f"{label} exceeds the {MAX_THEME_BYTES}-byte limit: {path}")
    try:
        raw = path.read_bytes()
        payload = yaml.load(raw.decode("utf-8"), Loader=_UniqueKeyLoader)
    except UnicodeError as exc:
        raise ThemeError(f"{label} must be UTF-8: {path}") from exc
    except yaml.YAMLError as exc:
        raise ThemeError(f"Invalid YAML in {label} {path}: {exc}") from exc
    except OSError as exc:
        raise ThemeError(f"Unable to read {label} {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ThemeError(f"{label} must contain one YAML mapping: {path}")
    return payload, raw


def load_custom_theme(path: str | Path) -> SemanticTheme:
    """Load a strict custom theme from one exact absolute YAML path."""

    exact_path = Path(path)
    if not exact_path.is_absolute():
        raise ThemeError("A custom theme must be supplied as an absolute YAML path.")
    if exact_path.suffix.lower() not in {".yaml", ".yml"}:
        raise ThemeError("A custom theme path must end in .yaml or .yml.")
    payload, _ = _load_yaml_mapping(exact_path, label="custom theme")
    return theme_from_payload(payload, allow_builtin_name=False)


def resolve_theme(selector: str | Path) -> SemanticTheme:
    """Resolve an exact built-in name or an exact absolute custom YAML path."""

    value = str(selector)
    if value in BUILTIN_THEMES:
        return BUILTIN_THEMES[value]
    return load_custom_theme(value)


def theme_selection_path(
    *,
    environ: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> Path:
    """Return the documented XDG theme-selection path."""

    values = os.environ if environ is None else environ
    configured = values.get("XDG_CONFIG_HOME")
    if configured:
        root = Path(configured)
        if not root.is_absolute():
            raise ThemeError("XDG_CONFIG_HOME must be an absolute path.")
    else:
        root = (Path.home() if home is None else home) / ".config"
    return root / "daylily" / "theme-v1.yaml"


def _atomic_write_yaml(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent, text=True
    )
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            yaml.safe_dump(dict(payload), handle, sort_keys=False, default_flow_style=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        path.chmod(stat.S_IRUSR | stat.S_IWUSR)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def _selection_source(selector: str | Path) -> dict[str, str]:
    value = str(selector)
    if value in BUILTIN_THEMES:
        return {"kind": "builtin", "value": value}
    exact_path = Path(value)
    if not exact_path.is_absolute():
        raise ThemeError("A custom theme must be supplied as an absolute YAML path.")
    _, raw = _load_yaml_mapping(exact_path, label="custom theme")
    return {
        "kind": "file",
        "value": str(exact_path),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }


def set_selected_theme(
    selector: str | Path,
    *,
    path: Path | None = None,
    environ: Mapping[str, str] | None = None,
    home: Path | None = None,
    now: datetime | None = None,
) -> tuple[SemanticTheme, Path]:
    """Atomically persist one resolved theme snapshot with mode ``0600``."""

    theme = resolve_theme(selector)
    destination = path or theme_selection_path(environ=environ, home=home)
    source = _selection_source(selector)
    observed = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    payload = {
        "schema_version": THEME_SELECTION_SCHEMA,
        "selected_at": observed.isoformat().replace("+00:00", "Z"),
        "source": source,
        "theme": theme.to_dict(),
    }
    try:
        _atomic_write_yaml(destination, payload)
    except OSError as exc:
        raise ThemeError(f"Unable to write theme selection {destination}: {exc}") from exc
    return theme, destination


def load_selected_theme(
    *,
    path: Path | None = None,
    environ: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> SemanticTheme:
    """Load the selected palette, using the documented ``midnight`` default."""

    selection = path or theme_selection_path(environ=environ, home=home)
    if selection.is_symlink():
        raise ThemeError(f"theme selection must be an existing regular file: {selection}")
    if not selection.exists():
        return BUILTIN_THEMES[DEFAULT_THEME_NAME]
    payload, _ = _load_yaml_mapping(selection, label="theme selection")
    data = _strict_mapping(
        payload,
        field="theme selection",
        keys={"schema_version", "selected_at", "source", "theme"},
    )
    if data["schema_version"] != THEME_SELECTION_SCHEMA:
        raise ThemeError(f"theme selection schema_version must be {THEME_SELECTION_SCHEMA!r}.")
    if not isinstance(data["selected_at"], str) or not data["selected_at"].strip():
        raise ThemeError("theme selection selected_at must be a non-empty string.")
    try:
        selected_at = datetime.fromisoformat(data["selected_at"].replace("Z", "+00:00"))
    except ValueError as exc:
        raise ThemeError("theme selection selected_at must be timezone-aware ISO-8601.") from exc
    if selected_at.tzinfo is None:
        raise ThemeError("theme selection selected_at must be timezone-aware ISO-8601.")
    source = data["source"]
    if not isinstance(source, dict) or source.get("kind") not in {"builtin", "file"}:
        raise ThemeError("theme selection source must identify a builtin or file.")
    expected_source_keys = (
        {"kind", "value"} if source.get("kind") == "builtin" else {"kind", "value", "sha256"}
    )
    _strict_mapping(source, field="theme selection source", keys=expected_source_keys)
    if not isinstance(source["value"], str) or not source["value"]:
        raise ThemeError("theme selection source.value must be a non-empty string.")
    if source["kind"] == "file":
        digest = source["sha256"]
        if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
            raise ThemeError("theme selection source.sha256 must be a lowercase SHA-256.")
        source_path = Path(source["value"])
        if not source_path.is_absolute() or source_path.suffix.lower() not in {".yaml", ".yml"}:
            raise ThemeError("theme selection file source must be an absolute YAML path.")
        return theme_from_payload(data["theme"], allow_builtin_name=False)
    source_name = source["value"]
    if source_name not in BUILTIN_THEMES:
        raise ThemeError("theme selection builtin source names an unknown theme.")
    selected = theme_from_payload(data["theme"])
    if selected != BUILTIN_THEMES[source_name]:
        raise ThemeError("theme selection builtin snapshot does not match its source.")
    return selected


def render_theme_preview(
    theme: SemanticTheme,
    *,
    no_color: bool | None = None,
    environ: Mapping[str, str] | None = None,
    width: int = 88,
) -> str:
    """Render literal semantic swatches using the DYEC-local presentation adapter."""

    presentation = DyecPresentation(theme, no_color=no_color, environ=environ)
    swatches = []
    for role in SEMANTIC_ROLES:
        label = Text()
        label.append(f"{role:<12}", style=f"dyec.{role}" if not presentation.no_color else "")
        label.append(f" {theme.color(role)}")
        swatches.append(Panel(label, border_style=f"dyec.{role}"))
    title = Text(f"DYEC theme: {theme.name}", style="dyec.accent")
    return presentation.render(title, Columns(swatches, equal=True, expand=True), width=width)


_SUPPORTED_TERM_PROGRAMS = MappingProxyType(
    {
        "Apple_Terminal": "Apple Terminal",
        "iTerm.app": "iTerm2",
        "WezTerm": "WezTerm",
        "vscode": "Visual Studio Code terminal",
        "ghostty": "Ghostty",
        "Alacritty": "Alacritty",
        "Hyper": "Hyper",
    }
)


def supported_terminal(
    *, environ: Mapping[str, str] | None = None, stream: TextIO | None = None
) -> str:
    """Fail closed unless a direct terminal with known OSC 11/111 support is present."""

    values = os.environ if environ is None else environ
    output = sys.stdout if stream is None else stream
    if not hasattr(output, "isatty") or not output.isatty():
        raise ThemeError("Terminal tint requires an interactive TTY on standard output.")
    if values.get("TMUX") or values.get("STY"):
        raise ThemeError(
            "Terminal tint is not supported through tmux or screen; run it in the direct terminal."
        )
    program = values.get("TERM_PROGRAM", "")
    if program in _SUPPORTED_TERM_PROGRAMS:
        return _SUPPORTED_TERM_PROGRAMS[program]
    if values.get("KITTY_WINDOW_ID"):
        return "kitty"
    term = values.get("TERM", "")
    if term == "xterm" or term.startswith("xterm-"):
        return "xterm"
    raise ThemeError(
        "Terminal tint requires a supported direct terminal "
        f"({', '.join(_SUPPORTED_TERM_PROGRAMS)}; kitty; xterm)."
    )


def terminal_background_sequence(color: str) -> str:
    """Return an OSC 11 background-color sequence for one validated color."""

    if _HEX_COLOR.fullmatch(color) is None:
        raise ThemeError("Terminal background color must be a #RRGGBB value.")
    return f"\x1b]11;{color.upper()}\x1b\\"


def terminal_restore_sequence() -> str:
    """Return the OSC 111 reset-to-terminal-default sequence."""

    return "\x1b]111\x1b\\"


def apply_terminal_tint(
    theme: SemanticTheme,
    *,
    environ: Mapping[str, str] | None = None,
    stream: TextIO | None = None,
) -> str:
    """Explicitly apply only the selected theme's terminal background."""

    values = os.environ if environ is None else environ
    if no_color_requested(values):
        raise ThemeError("NO_COLOR is set; terminal tint apply is disabled.")
    output = sys.stdout if stream is None else stream
    terminal = supported_terminal(environ=values, stream=output)
    output.write(terminal_background_sequence(theme.color("background")))
    output.flush()
    return terminal


def restore_terminal_tint(
    *,
    environ: Mapping[str, str] | None = None,
    stream: TextIO | None = None,
) -> str:
    """Explicitly restore the direct terminal's configured default background."""

    output = sys.stdout if stream is None else stream
    terminal = supported_terminal(environ=environ, stream=output)
    output.write(terminal_restore_sequence())
    output.flush()
    return terminal


def _usage_error(exc: Exception) -> click.UsageError:
    return click.UsageError(str(exc))


def theme_list_command() -> None:
    """List the four built-in DYEC semantic color themes."""

    try:
        selected = load_selected_theme()
    except (ThemeError, OSError) as exc:
        raise _usage_error(exc) from exc
    for name in BUILTIN_THEMES:
        marker = "*" if name == selected.name else " "
        typer.echo(f"{marker} {name}")
    if selected.name not in BUILTIN_THEMES:
        typer.echo(f"* {selected.name} (custom)")


def theme_preview_command(
    theme: str = typer.Argument(..., help="Built-in theme name or absolute custom YAML path."),
) -> None:
    """Preview one theme without selecting or applying it."""

    try:
        selected = resolve_theme(theme)
        typer.echo(
            render_theme_preview(
                selected,
                no_color=no_color_requested() or not sys.stdout.isatty(),
            ),
            nl=False,
        )
    except (ThemeError, OSError) as exc:
        raise _usage_error(exc) from exc


def theme_set_command(
    theme: str = typer.Argument(..., help="Built-in theme name or absolute custom YAML path."),
) -> None:
    """Persist one theme selection; do not alter terminal colors."""

    try:
        selected, path = set_selected_theme(theme)
    except (ThemeError, OSError) as exc:
        raise _usage_error(exc) from exc
    typer.echo(f"Selected DYEC theme {selected.name!r} in {path}.")


def theme_terminal_apply_command(
    theme: str = typer.Argument(..., help="Built-in theme name or absolute custom YAML path."),
) -> None:
    """Explicitly apply one theme's background to a supported direct terminal."""

    try:
        selected = resolve_theme(theme)
        terminal = apply_terminal_tint(selected)
    except (ThemeError, OSError) as exc:
        raise _usage_error(exc) from exc
    typer.echo(f"Applied {selected.name!r} background to {terminal}.")


def theme_terminal_restore_command() -> None:
    """Explicitly restore the supported direct terminal's default background."""

    try:
        terminal = restore_terminal_tint()
    except (ThemeError, OSError) as exc:
        raise _usage_error(exc) from exc
    typer.echo(f"Restored the default background for {terminal}.")
