# Resolve Color-Match MCP — Design

Date: 2026-12-21 · Status: draft for approval

## 1. Intent

An MCP server that lets Claude drive **DaVinci Resolve 21.0 (free)** on Windows. The headline
feature: the user hands over a **reference picture**, and the clip on the timeline is graded to
match that picture's look — automatically, with the node tree built for them, and with the
editable parts left editable.

The user shoots on a **phone**, so source footage is usually Rec.709 and sometimes phone HDR
(HLG / Dolby Vision HLG).

Success = point at a reference, get a grade that clearly reads as "that look", without broken
skin tones or banding, that the user can still fine-tune by hand.

## 2. Goals, non-goals, anti-goals

**Goals**
- Talk to a running Resolve (free) directly via its external scripting API (the user has
  confirmed external scripting works on their install).
- Reference-image color match → custom 3D LUT, applied on an auto-created node.
- Auto-build a labelled node tree: `01 Balance` → `02 Match LUT` → `03 Look Trim`.
- A see-and-adjust loop: Claude receives the reference, the before frame and the after frame
  as images, plus a numeric match score, and can trim the result.
- Apply the same match to other clips.
- Phone HDR (HLG) clips handled automatically.

**Non-goals (for v1)**
- Training a neural color model. The engine has a matcher slot so one can be added later (§6.4).
- Shot-to-shot matching across a whole timeline over time / per-scene analysis.
- Studio-only features (Magic Mask, AI tools).
- Direct control of color wheels/curves (the API doesn't expose them).

**Anti-goals (a failure even if it "works")**
- Silently wiping a grade the user already made.
- Banded, posterized or noisy LUTs.
- Green/grey skin, or a look that only works by crushing everything.
- A baked result the user can't adjust afterwards.

## 3. Constraints (verified on the machine)

- DaVinci Resolve **21.0.0.48**, free. Scripting module at
  `%PROGRAMDATA%\Blackmagic Design\DaVinci Resolve\Support\Developer\Scripting\Modules\DaVinciResolveScript.py`,
  library `C:\Program Files\Blackmagic Design\DaVinci Resolve\fusionscript.dll`.
- Resolve's API is only reachable from **Python or Lua** → the Resolve-facing side must be Python.
- Python 3.13.8 (numpy 2.2, pillow, opencv present). Rust/cargo 1.100.
- Grading API available (README, v21):
  - `Project.ExportCurrentFrameAsStill(path)` — get a frame.
  - `Graph.SetLUT(nodeIndex, path)` (LUT must be discoverable → `Project.RefreshLUTList()`),
    `Graph.GetNumNodes`, `GetNodeLabel`, `SetNodeEnabled`, `ResetAllGrades`.
  - `TimelineItem.SetCDL({NodeIndex, Slope, Offset, Power, Saturation})`.
  - `Graph.ApplyGradeFromDRX(path, gradeMode)` — applies a saved grade **including its node tree**.
  - `Timeline.GrabStill()`, `Gallery…ExportStills([...], folder, prefix, "drx")`.
  - **No "add node" call exists.** Node creation is done by applying a template `.drx`.
- Studio functions return False in free — every Resolve call result must be checked.

## 4. Approaches considered

| | Approach | Trade-off | Verdict |
|---|---|---|---|
| A | Python MCP server + Rust color engine (PyO3), optimal-transport match in OKLab, Claude visual verify loop | Two languages; fastest, best match quality, room to grow | **Chosen** |
| B | Same design, all Python/numpy | Simplest; slower; no real gain until multi-frame work | Rejected — user chose A |
| C | Neural/learned color transfer (pretrained or trained model) | Needs paired training data + GPU; pretrained models are photo-trained, less predictable, hard to trim | Deferred — engine exposes a `Matcher` slot so a learned model (ONNX) can be added later |
| — | All-Rust MCP server | Would still need Python to reach Resolve | Dropped |

User picked A, liked C, and left the final call to Claude: **A now, C as a pluggable future matcher.**

## 5. Architecture

```
Claude ──MCP (stdio)──> resolve_color_mcp (Python, official `mcp` SDK / FastMCP)
                          │
                          ├── resolve_api.py   → DaVinciResolveScript → running Resolve
                          ├── workflow.py      → grab frame, apply template, set LUT/CDL, verify
                          └── colormatch_engine (Rust, PyO3 + maturin wheel)
                                 ├── color spaces (sRGB/Rec.709, HLG, OKLab)
                                 ├── Matcher trait: SlicedOT (default), Linear (MKL fallback)
                                 ├── lattice fit + smoothing → 33³ LUT
                                 ├── skin protection, strength
                                 ├── .cube writer, LUT apply (tetrahedral) for previews
                                 └── match score
```

Project layout (repo root):

```
engine/            Rust crate `colormatch_engine` (lib + PyO3 bindings, maturin)
server/            Python package `resolve_color_mcp` (pyproject, deps: mcp, numpy, pillow)
templates/         ColorMatch_3node.drx (created by the setup tool, §5.3)
docs/superpowers/specs/
```

Registered with Claude Code via `claude mcp add resolve-color -- python -m resolve_color_mcp`.

### 5.1 Resolve connection
Sets `RESOLVE_SCRIPT_API` / `RESOLVE_SCRIPT_LIB` and `sys.path` itself (no manual env setup),
connects lazily via `scriptapp("Resolve")`, reconnects on failure, and returns plain-language
errors: "Resolve isn't running", "external scripting is off (Preferences → System → General →
External scripting using: Local)", "no timeline open", "no clip under the playhead".

