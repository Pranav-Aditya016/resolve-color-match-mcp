import asyncio
import base64
import io

import numpy as np
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from PIL import Image

from fakes import FakeItem, FakeProject, FakeResolve, FakeTimeline
from resolve_color_mcp import workflow
from resolve_color_mcp.resolve_api import Connection
from resolve_color_mcp.server import build_server

TOOLS = {"resolve_status", "list_clips", "grab_frame", "setup_node_template",
         "match_to_reference", "adjust_trim", "apply_match_to_clips", "reset_clip_grade"}


def _image(seed, tint, size=(64, 36)):
    rng = np.random.default_rng(seed)
    arr = np.clip((rng.random((size[1], size[0], 3)) * 0.7 + 0.15) * np.array(tint), 0, 1)
    return Image.fromarray((arr * 255).astype("uint8"))


def run(coro):
    return asyncio.run(coro)


def call(server, name, **args):
    return run(server.call_tool(name, args))


def make_server(tmp_path, nodes=("Balance", "Match LUT", "Look Trim"), image=None):
    template = tmp_path / "ColorMatch_3node.drx"
    template.write_bytes(b"drx")
    workflow.TEMPLATE_PATH = template
    item = FakeItem("A001", 0, 100, nodes=list(nodes))
    timeline = FakeTimeline(tracks={1: [item]}, timecode="00:00:00:00")
    timeline.current = item
    project = FakeProject(timeline=timeline, image=image or _image(1, (1.0, 0.9, 0.8)))
    resolve = FakeResolve(project=project)
    server = build_server(Connection(factory=lambda: resolve), work_dir=tmp_path / "work")
    return server, resolve, item


@pytest.fixture(autouse=True)
def restore_template():
    old = workflow.TEMPLATE_PATH
    yield
    workflow.TEMPLATE_PATH = old


@pytest.fixture
def reference(tmp_path):
    path = tmp_path / "ref dir" / "reference.png"
    path.parent.mkdir()
    _image(2, (0.8, 0.95, 1.0)).save(path)
    return path


def test_tools_registered(tmp_path):
    server, _, _ = make_server(tmp_path)
    tools = run(server.list_tools())
    assert {t.name for t in tools} == TOOLS
    assert all(t.description and len(t.description) > 40 for t in tools)
    match = next(t for t in tools if t.name == "match_to_reference")
    assert "clip:<track>:<index>" in match.input_schema["properties"]["reference"]["description"]


def test_resolve_error_becomes_tool_error(tmp_path):
    server = build_server(Connection(factory=lambda: None), work_dir=tmp_path)
    with pytest.raises(ToolError, match="External scripting"):
        call(server, "resolve_status")
    with pytest.raises(ToolError, match="External scripting"):
        call(server, "list_clips")


def test_resolve_status(tmp_path):
    server, _, _ = make_server(tmp_path)
    result = call(server, "resolve_status")
    text = result.content[0].text
    assert "21.0.0.1" in text and "edit" in text and "A001" in text
    assert "ColorMatch" in text


def test_match_returns_three_images(tmp_path, reference):
    server, _, _ = make_server(tmp_path)
    result = call(server, "match_to_reference", reference=str(reference))
    kinds = [c.type for c in result.content]
    assert kinds == ["image", "image", "image", "text"]
    assert all(c.mime_type == "image/png" for c in result.content[:3])
    assert '"status": "done"' in result.content[3].text
    assert "reference" in result.content[3].text


def test_needs_confirmation_is_text_only(tmp_path, reference):
    server, _, item = make_server(tmp_path)
    item.graph.wheels[1] = "lift"
    result = call(server, "match_to_reference", reference=str(reference))
    assert [c.type for c in result.content] == ["text"]
    assert 'on_existing="replace"' in result.content[0].text
    assert "ask" in result.content[0].text.lower()


def test_images_are_downscaled(tmp_path, reference):
    big = _image(3, (1, 1, 1), size=(2400, 1200))
    server, _, _ = make_server(tmp_path, image=big)
    result = call(server, "grab_frame", clip="current")
    img = Image.open(io.BytesIO(base64.b64decode(result.content[0].data)))
    assert img.format == "PNG" and max(img.size) == 1024 and img.size == (1024, 512)


