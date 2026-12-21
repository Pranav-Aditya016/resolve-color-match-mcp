import shutil
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from fakes import FakeItem, FakeMediaPoolItem, FakeProject, FakeResolve, FakeTimeline
from resolve_color_mcp import workflow
from resolve_color_mcp.resolve_api import Connection, ResolveError

FORBIDDEN = set('\\/:*?"<>|')


def _image(seed, tint, w=64, h=36):
    rng = np.random.default_rng(seed)
    arr = np.clip((rng.random((h, w, 3)) * 0.7 + 0.15) * np.array(tint), 0, 1)
    return Image.fromarray((arr * 255).astype("uint8"))


@pytest.fixture
def env(tmp_path, monkeypatch):
    template = tmp_path / "ColorMatch_3node.drx"
    template.write_bytes(b"drx")
    monkeypatch.setattr(workflow, "TEMPLATE_PATH", template)
    reference = tmp_path / "ref dir" / "reference.png"
    reference.parent.mkdir()
    _image(2, (0.8, 0.95, 1.0)).save(reference)
    return tmp_path, reference


def make_conn(items=None, project_settings=None, current=1):
    items = items if items is not None else [
        FakeItem("A001", 0, 100, nodes=["Balance", "Match LUT", "Look Trim"]),
        FakeItem("A002", 100, 200, nodes=["Balance", "Match LUT", "Look Trim"]),
    ]
    timeline = FakeTimeline(tracks={1: items}, timecode="00:00:00:00")
    timeline.current = items[current - 1] if current else None
    project = FakeProject(timeline=timeline, image=_image(1, (1.0, 0.9, 0.8)),
                          settings=project_settings)
    resolve = FakeResolve(project=project)
    return Connection(factory=lambda: resolve), resolve


def names(calls):
    return [c[0] for c in calls]


def cdl_for(item, node):
    return [c[1] for c in item.calls if c[0] == "SetCDL" and c[1]["NodeIndex"] == node]


# --- ask / replace -------------------------------------------------------

def test_existing_grade_asks(env):
    tmp, ref = env
    item = FakeItem("A001", 0, 100, nodes=["Balance", "Match LUT", "Look Trim"])
    item.graph.wheels[1] = "lift"
    conn, _ = make_conn([item])
    r = workflow.match_to_reference(conn, str(ref), work_dir=tmp / "work")
    assert r["status"] == "needs_confirmation"
    assert "on_existing" in r["message"]
    graph_calls = names(item.graph.calls)
    assert "ApplyGradeFromDRX" not in graph_calls
    assert "SetLUT" not in graph_calls
    assert "ResetAllGrades" not in graph_calls
    assert "SetCDL" not in names(item.calls)


def test_replace_runs_full_flow(env):
    tmp, ref = env
    item = FakeItem("A001", 0, 100, nodes=["Balance", "Match LUT", "Look Trim"])
    item.graph.luts[3] = "Some Look.cube"
    conn, resolve = make_conn([item])
    r = workflow.match_to_reference(conn, str(ref), on_existing="replace",
                                    work_dir=tmp / "work")
    assert r["status"] == "done"
    assert "ApplyGradeFromDRX" not in names(item.graph.calls)
    assert "ResetAllGrades" not in names(item.graph.calls)
    assert "other adjustments in these 3 nodes" in r["message"]
    set_luts = [c for c in item.graph.calls if c[0] == "SetLUT"]
    assert len(set_luts) == 1 and set_luts[0][1] == 2
    lut = Path(set_luts[0][2])
    assert lut.parent == workflow.lut_dir() and lut.exists()
    assert r["lut_path"] == str(lut)
    assert "RefreshLUTList" in names(resolve.project.calls)
    (node1,) = cdl_for(item, "1")
    slope = r["balance_cdl"]["slope"]
    assert node1["Slope"] == " ".join(f"{v:.6f}" for v in slope)
    assert set(node1) == {"NodeIndex", "Slope", "Offset", "Power", "Saturation"}
    (node3,) = cdl_for(item, "3")
    assert node3 == workflow.trim_to_cdl()
    for key in ("reference", "before", "after"):
        assert Path(r["images"][key]).is_file()
    assert r["images"]["after"].name == "after.png"
    assert r["images"]["before"].parent == r["images"]["after"].parent
    assert (r["images"]["after"].parent / "preview.png").is_file()
    assert set(r["score"]) == {"match_pct", "sw_before", "sw_after"}
    assert r["source"] == "rec709"


def test_rematch_own_grade_without_asking(env):
    tmp, ref = env
    item = FakeItem("A001", 0, 100, nodes=["Balance", "Match LUT", "Look Trim"])
    conn, _ = make_conn([item])
    first = workflow.match_to_reference(conn, str(ref), work_dir=tmp / "work")
    assert first["status"] == "done"
    assert not workflow.has_existing_grade(item)  # 3 nodes + LUT, but it is ours
    second = workflow.match_to_reference(conn, str(ref), work_dir=tmp / "work")
    assert second["status"] == "done"
    # Resolve reports LUT paths relative to the LUT root: still ours. (Without a record of
    # our last frame it is replaced too, and the message says hand changes went with it.)
    item.graph.luts[2] = "ColorMatch\\A001_12345678.cube"
    shutil.rmtree(tmp / "work" / "state")
    third = workflow.match_to_reference(conn, str(ref), work_dir=tmp / "work")
    assert third["status"] == "done"
    assert ("Replaced the previous ColorMatch grade (including any manual changes to "
            "nodes 1/3).") in third["message"]
    # Same labels but a LUT from elsewhere: not ours, so ask.
    item.graph.luts[2] = "Film Looks\\Rec709 Kodak.cube"
    assert workflow.match_to_reference(
        conn, str(ref), work_dir=tmp / "work")["status"] == "needs_confirmation"


