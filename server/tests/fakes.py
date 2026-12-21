"""In-memory fake of the DaVinci Resolve scripting API for tests.

    item = FakeItem(name="A001", nodes=["Node 1"])
    resolve = FakeResolve(project=FakeProject(timeline=FakeTimeline(tracks={1: [item]})))

Every fake has a ``fail`` set: any API method named in it returns None
(False for the bool-returning ones) instead of acting, e.g.
``item.graph.fail.add("SetLUT")``. Mutating calls are recorded on ``.calls``
as ``(method_name, *args)`` tuples.
"""
from __future__ import annotations

import hashlib
import os

from PIL import Image

_BOOL_METHODS = {
    "SetCDL", "SetLUT", "SetNodeEnabled", "ApplyGradeFromDRX", "ResetAllGrades",
    "OpenPage", "RefreshLUTList", "ExportCurrentFrameAsStill", "ExportStills",
    "DeleteStills", "SetCurrentTimecode",
}


class _Fake:
    def __init__(self, fail=()):
        self.fail = set(fail)
        self.calls: list[tuple] = []

    def _run(self, name, *args, record=True):
        """Record the call; return (ok, failure_value)."""
        if record:
            self.calls.append((name, *args))
        if name in self.fail:
            return False, (False if name in _BOOL_METHODS else None)
        return True, None


class FakeMediaPoolItem(_Fake):
    def __init__(self, props=None, **kw):
        super().__init__(**kw)
        self.props = {"Clip Name": "clip", "FPS": "24", **(props or {})}

    def GetClipProperty(self, key=None):
        ok, bad = self._run("GetClipProperty", key, record=False)
        if not ok:
            return bad
        return self.props if key is None else self.props.get(key)


def _valid(index, n):
    return isinstance(index, int) and not isinstance(index, bool) and 1 <= index <= n


def _neutral_cdl(cdl):
    try:
        values = [float(x) for key in ("Slope", "Offset", "Power") for x in cdl[key].split()]
        return values == [1.0] * 3 + [0.0] * 3 + [1.0] * 3 and float(cdl["Saturation"]) == 1.0
    except (KeyError, ValueError, AttributeError):
        return False


def graded_image(image, signature):
    """``image`` as a grade with ``signature`` would render it (deterministic, visible shift)."""
    if not signature:
        return image
    digest = hashlib.md5(signature.encode()).digest()
    shift = [8 + b % 40 for b in digest[:3]]
    bands = [band.point(lambda v, s=s: min(255, v + s)) for band, s in zip(image.split(), shift)]
    return Image.merge("RGB", bands)


class FakeGraph(_Fake):
    def __init__(self, labels=None, tools=None, **kw):
        super().__init__(**kw)
        self.labels = list(labels if labels is not None else ["Node 1"])
        self.enabled = {i + 1: True for i in range(len(self.labels))}
        self.luts: dict[int, str] = {}
        self.tools: dict[int, list[str]] = dict(tools or {})  # node -> tool names
        self.cdls: dict[int, dict] = {}  # node -> last CDL set via TimelineItem.SetCDL
        # Grade work Resolve does NOT report through GetToolsInNode (e.g. wheels/curves):
        # it changes the exported pixels but is invisible to the structural checks.
        self.wheels: dict[int, str] = {}

    def grade_signature(self) -> str:
        """What the enabled nodes do to the picture ('' = nothing; the frame is untouched)."""
        parts = []
        for i in range(1, len(self.labels) + 1):
            if not self.enabled.get(i, True):
                continue
            cdl = self.cdls.get(i)
            if cdl and _neutral_cdl(cdl):
                cdl = None
            if self.luts.get(i) or self.tools.get(i) or cdl or self.wheels.get(i):
                parts.append(repr((i, self.luts.get(i), self.tools.get(i),
                                   sorted((cdl or {}).items()), self.wheels.get(i))))
        return ";".join(parts)

    def GetToolsInNode(self, index):
        ok, bad = self._run("GetToolsInNode", index, record=False)
        if not ok:
            return bad
        return list(self.tools.get(index, [])) if _valid(index, len(self.labels)) else None

    def GetNumNodes(self):
        ok, bad = self._run("GetNumNodes", record=False)
        return len(self.labels) if ok else bad

    def GetNodeLabel(self, index):
        ok, bad = self._run("GetNodeLabel", index, record=False)
        if not ok:
            return bad
        return self.labels[index - 1] if _valid(index, len(self.labels)) else ""

    def SetLUT(self, index, path):
        ok, bad = self._run("SetLUT", index, path)
        if ok and not _valid(index, len(self.labels)):
            return False  # real Resolve: 1 <= index <= GetNumNodes()
        if ok:
            self.luts[index] = path
        return ok or bad

    def GetLUT(self, index):
        ok, bad = self._run("GetLUT", index, record=False)
        if not ok:
            return bad
        return self.luts.get(index, "") if _valid(index, len(self.labels)) else ""

    def SetNodeEnabled(self, index, enabled):
        ok, bad = self._run("SetNodeEnabled", index, enabled)
        if ok and not _valid(index, len(self.labels)):
            return False
        if ok:
            self.enabled[index] = bool(enabled)
        return ok or bad

    def ApplyGradeFromDRX(self, path, grade_mode=0, items=None):
        ok, bad = self._run("ApplyGradeFromDRX", path, grade_mode)
        if ok:
            self.labels = ["Balance", "Match LUT", "Look Trim"]
            self.enabled = {1: True, 2: True, 3: True}
            self.luts, self.tools, self.cdls, self.wheels = {}, {}, {}, {}
        return ok or bad

    def ResetAllGrades(self):
        ok, bad = self._run("ResetAllGrades")
        if ok:
            # Real Resolve leaves one unlabelled node after a reset.
            self.labels, self.enabled, self.luts = [""], {1: True}, {}
            self.tools, self.cdls, self.wheels = {}, {}, {}
        return ok or bad


