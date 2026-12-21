import sys
from pathlib import Path

import pytest

TESTS_DIR = str(Path(__file__).parent)
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)


@pytest.fixture(autouse=True)
def programdata(tmp_path, monkeypatch):
    """Never let a test touch the real Resolve LUT folder."""
    monkeypatch.setenv("PROGRAMDATA", str(tmp_path / "programdata"))


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    """Stale-frame retries wait between exports; tests don't."""
    from resolve_color_mcp import frames

    monkeypatch.setattr(frames, "sleep", lambda seconds: None)