def test_has_existing_grade_rules():
    assert not workflow.has_existing_grade(FakeItem(nodes=["Balance", "Match LUT", "Look Trim"]))
    assert workflow.has_existing_grade(FakeItem(nodes=["look trim"]))
    assert workflow.has_existing_grade(FakeItem(nodes=["", ""]))
    assert workflow.has_existing_grade(FakeItem(nodes=["Skin"]))
    item = FakeItem(nodes=["Balance", "Match LUT", "Look Trim"])
    item.graph.luts[1] = "x.cube"
    assert workflow.has_existing_grade(item)


def test_single_node_hand_grade_asks(env):
    tmp, ref = env
    item = FakeItem("A001", 0, 100, nodes=["Balance", "Match LUT", "Look Trim"])
    item.graph.tools[1] = ["Primaries"]
    conn, _ = make_conn([item])
    r = workflow.match_to_reference(conn, str(ref), work_dir=tmp / "work")
    assert r["status"] == "needs_confirmation"
    assert not {"ResetAllGrades", "ApplyGradeFromDRX", "SetLUT"} & set(names(item.graph.calls))
    assert "SetCDL" not in names(item.calls)


def test_tools_unavailable_but_pixels_identical_proceeds(env):
    tmp, ref = env
    item = FakeItem("A001", 0, 100, nodes=["Balance", "Match LUT", "Look Trim"])
    item.graph.fail.add("GetToolsInNode")
    conn, _ = make_conn([item])
    r = workflow.match_to_reference(conn, str(ref), work_dir=tmp / "work")
    assert r["status"] == "done"

    def boom(index):
        raise RuntimeError("not supported")

    item.graph.fail.clear()
    item.graph.GetToolsInNode = boom
    assert not workflow.has_existing_grade(FakeItem(nodes=["Balance", "Match LUT", "Look Trim"]))


def test_tools_unavailable_and_pixels_differ_asks(env):
    tmp, ref = env
    item = FakeItem("A001", 0, 100, nodes=["Balance", "Match LUT", "Look Trim"])
    item.graph.fail.add("GetToolsInNode")
    item.graph.wheels[1] = "lift"
    conn, _ = make_conn([item])
    r = workflow.match_to_reference(conn, str(ref), work_dir=tmp / "work")
    assert r["status"] == "needs_confirmation"


def _untouched(item):
    assert not {"ResetAllGrades", "ApplyGradeFromDRX", "SetLUT"} & set(names(item.graph.calls))
    assert "SetCDL" not in names(item.calls)
    assert all(item.graph.enabled.values())


def test_hidden_hand_grade_asks(env):
    """Wheel/curve work Resolve doesn't report as a tool is still caught by the pixel check."""
    tmp, ref = env
    item = FakeItem("A001", 0, 100, nodes=["Balance", "Match LUT", "Look Trim"])
    item.graph.wheels[1] = "gain +0.2"
    conn, resolve = make_conn([item])
    assert item.graph.GetToolsInNode(1) == []
    r = workflow.match_to_reference(conn, str(ref), work_dir=tmp / "work")
    assert r["status"] == "needs_confirmation" and "on_existing" in r["message"]
    _untouched(item)
    assert len(list((tmp / "work").glob("*"))) == 0  # nothing left behind for an ask
    lut = workflow.install_lut(conn, "cube", "A001")
    (res,) = workflow.apply_match_to_clips(conn, str(lut), ["1:1"], work_dir=tmp / "work")
    assert res["status"] == "needs_confirmation"
    _untouched(item)


def test_hidden_grade_with_stale_bypass_frame_still_asks(env):
    tmp, ref = env
    item = FakeItem("A001", 0, 100, nodes=["Balance", "Match LUT", "Look Trim"])
    item.graph.wheels[1] = "gain +0.2"
    conn, resolve = make_conn([item])
    resolve.project.stale = 1  # the first bypassed export still shows the grade
    r = workflow.match_to_reference(conn, str(ref), work_dir=tmp / "work")
    assert r["status"] == "needs_confirmation"
    _untouched(item)


def test_blank_clip_uses_bypassed_frame_as_before(env):
    tmp, ref = env
    item = FakeItem("A001", 0, 100, nodes=["Balance", "Match LUT", "Look Trim"])
    conn, resolve = make_conn([item])
    r = workflow.match_to_reference(conn, str(ref), work_dir=tmp / "work")
    exports = [Path(c[1]).name for c in resolve.project.calls
               if c[0] == "ExportCurrentFrameAsStill"]
    assert exports[0] == "graded.png" and exports[-1] == "after.png"
    assert set(exports[1:-1]) == {"before.png"}
    assert r["images"]["before"].name == "before.png"


def test_engine_error_leaves_grade_untouched(env, monkeypatch):
    tmp, ref = env
    item = FakeItem("A001", 0, 100, nodes=["Balance", "Match LUT", "Look Trim"])
    item.graph.wheels[1] = "lift"
    conn, _ = make_conn([item])

    def fail(*a, **k):
        raise ValueError("bad image")

    monkeypatch.setattr(workflow.colormatch_engine, "fit", fail)
    with pytest.raises(ResolveError) as e:
        workflow.match_to_reference(conn, str(ref), on_existing="replace", work_dir=tmp / "work")
    assert "bad image" in str(e.value)
    assert "ResetAllGrades" not in names(item.graph.calls)
    assert item.graph.enabled == {1: True, 2: True, 3: True}
    assert "SetLUT" not in names(item.graph.calls)


