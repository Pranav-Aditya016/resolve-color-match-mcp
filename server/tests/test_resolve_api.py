import builtins
import os
import sys
import types

import pytest

from fakes import FakeProject, FakeResolve, FakeTimeline
from resolve_color_mcp import resolve_api
from resolve_color_mcp.resolve_api import Connection, ResolveError


def test_not_running_message(monkeypatch):
    fake_mod = types.SimpleNamespace(scriptapp=lambda name: None)
    monkeypatch.setitem(sys.modules, "DaVinciResolveScript", fake_mod)
    monkeypatch.setattr(resolve_api, "configure_environment", lambda: None)
    monkeypatch.setattr(resolve_api, "_bridge", lambda: None)
    with pytest.raises(ResolveError) as e:
        Connection().resolve()
    assert str(e.value) == (
        "Can't reach DaVinci Resolve. Make sure it's running, then in Resolve choose "
        "Workspace → Scripts → ColorMatch Bridge (free version; once per Resolve session). "
        "On Resolve Studio you can instead set Preferences → System → General → "
        "'External scripting using' to Local."
    )


def test_module_missing_message(monkeypatch):
    monkeypatch.delitem(sys.modules, "DaVinciResolveScript", raising=False)
    real_import = builtins.__import__

    def fail(name, *a, **k):
        if name == "DaVinciResolveScript":
            raise ImportError("Could not locate module dependencies")
        return real_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", fail)
    monkeypatch.setattr(resolve_api, "configure_environment", lambda: None)
    monkeypatch.setattr(resolve_api, "_bridge", lambda: None)
    with pytest.raises(ResolveError) as e:
        Connection().resolve()
    assert str(e.value) == (
        "DaVinci Resolve scripting module not found — is Resolve 21 installed?"
    )


def test_no_project():
    conn = Connection(lambda: FakeResolve(project=None))
    with pytest.raises(ResolveError) as e:
        conn.project()
    assert str(e.value) == "No project is open in Resolve."


def test_no_timeline():
    conn = Connection(lambda: FakeResolve(project=FakeProject(timeline=None)))
    with pytest.raises(ResolveError) as e:
        conn.timeline()
    assert str(e.value) == "No timeline is open — open one in the Edit or Color page."


def test_timeline_ok():
    tl = FakeTimeline()
    conn = Connection(lambda: FakeResolve(project=FakeProject(timeline=tl)))
    assert conn.timeline() is tl


def test_reconnect_after_stale_handle():
    made = []

    def factory():
        r = FakeResolve()
        made.append(r)
        return r

    conn = Connection(factory)
    first = conn.resolve()
    assert conn.resolve() is first  # cached
    first.fail.add("GetVersionString")
    second = conn.resolve()
    assert second is not first and len(made) == 2


def test_configure_environment_sets_paths(monkeypatch):
    monkeypatch.delenv("RESOLVE_SCRIPT_API", raising=False)
    monkeypatch.delenv("RESOLVE_SCRIPT_LIB", raising=False)
    monkeypatch.setattr(sys, "path", list(sys.path))
    resolve_api.configure_environment()
    resolve_api.configure_environment()  # idempotent
    api = os.environ["RESOLVE_SCRIPT_API"]
    assert "Developer\\Scripting" in api
    assert "fusionscript.dll" in os.environ["RESOLVE_SCRIPT_LIB"]
    modules = os.path.join(api, "Modules")
    assert sys.path.count(modules) == 1


def test_configure_environment_respects_existing(monkeypatch):
    monkeypatch.setenv("RESOLVE_SCRIPT_LIB", "X:\\custom\\fusionscript.dll")
    monkeypatch.setattr(sys, "path", list(sys.path))
    resolve_api.configure_environment()
    assert os.environ["RESOLVE_SCRIPT_LIB"] == "X:\\custom\\fusionscript.dll"
