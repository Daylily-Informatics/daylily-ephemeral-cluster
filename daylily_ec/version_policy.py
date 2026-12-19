"""Command-scoped DYEC version compatibility policy."""

from __future__ import annotations

import sys
import os
from contextvars import ContextVar

_strict: ContextVar[bool | None] = ContextVar("dyec_strict", default=None)
_warnings: ContextVar[tuple[str, ...]] = ContextVar("dyec_version_warnings", default=())


def reset_version_policy() -> None:
    _strict.set(None)
    _warnings.set(())


def set_strict_version_checks(value: bool) -> None:
    _strict.set(bool(value))
    os.environ["DYEC_STRICT_VERSION_CHECKS"] = "1" if value else "0"


def strict_version_checks() -> bool:
    value = _strict.get()
    return value if value is not None else os.environ.get("DYEC_STRICT_VERSION_CHECKS") == "1"


def version_warnings() -> list[str]:
    return list(_warnings.get())


def check_version(condition: bool, message: str, *, error_type=RuntimeError) -> bool:
    """Warn loudly and continue by default; strict commands retain rejection."""
    if condition:
        return True
    if strict_version_checks():
        raise error_type(message)
    if message not in _warnings.get():
        _warnings.set((*_warnings.get(), message))
        print(
            "!!! DYEC VERSION WARNING — CONTINUING !!!\n"
            + message
            + "\nVersion compatibility is UNVERIFIED. Use dyec --dyec-strict to fail instead.",
            file=sys.stderr,
            flush=True,
        )
    return False