def test_non_template_clip_is_never_touched(env):
    """Single node, 2 nodes, other labels: stop with how-to, no reset, no DRX (crashes)."""
    tmp, ref = env
    for nodes in ([""], ["", ""], ["Skin", "", ""]):
        item = FakeItem("A001", 0, 100, nodes=list(nodes))
        conn, _ = make_conn([item])
        for mode in ("ask", "replace"):
            with pytest.raises(ResolveError, match="Alt\\+S twice"):
                workflow.match_to_reference(conn, str(ref), on_existing=mode,
                                            work_dir=tmp / "work")
        assert not {"ResetAllGrades", "ApplyGradeFromDRX", "SetLUT"} & set(names(item.graph.calls))
        assert "SetCDL" not in names(item.calls)


def test_error_while_filling_says_so(env):
    tmp, ref = env
    item = FakeItem("A001", 0, 100, nodes=["Balance", "Match LUT", "Look Trim"])
    item.graph.fail.add("SetLUT")
    conn, _ = make_conn([item])
    with pytest.raises(ResolveError) as e:
        workflow.match_to_reference(conn, str(ref), work_dir=tmp / "work")
    assert "filled in place" in str(e.value)
    assert "node 2" in str(e.value)


def test_before_frame_is_bypassed_before_filling(env):
    tmp, ref = env
    item = FakeItem("A001", 0, 100, nodes=["Balance", "Match LUT", "Look Trim"])
    conn, resolve = make_conn([item])
    order = []
    real_export = resolve.project.ExportCurrentFrameAsStill

    def export(path):
        order.append((Path(path).name, dict(item.graph.enabled), list(item.graph.labels)))
        return real_export(path)

    resolve.project.ExportCurrentFrameAsStill = export
    workflow.match_to_reference(conn, str(ref), on_existing="replace", work_dir=tmp / "work")
    assert order[0] == ("graded.png", {1: True, 2: True, 3: True}, ["Balance", "Match LUT", "Look Trim"])
    name, enabled, labels = order[1]
    assert name == "before.png"
    assert enabled == {1: False, 2: False, 3: False}
    assert item.graph.enabled == {1: True, 2: True, 3: True}


# --- template ----------------------------------------------------------------

def test_template_label_mismatch(env):
    item = FakeItem(nodes=["Balance", "Match LUT", "Look Trim"])

    def wrong(path, mode=0, items=None):
        item.graph.labels = ["Balance", "Grade", "Look Trim"]
        return True

    item.graph.ApplyGradeFromDRX = wrong
    with pytest.raises(ResolveError) as e:
        workflow.apply_template(item)
    assert "Match LUT" in str(e.value) and "Grade" in str(e.value)


def test_template_missing_file(env, tmp_path, monkeypatch):
    monkeypatch.setattr(workflow, "TEMPLATE_PATH", tmp_path / "nope.drx")
    with pytest.raises(ResolveError) as e:
        workflow.apply_template(FakeItem(nodes=["Balance", "Match LUT", "Look Trim"]))
    assert "setup_node_template" in str(e.value)


# --- LUT install ----------------------------------------------------------

def test_sanitize_lut_name(env):
    conn, resolve = make_conn()
    path = workflow.install_lut(conn, "LUT_3D_SIZE 2\n", 'a/b:c*?"<>|.mov')
    assert path.name.endswith(".cube")
    assert not FORBIDDEN & set(path.name)
    assert path.parent == workflow.lut_dir()
    assert path.read_bytes() == b"LUT_3D_SIZE 2\n"
    assert "RefreshLUTList" in names(resolve.project.calls)
    assert workflow.sanitize("name. \x01x. ") == "name. _x"


def test_lut_dir_with_spaces(tmp_path, monkeypatch):
    monkeypatch.setenv("PROGRAMDATA", str(tmp_path / "Some User"))
    conn, _ = make_conn()
    path = workflow.install_lut(conn, "cube", "A001")
    assert path.is_file()
    assert path.parent == (tmp_path / "Some User" / "Blackmagic Design" / "DaVinci Resolve"
                           / "Support" / "LUT" / "ColorMatch")
    assert path.parent.name == "ColorMatch"


def test_refresh_lut_list_failure(env):
    conn, resolve = make_conn()
    resolve.project.fail.add("RefreshLUTList")
    with pytest.raises(ResolveError):
        workflow.install_lut(conn, "cube", "A001")


# --- source detection --------------------------------------------------------

def test_detect_source_hlg():
    conn, _ = make_conn()
    item = FakeItem(media=FakeMediaPoolItem({"Gamma": "Rec.2100 hlg"}))
    assert workflow.detect_source(conn, item) == "hlg"
    item = FakeItem(media=FakeMediaPoolItem({"Input Color Space": "ARIB STD-B67"}))
    assert workflow.detect_source(conn, item) == "hlg"
    assert workflow.detect_source(conn, FakeItem()) == "rec709"


def test_detect_source_managed_project():
    conn, _ = make_conn(project_settings={"colorScienceMode": "davinciYRGBColorManagedv2"})
    item = FakeItem(media=FakeMediaPoolItem({"Gamma": "Hybrid Log Gamma"}))
    assert workflow.detect_source(conn, item) == "rec709"


# --- trim -------------------------------------------------------------------

def test_trim_to_cdl_neutral():
    cdl = workflow.trim_to_cdl()
    assert cdl == {"NodeIndex": "3", "Slope": "1.000000 1.000000 1.000000",
                   "Offset": "0.000000 0.000000 0.000000",
                   "Power": "1.000000 1.000000 1.000000", "Saturation": "1.000000"}
    assert workflow.trim_to_cdl(exposure=2.4)["Slope"] == "2.000000 2.000000 2.000000"
    warm = workflow.trim_to_cdl(warmth=1.0, tint=1.0, contrast=0.1, saturation=0.5)
    assert warm["Slope"] == "1.210000 0.990000 0.990000"
    assert warm["Offset"] == "-0.043500 -0.043500 -0.043500"
    assert warm["Saturation"] == "0.500000"


