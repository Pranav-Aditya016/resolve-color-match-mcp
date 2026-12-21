//! `fit()`: balance CDL (node 1) + smoothed 3D LUT (node 2) matching a reference look.

pub use crate::balance::Cdl;
use crate::balance::{self, luma};
use crate::color::{
    display_to_linear, hlg_to_linear709, lab_chroma, lab_hue_deg, linear_to_display,
    linear_to_oklab, oklab_to_linear,
};
use crate::image_io::{downsample, Image};
use crate::lut::Lut3;
use crate::matcher::linear::LinearMap;
use crate::matcher::MatcherKind;
use crate::score::sliced_w;
use rayon::prelude::*;

/// Long edge both images are downsampled to before fitting.
const WORK_EDGE: u32 = 512;
/// Most src samples fed to the matcher (deterministic stride subsample).
const MAX_SAMPLES: usize = 60_000;
/// Lattice smoothing, in grid cells.
const SIGMA: f32 = 1.25;
/// Splat weight at which data and fallback contribute equally.
const CONFIDENCE_HALF: f32 = 0.5;
/// Per-component limit of the LinearMap fallback displacement.
const FALLBACK_LIMIT: f32 = 0.25;
/// src/ref OKLab spread ratio at which the correction is halved (see `spread_trust`).
const SPREAD_RATIO_HALF: f64 = 0.15;
const SCORE_DIRS: usize = 32;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Source {
    Rec709,
    Hlg,
}

impl Source {
    pub fn parse(s: &str) -> Result<Self, String> {
        match s {
            "rec709" => Ok(Source::Rec709),
            "hlg" => Ok(Source::Hlg),
            other => Err(format!(
                "unknown source '{other}' (expected 'rec709' or 'hlg')"
            )),
        }
    }

    /// Code value -> linear Rec.709.
    fn decode(self, p: [f32; 3]) -> [f32; 3] {
        match self {
            Source::Rec709 => p.map(display_to_linear),
            Source::Hlg => hlg_to_linear709(p),
        }
    }

    /// Display output of an identity grade for LUT input `p`.
    fn identity_out(self, p: [f32; 3]) -> [f32; 3] {
        match self {
            Source::Rec709 => p,
            Source::Hlg => hlg_to_linear709(p).map(linear_to_display),
        }
    }
}

#[derive(Clone, Debug)]
pub struct FitOptions {
    pub strength: f32,
    pub protect_skin: bool,
    pub source: Source,
    pub matcher: MatcherKind,
    pub lut_size: usize,
    pub seed: u64,
}