### 5.2 MCP tools

| Tool | What it does |
|---|---|
| `resolve_status` | Version, project, timeline, current page, clip under playhead, its node count. |
| `list_clips` | Video clips on the current timeline (track, index, name, in/out, node count). |
| `grab_frame` | Exports the current frame (as graded, or with the grade bypassed) and returns it as an image. |
| `setup_node_template` | One-time: creates/validates the 3-node `.drx` template (§5.3). |
| `match_to_reference` | The main feature (§5.4). Args: `reference_path`, `clip` (default: under playhead), `strength` 0–1 (default 0.85), `protect_skin` (default true), `source` `auto\|rec709\|hlg`, `on_existing` `ask\|replace` (default `ask`). Returns reference / before / after images + score + what was set. |
| `adjust_trim` | Edits node 03 via CDL: `exposure`, `contrast`, `saturation`, `warmth`, `tint`. Returns updated after-frame + score. |
| `apply_match_to_clips` | Re-applies template + the same LUT (optionally recomputing Balance per clip) to listed clips, same `on_existing` rule. |
| `reset_clip_grade` | Resets the clip's grade (only on explicit request). |

### 5.3 Node template (how nodes get created)
Because the API can't add nodes, `setup_node_template`:
1. If `templates/ColorMatch_3node.drx` exists, checks it is present and readable.
2. If missing, walks the user through a 30-second step: on an ungraded clip, add two serial
   nodes (Alt+S twice), label them `Balance`, `Match LUT`, `Look Trim`; the tool then calls
   `GrabStill()` and `ExportStills(..., "drx")` to save it into `templates/`.
   (Builder may first try authoring the `.drx` programmatically; fall back to the guided path.)

`match_to_reference` applies it with `ApplyGradeFromDRX(path, 0)`, then confirms
`GetNumNodes() == 3` and the labels before writing anything; on mismatch it stops and says why.

### 5.4 `match_to_reference` flow
1. Resolve the target clip; move the playhead to it as needed.
2. If the clip already has a non-trivial grade (>1 node or any LUT): with `on_existing=ask`,
   stop and return a message so Claude asks the user; with `replace`, continue.
3. Reset grade → `ExportCurrentFrameAsStill` → **before** frame (PNG, in a work dir).
4. Detect source transfer (`auto`): read clip properties (gamma/color-space fields) and project
   color-science setting; if the project is DaVinci YRGB Color Managed, treat input as Rec.709;
   if the clip is HLG and the timeline is not managed, use `hlg`. Unknown → `rec709` and say so.
5. Rust engine: `fit(before, reference, opts) → LUT + balance CDL + preview + score` (§6).
6. Write `.cube` to `%PROGRAMDATA%\Blackmagic Design\DaVinci Resolve\Support\LUT\ColorMatch\<clip>_<hash>.cube`,
   `RefreshLUTList()`.