def test_adjust_trim(env):
    tmp, ref = env
    item = FakeItem("A001", 0, 100, nodes=["Balance", "Match LUT", "Look Trim"])
    conn, _ = make_conn([item])
    workflow.match_to_reference(conn, str(ref), work_dir=tmp / "work")
    r = workflow.adjust_trim(conn, "current", tmp / "work", exposure=1.0, warmth=0.5)
    assert r["after"].is_file()
    assert r["cdl"] == workflow.trim_to_cdl(exposure=1.0, warmth=0.5)
    assert cdl_for(item, "3")[-1] == r["cdl"]


def test_adjust_trim_needs_template(env):
    tmp, _ = env
    conn, _ = make_conn([FakeItem("A001", 0, 100, nodes=[""])])
    with pytest.raises(ResolveError) as e:
        workflow.adjust_trim(conn, "current", tmp / "work", exposure=1.0)
    assert "match_to_reference" in str(e.value)


# --- clips / playhead -----------------------------------------------------

def test_no_clip_under_playhead(env):
    tmp, ref = env
    conn, _ = make_conn(current=None)
    msg = "No clip under the playhead — move it onto a clip or pass a clip like '1:3'."
    with pytest.raises(ResolveError) as e:
        workflow.get_clip(conn, "current")
    assert str(e.value) == msg
    with pytest.raises(ResolveError) as e:
        workflow.match_to_reference(conn, str(ref), work_dir=tmp / "work")
    assert str(e.value) == msg


def test_bad_clip_ref():
    conn, _ = make_conn()
    for ref, (t, i) in {"1:5": (1, 5), "2:1": (2, 1), "1:0": (1, 0)}.items():
        with pytest.raises(ResolveError) as e:
            workflow.get_clip(conn, ref)
        assert str(e.value) == f"No clip at video track {t}, position {i}."
    with pytest.raises(ResolveError):
        workflow.get_clip(conn, "banana")


def test_get_clip_moves_playhead():
    conn, resolve = make_conn()
    item = workflow.get_clip(conn, "1:2")
    assert item.name == "A002"
    timeline = resolve.project.timeline
    # middle of frames 100..200 = frame 150 at 24 fps
    assert timeline.calls[-1] == ("SetCurrentTimecode", "00:00:06:06")
    assert timeline.current is item


def test_timecode_uses_rounded_frame_rate():
    conn, resolve = make_conn()
    resolve.project.timeline.fps = 30
    resolve.project.timeline.settings["timelineFrameRate"] = "29.97"
    workflow.get_clip(conn, "1:2")  # middle frame 150 at 30 fps
    assert resolve.project.timeline.timecode == "00:00:05:00"
    assert workflow.frames_to_timecode(86400 * 24 + 1, 23.976) == "24:00:00:01"


def test_drop_frame_timecode():
    df = workflow.frames_to_timecode
    assert df(1799, 29.97, drop_frame=True) == "00:00:59;29"
    assert df(1800, 29.97, drop_frame=True) == "00:01:00;02"
    assert df(17982, 29.97, drop_frame=True) == "00:10:00;00"
    assert df(107891, 29.97, drop_frame=True) == "00:59:59;29"
    assert df(107892, 29.97, drop_frame=True) == "01:00:00;00"
    assert df(3600, 59.94, drop_frame=True) == "00:01:00;04"
    assert df(1800, 25, drop_frame=True) == "00:01:12:00"  # DF only applies to 30/60
    assert df(1800, 29.97) == "00:01:00:00"


def test_drop_frame_timeline_lands_on_clip():
    items = [FakeItem("A001", 0, 2000, nodes=["Balance", "Match LUT", "Look Trim"]), FakeItem("A002", 2000, 2100, nodes=["Balance", "Match LUT", "Look Trim"])]
    conn, resolve = make_conn(items)
    timeline = resolve.project.timeline
    timeline.fps = 30
    timeline.settings.update(timelineFrameRate="29.97", timelineDropFrameTimecode="1")
    assert workflow.get_clip(conn, "1:2") is items[1]
    assert timeline.timecode == "00:01:08;12"  # frame 2050


def test_drop_frame_from_frame_rate_suffix_and_project():
    items = [FakeItem("A001", 0, 2000, nodes=["Balance", "Match LUT", "Look Trim"]), FakeItem("A002", 2000, 2100, nodes=["Balance", "Match LUT", "Look Trim"])]
    conn, resolve = make_conn(items)
    timeline = resolve.project.timeline
    timeline.fps = 30
    timeline.settings.update(timelineFrameRate="29.97 DF", timelineDropFrameTimecode="0")
    assert workflow.get_clip(conn, "1:2") is items[1]
    assert timeline.timecode == "00:01:08;12"
    timeline.settings = {}  # timeline doesn't say: fall back to the project
    resolve.project.settings.update(timelineFrameRate="29.97", timelineDropFrameTimecode="1")
    assert workflow.get_clip(conn, "1:2") is items[1]
    assert timeline.timecode == "00:01:08;12"


def test_middle_frame_guard_for_zero_length():
    items = [FakeItem("A001", 0, 100, nodes=["Balance", "Match LUT", "Look Trim"]), FakeItem("A002", 100, 100, nodes=["Balance", "Match LUT", "Look Trim"])]
    conn, resolve = make_conn(items)
    with pytest.raises(ResolveError, match="playhead"):
        workflow.get_clip(conn, "1:2")  # lands on frame 100 = no clip; refuses safely
    assert resolve.project.timeline.timecode == "00:00:04:04"


def test_get_clip_opens_color_page_first():
    conn, resolve = make_conn()
    resolve.page = "media"  # playhead calls fail on the Media and Fusion pages
    assert workflow.get_clip(conn, "1:2").name == "A002"
    assert resolve.page == "color"
    resolve.page = "fusion"
    assert workflow.get_clip(conn, "current").name == "A002"
    assert resolve.page == "color"
    resolve.fail.add("OpenPage")
    with pytest.raises(ResolveError, match="Color page"):
        workflow.get_clip(conn, "1:1")


