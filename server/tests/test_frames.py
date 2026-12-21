import numpy as np
import pytest
from PIL import Image

from resolve_color_mcp import frames


def _save(path, arr):
    Image.fromarray(np.asarray(arr, dtype="uint8")).save(path)
    return path


def _noise(seed, w=640, h=360):
    return np.random.default_rng(seed).integers(0, 256, (h, w, 3))


def test_identical_frames_do_not_differ(tmp_path):
    a = _save(tmp_path / "a.png", _noise(1))
    b = _save(tmp_path / "b with space.png", _noise(1))
    assert frames.mean_abs_diff(a, b) == 0.0
    assert not frames.differs(a, b)


def test_small_shift_differs_and_noise_floor_does_not(tmp_path):
    base = np.full((360, 640, 3), 120)
    a = _save(tmp_path / "a.png", base)
    assert frames.differs(a, _save(tmp_path / "b.png", base + 2))  # 2/255 > 1/255
    assert not frames.differs(a, _save(tmp_path / "c.png", base + 1 * (np.arange(640) % 2 == 0)[None, :, None]))


def test_diff_downsamples_and_tolerates_size_mismatch(tmp_path):
    a = _save(tmp_path / "a.png", np.full((1080, 1920, 3), 100))
    b = _save(tmp_path / "b.png", np.full((540, 960, 3), 100))
    assert frames.mean_abs_diff(a, b) == 0.0
    c = _save(tmp_path / "c.png", np.full((540, 960, 3), 140))
    assert frames.mean_abs_diff(a, c) == pytest.approx(40 / 255, abs=1e-3)


def test_record_round_trip(tmp_path):
    after = _save(tmp_path / "after.png", _noise(3, 32, 18))
    state = tmp_path / "state"
    assert frames.load_record(state, "uid/1") is None
    frames.save_record(state, "uid/1", after, "01:00:00:12", {"NodeIndex": "3"})
    rec = frames.load_record(state, "uid/1")
    assert rec["timecode"] == "01:00:00:12" and rec["trim"] == {"NodeIndex": "3"}
    assert rec["hand"] is False
    assert not frames.differs(rec["image"], after)
    assert rec["image"].parent == state and rec["image"].suffix == ".png"
    frames.save_record(state, "uid/1", after, "01:00:00:12", {}, hand=True)
    assert frames.load_record(state, "uid/1")["hand"] is True
    (state / rec["image"].with_suffix(".json").name).write_text("{broken")
    assert frames.load_record(state, "uid/1") is None
    before = sorted(p.name for p in state.iterdir())
    frames.save_record(state, None, after, "", {})  # no UniqueId: nothing to key on
    assert sorted(p.name for p in state.iterdir()) == before


def _project(tmp_path):
    from fakes import FakeItem, FakeProject, FakeResolve, FakeTimeline
    from resolve_color_mcp.resolve_api import Connection

    item = FakeItem("A", 0, 48, nodes=[""])
    project = FakeProject(timeline=FakeTimeline(tracks={1: [item]}, current=item))
    return Connection(factory=lambda: FakeResolve(project=project)), project, item


def test_export_expecting_change_retries_stale_frames(tmp_path, monkeypatch):
    conn, project, item = _project(tmp_path)
    slept = []
    monkeypatch.setattr(frames, "sleep", slept.append)
    before = frames.export_still(conn, tmp_path / "before.png")
    item.graph.wheels[1] = "gain"
    project.stale = 2
    path, changed = frames.export_expecting_change(conn, tmp_path / "after.png", before)
    assert changed and frames.differs(path, before)
    assert slept == [0.3, 0.3]
    slept.clear()
    item.graph.wheels[1] = "more gain"
    project.stale = 10  # Resolve keeps showing the previous grade
    path, changed = frames.export_expecting_change(conn, tmp_path / "after2.png", path)
    assert not changed and slept == [0.3] * 3
    exports = [c for c in project.calls if c[0] == "ExportCurrentFrameAsStill"]
    assert len(exports) == 1 + 3 + 4


def test_export_still_failure(tmp_path):
    conn, project, _ = _project(tmp_path)
    project.fail.add("ExportCurrentFrameAsStill")
    from resolve_color_mcp.resolve_api import ResolveError
    with pytest.raises(ResolveError, match="export the current frame"):
        frames.export_still(conn, tmp_path / "x.png")
