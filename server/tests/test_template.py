import pytest

from fakes import FakeAlbum, FakeGallery, FakeItem, FakeProject, FakeResolve, FakeTimeline
from resolve_color_mcp import workflow
from resolve_color_mcp.resolve_api import Connection, ResolveError

LABELS = ["Balance", "Match LUT", "Look Trim"]


def make(tmp_path, monkeypatch, nodes=LABELS, album=None, on_clip=True, template=False):
    templates = tmp_path / "templates"
    templates.mkdir()
    path = templates / "ColorMatch_3node.drx"
    monkeypatch.setattr(workflow, "TEMPLATE_PATH", path)
    if template:
        path.write_bytes(b"drx")
    item = FakeItem("A001", 0, 100, nodes=list(nodes))
    timeline = FakeTimeline(tracks={1: [item]}, timecode="00:00:00:00")
    timeline.current = item if on_clip else None
    album = album or FakeAlbum()
    project = FakeProject(timeline=timeline, gallery=FakeGallery(album))
    resolve = FakeResolve(project=project)
    return Connection(factory=lambda: resolve), resolve, album, path, timeline


def test_ready_when_template_exists(tmp_path, monkeypatch):
    conn, resolve, album, _, timeline = make(tmp_path, monkeypatch, template=True)
    assert workflow.setup_node_template(conn)["status"] == "ready"
    assert not [c for c in timeline.calls if c[0] == "GrabStill"]


def test_created_renames_export_and_cleans_up(tmp_path, monkeypatch):
    conn, resolve, album, path, timeline = make(
        tmp_path, monkeypatch, album=FakeAlbum(companions=("png",)))
    assert workflow.setup_node_template(conn) == {"status": "created"}
    assert path.is_file()
    assert sorted(p.name for p in path.parent.iterdir()) == ["ColorMatch_3node.drx"]
    assert resolve.page == "color"
    export = [c for c in album.calls if c[0] == "ExportStills"][0]
    assert export[3] == "ColorMatch_3node" and export[4] == "drx"
    assert album.stills == []  # the temporary still was deleted


def test_labels_are_case_insensitive(tmp_path, monkeypatch):
    conn, *_ , path, _ = make(tmp_path, monkeypatch, nodes=["balance", "MATCH LUT", "look trim"])
    assert workflow.setup_node_template(conn)["status"] == "created"


@pytest.mark.parametrize("nodes", [[""], ["Balance", "Match LUT"], ["A", "B", "C"],
                                   LABELS + ["Extra"]])
def test_needs_user_for_wrong_nodes(tmp_path, monkeypatch, nodes):
    conn, resolve, album, path, timeline = make(tmp_path, monkeypatch, nodes=nodes)
    res = workflow.setup_node_template(conn)
    assert res["status"] == "needs_user"
    assert any("Alt+S" in s for s in res["steps"])
    assert not path.exists()
    assert not [c for c in timeline.calls if c[0] == "GrabStill"]


def test_needs_user_when_playhead_not_on_clip(tmp_path, monkeypatch):
    conn, *_ = make(tmp_path, monkeypatch, on_clip=False)
    assert workflow.setup_node_template(conn)["status"] == "needs_user"


def test_export_produces_nothing_errors_and_still_deleted(tmp_path, monkeypatch):
    conn, resolve, album, path, _ = make(tmp_path, monkeypatch, album=FakeAlbum(silent=True))
    with pytest.raises(ResolveError, match="didn't write the template file"):
        workflow.setup_node_template(conn)
    assert album.stills == []
    assert not path.exists() and not (path.parent / "_export_tmp").exists()


def test_still_deleted_when_export_fails(tmp_path, monkeypatch):
    conn, resolve, album, path, _ = make(tmp_path, monkeypatch, album=FakeAlbum(fail={"ExportStills"}))
    with pytest.raises(ResolveError, match="export"):
        workflow.setup_node_template(conn)
    assert [c for c in album.calls if c[0] == "DeleteStills"]
    assert album.stills == []
    assert not (path.parent / "_export_tmp").exists()


def test_grab_still_failure_is_an_error(tmp_path, monkeypatch):
    conn, resolve, album, path, timeline = make(tmp_path, monkeypatch)
    timeline.fail.add("GrabStill")
    with pytest.raises(ResolveError, match="still"):
        workflow.setup_node_template(conn)


def _item_graph(timeline):
    return timeline.current.graph


def test_graded_nodes_refused(tmp_path, monkeypatch):
    conn, _, album, path, timeline = make(tmp_path, monkeypatch)
    _item_graph(timeline).tools = {2: ["Curves"]}
    res = workflow.setup_node_template(conn)
    assert res["status"] == "needs_user" and "Reset All Grades" in res["steps"][0]
    assert not [c for c in timeline.calls if c[0] == "GrabStill"]


def test_lut_present_refused(tmp_path, monkeypatch):
    conn, _, album, path, timeline = make(tmp_path, monkeypatch)
    _item_graph(timeline).luts = {1: "x.cube"}
    assert workflow.setup_node_template(conn)["status"] == "needs_user"


def test_tools_unknown_proceeds(tmp_path, monkeypatch):
    conn, _, album, path, timeline = make(tmp_path, monkeypatch)
    _item_graph(timeline).fail.add("GetToolsInNode")
    assert workflow.setup_node_template(conn)["status"] == "created"