def test_playhead_guard(monkeypatch):
    conn, resolve = make_conn()
    timeline = resolve.project.timeline
    first = timeline.tracks[1][0]

    def lands_wrong(tc):
        timeline.current = first
        return True

    timeline.SetCurrentTimecode = lands_wrong
    with pytest.raises(ResolveError) as e:
        workflow.get_clip(conn, "1:2")
    assert str(e.value) == ("Couldn't move the playhead onto clip 'A002' — check the "
                            "timeline frame rate / timecode.")


def test_list_clips():
    items = [FakeItem("A001", 0, 100, nodes=["Balance", "Match LUT", "Look Trim"]), FakeItem("A002", 100, 200, nodes=["", ""])]
    conn, _ = make_conn(items)
    clips = workflow.list_clips(conn)
    assert clips == [
        {"ref": "1:1", "name": "A001", "track": 1, "index": 1, "start": 0, "end": 100, "nodes": 3},
        {"ref": "1:2", "name": "A002", "track": 1, "index": 2, "start": 100, "end": 200, "nodes": 2},
    ]


def test_reference_from_clip(env, monkeypatch):
    tmp, _ = env
    conn, resolve = make_conn()
    project, timeline = resolve.project, resolve.project.timeline
    exports = []
    real_export = project.ExportCurrentFrameAsStill

    def export(path):
        exports.append((Path(path).name, timeline.current.name))
        return real_export(path)

    project.ExportCurrentFrameAsStill = export
    seen = {}
    real_fit = workflow.colormatch_engine.fit

    def fit(src, ref, **kw):
        seen["src"], seen["ref"], seen["kw"] = src, ref, kw
        return real_fit(src, ref, **kw)

    monkeypatch.setattr(workflow.colormatch_engine, "fit", fit)
    r = workflow.match_to_reference(conn, "clip:1:2", clip="1:1", strength=1.5,
                                    work_dir=tmp / "work")
    assert r["status"] == "done"
    order = [e for i, e in enumerate(exports) if i == 0 or e != exports[i - 1]]
    assert order == [("graded.png", "A001"), ("before.png", "A001"),
                     ("reference.png", "A002"), ("after.png", "A001")]
    assert seen["ref"] == str(r["images"]["reference"])
    assert seen["src"] == str(r["images"]["before"])
    assert seen["kw"]["strength"] == 1.0
    assert timeline.current.name == "A001"


def test_missing_reference_file(env):
    tmp, _ = env
    conn, _ = make_conn()
    with pytest.raises(ResolveError) as e:
        workflow.match_to_reference(conn, str(tmp / "missing.jpg"), work_dir=tmp / "work")
    assert "missing.jpg" in str(e.value)


# --- grab_frame ---------------------------------------------------------------

def test_grab_frame_opens_color_page(tmp_path):
    conn, resolve = make_conn()
    out = workflow.grab_frame(conn, "current", tmp_path / "f.png")
    assert out.is_file()
    assert ("OpenPage", "color") in resolve.calls


def test_bypass_restores_nodes(tmp_path):
    item = FakeItem("A001", 0, 100, nodes=["a", "b", "c"])
    conn, resolve = make_conn([item])
    resolve.project.fail.add("ExportCurrentFrameAsStill")
    with pytest.raises(ResolveError):
        workflow.grab_frame(conn, "current", tmp_path / "f.png", bypass_grade=True)
    disabled = [c for c in item.graph.calls if c[0] == "SetNodeEnabled" and c[2] is False]
    assert len(disabled) == 3
    assert item.graph.enabled == {1: True, 2: True, 3: True}


def test_bypass_export_and_reenable_both_fail(tmp_path):
    item = FakeItem("A001", 0, 100, nodes=["a", "b"])
    conn, resolve = make_conn([item])
    resolve.project.fail.add("ExportCurrentFrameAsStill")
    real = item.graph.SetNodeEnabled
    item.graph.SetNodeEnabled = lambda i, on: False if (on and i == 2) else real(i, on)
    with pytest.raises(ResolveError) as e:
        workflow.grab_frame(conn, "current", tmp_path / "f.png", bypass_grade=True)
    msg = str(e.value)
    assert "export" in msg and "re-enable" in msg and "[2]" in msg


# --- other tools ----------------------------------------------------------------

def test_apply_match_to_clips(env):
    tmp, _ = env
    graded = FakeItem("B001", 200, 300, nodes=["Balance", "Match LUT", "Look Trim"])
    graded.graph.tools[1] = ["Blur"]
    items = [FakeItem("A001", 0, 100, nodes=["Balance", "Match LUT", "Look Trim"]), FakeItem("A002", 100, 200, nodes=["Balance", "Match LUT", "Look Trim"]), graded]
    conn, _ = make_conn(items)
    lut = workflow.install_lut(conn, "cube", "A001")
    results = workflow.apply_match_to_clips(conn, str(lut), ["1:2", "1:3", "1:9"],
                                            work_dir=tmp / "work")
    assert [r["status"] for r in results] == ["done", "needs_confirmation", "error"]
    assert [r["clip"] for r in results] == ["1:2", "1:3", "1:9"]
    assert items[1].graph.luts[2] == str(lut)
    assert cdl_for(items[1], "1")[0]["Slope"] == "1.000000 1.000000 1.000000"
    assert cdl_for(items[1], "3")[0] == workflow.trim_to_cdl()
    assert "SetLUT" not in names(graded.graph.calls)
    assert "position 9" in results[2]["message"]


