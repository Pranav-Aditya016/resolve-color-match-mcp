# Resolve Color Match (MCP)

Tell Claude, in plain words, to make one of your clips look like a reference image (or like
another clip), and it grades the clip inside **DaVinci Resolve 21 (free)** for you.

It works as an MCP server (a small helper program Claude Code can talk to) written in Python,
plus a Rust "color engine" that does the actual color math. Nothing here needs Resolve Studio.

## What it does

- Looks at your reference and your clip, then builds a color lookup table (a LUT, a file that
  remaps colors) that makes the clip match.
- Applies it in Resolve through a fixed 3-node setup, so you can still see and tweak the grade.
- Shows you reference / before / after images and a match score, then lets you say
  "warmer", "less saturated", etc.

## What you need

1. **DaVinci Resolve 21 (free)**, running. The free version has no "External scripting"
   setting, so this project ships a tiny **ColorMatch Bridge** script that you start from
   inside Resolve (see below). Resolve Studio users can instead set Preferences → System →
   General → External scripting using = Local; then the bridge isn't needed.
2. **Rust** (stable, MSVC toolchain) and **Visual Studio Build Tools** (C++ workload). Rust
   needs these to compile the color engine.
3. **Python 3.13**.
4. **Claude Code**.

## Install (once)

Open PowerShell in the repo folder (called `<repo>` below) and run:

```powershell
# 1. Make a private Python environment
python -m venv server\.venv

# 2. Install the build tools and libraries
server\.venv\Scripts\python -m pip install maturin==1.16.0 pytest pillow numpy mcp==2.4.0

# 3. Compile the Rust color engine into that environment
$env:VIRTUAL_ENV="$PWD\server\.venv"
server\.venv\Scripts\python -m maturin develop --release -m engine\Cargo.toml

# 4. Install the server itself
server\.venv\Scripts\python -m pip install -e server

# 5. Put the ColorMatch Bridge into Resolve's Workspace → Scripts menu
server\.venv\Scripts\python -c "from resolve_color_mcp import bridge_client as b; print(b.install_script())"
```

## Start the bridge (each time you open Resolve)

In Resolve: **Workspace → Scripts → ColorMatch Bridge**. Nothing visible happens; Workspace →
Console shows "ColorMatch Bridge running". It listens on localhost only, with a random token
stored in `%LOCALAPPDATA%\resolve_color_mcp\bridge.json`, and stops when Resolve closes. Its
log is `%LOCALAPPDATA%\resolve_color_mcp\bridge.log`.

Optional check that everything works:

```powershell
cargo test --manifest-path engine/Cargo.toml
server\.venv\Scripts\python -m pytest server\tests -q
```

## Check the connection first (read-only)

With Resolve open, a project and timeline loaded, and the playhead on a clip in the **Color**
page, run this first:

```powershell
server\.venv\Scripts\python server\tools\live_smoke.py
```

It prints PASS/FAIL for each thing the tools rely on: the scripting module, the connection,
project / timeline / page, frame rate and drop-frame settings, color management, the clip under
the playhead (with all its clip properties), its nodes, and two test still exports (one into a
folder with a space in its name). It changes nothing in Resolve; the only files it writes are
the two stills in `%LOCALAPPDATA%\resolve_color_mcp\smoke`.

## Connect it to Claude Code (once)

```powershell
claude mcp add resolve-color --scope user -- "<repo>/server/.venv/Scripts/python.exe" -m resolve_color_mcp
```

Restart Claude Code. The tools below then appear under `resolve-color`.

## Give each clip the 3 nodes (before its first match)

Resolve's scripting API can't add nodes, and loading a saved node template
(`ApplyGradeFromDRX`) crashed Resolve 21 free in testing. So the tool never resets a grade or
loads a template: it only fills in 3 labelled nodes you add yourself.

1. On the **Color** page, select the clip and press **Alt+S** twice (3 nodes in a row).
2. Right-click each node → **Node Label**: `Balance`, `Match LUT`, `Look Trim`.

Faster for more clips: select the new clip, then **middle-click** an already matched clip in the
clip strip to copy its nodes. A clip without the 3 nodes is left untouched, and the tool replies
with these steps.

## Using it

Open a project and timeline in Resolve, then ask Claude things like:

- "Match the clip under the playhead to C:\refs\sunset.jpg"
- "Match clip 1:4 to clip 1:2"
- "Make it a bit warmer and less saturated"
- "Apply this match to clips 1:5 to 1:8"

A clip ref is `<track>:<position>`, for example `1:4` = video track 1, 4th clip. Ask Claude to
list the clips if you're unsure. With a ref, the tools switch Resolve to the Color page and put
the playhead on the clip's **middle frame**, and that frame is the one analysed. With
`current` (the default) the frame under the playhead is used, so park it on a representative
frame.

### The tools

