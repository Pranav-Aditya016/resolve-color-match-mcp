"""Connection layer for the DaVinci Resolve scripting API."""
from __future__ import annotations

import contextlib
import os
import sys
from typing import Any, Callable

_DEFAULT_LIB = r"C:\Program Files\Blackmagic Design\DaVinci Resolve\fusionscript.dll"

MSG_MODULE_MISSING = "DaVinci Resolve scripting module not found — is Resolve 21 installed?"
MSG_NOT_RUNNING = (
    "Can't reach DaVinci Resolve. Make sure it's running, then in Resolve choose "
    "Workspace → Scripts → ColorMatch Bridge (free version; once per Resolve session). "
    "On Resolve Studio you can instead set Preferences → System → General → "
    "'External scripting using' to Local."
)
MSG_NO_PROJECT = "No project is open in Resolve."
MSG_NO_TIMELINE = "No timeline is open — open one in the Edit or Color page."


class ResolveError(Exception):
    """Raised with a user-facing message."""


def configure_environment() -> None:
    """Set Resolve scripting env vars (if unset) and expose its Modules dir."""
    program_data = os.environ.get("PROGRAMDATA", r"C:\ProgramData")
    default_api = os.path.join(
        program_data, "Blackmagic Design", "DaVinci Resolve", "Support",
        "Developer", "Scripting",
    )
    api = os.environ.setdefault("RESOLVE_SCRIPT_API", default_api)
    os.environ.setdefault("RESOLVE_SCRIPT_LIB", _DEFAULT_LIB)
    modules = os.path.join(api, "Modules")
    if modules not in sys.path:
        sys.path.append(modules)


def _bridge() -> Any:
    from . import bridge_client

    return bridge_client.connect()


def _default_factory() -> Any:
    """External scripting (Studio) first, then the in-Resolve ColorMatch Bridge (free)."""
    configure_environment()
    try:
        import DaVinciResolveScript as dvr  # type: ignore[import-not-found]
    except ImportError as exc:
        app = _bridge()
        if app is None:
            raise ResolveError(MSG_MODULE_MISSING) from exc
        return app
    return dvr.scriptapp("Resolve") or _bridge()


class Connection:
    """Lazily connects to Resolve and reconnects when the handle goes stale."""

    def __init__(self, factory: Callable[[], Any] | None = None) -> None:
        self._factory = factory or _default_factory
        self._resolve: Any = None

    def _alive(self) -> bool:
        if self._resolve is None:
            return False
        try:
            return self._resolve.GetVersionString() is not None
        except Exception:
            return False

    def resolve(self) -> Any:
        if not self._alive():
            self._resolve = None
            with contextlib.redirect_stdout(sys.stderr):  # stdout carries the MCP stream
                app = self._factory()
            if app is None:
                raise ResolveError(MSG_NOT_RUNNING)
            self._resolve = app
        return self._resolve

    def project(self) -> Any:
        manager = self.resolve().GetProjectManager()
        project = manager.GetCurrentProject() if manager else None
        if not project:
            raise ResolveError(MSG_NO_PROJECT)
        return project

    def timeline(self) -> Any:
        timeline = self.project().GetCurrentTimeline()
        if not timeline:
            raise ResolveError(MSG_NO_TIMELINE)
        return timeline