def test_apply_match_rejects_foreign_lut(env):
    tmp, _ = env
    conn, _ = make_conn()
    foreign = tmp / "elsewhere.cube"
    foreign.write_text("cube")
    with pytest.raises(ResolveError) as e:
        workflow.apply_match_to_clips(conn, str(foreign), ["1:1"], work_dir=tmp / "work")
    assert "ColorMatch" in str(e.value)


def test_apply_match_error_after_reset(env):
    tmp, _ = env
    item = FakeItem("A001", 0, 100, nodes=["Balance", "Match LUT", "Look Trim"])
    item.graph.fail.add("SetLUT")
    conn, _ = make_conn([item])
    lut = workflow.install_lut(conn, "cube", "A001")
    (r,) = workflow.apply_match_to_clips(conn, str(lut), ["1:1"], work_dir=tmp / "work")
    assert r["status"] == "error" and "filled in place" in r["message"]


def test_reset_clip_grade(env):
    item = FakeItem("A001", 0, 100, nodes=["", ""])
    conn, _ = make_conn([item])
    workflow.reset_clip_grade(conn, "current")
    assert "ResetAllGrades" in names(item.graph.calls)
    item.graph.fail.add("ResetAllGrades")
    with pytest.raises(ResolveError):
        workflow.reset_clip_grade(conn, "current")


# --- color management -----------------------------------------------------------

MANAGED = {"colorScienceMode": "davinciYRGBColorManagedv2"}


@pytest.mark.parametrize("space", ["DaVinci WG/Intermediate", "Rec.2020 Gamma 2.4",
                                   "Rec.709 (Scene)"])
def test_managed_non_709_timeline_refuses(env, space):
    tmp, ref = env
    item = FakeItem("A001", 0, 100, nodes=["Balance", "Match LUT", "Look Trim"])
    conn, _ = make_conn([item], project_settings={**MANAGED, "colorSpaceTimeline": space})
    with pytest.raises(ResolveError) as e:
        workflow.match_to_reference(conn, str(ref), work_dir=tmp / "work")
    assert str(e.value) == (
        f"This project's timeline color space is {space}. ColorMatch LUTs are built for "
        "Rec.709 — set Project Settings → Color Management → Timeline color space to Rec.709 "
        "Gamma 2.4, or use an unmanaged (DaVinci YRGB) project.")
    _untouched(item)
    lut = workflow.install_lut(conn, "cube", "A001")
    with pytest.raises(ResolveError, match="Rec.709"):
        workflow.apply_match_to_clips(conn, str(lut), ["1:1"], work_dir=tmp / "work")


@pytest.mark.parametrize("space", ["Rec.709 Gamma 2.4", "Rec.709 Gamma 2.2", "Rec.709-A"])
def test_managed_709_timeline_matches_without_hlg_hint(env, space):
    tmp, ref = env
    item = FakeItem("A001", 0, 100, nodes=["Balance", "Match LUT", "Look Trim"],
                    media=FakeMediaPoolItem({"Gamma": "Hybrid Log Gamma"}))
    conn, resolve = make_conn([item], project_settings=MANAGED)
    resolve.project.timeline.settings["colorSpaceTimeline"] = space  # timeline wins
    resolve.project.settings["colorSpaceTimeline"] = "DaVinci WG/Intermediate"
    r = workflow.match_to_reference(conn, str(ref), work_dir=tmp / "work")
    assert r["status"] == "done" and r["source"] == "rec709"
    assert "hlg" not in r["message"].lower()


def test_aces_project_checks_timeline_too(env):
    tmp, ref = env
    conn, _ = make_conn(project_settings={"colorScienceMode": "acescct",
                                          "colorSpaceTimeline": "ACEScct"})
    with pytest.raises(ResolveError, match="ACEScct"):
        workflow.match_to_reference(conn, str(ref), work_dir=tmp / "work")


def test_managed_unreadable_timeline_space_notes_it(env):
    tmp, ref = env
    conn, _ = make_conn(project_settings=MANAGED)
    r = workflow.match_to_reference(conn, str(ref), work_dir=tmp / "work")
    assert r["status"] == "done" and r["source"] == "rec709"
    assert "Couldn't read the timeline color space" in r["message"]
    assert "hlg" not in r["message"].lower()


def test_unmanaged_auto_rec709_says_so(env):
    tmp, ref = env
    conn, _ = make_conn()
    r = workflow.match_to_reference(conn, str(ref), work_dir=tmp / "work")
    assert "assumed Rec.709" in r["message"] and "source='hlg'" in r["message"]


# --- our own grade, changed by hand -------------------------------------------------

HAND_MSG = ("This clip has a ColorMatch grade that was changed by hand since the last match "
            "(nodes 1–3). Replace it?")


def test_rematch_after_hand_change_asks(env):
    tmp, ref = env
    item = FakeItem("A001", 0, 100, nodes=["Balance", "Match LUT", "Look Trim"])
    conn, _ = make_conn([item])
    assert workflow.match_to_reference(conn, str(ref), work_dir=tmp / "work")["status"] == "done"
    item.graph.wheels[1] = "user nudged the Balance wheels"
    item.graph.calls.clear()
    item.calls.clear()
    r = workflow.match_to_reference(conn, str(ref), work_dir=tmp / "work")
    assert r["status"] == "needs_confirmation"
    assert r["message"].startswith(HAND_MSG) and "on_existing" in r["message"]
    _untouched(item)
    r = workflow.match_to_reference(conn, str(ref), on_existing="replace", work_dir=tmp / "work")
    assert r["status"] == "done"
    # The new record matches what's on screen now: a plain re-match goes ahead again.
    assert workflow.match_to_reference(conn, str(ref), work_dir=tmp / "work")["status"] == "done"