class FakeItem(_Fake):
    def __init__(self, name="Clip", start=0, end=100, nodes=None, uid=None,
                 media=None, **kw):
        super().__init__(**kw)
        self.name, self.start, self.end = name, start, end
        self.uid = uid or f"uid-{name}"
        self.graph = FakeGraph(nodes)
        self.media = media if media is not None else FakeMediaPoolItem({"Clip Name": name})

    def GetName(self):
        ok, bad = self._run("GetName", record=False)
        return self.name if ok else bad

    def GetStart(self):
        ok, bad = self._run("GetStart", record=False)
        return self.start if ok else bad

    def GetEnd(self):
        ok, bad = self._run("GetEnd", record=False)
        return self.end if ok else bad

    def GetUniqueId(self):
        ok, bad = self._run("GetUniqueId", record=False)
        return self.uid if ok else bad

    def GetMediaPoolItem(self):
        ok, bad = self._run("GetMediaPoolItem", record=False)
        return self.media if ok else bad

    def GetNodeGraph(self, layer=1):
        ok, bad = self._run("GetNodeGraph", record=False)
        return self.graph if ok else bad

    def SetCDL(self, cdl):
        ok, bad = self._run("SetCDL", dict(cdl))
        if not ok:
            return bad
        # Resolve wants all-string values and a 1-based NodeIndex string.
        if not all(isinstance(v, str) for v in cdl.values()):
            return False
        try:
            index = int(cdl["NodeIndex"])
        except (KeyError, ValueError):
            return False
        if not _valid(index, len(self.graph.labels)):
            return False
        self.graph.cdls[index] = dict(cdl)
        return True


class FakeStill:
    def __init__(self, label="still"):
        self.label = label


class FakeAlbum(_Fake):
    def __init__(self, companions=(), silent=False, **kw):
        super().__init__(**kw)
        self.stills: list[FakeStill] = []
        self.companions = tuple(companions)  # extra files written beside each export (e.g. "png")
        self.silent = silent  # ExportStills claims success but writes nothing

    def ExportStills(self, stills, folder, prefix="still", fmt="png"):
        ok, bad = self._run("ExportStills", list(stills), folder, prefix, fmt)
        if ok and not self.silent:
            for i, _ in enumerate(stills):
                for ext in (fmt, *self.companions):
                    path = os.path.join(folder, f"{prefix}_{i + 1}.{ext}")
                    Image.new("RGB", (4, 4), (128, 128, 128)).save(path, format="PNG")
        return ok or bad

    def DeleteStills(self, stills):
        ok, bad = self._run("DeleteStills", list(stills))
        if ok:
            self.stills = [s for s in self.stills if s not in stills]
        return ok or bad


class FakeGallery(_Fake):
    def __init__(self, album=None, **kw):
        super().__init__(**kw)
        self.album = album or FakeAlbum()

    def GetCurrentStillAlbum(self):
        ok, bad = self._run("GetCurrentStillAlbum", record=False)
        return self.album if ok else bad


