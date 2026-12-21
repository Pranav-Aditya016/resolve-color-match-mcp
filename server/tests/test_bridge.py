"""The in-Resolve bridge: wire format, auth, and the real workflow driven through it."""
import gc
import json
import socket
import threading
from pathlib import Path

import pytest

from fakes import FakeItem
from resolve_color_mcp import bridge_client, bridge_host, workflow
from resolve_color_mcp.resolve_api import Connection
from test_workflow import env, make_conn  # noqa: F401  (env is a fixture)


@pytest.fixture
def bridge(tmp_path):
    """Start a bridge in front of a fake Resolve; ``start(resolve)`` returns its state file."""
    stops = []

    def start(resolve):
        state = tmp_path / "bridge.json"
        ready, stop = threading.Event(), threading.Event()
        threading.Thread(target=bridge_host.serve_forever,
                         args=(resolve, str(state), ready, stop), daemon=True).start()
        assert ready.wait(5)
        stops.append(stop)
        return state

    yield start
    for stop in stops:
        stop.set()


def test_codec_round_trip_keeps_int_keys_and_handles():
    objects = {}

    def register(obj):
        objects[len(objects) + 1] = obj
        return len(objects)

    marker = object()
    value = {1: ["a", 2.5, None, True], "k": {"nested": marker}, 3: (1, 2)}
    wire = json.loads(json.dumps(bridge_host.encode(value, register)))
    back = bridge_host.decode(wire, objects.__getitem__)
    assert back == {1: ["a", 2.5, None, True], "k": {"nested": marker}, 3: [1, 2]}


def test_proxy_calls_and_objects_as_arguments(bridge):
    _, resolve = make_conn()
    proxy = bridge_client.connect(str(bridge(resolve)))
    assert proxy.GetVersionString() == resolve.version
    timeline = proxy.GetProjectManager().GetCurrentProject().GetCurrentTimeline()
    items = timeline.GetItemListInTrack("video", 1)
    assert [i.GetName() for i in items] == ["A001", "A002"]
    # A proxy passed back as an argument arrives inside Resolve as the real object.
    session = bridge_host.Session(resolve)
    real_tl = resolve.project.timeline
    h = session.register(real_tl)
    assert session.lookup(h) is real_tl
    assert bridge_host.decode([{"__h": h}], session.lookup) == [real_tl]


def test_errors_cross_the_bridge_and_it_keeps_serving(bridge):
    _, resolve = make_conn()
    proxy = bridge_client.connect(str(bridge(resolve)))
    with pytest.raises(bridge_client.BridgeError, match="AttributeError"):
        proxy.NoSuchMethod()
    with pytest.raises(AttributeError):
        proxy._private  # never forwarded
    assert proxy.GetCurrentPage() == "edit"


def test_wrong_token_is_refused(bridge, tmp_path):
    _, resolve = make_conn()
    state = bridge(resolve)
    info = json.loads(state.read_text())
    forged = tmp_path / "forged.json"
    forged.write_text(json.dumps({**info, "token": "0" * 32}))
    assert bridge_client.connect(str(forged)) is None
    assert bridge_client.connect(str(state)) is not None  # still serving


def test_no_bridge_running(tmp_path):
    assert bridge_client.connect(str(tmp_path / "missing.json")) is None
    dead = tmp_path / "dead.json"
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    dead.write_text(json.dumps({"port": port, "token": "x"}))
    assert bridge_client.connect(str(dead)) is None


def test_released_handles_are_dropped_by_host():
    _, resolve = make_conn()
    session = bridge_host.Session(resolve)
    r = session.handle({"op": "call", "h": 0, "m": "GetProjectManager", "a": []})
    handle = r["r"]["__h"]
    session.handle({"op": "ping", "rel": [handle, 0]})
    with pytest.raises(ValueError, match="stale handle"):
        session.handle({"op": "call", "h": handle, "m": "GetCurrentProject", "a": []})
    assert session.handle({"op": "call", "h": 0, "m": "GetCurrentPage", "a": []})["ok"]


def test_client_releases_proxies_it_drops(bridge):
    _, resolve = make_conn()
    proxy = bridge_client.connect(str(bridge(resolve)))
    for _ in range(50):
        proxy.GetProjectManager()
    gc.collect()
    # Each dropped proxy rides along with the next call, so at most the last is pending.
    assert len(proxy._ch._released) <= 1
    proxy.GetCurrentPage()  # carries the releases
    assert proxy._ch._released == []


def test_full_match_runs_through_the_bridge(env, bridge):
    tmp, ref = env
    item = FakeItem("A001", 0, 100, nodes=["Balance", "Match LUT", "Look Trim"])
    _, resolve = make_conn([item])
    state = bridge(resolve)
    conn = Connection(factory=lambda: bridge_client.connect(str(state)))
    r = workflow.match_to_reference(conn, str(ref), work_dir=tmp / "work")
    assert r["status"] == "done"
    assert "ApplyGradeFromDRX" not in [c[0] for c in item.graph.calls]
    lut = [c for c in item.graph.calls if c[0] == "SetLUT"][0][2]
    assert Path(lut).exists()


def test_already_running_only_counts_a_live_resolve(bridge):
    _, resolve = make_conn()
    state = bridge(resolve)
    assert bridge_host._already_running(str(state))
    resolve.fail.add("GetVersionString")  # Resolve behind the old bridge has died
    assert not bridge_host._already_running(str(state))


def test_connect_skips_a_bridge_whose_resolve_died(bridge):
    _, resolve = make_conn()
    state = bridge(resolve)
    resolve.fail.add("GetVersionString")
    assert bridge_client.connect(str(state)) is None


def test_install_script_copies_host(tmp_path):
    target = bridge_client.install_script(tmp_path / "Utility")
    assert target.name == "ColorMatch Bridge.py"
    assert target.read_bytes() == Path(bridge_host.__file__).read_bytes()