def test_hand_change_compared_at_recorded_frame(env):
    tmp, ref = env
    item = FakeItem("A001", 0, 100, nodes=["Balance", "Match LUT", "Look Trim"])
    conn, resolve = make_conn([item])
    workflow.match_to_reference(conn, str(ref), clip="1:1", work_dir=tmp / "work")
    timeline = resolve.project.timeline
    timeline.SetCurrentTimecode("00:00:00:10")  # user parks elsewhere in the clip
    r = workflow.match_to_reference(conn, str(ref), work_dir=tmp / "work")
    assert r["status"] == "done"
    assert timeline.timecode == "00:00:00:10"


def test_adjust_trim_keeps_hand_change_visible(env):
    tmp, ref = env
    item = FakeItem("A001", 0, 100, nodes=["Balance", "Match LUT", "Look Trim"])
    conn, resolve = make_conn([item])
    workflow.match_to_reference(conn, str(ref), work_dir=tmp / "work")
    workflow.adjust_trim(conn, "current", tmp / "work", exposure=0.5)
    assert workflow.match_to_reference(conn, str(ref), work_dir=tmp / "work")["status"] == "done"
    item.graph.wheels[1] = "hand"
    resolve.project.timeline.SetCurrentTimecode("00:00:00:10")  # elsewhere in the clip
    workflow.adjust_trim(conn, "current", tmp / "work", exposure=0.2)
    r = workflow.match_to_reference(conn, str(ref), work_dir=tmp / "work")
    assert r["status"] == "needs_confirmation" and r["message"].startswith(HAND_MSG)


def test_apply_match_records_and_detects_hand_change(env):
    tmp, _ = env
    item = FakeItem("A001", 0, 100, nodes=["Balance", "Match LUT", "Look Trim"])
    conn, _ = make_conn([item])
    lut = workflow.install_lut(conn, "cube", "A001")
    (r,) = workflow.apply_match_to_clips(conn, str(lut), ["1:1"], work_dir=tmp / "work")
    assert r["status"] == "done"
    (r,) = workflow.apply_match_to_clips(conn, str(lut), ["1:1"], work_dir=tmp / "work")
    assert r["status"] == "done"
    item.graph.wheels[3] = "hand"
    (r,) = workflow.apply_match_to_clips(conn, str(lut), ["1:1"], work_dir=tmp / "work")
    assert r["status"] == "needs_confirmation" and r["message"].startswith(HAND_MSG)


# --- stale frames ----------------------------------------------------------------

def test_stale_after_frame_is_retried_then_noted(env):
    tmp, ref = env
    item = FakeItem("A001", 0, 100, nodes=["Balance", "Match LUT", "Look Trim"])
    conn, resolve = make_conn([item])
    real = resolve.project.ExportCurrentFrameAsStill
    afters = []

    def export(path):
        if Path(path).name == "after.png":
            afters.append(path)
            resolve.project.stale = 1 if len(afters) == 1 else 0
        return real(path)

    resolve.project.ExportCurrentFrameAsStill = export
    r = workflow.match_to_reference(conn, str(ref), on_existing="replace", work_dir=tmp / "work")
    assert "refreshed" not in r["message"]  # one stale export, then a fresh one
    assert len(afters) == 2
    resolve.project.ExportCurrentFrameAsStill = real
    real_export = real

    def always_stale(path):
        resolve.project.stale = 99 if Path(path).name == "after.png" else 0
        return real_export(path)

    resolve.project.ExportCurrentFrameAsStill = always_stale
    r = workflow.match_to_reference(conn, str(ref), on_existing="replace", work_dir=tmp / "work")
    assert r["status"] == "done"
    assert "Resolve may not have refreshed the frame — check the viewer" in r["message"]


def test_adjust_trim_stale_note(env):
    tmp, ref = env
    item = FakeItem("A001", 0, 100, nodes=["Balance", "Match LUT", "Look Trim"])
    conn, resolve = make_conn([item])
    workflow.match_to_reference(conn, str(ref), work_dir=tmp / "work")
    r = workflow.adjust_trim(conn, "current", tmp / "work", exposure=0.5)
    assert r["note"] == ""
    resolve.project.stale = 99
    r = workflow.adjust_trim(conn, "current", tmp / "work", exposure=1.0)
    assert "refreshed" in r["note"]
    resolve.project.stale = 0
    same = workflow.adjust_trim(conn, "current", tmp / "work", exposure=1.0)
    assert same["note"] == ""  # same values as last time: no change expected


# --- bounds, errors, engine ---------------------------------------------------------

@pytest.mark.parametrize("kw", [{"saturation": -0.1}, {"saturation": 4.1}, {"contrast": -0.9},
                                {"contrast": 2.1}, {"exposure": 4.5}, {"exposure": -4.5},
                                {"warmth": 5.5}, {"tint": -5.5}, {"exposure": float("nan")}])
def test_trim_bounds(kw):
    with pytest.raises(ResolveError):
        workflow.trim_to_cdl(**kw)


def test_trim_bounds_edges_ok():
    workflow.trim_to_cdl(saturation=0, contrast=2, exposure=-4, warmth=5, tint=-5)
    workflow.trim_to_cdl(saturation=4, contrast=-0.89, exposure=4)


def test_apply_match_keeps_going_after_unexpected_error(env):
    tmp, _ = env
    items = [FakeItem("A001", 0, 100, nodes=["Balance", "Match LUT", "Look Trim"]), FakeItem("A002", 100, 200, nodes=["Balance", "Match LUT", "Look Trim"])]
    conn, _ = make_conn(items)

    def boom(layer=1):
        raise RuntimeError("graph went away")

    items[0].GetNodeGraph = boom
    lut = workflow.install_lut(conn, "cube", "A001")
    results = workflow.apply_match_to_clips(conn, str(lut), ["1:1", "1:2"], work_dir=tmp / "work")
    assert results[0] == {"clip": "1:1", "status": "error",
                          "message": "RuntimeError: graph went away"}
    assert results[1]["status"] == "done"


