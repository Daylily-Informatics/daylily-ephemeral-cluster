from __future__ import annotations

import inspect

from rich.panel import Panel
from rich.text import Text

import daylily_ec.presentation as presentation_module
from daylily_ec.presentation import SEMANTIC_ROLES, DyecPresentation
from daylily_ec.themes import BUILTIN_THEMES


def test_presentation_uses_one_complete_semantic_palette() -> None:
    presentation = DyecPresentation(BUILTIN_THEMES["midnight"], no_color=False)

    assert set(presentation.theme.colors) == set(SEMANTIC_ROLES)
    assert presentation.rich_style("ok") == "#3FB950"
    assert presentation.prompt_toolkit_style() is not None

    rendered = presentation.render(
        Panel(Text("healthy", style="dyec.ok"), border_style="dyec.border"),
        width=60,
    )
    assert "healthy" in rendered
    assert "\x1b[" in rendered


def test_no_color_removes_ansi_but_preserves_text(monkeypatch) -> None:
    monkeypatch.setenv("NO_COLOR", "")
    presentation = DyecPresentation(BUILTIN_THEMES["midnight"])

    rendered = presentation.render(Text("warning", style="dyec.warning"), width=60)

    assert rendered == "warning\n"
    assert "\x1b" not in rendered


def test_presentation_adapter_does_not_import_cli_core_yo() -> None:
    source = inspect.getsource(presentation_module)

    assert "cli_core_yo" not in source
    assert "cli-core-yo" in source  # Boundary is documented, not imported.
