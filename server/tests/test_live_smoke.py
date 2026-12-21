"""The live smoke script must stay read-only, and must run end to end (here: on the fakes)."""
import re
import runpy
import sys
import types
from pathlib import Path

import pytest

from fakes import FakeItem, FakeMediaPoolItem, FakeProject, FakeResolve, FakeTimeline

SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "live_smoke.py"
MUTATING = ("SetLUT", "SetCDL", "ResetAllGrades", "ApplyGradeFromDRX", "OpenPage", "SetSetting",
            "SetNodeEnabled", "SetCurrentTimecode", "SetClipProperty", "GrabStill",
            "ExportStills", "DeleteStills", "RefreshLUTList")


def test_smoke_script_makes_no_mutating_calls():
    source = SCRIPT.read_text(encoding="utf-8")
    code = source.split('"""', 2)[2]  # skip the docstring, which names what it avoids
    for name in MUTATING:
        assert not re.search(rf"\b{name}\b", code), name


def test_smoke_script_runs_on_fakes(tmp_path, monkeypatch, capsys):
    item = FakeItem("A001", 0, 100, nodes=["Balance", ""],
                    media=FakeMediaPoolItem({"Gamma": "Rec.2100 HLG"}))
    item.graph.luts[1] = "x.cube"
    timeline = FakeTimeline(tracks={1: [item]}, current=item)
    resolve = FakeResolve(project=FakeProject(timeline=timeline), page="color")
    resolve.GetProductName = lambda: "DaVinci Resolve"
    resolve.project.GetName = lambda: "Proj"
    timeline.GetName = lambda: "TL"
    module = types.ModuleType("DaVinciResolveScript")
    module.scriptapp = lambda name: resolve
    monkeypatch.setitem(sys.modules, "DaVinciResolveScript", module)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local app"))
    with pytest.raises(SystemExit) as exit_:
        runpy.run_path(str(SCRIPT), run_name="__main__")
    out = capsys.readouterr().out
    assert exit_.value.code == 0, out
    assert "FAIL" not in out
    assert "Rec.2100 HLG" in out and "x.cube" in out
    assert (tmp_path / "local app" / "resolve_color_mcp" / "smoke" / "with space"
            / "smoke frame.png").is_file()
    assert not [c for c in resolve.calls if c[0] == "OpenPage"]
    assert not item.graph.calls and not [c for c in item.calls if c[0] == "SetCDL"]
