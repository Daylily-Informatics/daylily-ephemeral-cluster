"""DYEC-local semantic presentation primitives.

The adapter deliberately owns presentation only.  It does not import AWS
helpers, execute commands, or extend ``cli-core-yo``.  Rich and
prompt-toolkit consume the same semantic palette so text, previews, and the
cockpit cannot drift into separate color vocabularies.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from io import StringIO
from types import MappingProxyType
from typing import Any, TextIO

from prompt_toolkit.styles import Style
from rich.console import Console
from rich.text import Text
from rich.theme import Theme as RichTheme

SEMANTIC_ROLES = (
    "foreground",
    "background",
    "accent",
    "ok",
    "warning",
    "error",
    "stale",
    "muted",
    "border",
    "highlight",
)


class PresentationError(ValueError):
    """Raised when a semantic presentation contract is invalid."""


@dataclass(frozen=True)
class SemanticTheme:
    """One complete, immutable semantic color palette."""

    name: str
    colors: Mapping[str, str]

    def __post_init__(self) -> None:
        supplied = dict(self.colors)
        missing = sorted(set(SEMANTIC_ROLES) - set(supplied))
        unknown = sorted(set(supplied) - set(SEMANTIC_ROLES))
        if missing or unknown:
            details = []
            if missing:
                details.append(f"missing roles: {', '.join(missing)}")
            if unknown:
                details.append(f"unknown roles: {', '.join(unknown)}")
            raise PresentationError("Invalid semantic theme (" + "; ".join(details) + ").")
        object.__setattr__(self, "colors", MappingProxyType(supplied))

    def color(self, role: str) -> str:
        """Return the exact color assigned to a known semantic role."""

        try:
            return self.colors[role]
        except KeyError as exc:
            raise PresentationError(f"Unknown semantic presentation role: {role}") from exc

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON/YAML-safe representation."""

        return {
            "schema_version": "dyec.theme.v1",
            "name": self.name,
            "colors": {role: self.colors[role] for role in SEMANTIC_ROLES},
        }


def no_color_requested(environ: Mapping[str, str] | None = None) -> bool:
    """Honor the standard presence-based ``NO_COLOR`` convention."""

    values = os.environ if environ is None else environ
    return "NO_COLOR" in values


class DyecPresentation:
    """Translate one semantic theme into Rich and prompt-toolkit styles."""

    def __init__(
        self,
        theme: SemanticTheme,
        *,
        no_color: bool | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self.theme = theme
        self.no_color = no_color_requested(environ) if no_color is None else bool(no_color)

    def rich_style(self, role: str) -> str:
        """Return a Rich style expression, or no style when color is disabled."""

        color = self.theme.color(role)
        return "" if self.no_color else color

    def rich_theme(self) -> RichTheme:
        """Build the Rich theme used by all DYEC-local rendered surfaces."""

        return RichTheme(
            {f"dyec.{role}": self.rich_style(role) for role in SEMANTIC_ROLES},
            inherit=False,
        )

    def prompt_toolkit_style(self) -> Style:
        """Build the equivalent prompt-toolkit semantic style."""

        styles = {f"dyec.{role}": self.rich_style(role) for role in SEMANTIC_ROLES}
        return Style.from_dict(styles)

    def text(self, value: object, role: str = "foreground") -> Text:
        """Create literal Rich text without interpreting operator data as markup."""

        return Text(str(value), style=f"dyec.{role}" if not self.no_color else "")

    def console(
        self,
        *,
        file: TextIO | None = None,
        width: int | None = None,
        force_terminal: bool | None = None,
    ) -> Console:
        """Create a console with deterministic semantic styles."""

        resolved_force_terminal = force_terminal
        if resolved_force_terminal is None and self.no_color:
            resolved_force_terminal = False
        return Console(
            file=file,
            width=width,
            theme=self.rich_theme(),
            no_color=self.no_color,
            color_system=None if self.no_color else "truecolor",
            force_terminal=resolved_force_terminal,
            highlight=False,
        )

    def render(self, *renderables: object, width: int = 100) -> str:
        """Render Rich objects for prompt-toolkit, with ANSI only when enabled."""

        buffer = StringIO()
        console = self.console(
            file=buffer,
            width=max(40, int(width)),
            force_terminal=not self.no_color,
        )
        for renderable in renderables:
            console.print(renderable)
        return buffer.getvalue()
