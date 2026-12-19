from __future__ import annotations

import fcntl
import os
import socket
import stat
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from daylily_ec.overview import build_unavailable_overview_snapshot
from daylily_ec.prompt_status import (
    PromptRefreshLocked,
    PromptStatusError,
    configure_prompt_region,
    load_prompt_cache,
    load_prompt_config,
    prompt_lock_path,
    prompt_refresh_due,
    refresh_prompt_cache,
    render_cached_prompt,
    render_prompt_text,
    render_shell_init,
)
from daylily_ec.themes import BUILTIN_THEMES

NOW = datetime(2026, 9, 4, 14, 0, tzinfo=timezone.utc)


def _configure(path: Path, *, region: str = "us-west-2", label: str = "UW2") -> None:
    configure_prompt_region(profile="daylily", region=region, label=label, path=path)


def _collector(**kwargs):
    return build_unavailable_overview_snapshot(
        profile=kwargs["profile"],
        region=kwargs["region"],
        label=kwargs["label"],
        now=kwargs["now"],
    )


def test_prompt_configuration_is_ordered_private_atomic_and_strict(tmp_path):
    config = tmp_path / "config" / "prompt-v1.yaml"
    _configure(config)
    _configure(config, region="us-east-1", label="UE1")
    _configure(config, region="us-west-2", label="WEST")

    rows = load_prompt_config(config)
    assert [(row.region, row.label) for row in rows] == [
        ("us-west-2", "WEST"),
        ("us-east-1", "UE1"),
    ]
    assert stat.S_IMODE(config.stat().st_mode) == 0o600
    assert not list(config.parent.glob("*.tmp"))
    with pytest.raises(PromptStatusError, match="already assigned"):
        _configure(config, region="eu-west-1", label="UE1")


def test_refresh_is_single_writer_atomic_private_and_marks_collector_failure_unknown(tmp_path):
    config = tmp_path / "config.yaml"
    cache = tmp_path / "cache" / "prompt-v1.json"
    _configure(config)

    def broken_collector(**_kwargs):
        raise RuntimeError("secret provider detail")

    payload = refresh_prompt_cache(
        config_path=config,
        cache_path=cache,
        collect_snapshot=broken_collector,
        load_theme=lambda: BUILTIN_THEMES["midnight"],
        now=NOW,
    )

    assert payload["regions"][0]["metrics"]["cluster_burn_hourly_usd"] is None
    assert payload["regions"][0]["metrics"]["active_clusters"] is None
    assert "secret provider detail" not in cache.read_text(encoding="utf-8")
    assert stat.S_IMODE(cache.stat().st_mode) == 0o600
    assert stat.S_IMODE(prompt_lock_path(cache).stat().st_mode) == 0o600
    assert not list(cache.parent.glob("*.tmp"))

    descriptor = os.open(prompt_lock_path(cache), os.O_RDWR)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(PromptRefreshLocked, match="already running"):
            refresh_prompt_cache(
                config_path=config,
                cache_path=cache,
                collect_snapshot=_collector,
                load_theme=lambda: BUILTIN_THEMES["midnight"],
                now=NOW,
            )
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def test_refresh_due_checks_age_and_exact_configuration(tmp_path):
    config = tmp_path / "config.yaml"
    cache = tmp_path / "cache.json"
    _configure(config)
    refresh_prompt_cache(
        config_path=config,
        cache_path=cache,
        collect_snapshot=_collector,
        load_theme=lambda: BUILTIN_THEMES["midnight"],
        now=NOW,
    )

    assert prompt_refresh_due(cache, config_path=config, now=NOW + timedelta(minutes=14)) is False
    assert prompt_refresh_due(cache, config_path=config, now=NOW + timedelta(minutes=15)) is True
    _configure(config, region="us-west-2", label="WEST")
    assert prompt_refresh_due(cache, config_path=config, now=NOW + timedelta(minutes=1)) is True


