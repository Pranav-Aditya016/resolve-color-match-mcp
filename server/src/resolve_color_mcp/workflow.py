"""Grading workflow: grab frames, apply the node template, set LUT/CDL, verify."""
from __future__ import annotations

import hashlib
import math
import os
import re
import shutil
import time
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from typing import Any

import colormatch_engine

from . import frames
from .frames import STALE_NOTE
from .resolve_api import Connection, ResolveError

ClipRef = str  # "current" or "<track>:<index>" (1-based video track / item index)

TEMPLATE_LABELS = ("Balance", "Match LUT", "Look Trim")
TEMPLATE_ENV = "RESOLVE_COLOR_MCP_TEMPLATES"
LUT_SUBFOLDER = "ColorMatch"


def default_template_path() -> Path:
    """templates/ColorMatch_3node.drx in the repo, or in $RESOLVE_COLOR_MCP_TEMPLATES."""
    folder = os.environ.get(TEMPLATE_ENV) or Path(__file__).resolve().parents[3] / "templates"
    return Path(folder) / "ColorMatch_3node.drx"


TEMPLATE_PATH: Path = default_template_path()

MSG_NO_CLIP = "No clip under the playhead — move it onto a clip or pass a clip like '1:3'."
_FORBIDDEN = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]')
_SOURCES = ("auto", "rec709", "hlg")
_HLG_MARKERS = ("hlg", "hybrid log", "arib std-b67")
_NEUTRAL = {"slope": [1.0] * 3, "offset": [0.0] * 3, "power": [1.0] * 3, "saturation": 1.0}
# Rec.709 Gamma 2.4 / Gamma 2.2 / Rec.709-A (not "Rec.709 (Scene)").
_TIMELINE_709 = re.compile(r"rec\.?\s*709\s*(-\s*a\b|.*gamma\s*2\.[24])", re.IGNORECASE)
_TRUE = ("1", "true", "yes", "on")


# --- small helpers -------------------------------------------------------------

def _fmt(v: float) -> str:
    return f"{float(v) + 0.0:.6f}"  # + 0.0 turns -0.0 into 0.0


def _triple(values) -> str:
    return " ".join(_fmt(v) for v in values)


def _cdl(node: int, slope, offset, power, saturation) -> dict:
    return {"NodeIndex": str(node), "Slope": _triple(slope), "Offset": _triple(offset),
            "Power": _triple(power), "Saturation": _fmt(saturation)}


def _cdl_from_engine(node: int, cdl: dict) -> dict:
    return _cdl(node, cdl["slope"], cdl["offset"], cdl["power"], cdl["saturation"])


def _graph(item: Any) -> Any:
    graph = item.GetNodeGraph()
    if not graph:
        raise ResolveError(f"Couldn't read the node graph of clip '{item.GetName()}'.")
    return graph


def _node_count(graph: Any) -> int:
    n = graph.GetNumNodes()
    if n is None:
        raise ResolveError("Couldn't read the clip's node count.")
    return int(n)


def _labels(graph: Any) -> list[str]:
    return [graph.GetNodeLabel(i) or "" for i in range(1, _node_count(graph) + 1)]


def _set_cdl(item: Any, cdl: dict, what: str) -> None:
    if not item.SetCDL(cdl):
        raise ResolveError(f"Resolve refused to set the {what} CDL on node {cdl['NodeIndex']}.")


def _new_run_dir(work_dir: Path, clip_name: str) -> Path:
    base = Path(work_dir) / f"{sanitize(clip_name)[:60] or 'clip'}_{time.strftime('%Y%m%d-%H%M%S')}"
    run, n = base, 1
    while run.exists():
        n += 1
        run = base.with_name(f"{base.name}-{n}")
    run.mkdir(parents=True)
    return run


# --- timecode / clips -------------------------------------------------------------

