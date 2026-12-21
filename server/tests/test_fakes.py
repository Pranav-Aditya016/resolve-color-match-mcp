from fakes import FakeItem, FakeTimeline


def _item():
    return FakeItem(name="A", start=0, end=48, nodes=["a", "b"])


def test_graph_indices_are_one_based_and_range_checked():
    g = _item().graph
    for bad in (0, 3, -1):
        assert g.SetLUT(bad, "x.cube") is False
        assert g.SetNodeEnabled(bad, False) is False
    assert g.luts == {} and g.enabled == {1: True, 2: True}
    assert g.SetLUT(2, "x.cube") is True and g.GetLUT(2) == "x.cube"
    assert g.GetNodeLabel(0) == "" and g.GetNodeLabel(1) == "a"


def test_setcdl_checks_node_index_and_string_values():
    it = _item()
    ok = {"NodeIndex": "2", "Slope": "1 1 1", "Offset": "0 0 0", "Power": "1 1 1", "Saturation": "1"}
    assert it.SetCDL(ok) is True
    assert it.SetCDL({**ok, "NodeIndex": "0"}) is False
    assert it.SetCDL({**ok, "NodeIndex": "3"}) is False
    assert it.SetCDL({**ok, "NodeIndex": 1}) is False  # non-string value
    assert it.SetCDL({k: v for k, v in ok.items() if k != "NodeIndex"}) is False


def test_current_item_none_until_playhead_on_clip():
    a, b = _item(), FakeItem(name="B", start=48, end=96)
    tl = FakeTimeline(tracks={1: [a, b]}, fps=24)
    assert tl.GetCurrentVideoItem() is None
    assert tl.SetCurrentTimecode("00:00:02:00") is True  # frame 48
    assert tl.GetCurrentVideoItem() is b
    tl.SetCurrentTimecode("00:00:01:12")  # frame 36
    assert tl.GetCurrentVideoItem() is a
    tl.SetCurrentTimecode("00:00:04:00")  # frame 96, end exclusive
    assert tl.GetCurrentVideoItem() is None


def test_export_reflects_enabled_grade(tmp_path):
    from PIL import Image, ImageChops

    from fakes import FakeProject

    item = FakeItem("A", 0, 48, nodes=[""])
    project = FakeProject(timeline=FakeTimeline(tracks={1: [item]}, current=item))

    def export(name):
        project.ExportCurrentFrameAsStill(str(tmp_path / name))
        return Image.open(tmp_path / name).convert("RGB")

    plain = export("plain.png")
    item.graph.wheels[1] = "lift +0.1"  # not reported as a tool, but visible
    assert item.graph.GetToolsInNode(1) == []
    wheels = export("wheels.png")
    assert ImageChops.difference(plain, wheels).getbbox() is not None
    item.graph.SetNodeEnabled(1, False)
    assert ImageChops.difference(plain, export("bypass.png")).getbbox() is None
    item.graph.SetNodeEnabled(1, True)
    neutral = {"NodeIndex": "1", "Slope": "1 1 1", "Offset": "0 0 0", "Power": "1 1 1",
               "Saturation": "1"}
    item.graph.wheels.clear()
    assert item.SetCDL(neutral)
    assert ImageChops.difference(plain, export("neutral.png")).getbbox() is None
    project.stale = 1
    assert item.SetCDL({**neutral, "Slope": "1.2 1 1"})
    assert ImageChops.difference(plain, export("stale.png")).getbbox() is None
    assert ImageChops.difference(plain, export("fresh.png")).getbbox() is not None
