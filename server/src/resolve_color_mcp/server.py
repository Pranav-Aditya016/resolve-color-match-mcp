"""MCP server (stdio) exposing the Resolve color-match workflow as tools."""
from __future__ import annotations

import functools
import io
import json
import os
import sys
import threading
import traceback
from pathlib import Path
from typing import Annotated, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.utilities.types import Image as McpImage
from PIL import Image
from pydantic import Field

from . import workflow
from .resolve_api import Connection, ResolveError

MAX_EDGE = 1024
CLIP_HELP = ("Clip to act on: 'current' (clip under the playhead, default) or '<track>:<index>' "
             "(1-based video track and clip position, as shown by list_clips, e.g. '1:3').")


def default_work_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "resolve_color_mcp" / "work"


def _png(path: Path | str) -> McpImage:
    """Load an image, downscale to <= 1024 px on the long edge, return it as PNG."""
    with Image.open(path) as img:
        img = img.convert("RGB")
        if max(img.size) > MAX_EDGE:
            scale = MAX_EDGE / max(img.size)
            img = img.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))),
                             Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
    return McpImage(data=buf.getvalue(), format="png")


def _json(value) -> str:
    return json.dumps(value, indent=2, default=str)


def build_server(conn: Connection | None = None, work_dir: Path | None = None) -> MCPServer:
    conn = conn or Connection()
    work = Path(work_dir) if work_dir else default_work_dir()
    mcp = MCPServer("resolve-color")

    lock = threading.Lock()  # tool calls may run on parallel worker threads; Resolve isn't thread-safe

    def safe(fn):
        """Serialize access to Resolve and turn every failure into a readable ToolError."""
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            with lock:
                try:
                    return fn(*args, **kwargs)
                except ToolError:
                    raise
                except ResolveError as exc:
                    raise ToolError(str(exc)) from exc
                except Exception as exc:
                    traceback.print_exc(file=sys.stderr)
                    raise ToolError(f"{type(exc).__name__}: {exc}") from exc
        return wrapper

    @mcp.tool()
    @safe
    def resolve_status() -> str:
        """Report DaVinci Resolve's state: version, project, timeline, current page, the clip
        under the playhead (name, ref, node count) and the LUT folder used by this tool. Call
        this first to check that Resolve is running and reachable; if it isn't, the error says
        how to enable external scripting."""
        return _json(workflow.resolve_status(conn))

    @mcp.tool()
    @safe
    def list_clips() -> str:
        """List video clips on the current timeline with ref ('<track>:<index>'), name,
        start/end frames and node count. Use the refs with the other tools' `clip` argument."""
        return _json(workflow.list_clips(conn))

    @mcp.tool()
    @safe
    def grab_frame(clip: Annotated[str, Field(description=CLIP_HELP)] = "current",
                   bypass_grade: Annotated[bool, Field(description=(
                       "Show the frame with the grade bypassed (ungraded). CAVEAT: this "
                       "re-enables ALL nodes afterwards, including any the user had switched "
                       "off."))] = False) -> list:
        """Export the clip's current frame from Resolve (opens the Color page; a '<track>:<index>'
        clip moves the playhead to that clip's middle frame) and return it as an image, as graded or with the grade bypassed.
        Use it to look at the result or at an ungraded frame."""
        def go():
            out = work / "grabs" / ("bypass.png" if bypass_grade else "graded.png")
            return workflow.grab_frame(conn, clip, out, bypass_grade=bypass_grade)
        return [_png(go())]

    @mcp.tool()
    @safe
    def setup_node_template() -> str:
        """One-time setup: create/validate the 3-node template (Balance → Match LUT → Look
        Trim) that match_to_reference needs. Returns a status; 'needs_user' lists manual steps
        to perform in Resolve, then call again."""
        return _json(workflow.setup_node_template(conn))

    @mcp.tool()
    @safe
    def match_to_reference(
        reference: Annotated[str, Field(description=(
            "Reference image file path, or clip:<track>:<index> to match another shot on the "
            "timeline (e.g. clip:1:2)."))],
        clip: Annotated[str, Field(description=CLIP_HELP)] = "current",
        strength: Annotated[float, Field(ge=0, le=1, description=(
            "How fully to match, 0–1. Default 0.85 (slightly under a full match looks more "
            "natural)."))] = 0.85,
        protect_skin: Annotated[bool, Field(description="Limit hue/chroma changes to skin tones.")] = True,
        source: Annotated[Literal["auto", "rec709", "hlg"], Field(description=(
            "Source transfer function of the clip; auto detects it (if it can't tell it assumes "
            "rec709 and says so). In a color-managed project leave it on auto: Resolve already "
            "converts the clip."))] = "auto",
        on_existing: Annotated[Literal["ask", "replace"], Field(description=(
            "What to do if the clip already has a grade. 'ask' (default) stops and returns a "
            "message so you can ask the user; 'replace' WIPES the clip's whole grade first. "
            "Only use 'replace' after the user agreed."))] = "ask",
    ) -> list:
        """Grade a clip to match a reference image (or another clip): builds a 3D LUT with the
        color engine and applies it through the 3-node template (Balance CDL, Match LUT, Look
        Trim). Returns the reference, before and after images (in that order) plus a JSON block
        with the match score and what was set. Look at the images and, if needed, refine with
        adjust_trim. If the clip already has a grade and on_existing='ask', nothing is changed
        and you get a message: ask the user, then re-call with on_existing="replace"."""
        result = workflow.match_to_reference(
            conn, reference, clip, strength, protect_skin, source, on_existing, work_dir=work)
        if result["status"] == "needs_confirmation":
            return [result["message"] + ' Ask the user, then re-call match_to_reference with '
                    'on_existing="replace" if they agree.']
        images = result["images"]
        payload = {k: v for k, v in result.items() if k != "images"}
        return [_png(images["reference"]), _png(images["before"]), _png(images["after"]),
                _json(payload)]

    @mcp.tool()
    @safe
    def adjust_trim(
        clip: Annotated[str, Field(description=CLIP_HELP)] = "current",
        exposure: Annotated[float, Field(ge=-4, le=4, description=(
            "Stops, -4..4; + brighter. Typical -1..1."))] = 0.0,
        contrast: Annotated[float, Field(gt=-0.9, le=2, description=(
            "Above -0.9, up to 2; + more contrast. Typical -0.5..0.5."))] = 0.0,
        saturation: Annotated[float, Field(ge=0, le=4, description=(
            "Multiplier 0..4; 1.0 = unchanged."))] = 1.0,
        warmth: Annotated[float, Field(ge=-5, le=5, description=(
            "-5..5; + warmer (more red, less blue). Typical -1..1."))] = 0.0,
        tint: Annotated[float, Field(ge=-5, le=5, description=(
            "-5..5; + more magenta, - more green. Typical -1..1."))] = 0.0,
    ) -> list:
        """Fine-tune the look after match_to_reference by setting the Look Trim node (node 3)
        via CDL. Values are absolute, not cumulative: each call replaces the previous trim.
        Requires the clip to have the ColorMatch nodes. Returns the updated graded frame and a
        JSON block with the CDL (and a note if Resolve may not have refreshed the frame)."""
        r = workflow.adjust_trim(
            conn, clip, work, exposure=exposure, contrast=contrast, saturation=saturation,
            warmth=warmth, tint=tint)
        payload = {"cdl": r["cdl"], **({"note": r["note"]} if r["note"] else {})}
        return [_png(r["after"]), _json(payload)]

    @mcp.tool()
    @safe
    def apply_match_to_clips(
        lut_path: Annotated[str, Field(description=(
            "A .cube path returned as lut_path by match_to_reference (must be in this tool's "
            "ColorMatch LUT folder)."))],
        clips: Annotated[list[str], Field(description="Clip refs like ['1:2', '1:3'].")],
        on_existing: Annotated[Literal["ask", "replace"], Field(description=(
            "'ask' skips clips that already have a grade and reports them; 'replace' WIPES "
            "their grade first (only after the user agreed)."))] = "ask",
    ) -> str:
        """Re-apply the template and a LUT made by an earlier match_to_reference to other
        clips (same look, neutral Balance and Trim; no per-clip analysis). Returns a per-clip
        status; clips needing confirmation are reported with status needs_confirmation, so ask
        the user and re-call with on_existing='replace' for those clips."""
        return _json(workflow.apply_match_to_clips(
            conn, lut_path, clips, on_existing, work_dir=work))

    @mcp.tool()
    @safe
    def reset_clip_grade(clip: Annotated[str, Field(description=CLIP_HELP)] = "current") -> str:
        """Reset ALL grading on the clip (every node, LUT and CDL). Destructive: only call it
        when the user explicitly asks."""
        workflow.reset_clip_grade(conn, clip)
        return f"Reset the grade on clip '{clip}'."

    return mcp


def main() -> None:
    build_server().run("stdio")
