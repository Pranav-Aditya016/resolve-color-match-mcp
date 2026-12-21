"""Frame exports, pixel comparison, and the per-clip record of our last match."""
from __future__ import annotations

import json
import re
import shutil
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable

import numpy as np
from PIL import Image

from .resolve_api import Connection, ResolveError

DIFF_EDGE = 256  # frames are compared at <= 256 px on the long edge
DIFF_THRESHOLD = 1 / 255  # mean absolute difference (0-1) above which two frames differ
RETRIES = 3
RETRY_DELAY = 0.3
STALE_NOTE = " (Resolve may not have refreshed the frame — check the viewer.)"

sleep: Callable[[float], None] = time.sleep  # replaced in tests


# --- pixels ------------------------------------------------------------------------

def _load(path: Path | str, size: tuple[int, int] | None = None) -> np.ndarray:
    """RGB as float32 0-1, box-downsampled to <= DIFF_EDGE (or exactly ``size``)."""
    with Image.open(path) as img:
        rgb = np.asarray(img.convert("RGB"), dtype=np.float32) / 255.0
    h, w = rgb.shape[:2]
    if size is None:
        scale = min(1.0, DIFF_EDGE / max(w, h))
        size = (max(1, round(w * scale)), max(1, round(h * scale)))
    if size == (w, h):
        return rgb
    bands = [np.asarray(Image.fromarray(np.ascontiguousarray(rgb[:, :, c])).resize(size, Image.BOX))
             for c in range(3)]
    return np.stack(bands, axis=-1)


def mean_abs_diff(a: Path | str, b: Path | str) -> float:
    """Mean absolute per-channel difference (0-1) of two frames after downsampling."""
    x = _load(a)
    y = _load(b, size=(x.shape[1], x.shape[0]))
    return float(np.abs(x - y).mean())


def differs(a: Path | str, b: Path | str) -> bool:
    return mean_abs_diff(a, b) > DIFF_THRESHOLD


# --- exports -----------------------------------------------------------------------

def export_still(conn: Connection, out_path: Path) -> Path:
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if not conn.project().ExportCurrentFrameAsStill(str(out_path)):
        raise ResolveError(f"Resolve couldn't export the current frame to {out_path}.")
    return out_path


def export_expecting_change(conn: Connection, out_path: Path,
                            other: Path) -> tuple[Path, bool]:
    """Export the frame; while it is pixel-identical to ``other`` (Resolve can lag behind a
    grade change), wait and re-export, up to RETRIES times. Returns (path, differs)."""
    path = export_still(conn, out_path)
    for _ in range(RETRIES):
        if differs(path, other):
            return path, True
        sleep(RETRY_DELAY)
        export_still(conn, out_path)
    return path, differs(path, other)


@contextmanager
def bypassed(graph: Any, count: int):
    """Disable nodes 1..count for the block, then re-enable *all* of them (the API has no
    GetNodeEnabled, so a node the user had switched off comes back on)."""
    def reenable() -> list[int]:
        return [i for i in range(1, count + 1) if not graph.SetNodeEnabled(i, True)]

    try:
        for i in range(1, count + 1):
            if not graph.SetNodeEnabled(i, False):
                raise ResolveError(f"Couldn't disable node {i} to bypass the grade.")
        yield
    except BaseException as exc:
        failed = reenable()
        if failed and isinstance(exc, ResolveError):
            raise ResolveError(f"{exc} Also couldn't re-enable node(s) {failed} — turn them "
                               "back on in the Color page.") from exc
        raise
    failed = reenable()
    if failed:
        raise ResolveError(f"Couldn't re-enable node(s) {failed} after the bypassed grab — "
                           "turn them back on in the Color page.")


# --- per-clip record of our last match -----------------------------------------------

def _record_base(state_dir: Path, uid: str) -> Path:
    return Path(state_dir) / re.sub(r"[^\w.-]", "_", str(uid))


def save_record(state_dir: Path, uid: str | None, after: Path, timecode: str, trim: dict,
                hand: bool = False) -> None:
    """Remember the graded frame we left on clip ``uid`` (``hand``: it already had manual
    changes on top of our match when we saved it)."""
    if not uid:
        return
    base = _record_base(state_dir, uid)
    base.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(after, base.with_suffix(".png"))
    base.with_suffix(".json").write_text(json.dumps(
        {"uid": str(uid), "timecode": timecode or "", "trim": trim, "hand": bool(hand)}))


def load_record(state_dir: Path, uid: str | None) -> dict | None:
    """{'image', 'timecode', 'trim', 'hand'} or None if there's no (readable) record."""
    if not uid:
        return None
    base = _record_base(state_dir, uid)
    image = base.with_suffix(".png")
    try:
        meta = json.loads(base.with_suffix(".json").read_text())
    except (OSError, ValueError):
        return None
    if not image.is_file() or not isinstance(meta, dict):
        return None
    return {"image": image, "timecode": str(meta.get("timecode") or ""),
            "trim": meta.get("trim") or {}, "hand": bool(meta.get("hand"))}