def frames_to_timecode(frames: int, fps: float, drop_frame: bool = False) -> str:
    """HH:MM:SS:FF; fractional rates round (23.976 -> 24, 29.97 -> 30).

    With ``drop_frame`` at 30/60 fps, uses SMPTE drop-frame numbering
    (skip 2/4 labels each minute except every tenth) and the ``;`` separator.
    """
    rate = max(1, round(float(fps)))
    frames, sep = int(frames), ":"
    if drop_frame and rate in (30, 60):
        drop = rate // 15
        per_min, per_10 = rate * 60 - drop, rate * 600 - drop * 9
        tens, rem = divmod(frames, per_10)
        frames += drop * 9 * tens + (drop * ((rem - drop) // per_min) if rem >= drop else 0)
        sep = ";"
    ff, secs = frames % rate, frames // rate
    return f"{secs // 3600:02d}:{secs // 60 % 60:02d}:{secs % 60:02d}{sep}{ff:02d}"


def _setting(conn: Connection, timeline: Any, key: str) -> str:
    """A timeline setting, falling back to the project's when the timeline gives nothing."""
    for source in (timeline, conn.project()):
        value = source.GetSetting(key)
        if value not in (None, ""):
            return str(value).strip()
    return ""


def _frame_rate(conn: Connection, timeline: Any) -> float:
    for source in (timeline, conn.project()):
        match = re.match(r"\s*(\d+(?:\.\d+)?)", str(source.GetSetting("timelineFrameRate") or ""))
        if match and float(match.group(1)) > 0:
            return float(match.group(1))
    return 24.0


def _drop_frame(conn: Connection, timeline: Any) -> bool:
    """DF if timelineDropFrameTimecode is truthy or the frame rate reads like '29.97 DF'."""
    return (_setting(conn, timeline, "timelineDropFrameTimecode").lower() in _TRUE
            or _setting(conn, timeline, "timelineFrameRate").upper().endswith("DF"))


def _clip_timecode(conn: Connection, timeline: Any, frame: int) -> str:
    return frames_to_timecode(frame, _frame_rate(conn, timeline),
                              drop_frame=_drop_frame(conn, timeline))


def _open_color_page(conn: Connection) -> None:
    # The playhead API only works on Cut/Edit/Color/Fairlight/Deliver, and stills are
    # exported from the Color page.
    if not conn.resolve().OpenPage("color"):
        raise ResolveError("Couldn't open the Color page in Resolve.")


def _parse_ref(ref: ClipRef) -> tuple[int, int]:
    match = re.fullmatch(r"\s*(\d+)\s*:\s*(\d+)\s*", str(ref))
    if not match:
        raise ResolveError(f"Clip '{ref}' isn't valid — use 'current' or '<track>:<position>' like '1:3'.")
    return int(match.group(1)), int(match.group(2))


def _items(timeline: Any, track: int) -> list:
    return list(timeline.GetItemListInTrack("video", track) or [])


def list_clips(conn: Connection) -> list[dict]:
    timeline = conn.timeline()
    clips = []
    for track in range(1, int(timeline.GetTrackCount("video") or 0) + 1):
        for index, item in enumerate(_items(timeline, track), start=1):
            graph = item.GetNodeGraph()
            clips.append({"ref": f"{track}:{index}", "name": item.GetName(), "track": track,
                          "index": index, "start": item.GetStart(), "end": item.GetEnd(),
                          "nodes": int(graph.GetNumNodes() or 0) if graph else 0})
    return clips


def get_clip(conn: Connection, ref: ClipRef) -> Any:
    """The clip for ``ref`` with the playhead on it (Color page open). A '<track>:<index>'
    ref puts the playhead on the clip's middle frame; 'current' leaves it where it is."""
    _open_color_page(conn)
    timeline = conn.timeline()
    if str(ref).strip().lower() == "current":
        item = timeline.GetCurrentVideoItem()
        if not item:
            raise ResolveError(MSG_NO_CLIP)
        return item
    track, index = _parse_ref(ref)
    items = _items(timeline, track) if 1 <= track <= int(timeline.GetTrackCount("video") or 0) else []
    if not 1 <= index <= len(items):
        raise ResolveError(f"No clip at video track {track}, position {index}.")
    item = items[index - 1]
    start = int(item.GetStart() or 0)
    end = item.GetEnd()
    middle = start + max(0, int(end if end is not None else start) - start) // 2
    _move_playhead(timeline, _clip_timecode(conn, timeline, middle), item)
    return item


def _move_playhead(timeline: Any, timecode: str, item: Any) -> None:
    """Move to ``timecode`` and check the playhead really is on ``item``."""
    landed = timeline.GetCurrentVideoItem() if timeline.SetCurrentTimecode(timecode) else None
    if not landed or landed.GetUniqueId() != item.GetUniqueId():
        raise ResolveError(f"Couldn't move the playhead onto clip '{item.GetName()}' — "
                           "check the timeline frame rate / timecode.")


# --- frames --------------------------------------------------------------------------

def _grab_bypassed(conn: Connection, item: Any, out_path: Path,
                   graded: Path | None = None) -> Path:
    """Export the current frame with every node disabled. With ``graded`` (the same frame
    with the grade on), re-export a few times while the two are still identical, in case
    Resolve hasn't refreshed the viewer after disabling the nodes."""
    graph = _graph(item)
    with frames.bypassed(graph, _node_count(graph)):
        if graded is None:
            return frames.export_still(conn, out_path)
        return frames.export_expecting_change(conn, out_path, graded)[0]


def grab_frame(conn: Connection, ref: ClipRef, out_path: Path, bypass_grade: bool = False) -> Path:
    """Export the clip's frame under the playhead (Color page) to ``out_path``.

    ``bypass_grade`` disables every node for the grab and afterwards re-enables
    *all* nodes — the API has no GetNodeEnabled, so a node the user had switched
    off comes back on.
    """
    item = get_clip(conn, ref)
    if not bypass_grade:
        return frames.export_still(conn, out_path)
    return _grab_bypassed(conn, item, out_path)


# --- grade inspection -------------------------------------------------------------------

def _node_is_bare(graph: Any, i: int) -> bool:
    """No LUT, and Resolve doesn't report tools on the node (an empty list, or no answer)."""
    if graph.GetLUT(i):
        return False
    try:
        tools = graph.GetToolsInNode(i)
    except Exception:
        return True
    return not (isinstance(tools, (list, tuple)) and len(tools) > 0)


def _is_template_shaped(graph: Any) -> bool:
    return [l.lower() for l in _labels(graph)] == [l.lower() for l in TEMPLATE_LABELS]


def _is_empty(graph: Any) -> bool:
    """Structurally blank: one unlabelled bare node, or our 3 labelled template nodes, all
    bare. Wheel/curve work may still be there: the caller must also compare the frame with
    and without the grade."""
    if _is_template_shaped(graph):
        return all(_node_is_bare(graph, i) for i in (1, 2, 3))
    if _node_count(graph) != 1 or (graph.GetNodeLabel(1) or "").strip():
        return False
    return _node_is_bare(graph, 1)


def _classify(item: Any) -> str:
    """'ours' (our template + LUT), 'blank' (see _is_empty; pixels still to check) or 'graded'."""
    if is_own_grade(item):
        return "ours"
    return "blank" if _is_empty(_graph(item)) else "graded"


def has_existing_grade(item: Any) -> bool:
    """Structural check only: True if the node graph itself shows somebody else's grade.
    A False answer for a blank clip still needs the pixel check in _prepare_clip."""
    return _classify(item) == "graded"


def _is_our_lut(path: str) -> bool:
    if not path:
        return False
    p = PureWindowsPath(path)
    if p.is_absolute():
        return _in_lut_dir(path)
    return len(p.parts) >= 2 and p.parts[-2].lower() == LUT_SUBFOLDER.lower()


def _in_lut_dir(path: str) -> bool:
    try:
        return Path(path).resolve().is_relative_to(lut_dir().resolve())
    except OSError:
        return False


def is_own_grade(item: Any) -> bool:
    """Our 3-node template with our LUT on node 2: safe to replace without asking."""
    graph = _graph(item)
    if [l.lower() for l in _labels(graph)] != [l.lower() for l in TEMPLATE_LABELS]:
        return False
    return (_is_our_lut(graph.GetLUT(2) or "")
            and not graph.GetLUT(1) and not graph.GetLUT(3))


MSG_NEEDS_NODES = (
    "'{name}' doesn't have the 3 ColorMatch nodes yet, so nothing was changed. In Resolve's "
    "Color page, on this clip: press Alt+S twice (3 nodes in a row), then right-click each "
    "node → Node Label: Balance, Match LUT, Look Trim. Or copy them from an already matched "
    "clip (select this clip, middle-click the matched one in the clip strip). Then run the "
    "match again. (This tool can't add nodes itself: loading a node template crashes "
    "Resolve 21 free.)")
NOTE_LEFTOVER = (" The LUT and both CDLs were replaced, but any other adjustments in these 3 "
                 "nodes (wheels, curves, windows) are still there — reset them by hand for a "
                 "clean match.")
ASK_HINT = " Ask the user, then call again with on_existing='replace'."
MSG_HAND_CHANGED = ("This clip has a ColorMatch grade that was changed by hand since the last "
                    "match (nodes 1–3). Replace it?")
NOTE_NO_RECORD = (" Replaced the previous ColorMatch grade (including any manual changes to "
                  "nodes 1/3).")


def _check_on_existing(on_existing: str) -> None:
    if on_existing not in ("ask", "replace"):
        raise ResolveError(f"on_existing must be 'ask' or 'replace', not '{on_existing}'.")


def _graded_message(item: Any) -> str:
    return (f"Clip '{item.GetName()}' already has a grade ({_node_count(_graph(item))} "
            f"node(s)). Matching replaces it.{ASK_HINT}")


def _changed_by_hand(conn: Connection, timeline: Any, item: Any, run: Path,
                     state_dir: Path) -> bool | None:
    """Compare the graded frame with the one we left after our last match on this clip.
    None when there's no usable record (no file, or its frame is no longer on the clip)."""
    record = frames.load_record(state_dir, item.GetUniqueId())
    if record is None:
        return None
    if record["hand"]:
        return True
    here = timeline.GetCurrentTimecode()
    there = record["timecode"] or here
    if there != here:
        try:
            _move_playhead(timeline, there, item)
        except ResolveError:
            _move_playhead(timeline, here, item)
            return None
    try:
        now = frames.export_still(conn, run / "graded.png")
    finally:
        if there != here:
            _move_playhead(timeline, here, item)
    return frames.differs(now, record["image"])


def _prepare_clip(conn: Connection, timeline: Any, item: Any, on_existing: str, run: Path,
                  state_dir: Path) -> tuple[str | None, Path | None, str, bool]:
    """Decide whether the clip's grade may be replaced, without changing it.

    Returns (confirmation message, None, "", False) to stop, or (None, bypassed "before"
    frame, note for the result, reuse). ``reuse`` is True when the clip already carries the
    3 template nodes and they provably hold nothing but what we are about to overwrite
    (blank and pixel-identical when bypassed, or our own grade unchanged since our last
    match): then the grade is filled in place, without ResetAllGrades/ApplyGradeFromDRX. Replaceable without asking: our own grade unchanged since our last
    match, or a structurally blank clip whose frame looks the same with the grade bypassed.
    The bypassed frame is re-exported while it still matches the graded one, so a viewer
    that hasn't refreshed can neither hide a grade nor feed the graded frame to the engine.
    """
    _check_on_existing(on_existing)
    if not _is_template_shaped(_graph(item)):
        raise ResolveError(MSG_NEEDS_NODES.format(name=item.GetName() or "this clip"))
    kind, note = _classify(item), ""
    changed = None
    if on_existing == "ask" and kind == "graded":
        return _graded_message(item), None, "", False
    if on_existing == "ask" and kind == "ours":
        changed = _changed_by_hand(conn, timeline, item, run, state_dir)
        if changed:
            return MSG_HAND_CHANGED + ASK_HINT, None, "", False
        note = NOTE_NO_RECORD if changed is None else ""
    graded = frames.export_still(conn, run / "graded.png")
    before = _grab_bypassed(conn, item, run / "before.png", graded=graded)
    differs = frames.differs(graded, before)
    if differs:
        if on_existing == "ask" and kind == "blank":
            return _graded_message(item), None, "", False
    elif kind == "ours":  # our LUT is on, so the bypassed frame should look different
        note += STALE_NOTE
    shaped = _is_template_shaped(_graph(item))
    reuse = shaped and ((kind == "blank" and not differs) or (kind == "ours" and changed is False))
    return None, before, note, reuse


def _is_managed(project: Any) -> bool:
    mode = str(project.GetSetting("colorScienceMode") or "").lower()
    return "colormanaged" in mode or "aces" in mode


def check_color_management(conn: Connection, timeline: Any) -> tuple[bool, str]:
    """(managed, note). Refuses a managed project whose timeline space isn't Rec.709."""
    if not _is_managed(conn.project()):
        return False, ""
    space = _setting(conn, timeline, "colorSpaceTimeline")
    if not space:
        return True, (" (Couldn't read the timeline color space of this color-managed "
                      "project; assumed Rec.709.)")
    if not _TIMELINE_709.search(space):
        raise ResolveError(
            f"This project's timeline color space is {space}. ColorMatch LUTs are built for "
            "Rec.709 — set Project Settings → Color Management → Timeline color space to "
            "Rec.709 Gamma 2.4, or use an unmanaged (DaVinci YRGB) project.")
    return True, ""


def detect_source(conn: Connection, item: Any) -> str:
    if _is_managed(conn.project()):
        return "rec709"  # Resolve already converts the clip into the timeline space
    media = item.GetMediaPoolItem()
    props = (media.GetClipProperty() if media else None) or {}
    for value in props.values():
        if any(marker in str(value).lower() for marker in _HLG_MARKERS):
            return "hlg"
    return "rec709"


# --- LUT + template ---------------------------------------------------------------

def lut_dir() -> Path:
    """Our subfolder of Resolve's master LUT folder (created if missing)."""
    program_data = os.environ.get("PROGRAMDATA") or r"C:\ProgramData"
    path = Path(program_data) / "Blackmagic Design" / "DaVinci Resolve" / "Support" / "LUT" / LUT_SUBFOLDER
    path.mkdir(parents=True, exist_ok=True)
    return path


def sanitize(name: str) -> str:
    return _FORBIDDEN.sub("_", str(name)).rstrip(". ")


def install_lut(conn: Connection, cube_text: str, clip_name: str) -> Path:
    digest = hashlib.sha1(cube_text.encode("utf-8")).hexdigest()[:8]
    try:
        path = lut_dir() / f"{sanitize(clip_name)[:60]}_{digest}.cube"
        path.write_bytes(cube_text.encode("utf-8"))
    except OSError as exc:
        raise ResolveError(f"Couldn't write the match LUT into Resolve's LUT folder: {exc}") from exc
    if not conn.project().RefreshLUTList():
        raise ResolveError("Resolve couldn't refresh its LUT list after installing the match LUT.")
    return path


def apply_template(item: Any) -> None:
    if not TEMPLATE_PATH.is_file():
        raise ResolveError(f"The node template {TEMPLATE_PATH} is missing — run "
                           "setup_node_template first.")
    graph = _graph(item)
    if not graph.ApplyGradeFromDRX(str(TEMPLATE_PATH), 0):
        raise ResolveError(f"Resolve couldn't apply the node template {TEMPLATE_PATH}.")
    labels = _labels(graph)
    if [l.lower() for l in labels] != [l.lower() for l in TEMPLATE_LABELS]:
        raise ResolveError(
            f"The node template should give 3 nodes labelled {', '.join(TEMPLATE_LABELS)}, "
            f"but the clip has {len(labels)}: {', '.join(repr(l) for l in labels)}. "
            "Re-run setup_node_template.")


def _set_lut(item: Any, lut_path: str) -> None:
    if not _graph(item).SetLUT(2, str(lut_path)):
        raise ResolveError(f"Resolve refused to set the LUT {lut_path} on node 2 (Match LUT).")


TRIM_BOUNDS = {  # name: (low, high, low is exclusive)
    "exposure": (-4.0, 4.0, False), "contrast": (-0.9, 2.0, True),
    "saturation": (0.0, 4.0, False), "warmth": (-5.0, 5.0, False), "tint": (-5.0, 5.0, False),
}


def _check_trim(**values: float) -> None:
    for name, value in values.items():
        low, high, open_low = TRIM_BOUNDS[name]
        ok = math.isfinite(value) and value <= high and (value > low if open_low else value >= low)
        if not ok:
            bracket = "(" if open_low else "["
            raise ResolveError(f"{name} must be in {bracket}{low:g}, {high:g}], not {value}.")


def trim_to_cdl(exposure: float = 0.0, contrast: float = 0.0, saturation: float = 1.0,
                warmth: float = 0.0, tint: float = 0.0) -> dict:
    _check_trim(exposure=float(exposure), contrast=float(contrast),
                saturation=float(saturation), warmth=float(warmth), tint=float(tint))
    slope = 2 ** (exposure / 2.4) * (1 + contrast)
    rgb = (slope * (1 + 0.1 * warmth), slope * (1 - 0.1 * tint), slope * (1 - 0.1 * warmth))
    return _cdl(3, rgb, [-0.435 * contrast] * 3, [1.0] * 3, saturation)


# --- tools -----------------------------------------------------------------------------

RESET_NOTE = " (The clip's grade was reset — re-run the match or undo in Resolve.)"


@contextmanager
def _reset_grade(item: Any, name: str):
    """Reset the clip's grade; errors raised inside the block say the grade is gone."""
    if not _graph(item).ResetAllGrades():
        raise ResolveError(f"Resolve couldn't reset the grade on clip '{name}'.")
    try:
        yield
    except ResolveError as exc:
        raise ResolveError(f"{exc}{RESET_NOTE}") from exc

def _stage_reference(conn: Connection, reference: str, run: Path) -> Path:
    if reference.lower().startswith("clip:"):
        return grab_frame(conn, reference[5:], run / "reference.png")
    src = Path(reference)
    if not src.is_file():
        raise ResolveError(f"Reference image not found: {reference}")
    dest = run / f"reference{src.suffix.lower() or '.png'}"
    shutil.copyfile(src, dest)
    return dest


def _fit(before: Path, reference: Path, strength: float, protect_skin: bool, src: str) -> dict:
    try:
        return colormatch_engine.fit(str(before), str(reference),
                                     strength=min(1.0, max(0.0, float(strength))),
                                     protect_skin=bool(protect_skin), source=src)
    except (KeyboardInterrupt, SystemExit, GeneratorExit):
        raise
    except ValueError as exc:
        raise ResolveError(f"The color engine couldn't match these images: {exc}") from exc
    except BaseException as exc:  # e.g. pyo3's PanicException derives from BaseException
        raise ResolveError(f"The color engine failed: {type(exc).__name__}: {exc}") from exc


@contextmanager
def _in_place(name: str):
    try:
        yield
    except ResolveError as exc:
        raise ResolveError(f"{exc} (Clip '{name}' may be partly updated: its 3 ColorMatch "
                           "nodes were filled in place.)") from exc


def _apply_grade(conn: Connection, item: Any, name: str, lut: str, balance: dict,
                 run: Path, before: Path, reuse: bool = False) -> tuple[Path, str]:
    """Fill the clip's 3 template nodes in place: LUT, CDLs, then export the result.
    Returns (after, note). Never resets the grade or loads the .drx template: on Resolve 21
    free ApplyGradeFromDRX crashed Resolve every time it was tried live. ``reuse`` False
    means the nodes held other work the user agreed to replace: that work stays, and the
    note says so."""
    with _in_place(name):
        _set_lut(item, lut)
        _set_cdl(item, _cdl_from_engine(1, balance), "Balance")
        _set_cdl(item, trim_to_cdl(), "Look Trim")
        after, changed = frames.export_expecting_change(conn, run / "after.png", before)
    return after, ("" if reuse else NOTE_LEFTOVER) + ("" if changed else STALE_NOTE)


def _source_note(source: str, src: str, managed: bool) -> str:
    if managed:
        return " (color-managed project: Resolve converts the clip to the Rec.709 timeline)"
    if source == "auto" and src == "rec709":
        return (" (couldn't tell if the clip is HLG, so assumed Rec.709 — ask for "
                "source='hlg' if it is)")
    return ""


def match_to_reference(conn: Connection, reference: str, clip: ClipRef = "current",
                       strength: float = 0.85, protect_skin: bool = True, source: str = "auto",
                       on_existing: str = "ask", *, work_dir: Path) -> dict:
    if source not in _SOURCES:
        raise ResolveError(f"source must be one of {', '.join(_SOURCES)}, not '{source}'.")
    _check_on_existing(on_existing)
    item = get_clip(conn, clip)
    timeline = conn.timeline()
    managed, cm_note = check_color_management(conn, timeline)
    name = item.GetName() or "clip"
    state = Path(work_dir) / "state"

    # Everything that can fail without touching the grade happens before the reset.
    run = _new_run_dir(work_dir, name)
    ask, before, note, reuse = _prepare_clip(conn, timeline, item, on_existing, run, state)
    if ask:
        shutil.rmtree(run, ignore_errors=True)
        return {"status": "needs_confirmation", "message": ask, "images": {}, "score": {},
                "lut_path": "", "source": "", "balance_cdl": {}}
    here = timeline.GetCurrentTimecode()
    if reference.lower().startswith("clip:"):
        try:
            ref_path = _stage_reference(conn, reference, run)
        finally:
            _move_playhead(timeline, here, item)
    else:
        ref_path = _stage_reference(conn, reference, run)

    src = detect_source(conn, item) if source == "auto" else source
    fit = _fit(before, ref_path, strength, protect_skin, src)
    (run / "preview.png").write_bytes(bytes(fit["preview_png"]))
    lut = install_lut(conn, fit["cube_text"], name)
    after, stale = _apply_grade(conn, item, name, str(lut), fit["balance_cdl"], run, before,
                                reuse)
    frames.save_record(state, item.GetUniqueId(), after, here, trim_to_cdl())

    score = dict(fit["score"])
    message = (f"Matched '{name}' to the reference: {score['match_pct']:.0f}% match, "
               f"source {src}{_source_note(source, src, managed)}{cm_note}. Balance CDL on "
               f"node 1, LUT {lut.name} on node 2, Look Trim neutral.{note}{stale}")
    return {"status": "done", "message": message,
            "images": {"reference": ref_path, "before": before, "after": after},
            "score": score, "lut_path": str(lut), "source": src,
            "balance_cdl": dict(fit["balance_cdl"])}


def adjust_trim(conn: Connection, clip: ClipRef, work_dir: Path, **trim) -> dict:
    cdl = trim_to_cdl(**trim)
    item = get_clip(conn, clip)
    labels = [l.lower() for l in _labels(_graph(item))]
    if labels != [l.lower() for l in TEMPLATE_LABELS]:
        raise ResolveError(f"Clip '{item.GetName()}' doesn't have the ColorMatch nodes — "
                           "run match_to_reference on it first.")
    timeline = conn.timeline()
    here = timeline.GetCurrentTimecode()
    state, uid = Path(work_dir) / "state", item.GetUniqueId()
    run = _new_run_dir(work_dir, item.GetName() or "clip")
    record = frames.load_record(state, uid)
    same_frame = record is not None and record["timecode"] == here
    # Keep hand changes made since our last match visible to the next match_to_reference.
    hand = bool(_changed_by_hand(conn, timeline, item, run, state))
    _set_cdl(item, cdl, "Look Trim")
    note = ""
    if same_frame and record["trim"] != cdl:
        after, changed = frames.export_expecting_change(conn, run / "after.png", record["image"])
        note = "" if changed else STALE_NOTE.strip()
    else:
        after = frames.export_still(conn, run / "after.png")
    frames.save_record(state, uid, after, here, cdl, hand=hand)
    return {"after": after, "cdl": cdl, "note": note}


def apply_match_to_clips(conn: Connection, lut_path: str, clips: list[ClipRef],
                         on_existing: str = "ask", *, work_dir: Path) -> list[dict]:
    """Template + the same LUT + neutral CDLs per clip; checks and records like a match."""
    if not Path(lut_path).is_file():
        raise ResolveError(f"LUT not found: {lut_path}")
    if not _in_lut_dir(lut_path):
        raise ResolveError(f"The LUT must be one this tool installed in {lut_dir()} "
                           f"(Resolve's {LUT_SUBFOLDER} LUT folder), not {lut_path}.")
    _check_on_existing(on_existing)
    timeline = conn.timeline()
    _, cm_note = check_color_management(conn, timeline)
    state = Path(work_dir) / "state"
    results = []
    for ref in clips:
        try:
            item = get_clip(conn, ref)
            name = item.GetName() or ref
            run = _new_run_dir(work_dir, name)
            ask, before, note, reuse = _prepare_clip(conn, timeline, item, on_existing, run, state)
            if ask:
                shutil.rmtree(run, ignore_errors=True)
                results.append({"clip": ref, "status": "needs_confirmation", "message": ask})
                continue
            after, stale = _apply_grade(conn, item, name, lut_path, _NEUTRAL, run, before,
                                        reuse)
            frames.save_record(state, item.GetUniqueId(), after,
                               timeline.GetCurrentTimecode(), trim_to_cdl())
            results.append({"clip": ref, "status": "done", "message":
                            f"Applied {Path(lut_path).name} to '{name}'.{note}{stale}{cm_note}"})
        except ResolveError as exc:
            results.append({"clip": ref, "status": "error", "message": str(exc)})
        except Exception as exc:
            results.append({"clip": ref, "status": "error",
                            "message": f"{type(exc).__name__}: {exc}"})
    return results


def reset_clip_grade(conn: Connection, clip: ClipRef) -> None:
    item = get_clip(conn, clip)
    if not _graph(item).ResetAllGrades():
        raise ResolveError(f"Resolve couldn't reset the grade on clip '{item.GetName()}'.")


_TEMPLATE_STEPS = [
    "In DaVinci Resolve, open the Color page and click on an ungraded clip (a phone clip is "
    "fine) — or right-click the clip → Reset All Grades first.",
    "Press Alt+S twice so the clip has 3 nodes in a row.",
    "Right-click each node → Node Label, and name them in order: Balance, Match LUT, Look Trim.",
    "Ask me to run setup_node_template again — I'll save the template from that clip.",
]


_GRADED_STEPS = [
    "These nodes already have adjustments — reset the grade on this clip (right-click → "
    "Reset All Grades), re-add the 3 labelled nodes, then run setup again.",
]


def _node_has_grade(graph: Any, i: int) -> bool:
    if graph.GetLUT(i):
        return True
    try:
        tools = graph.GetToolsInNode(i)
    except Exception:
        return False  # API can't tell us; setup only reads, so proceed
    return bool(tools)


_GRADED = object()


def _template_clip(conn: Connection) -> Any | None:
    """The current Color-page clip if it carries exactly the 3 template nodes, else None."""
    if not conn.resolve().OpenPage("color"):
        raise ResolveError("Resolve wouldn't switch to the Color page.")
    item = conn.timeline().GetCurrentVideoItem()
    if not item:
        return None
    graph = item.GetNodeGraph()
    if not graph or [l.lower() for l in _labels(graph)] != [l.lower() for l in TEMPLATE_LABELS]:
        return None
    if any(_node_has_grade(graph, i) for i in (1, 2, 3)):
        return _GRADED
    return item


def _export_template(album: Any, still: Any, templates: Path, prefix: str) -> Path:
    """Export ``still`` as .drx into a scratch folder, return the new .drx (still in scratch)."""
    scratch = templates / "_export_tmp"
    shutil.rmtree(scratch, ignore_errors=True)
    scratch.mkdir(parents=True)
    if not album.ExportStills([still], str(scratch), prefix, "drx"):
        raise ResolveError("Resolve couldn't export the node template (ExportStills failed).")
    new = [p for p in scratch.iterdir()
           if p.suffix.lower() == ".drx"
           and p.name.lower().startswith(prefix.lower())]
    if not new:
        raise ResolveError(
            f"Resolve didn't write the template file — no new {prefix}*.drx appeared in {scratch}.")
    return max(new, key=lambda p: p.stat().st_mtime)


def setup_node_template(conn: Connection) -> dict:
    """Create the 3-node ``.drx`` template from the user's prepared clip (idempotent)."""
    if TEMPLATE_PATH.is_file():
        return {"status": "ready", "hint": "To rebuild the template, delete "
                "templates/ColorMatch_3node.drx and run setup again."}
    clip = _template_clip(conn)
    if clip is _GRADED:
        return {"status": "needs_user", "steps": list(_GRADED_STEPS)}
    if clip is None:
        return {"status": "needs_user", "steps": list(_TEMPLATE_STEPS)}
    project = conn.project()
    still = conn.timeline().GrabStill()
    if not still:
        raise ResolveError("Resolve couldn't grab a still of the current frame.")
    templates = TEMPLATE_PATH.parent
    scratch = templates / "_export_tmp"
    album = None
    try:
        gallery = project.GetGallery()
        album = gallery.GetCurrentStillAlbum() if gallery else None
        if not album:
            raise ResolveError("Couldn't open Resolve's current still album.")
        exported = _export_template(album, still, templates, TEMPLATE_PATH.stem)
        os.replace(exported, TEMPLATE_PATH)
    finally:
        try:
            if album:
                album.DeleteStills([still])
        except Exception:
            pass  # best-effort cleanup; never mask the real error
        shutil.rmtree(scratch, ignore_errors=True)
    return {"status": "created"}


def _ref_of(timeline: Any, item: Any) -> str | None:
    uid = item.GetUniqueId()
    for track in range(1, int(timeline.GetTrackCount("video") or 0) + 1):
        for index, other in enumerate(_items(timeline, track), start=1):
            if uid and other.GetUniqueId() == uid:
                return f"{track}:{index}"
    return None


def resolve_status(conn: Connection) -> dict:
    resolve = conn.resolve()
    product = None
    try:
        product = resolve.GetProductName()
    except Exception:
        pass
    project = conn.project()
    timeline = project.GetCurrentTimeline()
    clip = None
    if timeline:
        item = timeline.GetCurrentVideoItem()
        if item:
            graph = item.GetNodeGraph()
            clip = {"name": item.GetName(), "ref": _ref_of(timeline, item),
                    "nodes": int(graph.GetNumNodes() or 0) if graph else 0}
    return {"version": resolve.GetVersionString(), "product": product or None,
            "project": project.GetName() if hasattr(project, "GetName") else None,
            "timeline": timeline.GetName() if timeline and hasattr(timeline, "GetName") else None,
            "page": resolve.GetCurrentPage(), "clip_under_playhead": clip,
            "lut_dir": str(lut_dir())}