| Tool | What it does |
|---|---|
| `resolve_status` | Checks Resolve is reachable; shows project, timeline, current clip. |
| `list_clips` | Lists clips with their refs, frame range and node count. |
| `grab_frame` | Shows a clip's current frame, graded or ungraded. |
| `setup_node_template` | Saves the 3 nodes as a `.drx` file (optional; matching doesn't load it). |
| `match_to_reference` | Grades a clip to match an image path or `clip:<track>:<index>`. Options: `strength` 0–1 (default 0.85, a little under full looks more natural), `protect_skin` (default on), `source` auto / rec709 / hlg, `on_existing` ask / replace. |
| `adjust_trim` | Fine-tunes exposure, contrast, saturation, warmth, tint. |
| `apply_match_to_clips` | Puts the LUT from an earlier `match_to_reference` on other clips (same look, neutral Balance and Trim; those clips aren't analysed themselves). |
| `reset_clip_grade` | Wipes all grading on a clip. Only when you ask. |

### What the grade looks like in Resolve

1. **Balance**: exposure / white-balance correction (tweakable by hand).
2. **Match LUT**: the generated `.cube` file, stored in
   `C:\ProgramData\Blackmagic Design\DaVinci Resolve\Support\LUT\ColorMatch`.
3. **Look Trim**: small look adjustments. `adjust_trim` edits this node. Its values are
   absolute, so each call **replaces** the previous trim; it doesn't stack.

### Safety

- It **never replaces a grade you made** without asking. If a clip already has a grade, you get
  a message first, and it only overwrites after you agree. A clip that looks ungraded in the
  node graph is also checked by eye: the frame is exported with the grade on and bypassed, and
  if the two differ (wheel or curve work Resolve doesn't report), it asks.
- Its own earlier match is replaced without asking, unless you changed it by hand since: it
  keeps the frame it left after each match or trim (in
  `%LOCALAPPDATA%\resolve_color_mcp\work\state`) and asks if the clip now looks different.
  If there's no such record (for example after clearing the work folder), it replaces its own
  grade and says it may have replaced manual changes to nodes 1/3.
- If Resolve seems not to have refreshed a frame after a change, it re-exports a few times and
  then tells you to check the viewer.
- All the color math is done *before* it touches your grade. Matching only sets the LUT on node
  2 and CDLs on nodes 1 and 3; if you agreed to replace a grade whose 3 nodes had other work
  (wheels, curves), that work stays and the message says so.

### Good to know

- **Phone HDR (HLG)** clips are detected from the clip's properties in an unmanaged project. If
  it can't tell, it assumes Rec.709 and says so; then ask for `source hlg` if the clip is HLG.
  Drop-frame timelines work.
- **Color-managed projects** (DaVinci YRGB Color Managed or ACES) must have the timeline color
  space set to Rec.709 (Gamma 2.4, Gamma 2.2 or Rec.709-A): the LUTs are built for Rec.709.
  Otherwise the tools stop and say how to change it (Project Settings → Color Management →
  Timeline color space). In a managed project Resolve already converts HLG clips, so leave
  `source` on auto.
- Work files (grabbed frames) go in `%LOCALAPPDATA%\resolve_color_mcp\work`.
- Only free-version features are used.

## How the match works

The engine converts the colors of both images into OKLab, a color space built to follow how
people see color. It then uses sliced optimal transport (a way of moving one color
distribution onto another) to line the clip's colors up with the reference. The result is
smoothed into a 33×33×33 LUT, with skin tones protected so faces don't turn odd colors. You get a
match score showing how close it got.

## Troubleshooting

| Message | Fix |
|---|---|
| "Can't reach DaVinci Resolve…" | Start Resolve, then Workspace → Scripts → ColorMatch Bridge (free), or set External scripting = Local (Studio). |
| "DaVinci Resolve scripting module not found" | Install Resolve 21 in the default location. |
| "No project is open" / "No timeline is open" | Open a project and a timeline in Resolve. |
| "No clip under the playhead" | Move the playhead onto a clip, or give a ref like `1:3`. |
| "…doesn't have the 3 ColorMatch nodes yet" | Add the 3 labelled nodes (see above). |
| "…doesn't have the ColorMatch nodes" | Run `match_to_reference` on that clip first. |
| "already has a grade…" | Expected. Say yes if you want it replaced. |
| "Couldn't move the playhead onto clip…" | Check the timeline frame rate / timecode. |
| "Reference image not found" | Check the path to your image. |

Known limits:

- `grab_frame` with `bypass_grade` re-enables **all** nodes afterwards, including any you had
  switched off yourself.
- A clip stacked underneath another track's clip may be refused by the playhead check.
- Only the clip's own grade is checked and replaced. Timeline-level grades and group
  (pre-/post-clip) grades aren't checked or changed: they stay on, are part of every frame it
  analyses (even "bypassed" ones), and the match is computed on top of them.

## License

MIT — see [LICENSE](LICENSE). Not affiliated with or endorsed by Blackmagic Design; DaVinci
Resolve is their trademark.

## Later idea

An optional learned (AI) matcher, using ONNX models, could be plugged in beside the current
one. It is **not built yet**.