class FakeTimeline(_Fake):
    def __init__(self, tracks=None, current=None, timecode="01:00:00:00", fps=24, **kw):
        super().__init__(**kw)
        self.tracks = tracks if tracks is not None else {1: [FakeItem()]}
        self.current = current
        self.timecode, self.fps = timecode, fps
        self.settings = {"timelineFrameRate": str(fps), "timelineDropFrameTimecode": "0"}
        self.album = None  # wired to the project gallery by FakeProject
        self.page = lambda: "edit"  # wired to FakeResolve.page by FakeResolve

    def _playhead_page(self):
        # Real Resolve: Get/SetCurrentTimecode only work on Cut/Edit/Color/Fairlight/Deliver.
        return self.page() not in ("media", "fusion")

    def GetSetting(self, name=""):
        ok, bad = self._run("GetSetting", name, record=False)
        if not ok:
            return bad
        return self.settings if name == "" else self.settings.get(name, "")

    def GetTrackCount(self, kind="video"):
        ok, bad = self._run("GetTrackCount", kind, record=False)
        return len(self.tracks) if ok else bad

    def GetItemListInTrack(self, kind, index):
        ok, bad = self._run("GetItemListInTrack", kind, index, record=False)
        return list(self.tracks.get(index, [])) if ok else bad

    def GetCurrentVideoItem(self):
        ok, bad = self._run("GetCurrentVideoItem", record=False)
        if not ok:
            return bad
        return self.current  # None when the playhead is not on a clip

    def GetCurrentTimecode(self):
        ok, bad = self._run("GetCurrentTimecode", record=False)
        if ok and not self._playhead_page():
            return ""
        return self.timecode if ok else bad

    def SetCurrentTimecode(self, tc):
        ok, bad = self._run("SetCurrentTimecode", tc)
        if ok and not self._playhead_page():
            return False
        if ok:
            self.timecode = tc
            frame = self._frame(tc)
            self.current = next(
                (i for items in self.tracks.values() for i in items
                 if i.start <= frame < i.end), None)
        return ok or bad

    def _frame(self, tc):
        h, m, sec, f = (int(x) for x in tc.replace(";", ":").split(":"))
        frame = ((h * 60 + m) * 60 + sec) * self.fps + f
        if ";" in tc:  # SMPTE drop-frame: skip 2 (4 at 60) labels/minute except every 10th
            minutes = h * 60 + m
            frame -= round(self.fps / 15) * (minutes - minutes // 10)
        return frame

    def GrabStill(self, still_frame_source=1):
        ok, bad = self._run("GrabStill", still_frame_source)
        if not ok:
            return bad
        still = FakeStill()
        if self.album is not None:
            self.album.stills.append(still)
        return still


class FakeProject(_Fake):
    """``image`` is the ungraded picture ExportCurrentFrameAsStill writes (default: mid-grey
    64x36); enabled nodes of the clip under the playhead that carry a LUT, tools, a
    non-neutral CDL or ``wheels`` shift it visibly. ``stale`` > 0 makes that many following
    exports repeat the previous picture (Resolve not having refreshed the viewer yet)."""

    def __init__(self, timeline="default", image=None, settings=None, gallery=None, **kw):
        super().__init__(**kw)
        self.timeline = FakeTimeline() if timeline == "default" else timeline
        self.image = image or Image.new("RGB", (64, 36), (128, 128, 128))
        self.settings = {"colorScienceMode": "davinciYRGB", **(settings or {})}
        self.gallery = gallery or FakeGallery()
        self.stale, self._last = 0, None
        if self.timeline is not None:
            self.timeline.album = self.gallery.album

    def GetCurrentTimeline(self):
        ok, bad = self._run("GetCurrentTimeline", record=False)
        return self.timeline if ok else bad

    def ExportCurrentFrameAsStill(self, path):
        ok, bad = self._run("ExportCurrentFrameAsStill", path)
        if ok:
            item = self.timeline.current if self.timeline is not None else None
            image = graded_image(self.image, item.graph.grade_signature() if item else "")
            if self.stale > 0 and self._last is not None:
                self.stale -= 1
                image = self._last
            self._last = image
            image.save(path, format="PNG")
        return ok or bad

    def RefreshLUTList(self):
        ok, bad = self._run("RefreshLUTList")
        return ok or bad

    def GetSetting(self, name=""):
        ok, bad = self._run("GetSetting", name, record=False)
        if not ok:
            return bad
        return self.settings if name == "" else self.settings.get(name, "")

    def GetGallery(self):
        ok, bad = self._run("GetGallery", record=False)
        return self.gallery if ok else bad


class FakeProjectManager(_Fake):
    def __init__(self, project, **kw):
        super().__init__(**kw)
        self.project = project

    def GetCurrentProject(self):
        ok, bad = self._run("GetCurrentProject", record=False)
        return self.project if ok else bad


class FakeResolve(_Fake):
    """Top-level handle. ``project=None`` simulates 'no project open'."""

    def __init__(self, project="default", version="21.0.0.1", page="edit", **kw):
        super().__init__(**kw)
        self.project = FakeProject() if project == "default" else project
        self.version, self.page = version, page
        self.manager = FakeProjectManager(self.project)
        timeline = getattr(self.project, "timeline", None)
        if timeline is not None:
            timeline.page = lambda: self.page

    def GetVersionString(self):
        ok, bad = self._run("GetVersionString", record=False)
        return self.version if ok else bad

    def GetProjectManager(self):
        ok, bad = self._run("GetProjectManager", record=False)
        return self.manager if ok else bad

    def OpenPage(self, page):
        ok, bad = self._run("OpenPage", page)
        if ok:
            self.page = page
        return ok or bad

    def GetCurrentPage(self):
        ok, bad = self._run("GetCurrentPage", record=False)
        return self.page if ok else bad