class FakePanic(BaseException):
    pass


def test_engine_panic_becomes_resolve_error(env, monkeypatch):
    tmp, ref = env
    item = FakeItem("A001", 0, 100, nodes=["Balance", "Match LUT", "Look Trim"])
    conn, _ = make_conn([item])

    def panic(*a, **k):
        raise FakePanic("index out of bounds")

    monkeypatch.setattr(workflow.colormatch_engine, "fit", panic)
    with pytest.raises(ResolveError) as e:
        workflow.match_to_reference(conn, str(ref), work_dir=tmp / "work")
    assert str(e.value).startswith("The color engine failed: ")
    assert "index out of bounds" in str(e.value)
    _untouched(item)

    def interrupt(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(workflow.colormatch_engine, "fit", interrupt)
    with pytest.raises(KeyboardInterrupt):
        workflow.match_to_reference(conn, str(ref), work_dir=tmp / "work")


def test_template_path_env_override(tmp_path, monkeypatch):
    monkeypatch.setenv("RESOLVE_COLOR_MCP_TEMPLATES", str(tmp_path / "my templates"))
    assert workflow.default_template_path() == tmp_path / "my templates" / "ColorMatch_3node.drx"
    monkeypatch.delenv("RESOLVE_COLOR_MCP_TEMPLATES")
    default = workflow.default_template_path()
    assert default.name == "ColorMatch_3node.drx" and default.parent.name == "templates"


def test_stale_bypass_on_own_grade_is_retried(env, monkeypatch):
    """A viewer that lags after disabling the nodes must not hand the graded frame to the
    engine as the 'before' frame."""
    tmp, ref = env
    item = FakeItem("A001", 0, 100, nodes=["Balance", "Match LUT", "Look Trim"])
    conn, resolve = make_conn([item])
    workflow.match_to_reference(conn, str(ref), work_dir=tmp / "work")
    seen = {}
    real_fit = workflow.colormatch_engine.fit

    def fit(src, ref_path, **kw):
        seen["before"] = src
        return real_fit(src, ref_path, **kw)

    monkeypatch.setattr(workflow.colormatch_engine, "fit", fit)
    real = resolve.project.ExportCurrentFrameAsStill

    def export(path):
        if Path(path).name == "before.png" and not seen.get("stale"):
            seen["stale"] = resolve.project.stale = 1
        return real(path)

    resolve.project.ExportCurrentFrameAsStill = export
    r = workflow.match_to_reference(conn, str(ref), on_existing="replace", work_dir=tmp / "work")
    assert r["status"] == "done"
    graded = r["images"]["before"].parent / "graded.png"
    assert workflow.frames.differs(seen["before"], graded)
    assert "refreshed" not in r["message"]


# --- filling empty template nodes in place ------------------------------------------------

TEMPLATE = ["Balance", "Match LUT", "Look Trim"]


def test_empty_template_nodes_are_filled_in_place(env):
    """Hand-built empty template nodes: no reset and no DRX load (that crashed Resolve 21)."""
    tmp, ref = env
    item = FakeItem("A001", 0, 100, nodes=list(TEMPLATE))
    conn, _ = make_conn([item])
    r = workflow.match_to_reference(conn, str(ref), work_dir=tmp / "work")
    assert r["status"] == "done"
    graph_calls = names(item.graph.calls)
    assert "ResetAllGrades" not in graph_calls
    assert "ApplyGradeFromDRX" not in graph_calls
    assert [c[1] for c in item.graph.calls if c[0] == "SetLUT"] == [2]
    assert len(cdl_for(item, "1")) == 1 and len(cdl_for(item, "3")) == 1


def test_rematch_of_our_unchanged_grade_is_in_place(env):
    tmp, ref = env
    item = FakeItem("A001", 0, 100, nodes=["Balance", "Match LUT", "Look Trim"])
    conn, _ = make_conn([item])
    assert workflow.match_to_reference(conn, str(ref), work_dir=tmp / "work")["status"] == "done"
    item.graph.calls.clear()
    assert workflow.match_to_reference(conn, str(ref), work_dir=tmp / "work")["status"] == "done"
    assert "ResetAllGrades" not in names(item.graph.calls)
    assert "ApplyGradeFromDRX" not in names(item.graph.calls)


@pytest.mark.parametrize("dirty", ["wheels", "tools", "lut1"])
def test_template_nodes_with_extra_work_ask_then_fill_with_note(env, dirty):
    tmp, ref = env
    item = FakeItem("A001", 0, 100, nodes=list(TEMPLATE))
    if dirty == "wheels":
        item.graph.wheels[1] = "lift"
    elif dirty == "tools":
        item.graph.tools[3] = ["Blur"]
    else:
        item.graph.luts[1] = "Film Looks\\Kodak.cube"
    conn, _ = make_conn([item])
    assert workflow.match_to_reference(
        conn, str(ref), work_dir=tmp / "work")["status"] == "needs_confirmation"
    r = workflow.match_to_reference(conn, str(ref), on_existing="replace",
                                    work_dir=tmp / "work")
    assert r["status"] == "done"
    assert "ResetAllGrades" not in names(item.graph.calls)
    assert "ApplyGradeFromDRX" not in names(item.graph.calls)
    assert "other adjustments in these 3 nodes" in r["message"]


def test_in_place_error_says_clip_may_be_partly_updated(env):
    tmp, ref = env
    item = FakeItem("A001", 0, 100, nodes=list(TEMPLATE))
    item.graph.fail.add("SetLUT")
    conn, _ = make_conn([item])
    with pytest.raises(ResolveError, match="filled in place"):
        workflow.match_to_reference(conn, str(ref), work_dir=tmp / "work")
    assert "ResetAllGrades" not in names(item.graph.calls)
