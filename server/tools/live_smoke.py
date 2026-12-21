"""Read-only smoke test against a running DaVinci Resolve. Run this first:

    server\\.venv\\Scripts\\python server\\tools\\live_smoke.py

It prints, step by step with PASS/FAIL, what the MCP server relies on: the scripting
module, the connection, project/timeline/page, frame-rate and drop-frame keys, color
management, the clip under the playhead (with all its clip properties, to learn the HLG
keys), its nodes, and two still exports (one into a folder with a space in its name).

It changes nothing in Resolve: no page switch, no grade/node/LUT/CDL/setting calls. The
only files it writes are the two stills under %LOCALAPPDATA%\\resolve_color_mcp\\smoke.
Put the playhead on a clip in the Color page before running it.
"""
from __future__ import annotations

import os
import sys
import traceback
from pathlib import Path

RESULTS: list[bool] = []


def step(title: str, fn):
    """Run ``fn``; print PASS/FAIL with whatever it returns (or the error). Returns its value."""
    print(f"\n== {title}")
    try:
        value = fn()
    except Exception as exc:  # report and keep going
        RESULTS.append(False)
        print(f"   FAIL  {type(exc).__name__}: {exc}")
        traceback.print_exc(limit=1, file=sys.stdout)
        return None
    ok = value is not None and value is not False
    RESULTS.append(ok)
    print(f"   {'PASS' if ok else 'FAIL'}  {value!r}"[:2000])
    return value


def show(label: str, value) -> None:
    print(f"   {label}: {value!r}")


def main() -> int:
    print(f"Python {sys.version.split()[0]} at {sys.executable}")

    def import_module():
        from resolve_color_mcp.resolve_api import configure_environment

        configure_environment()
        show("RESOLVE_SCRIPT_API", os.environ.get("RESOLVE_SCRIPT_API"))
        show("RESOLVE_SCRIPT_LIB", os.environ.get("RESOLVE_SCRIPT_LIB"))
        import DaVinciResolveScript as dvr  # type: ignore[import-not-found]

        return dvr

    dvr = step("1. Import the fusionscript module (DaVinciResolveScript) from this venv",
               import_module)
    if dvr is None:
        return summary()

    resolve = dvr.scriptapp("Resolve")
    if resolve is None:
        print("\n   External scripting unavailable (normal on Resolve free); trying the bridge.")
        from resolve_color_mcp import bridge_client

        resolve = step("2. Connect via ColorMatch Bridge", bridge_client.connect)
    else:
        step("2. Connect: scriptapp('Resolve')", lambda: resolve)
    if resolve is None:
        print("   In Resolve: Workspace → Scripts → ColorMatch Bridge, then run this again.")
        return summary()
    step("   version", resolve.GetVersionString)
    step("   product", resolve.GetProductName)

    page = step("3. Current page", resolve.GetCurrentPage)
    if page != "color":
        print("   NOTE: not on the Color page — stills export and node reads may fail; "
              "this script won't switch pages for you.")
    manager = resolve.GetProjectManager()
    project = step("   current project", lambda: manager.GetCurrentProject() if manager else None)
    if project is None:
        return summary()
    show("project name", project.GetName())
    timeline = step("   current timeline", project.GetCurrentTimeline)
    if timeline is None:
        return summary()
    show("timeline name", timeline.GetName())

    print("\n== 4. Frame rate / drop frame (timeline, then project)")
    for key in ("timelineFrameRate", "timelineDropFrameTimecode"):
        show(f"timeline {key}", timeline.GetSetting(key))
        show(f"project  {key}", project.GetSetting(key))
    step("   current timecode", timeline.GetCurrentTimecode)

    print("\n== 5. Color management")
    for key in ("colorScienceMode", "colorSpaceTimeline", "colorSpaceInput",
                "colorSpaceOutput", "separateColorSpaceAndGamma"):
        show(f"project  {key}", project.GetSetting(key))
        show(f"timeline {key}", timeline.GetSetting(key))
    snapshot = project.GetSetting() or {}
    related = {k: v for k, v in snapshot.items()
               if any(w in k.lower() for w in ("color", "gamma", "hdr", "rcm", "aces"))}
    show(f"all project keys with color/gamma/hdr/rcm/aces ({len(related)})", related)

    item = step("6. Clip under the playhead (GetCurrentVideoItem)", timeline.GetCurrentVideoItem)
    if item is None:
        print("   Put the playhead on a clip (Color page) and run again.")
        return summary()
    show("name", item.GetName())
    show("UniqueId", item.GetUniqueId())
    show("start / end", (item.GetStart(), item.GetEnd()))
    media = item.GetMediaPoolItem()
    props = step("   clip properties (GetClipProperty())",
                 lambda: media.GetClipProperty() if media else None)
    for key, value in sorted((props or {}).items()):
        print(f"      {key} = {value!r}")

    graph = step("7. Node graph (GetNodeGraph)", item.GetNodeGraph)
    if graph is not None:
        count = step("   GetNumNodes", graph.GetNumNodes) or 0
        for i in range(1, int(count) + 1):
            show(f"node {i} label", graph.GetNodeLabel(i))
            show(f"node {i} GetLUT", graph.GetLUT(i))
            try:
                show(f"node {i} GetToolsInNode", graph.GetToolsInNode(i))
            except Exception as exc:
                show(f"node {i} GetToolsInNode raised", f"{type(exc).__name__}: {exc}")

    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    smoke = base / "resolve_color_mcp" / "smoke"
    targets = [smoke / "smoke.png", smoke / "with space" / "smoke frame.png"]
    exported = []
    for n, target in enumerate(targets, start=1):
        def export(target=target):
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                target.unlink()
            if not project.ExportCurrentFrameAsStill(str(target)):
                return False
            if not target.is_file():
                print(f"   Resolve returned True but {target} doesn't exist")
                return False
            from PIL import Image

            with Image.open(target) as img:
                exported.append(target)
                return f"{target} {img.size[0]}x{img.size[1]} {img.mode}"

        step(f"8.{n} ExportCurrentFrameAsStill → {target}", export)

    if len(exported) == 2:
        def compare():
            from resolve_color_mcp import frames

            diff = frames.mean_abs_diff(*exported)
            show("mean abs diff of the two exports (0-1)", diff)
            show("threshold", frames.DIFF_THRESHOLD)
            return diff <= frames.DIFF_THRESHOLD
        step("9. Two exports of the same frame look identical (pixel-check baseline)", compare)
    return summary()


def summary() -> int:
    failed = RESULTS.count(False)
    print(f"\n{len(RESULTS) - failed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