def test_renderer_is_local_only_and_unknown_cost_renders_question_mark(tmp_path, monkeypatch):
    config = tmp_path / "config.yaml"
    cache = tmp_path / "cache.json"
    _configure(config)
    refresh_prompt_cache(
        config_path=config,
        cache_path=cache,
        collect_snapshot=_collector,
        load_theme=lambda: BUILTIN_THEMES["daylight"],
        now=NOW,
    )

    def network_forbidden(*_args, **_kwargs):
        raise AssertionError("prompt renderer attempted network access")

    monkeypatch.setattr(socket, "socket", network_forbidden)
    text = render_cached_prompt(cache, now=NOW + timedelta(minutes=15))
    assert "UW2::?::?::$?/h::" in text
    assert "STALE" in text
    assert "secret" not in text

    payload = load_prompt_cache(cache, now=NOW)
    assert payload["prompt_presentation"]["theme"]["name"] == "daylight"
    assert render_prompt_text(payload, now=NOW).startswith("UW2::?::?::$?/h::")

    styled = render_prompt_text(payload, now=NOW, styled=True, environ={})
    assert "\x1b[" in styled
    assert "UW2" in styled
    assert "$?/h" in styled
    no_color = render_prompt_text(
        payload,
        now=NOW,
        styled=True,
        environ={"NO_COLOR": "1"},
    )
    assert "\x1b[" not in no_color
    assert no_color == render_prompt_text(payload, now=NOW)


def test_styled_renderer_uses_only_the_theme_snapshot_in_the_prompt_cache(tmp_path, monkeypatch):
    config = tmp_path / "config.yaml"
    cache = tmp_path / "cache.json"
    _configure(config)
    refresh_prompt_cache(
        config_path=config,
        cache_path=cache,
        collect_snapshot=_collector,
        load_theme=lambda: BUILTIN_THEMES["high-contrast"],
        now=NOW,
    )

    def theme_file_forbidden(*_args, **_kwargs):
        raise AssertionError("prompt renderer consulted the theme-selection file")

    monkeypatch.setattr("daylily_ec.themes.load_selected_theme", theme_file_forbidden)
    assert "\x1b[" in render_cached_prompt(cache, now=NOW, styled=True, environ={})

    raw = cache.read_text(encoding="utf-8")
    cache.write_text(raw.replace("dyec.prompt.presentation.v1", "invalid.v0"), encoding="utf-8")
    with pytest.raises(PromptStatusError, match="presentation schema_version"):
        load_prompt_cache(cache, now=NOW)


def test_cache_symlinks_are_rejected_even_before_first_refresh(tmp_path):
    target = tmp_path / "missing"
    link = tmp_path / "prompt-v1.json"
    link.symlink_to(target)
    with pytest.raises(PromptStatusError, match="symbolic link"):
        render_cached_prompt(link, now=NOW)


@pytest.mark.parametrize("shell", ["zsh", "bash"])
def test_shell_init_is_syntax_valid_opt_in_and_does_not_override_prompt(shell, tmp_path):
    executable = "/bin/zsh" if shell == "zsh" else "/bin/bash"
    if not Path(executable).is_file():
        pytest.skip(f"{executable} is unavailable")
    snippet = render_shell_init(
        shell,
        prompt=True,
        python_executable=sys.executable,
        dyec_executable="/usr/bin/true",
    )
    script = tmp_path / f"dyec.{shell}"
    script.write_text(snippet, encoding="utf-8")

    assert "PS1=" not in snippet
    assert "RPROMPT=" not in snippet
    assert "prompt refresh" in snippet
    assert "render_cached_prompt(styled=True)" in snippet
    completed = subprocess.run(
        [executable, "-n", str(script)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr


def test_shell_hooks_preserve_existing_hooks_and_are_idempotent(tmp_path):
    zsh = Path("/bin/zsh")
    bash = Path("/bin/bash")
    if not zsh.is_file() or not bash.is_file():
        pytest.skip("zsh and bash are required")
    zsh_script = tmp_path / "dyec.zsh"
    bash_script = tmp_path / "dyec.bash"
    zsh_script.write_text(
        render_shell_init(
            "zsh",
            prompt=True,
            python_executable=sys.executable,
            dyec_executable="/usr/bin/true",
        ),
        encoding="utf-8",
    )
    bash_script.write_text(
        render_shell_init(
            "bash",
            prompt=True,
            python_executable=sys.executable,
            dyec_executable="/usr/bin/true",
        ),
        encoding="utf-8",
    )

    zsh_result = subprocess.run(
        [
            str(zsh),
            "-c",
            (
                f"precmd_functions=(legacy); source {zsh_script}; source {zsh_script}; "
                "print -r -- ${(j:,:)precmd_functions}"
            ),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert zsh_result.stdout.strip() == "legacy,__dyec_prompt_precmd"

    bash_result = subprocess.run(
        [
            str(bash),
            "-c",
            (
                f"PROMPT_COMMAND=legacy; source {bash_script}; source {bash_script}; "
                "printf '%s' \"$PROMPT_COMMAND\""
            ),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert bash_result.stdout == "legacy; __dyec_prompt_precmd"
