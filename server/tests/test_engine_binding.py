import numpy as np
import pytest
from PIL import Image

import colormatch_engine as eng


def _make(path, w, h, seed, tint):
    rng = np.random.default_rng(seed)
    arr = rng.random((h, w, 3)) * 0.7 + 0.15
    arr = np.clip(arr * np.array(tint), 0, 1)
    Image.fromarray((arr * 255).astype("uint8")).save(path)
    return str(path)


@pytest.fixture
def pair(tmp_path):
    d = tmp_path / "with space"
    d.mkdir()
    return _make(d / "src.png", 64, 48, 1, (1.0, 0.9, 0.8)), _make(d / "ref.png", 64, 48, 2, (0.8, 0.95, 1.0))


def test_fit_returns_contract(pair):
    r = eng.fit(*pair)
    for k in ("cube_text", "balance_cdl", "preview_png", "score", "source", "elapsed_ms"):
        assert k in r
    assert "LUT_3D_SIZE 33" in r["cube_text"]
    assert r["preview_png"][:4] == b"\x89PNG"
    assert len(r["balance_cdl"]["slope"]) == 3
    assert set(r["score"]) == {"match_pct", "sw_before", "sw_after"}
    assert r["source"] == "rec709"


def test_bad_source_raises(pair):
    with pytest.raises(ValueError):
        eng.fit(*pair, source="pq")


def test_bad_matcher_raises(pair):
    with pytest.raises(ValueError):
        eng.fit(*pair, matcher="nope")


def test_bad_strength_and_size_raise(pair):
    with pytest.raises(ValueError):
        eng.fit(*pair, strength=1.5)
    with pytest.raises(ValueError):
        eng.fit(*pair, lut_size=1)
    with pytest.raises(ValueError):
        eng.fit(*pair, lut_size=130)


def test_title_injection_sanitized(pair):
    r = eng.fit(*pair, title='a"\nb\rc')
    header = r["cube_text"].split("LUT_3D_SIZE")[0]
    assert 'TITLE "a\' b c"' in header
    assert header.count('"') == 2 and "\r" not in header


def test_missing_file_raises(pair, tmp_path):
    missing = str(tmp_path / "nope.png")
    with pytest.raises(ValueError) as e:
        eng.fit(missing, pair[1])
    assert missing in str(e.value)


@pytest.mark.perf
def test_speed(tmp_path):
    d = tmp_path / "with space"
    d.mkdir()
    s = _make(d / "s.png", 1920, 1080, 3, (1, 0.9, 0.8))
    f = _make(d / "r.png", 1200, 800, 4, (0.8, 0.9, 1))
    r = eng.fit(s, f)
    print("elapsed_ms", r["elapsed_ms"])
    assert r["elapsed_ms"] < 2000  # target ~1 s; headroom for a loaded machine