7. Apply template; `SetLUT(2, path)`; `SetCDL` node 1 = engine's exposure/WB correction
   (tweakable on the wheels); node 3 = neutral.
8. Export the graded frame → **after**; return reference, before, after images and the score.
9. Claude looks at all three and may call `adjust_trim`; stop when the user is happy.

## 6. Color engine (Rust)

### 6.1 Pipeline
1. Decode PNG/JPG, downsample to ~512 px long edge (area filter), to float RGB.
2. Source decode: Rec.709/sRGB display → linear; `hlg`: BT.2100 HLG inverse OETF, Rec.2020→709
   gamut, simple tone-map to SDR (baked into the front of the LUT).
3. Linear → **OKLab**.
4. **Balance**: estimate exposure + white-balance shift that moves the source's neutral/mid
   statistics toward the reference; expressed as CDL slope/offset → node 1. The LUT is fitted on
   the balanced source so the two don't double-correct.
5. **Matcher** (`trait Matcher { fn fit(&self, src: &[Lab], reference: &[Lab], opts) -> Transport }`):
   - `SlicedOT` (default): iterative sliced-Wasserstein distribution transfer in OKLab
     (random 3-D rotations, ~64 iterations × 1-D quantile matching) → per-sample displacement.
   - `Linear` (Monge-Kantorovich linear map): robust fallback, also fills LUT regions the
     samples don't cover.
6. **Lattice fit**: scatter displacements into a 33³ grid over the input RGB cube, solve with a
   smoothness regularizer (normalised Gaussian splat + Laplacian smoothing); empty regions blend
   to the Linear map; clamp to [0,1]; keep luminance monotonic to avoid inversions.
7. **Skin protection**: samples in the OKLab skin-hue wedge get their hue/chroma displacement
   limited (luma allowed); the limit is spread smoothly in the lattice.
8. **Strength**: blend LUT with identity.
9. Output: `.cube` (LUT_3D_SIZE 33, domain 0–1, Rec.709 in/out), preview image (tetrahedral
   apply), **score** = 0–100 "match %" from sliced-Wasserstein distance in OKLab before vs after
   (+ ΔE of the 5 dominant palette colours).

### 6.2 Python binding
`colormatch_engine.fit(src_path, ref_path, strength, protect_skin, source, matcher="sliced_ot")
→ {cube_text, balance_cdl, preview_png_bytes, score}`. Built with maturin into the server's env.

### 6.3 Performance target
< 1 s for a 512 px frame pair on this laptop.

### 6.4 Future: learned matcher (approach C)
A `LearnedMatcher` behind the same trait, running an ONNX model via the `ort` crate (e.g. a
learned-3D-LUT network). Could later be trained on the user's own before/after pairs, which this
tool can keep (opt-in) in its work dir. Not built in v1.

## 7. Testing
- Rust unit tests: identity (image matched to itself → identity LUT within tolerance);
  synthetic cast removal; LUT smoothness (no adjacent-cell jump over threshold); `.cube`
  round-trip; HLG decode against reference values; skin samples stay within hue limit.
- Python tests against a fake Resolve object (connection errors, `on_existing`, template
  validation, LUT path handling, Studio-only False returns).
- Manual end-to-end checklist on the real Resolve 21 free with phone clips (SDR + HLG).

## 8. Calls made by Claude (please check)
- Phone HDR is auto-detected and converted inside the LUT rather than requiring a CST node.
- `on_existing` defaults to **ask** — an existing grade is never overwritten without your OK.
  (The API can't insert nodes into an existing tree, so the choice is replace or stop.)
- Default strength 0.85 (slightly under a full match looks more natural); LUT size 33³.
- Template is 3 nodes: Balance (CDL, editable) → Match LUT → Look Trim (CDL, editable).
- Work files (frames, LUTs) live in Resolve's LUT folder under `ColorMatch\` and a temp work dir.
- The project folder isn't a git repo yet; it'll be initialised when building starts.

## 9. Left to the builder
- Exact clip-property keys Resolve 21 reports for phone HLG; fallback is the `source` argument.
- Whether a `.drx` can be authored directly (else guided capture).
- Regularizer tuning, iteration counts, score calibration.