def test_adjust_trim_returns_image(tmp_path, reference):
    server, _, _ = make_server(tmp_path)
    call(server, "match_to_reference", reference=str(reference))
    result = call(server, "adjust_trim", exposure=0.3, warmth=0.2)
    assert [c.type for c in result.content] == ["image", "text"]


def test_apply_and_reset(tmp_path, reference):
    server, _, _ = make_server(tmp_path)
    match = call(server, "match_to_reference", reference=str(reference))
    import json
    lut = json.loads(match.content[3].text)["lut_path"]
    res = call(server, "apply_match_to_clips", lut_path=lut, clips=["1:1"], on_existing="replace")
    assert '"done"' in res.content[0].text
    res = call(server, "reset_clip_grade", clip="current")
    assert "reset" in res.content[0].text.lower()


def test_setup_node_template_reports_ready(tmp_path):
    server, _, _ = make_server(tmp_path)
    res = call(server, "setup_node_template")
    assert '"ready"' in res.content[0].text


def test_unexpected_exception_is_readable(tmp_path):
    server, resolve, _ = make_server(tmp_path)

    def boom(*a, **k):
        raise OSError("disk exploded")
    resolve.GetCurrentPage = boom
    with pytest.raises(ToolError, match=r"OSError: disk exploded"):
        call(server, "resolve_status")


def test_bad_reference_path_is_readable(tmp_path):
    server, _, _ = make_server(tmp_path)
    with pytest.raises(ToolError) as exc:
        call(server, "match_to_reference", reference=str(tmp_path / "nope.png"))
    assert "nope.png" in str(exc.value) or "Error" in str(exc.value)
    assert str(exc.value) != "Error executing tool match_to_reference"


def test_bad_arguments_are_readable(tmp_path, reference):
    server, _, _ = make_server(tmp_path)
    with pytest.raises(ToolError, match="on_existing"):
        call(server, "match_to_reference", reference=str(reference), on_existing="maybe")
    with pytest.raises(ToolError, match="strength"):
        call(server, "match_to_reference", reference=str(reference), strength=2)
    with pytest.raises(ToolError):
        call(server, "grab_frame", clip="banana")


def test_factory_stdout_goes_to_stderr(tmp_path, capsys):
    resolve = FakeResolve(project=FakeProject(timeline=FakeTimeline(tracks={1: []})))

    def noisy():
        print("Resolve says hi")
        return resolve
    server = build_server(Connection(factory=noisy), work_dir=tmp_path)
    call(server, "list_clips")
    out = capsys.readouterr()
    assert out.out == ""
    assert "Resolve says hi" in out.err


def test_status_ref_present_when_unmatched(tmp_path):
    server, resolve, item = make_server(tmp_path)
    timeline = resolve.GetProjectManager().GetCurrentProject().GetCurrentTimeline()
    timeline.current = FakeItem("Stray", 500, 600, nodes=["Balance", "Match LUT", "Look Trim"])
    assert '"ref": null' in call(server, "resolve_status").content[0].text


@pytest.mark.parametrize("args", [{"saturation": 4.5}, {"saturation": -1}, {"contrast": -0.9},
                                  {"contrast": 2.5}, {"exposure": 5}, {"warmth": -6},
                                  {"tint": 6}])
def test_adjust_trim_bounds(tmp_path, reference, args):
    server, _, item = make_server(tmp_path)
    call(server, "match_to_reference", reference=str(reference))
    before = len([c for c in item.calls if c[0] == "SetCDL"])
    with pytest.raises(ToolError, match=next(iter(args))):
        call(server, "adjust_trim", **args)
    assert len([c for c in item.calls if c[0] == "SetCDL"]) == before


def test_status_ref_uses_unique_id(tmp_path):
    server, resolve, item = make_server(tmp_path)
    timeline = resolve.GetProjectManager().GetCurrentProject().GetCurrentTimeline()
    twin = FakeItem("A001", 0, 100, nodes=["Balance", "Match LUT", "Look Trim"], uid="uid-twin")  # same name and start
    timeline.tracks[2] = [twin]
    timeline.current = twin
    assert '"ref": "2:1"' in call(server, "resolve_status").content[0].text


def test_no_dead_guarded_helper():
    import inspect

    from resolve_color_mcp import server as srv
    assert "guarded" not in inspect.getsource(srv)