impl Default for FitOptions {
    fn default() -> Self {
        FitOptions {
            strength: 0.85,
            protect_skin: true,
            source: Source::Rec709,
            matcher: MatcherKind::SlicedOt,
            lut_size: 33,
            seed: 0x5EED,
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Score {
    pub match_pct: f32,
    pub sw_before: f32,
    pub sw_after: f32,
}

#[derive(Clone, Debug)]
pub struct FitResult {
    pub lut: Lut3,
    pub balance: Cdl,
    pub preview: Image,
    pub score: Score,
}

fn clamp01(p: [f32; 3]) -> [f32; 3] {
    p.map(|v| if v.is_nan() { 0.0 } else { v.clamp(0.0, 1.0) })
}

fn wrap_deg(d: f32) -> f32 {
    (d + 540.0).rem_euclid(360.0) - 180.0
}

fn is_skin(lab: [f32; 3]) -> bool {
    let (c, h) = (lab_chroma(lab), lab_hue_deg(lab));
    (0.3..=0.9).contains(&lab[0]) && (0.02..=0.16).contains(&c) && (25.0..=80.0).contains(&h)
}

/// Keep `target`'s L; limit its hue to `src` hue +/- 8 deg and its chroma to 0.85..1.2 x src.
fn protect_skin(src: [f32; 3], target: [f32; 3]) -> [f32; 3] {
    let (cs, hs) = (lab_chroma(src), lab_hue_deg(src));
    let dh = wrap_deg(lab_hue_deg(target) - hs).clamp(-8.0, 8.0);
    let c = cs * (lab_chroma(target) / cs).clamp(0.85, 1.2);
    let h = (hs + dh).to_radians();
    [target[0], c * h.cos(), c * h.sin()]
}

/// Total standard deviation (sqrt of covariance trace) of a point set.
fn spread(p: &[[f32; 3]]) -> f64 {
    let n = p.len().max(1) as f64;
    let mut m = [0f64; 3];
    for q in p {
        for k in 0..3 {
            m[k] += q[k] as f64 / n;
        }
    }
    let var: f64 = p
        .iter()
        .map(|q| (0..3).map(|k| (q[k] as f64 - m[k]).powi(2)).sum::<f64>())
        .sum::<f64>();
    (var / n).sqrt()
}

/// Smooth 0..1 trust in the correction from the src/ref spread ratio rho:
/// `rho^4 / (rho^4 + rho0^4)`. A near-flat src (black frame, even with sensor noise) carries
/// no colour correspondence: sliced OT would spread it over the whole reference and the
/// LinearMap fallback would amplify it, so its correction fades to identity. Ordinary
/// frames (rho >= ~0.4) keep > 99% of the correction.
fn spread_trust(src_spread: f64, ref_spread: f64) -> f32 {
    if !(src_spread.is_finite() && ref_spread.is_finite()) || src_spread <= 0.0 {
        return 0.0;
    }
    if ref_spread <= 0.0 {
        return 1.0;
    }
    let r4 = (src_spread / ref_spread).powi(4);
    (r4 / (r4 + SPREAD_RATIO_HALF.powi(4))) as f32
}

fn gaussian_kernel(sigma: f32) -> Vec<f32> {
    let r = (3.0 * sigma).ceil() as i32;
    (-r..=r)
        .map(|k| (-((k * k) as f32) / (2.0 * sigma * sigma)).exp())
        .collect()
}

/// One separable pass of a truncated Gaussian along `axis` (stride 1, n, n*n).
fn blur_axis(grid: &[[f32; 4]], n: usize, axis: usize, kernel: &[f32]) -> Vec<[f32; 4]> {
    let stride = [1, n, n * n][axis];
    let r = (kernel.len() / 2) as isize;
    (0..grid.len())
        .into_par_iter()
        .map(|idx| {
            let coord = ((idx / stride) % n) as isize;
            let mut acc = [0f32; 4];
            for (ki, &kw) in kernel.iter().enumerate() {
                let c = coord + ki as isize - r;
                if c < 0 || c >= n as isize {
                    continue;
                }
                let j = (idx as isize + (ki as isize - r) * stride as isize) as usize;
                for ch in 0..4 {
                    acc[ch] += kw * grid[j][ch];
                }
            }
            acc
        })
        .collect()
}

/// Trilinear splat of (w*d, w) at LUT-input positions `x` into an `n^3` grid.
fn splat(n: usize, x: &[[f32; 3]], d: &[[f32; 3]]) -> Vec<[f32; 4]> {
    let mut grid = vec![[0f32; 4]; n * n * n];
    let maxi = (n - 1) as f32;
    for (p, dv) in x.iter().zip(d) {
        let mut i0 = [0usize; 3];
        let mut f = [0f32; 3];
        for k in 0..3 {
            let v = p[k].clamp(0.0, 1.0) * maxi;
            i0[k] = (v.floor() as usize).min(n - 2);
            f[k] = v - i0[k] as f32;
        }
        for corner in 0..8 {
            let mut w = 1.0;
            let mut idx = 0;
            for (k, mul) in [1, n, n * n].into_iter().enumerate() {
                let hi = (corner >> k) & 1;
                w *= if hi == 1 { f[k] } else { 1.0 - f[k] };
                idx += (i0[k] + hi) * mul;
            }
            let g = &mut grid[idx];
            g[0] += w * dv[0];
            g[1] += w * dv[1];
            g[2] += w * dv[2];
            g[3] += w;
        }
    }
    grid
}

fn lab_of(lin: &[[f32; 3]]) -> Vec<[f32; 3]> {
    lin.par_iter().map(|&p| linear_to_oklab(p)).collect()
}

/// Lattice displacement (in display units, relative to `identity_out`) of every node.
fn node_displacements(
    opts: &FitOptions,
    n: usize,
    x_in: &[[f32; 3]],
    src_lab: &[[f32; 3]],
    camera_lab: &[[f32; 3]],
    reference: &[[f32; 3]],
) -> Vec<[f32; 3]> {
    let src = opts.source;
    if src_lab.is_empty() || reference.is_empty() {
        return vec![[0.0; 3]; n * n * n];
    }
    let trust = spread_trust(spread(src_lab), spread(reference));
    if trust < 1e-6 {
        return vec![[0.0; 3]; n * n * n];
    }
    let targets = opts.matcher.build(opts.seed).transport(src_lab, reference);
    let strength = opts.strength;
    let protect = opts.protect_skin && strength > 0.0;
    let d: Vec<[f32; 3]> = targets
        .par_iter()
        .zip(x_in.par_iter())
        .zip(camera_lab.par_iter())
        .map(|((&t, &x), &cam)| {
            let y = clamp01(oklab_to_linear(t).map(linear_to_display));
            let id = src.identity_out(x);
            let d = [y[0] - id[0], y[1] - id[1], y[2] - id[2]];
            if !(protect && is_skin(cam)) {
                return d;
            }
            // Skin: clamp the colour the user will actually see at this strength (balance +
            // blended LUT) against the camera colour, then solve for the displacement that
            // lands the blend exactly there.
            let y_final = clamp01([
                id[0] + strength * d[0],
                id[1] + strength * d[1],
                id[2] + strength * d[2],
            ]);
            let lab = linear_to_oklab(y_final.map(display_to_linear));
            let yc = clamp01(oklab_to_linear(protect_skin(cam, lab)).map(linear_to_display));
            [0, 1, 2].map(|k| ((yc[k] - id[k]) / strength).clamp(-1.0, 1.0))
        })
        .collect();

    let kernel = gaussian_kernel(SIGMA);
    let mut grid = splat(n, x_in, &d);
    for axis in 0..3 {
        grid = blur_axis(&grid, n, axis, &kernel);
    }

    let fallback_map = LinearMap::fit(src_lab, reference);
    let step = (n - 1) as f32;
    (0..n * n * n)
        .into_par_iter()
        .map(|idx| {
            let node = [
                (idx % n) as f32 / step,
                ((idx / n) % n) as f32 / step,
                (idx / (n * n)) as f32 / step,
            ];
            let id = src.identity_out(node);
            let mapped = oklab_to_linear(fallback_map.map(linear_to_oklab(src.decode(node))))
                .map(linear_to_display);
            let mut fb = [0f32; 3];
            for k in 0..3 {
                let v = mapped[k] - id[k];
                fb[k] = if v.is_finite() {
                    v.clamp(-FALLBACK_LIMIT, FALLBACK_LIMIT)
                } else {
                    0.0
                };
            }
            let g = grid[idx];
            let wb = g[3];
            let c = wb / (wb + CONFIDENCE_HALF);
            let mut out = [0f32; 3];
            for k in 0..3 {
                let data = if wb > 1e-12 { g[k] / wb } else { 0.0 };
                let v = trust * (c * data + (1.0 - c) * fb[k]);
                out[k] = if v.is_finite() { v } else { 0.0 };
            }
            out
        })
        .collect()
}

/// Walk the grey diagonal; raise any node whose luma falls below its predecessor's.
fn enforce_grey_monotonic(lut: &mut Lut3) {
    let n = lut.size;
    let mut prev = f32::NEG_INFINITY;
    for i in 0..n {
        let idx = i + i * n + i * n * n;
        let mut p = lut.data[idx];
        let l = luma(p);
        if l < prev {
            if l > 1e-6 {
                p = clamp01(p.map(|v| v * prev / l));
            }
            let l2 = luma(p);
            if l2 < prev {
                let lift = prev - l2;
                p = clamp01(p.map(|v| v + lift));
            }
            lut.data[idx] = p;
        }
        prev = prev.max(luma(lut.data[idx]));
    }
}

fn score(src_lab: &[[f32; 3]], preview_lab: &[[f32; 3]], ref_lab: &[[f32; 3]], seed: u64) -> Score {
    let sw_before = sliced_w(src_lab, ref_lab, SCORE_DIRS, seed);
    let sw_after = sliced_w(preview_lab, ref_lab, SCORE_DIRS, seed);
    let match_pct = if sw_before < 1e-4 {
        100.0
    } else {
        (100.0 * (1.0 - sw_after / sw_before)).clamp(0.0, 100.0)
    };
    let match_pct = if match_pct.is_finite() {
        match_pct
    } else {
        0.0
    };
    Score {
        match_pct,
        sw_before,
        sw_after,
    }
}

/// Fit the node-1 balance CDL and node-2 LUT taking `src` (display code values of
/// `opts.source`) towards the look of the display-referred `reference`.
pub fn fit(src: &Image, reference: &Image, opts: &FitOptions) -> FitResult {
    let n = opts.lut_size.max(2);
    let source = opts.source;
    let src_d = downsample(src, WORK_EDGE);
    let ref_d = downsample(reference, WORK_EDGE);

    let src_lin: Vec<[f32; 3]> = src_d.pixels.par_iter().map(|&p| source.decode(p)).collect();
    let ref_lin: Vec<[f32; 3]> = ref_d
        .pixels
        .par_iter()
        .map(|&p| p.map(display_to_linear))
        .collect();

    // `strength` scales the whole correction: the balance slope is raised to `strength`
    // (linear gain (k·g)^strength), so strength 0 gives a neutral CDL and an identity LUT.
    let balance = match source {
        Source::Rec709 => {
            let full = balance::estimate(&src_lin, &ref_lin);
            let s = opts.strength.max(0.0);
            Cdl {
                slope: full.slope.map(|v| v.powf(s)),
                ..full
            }
        }
        Source::Hlg => Cdl::neutral(),
    };
    // LUT input coordinates: display values after the balance (raw code values for HLG).
    let x_in: Vec<[f32; 3]> = match source {
        Source::Rec709 => src_d
            .pixels
            .par_iter()
            .map(|&p| clamp01(balance.apply(p)))
            .collect(),
        Source::Hlg => src_d.pixels.par_iter().map(|&p| clamp01(p)).collect(),
    };

    // Deterministic stride subsample for the matcher.
    let total = x_in.len();
    let take = total.min(MAX_SAMPLES);
    let pick: Vec<usize> = (0..take).map(|i| i * total / take).collect();
    let x_s: Vec<[f32; 3]> = pick.iter().map(|&i| x_in[i]).collect();
    let src_lab_s: Vec<[f32; 3]> = x_s
        .par_iter()
        .map(|&p| linear_to_oklab(source.decode(p)))
        .collect();
    let src_lab_all = lab_of(&src_lin);
    let camera_lab_s: Vec<[f32; 3]> = pick.iter().map(|&i| src_lab_all[i]).collect();
    let ref_lab = lab_of(&ref_lin);

    let disp = node_displacements(opts, n, &x_s, &src_lab_s, &camera_lab_s, &ref_lab);
    let mut lut = Lut3::identity(n);
    for (node, dv) in lut.data.iter_mut().zip(&disp) {
        let id = source.identity_out(*node);
        *node = clamp01([
            id[0] + opts.strength * dv[0],
            id[1] + opts.strength * dv[1],
            id[2] + opts.strength * dv[2],
        ]);
    }
    enforce_grey_monotonic(&mut lut);

    let preview = Image {
        width: src_d.width,
        height: src_d.height,
        pixels: x_in.par_iter().map(|&p| lut.apply(p)).collect(),
    };
    let preview_lin: Vec<[f32; 3]> = preview
        .pixels
        .par_iter()
        .map(|&p| p.map(display_to_linear))
        .collect();
    let score = score(&src_lab_all, &lab_of(&preview_lin), &ref_lab, opts.seed);

    FitResult {
        lut,
        balance,
        preview,
        score,
    }
}
