//! Node-1 balance: exposure + white-balance gains expressed as an ASC CDL.

use crate::color::linear_to_oklab;

/// Rec.709 luma weights (linear light).
pub const LUMA: [f32; 3] = [0.2126, 0.7152, 0.0722];

/// Pixels used for balance statistics have OKLab L within this range.
const L_RANGE: (f32, f32) = (0.25, 0.85);
/// Exposure ratio limits: +/- 1.5 stops.
const K_MIN: f32 = 0.353_553_4; // 2^-1.5
const K_MAX: f32 = 2.828_427; // 2^1.5
const GAIN_MIN: f32 = 0.75;
const GAIN_MAX: f32 = 1.33;
const EPS: f64 = 1e-6;

/// ASC CDL operating on display-encoded values.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Cdl {
    pub slope: [f32; 3],
    pub offset: [f32; 3],
    pub power: [f32; 3],
    pub saturation: f32,
}

impl Cdl {
    pub fn neutral() -> Cdl {
        Cdl {
            slope: [1.0; 3],
            offset: [0.0; 3],
            power: [1.0; 3],
            saturation: 1.0,
        }
    }

    /// `max(in*slope + offset, 0)^power`, then saturation around Rec.709 luma.
    pub fn apply(&self, rgb: [f32; 3]) -> [f32; 3] {
        let mut v = [0f32; 3];
        for k in 0..3 {
            v[k] = (rgb[k] * self.slope[k] + self.offset[k])
                .max(0.0)
                .powf(self.power[k]);
        }
        let y = luma(v);
        v.map(|c| y + self.saturation * (c - y))
    }
}

pub fn luma(p: [f32; 3]) -> f32 {
    LUMA[0] * p[0] + LUMA[1] * p[1] + LUMA[2] * p[2]
}

fn midtones(p: &[[f32; 3]]) -> Vec<[f32; 3]> {
    p.iter()
        .copied()
        .filter(|&c| {
            let l = linear_to_oklab(c)[0];
            l >= L_RANGE.0 && l <= L_RANGE.1
        })
        .collect()
}

fn median_luma(p: &[[f32; 3]]) -> f64 {
    let mut v: Vec<f32> = p.iter().map(|&c| luma(c)).collect();
    v.sort_unstable_by(|a, b| a.total_cmp(b));
    let m = v.len();
    if m % 2 == 1 {
        v[m / 2] as f64
    } else {
        0.5 * (v[m / 2 - 1] as f64 + v[m / 2] as f64)
    }
}

fn channel_means(p: &[[f32; 3]]) -> [f64; 3] {
    let mut m = [0f64; 3];
    for c in p {
        for k in 0..3 {
            m[k] += c[k] as f64;
        }
    }
    m.map(|v| v / p.len() as f64)
}

/// Exposure + white-balance CDL taking linear `src` towards linear `ref` (midtones only).
/// Falls back to `Cdl::neutral()` when either midtone set is empty or degenerate.
pub fn estimate(src_lin: &[[f32; 3]], ref_lin: &[[f32; 3]]) -> Cdl {
    let s = midtones(src_lin);
    let r = midtones(ref_lin);
    if s.is_empty() || r.is_empty() {
        return Cdl::neutral();
    }
    let (ms, mr) = (median_luma(&s), median_luma(&r));
    let (cs, cr) = (channel_means(&s), channel_means(&r));
    let finite = |a: &[f64]| a.iter().all(|v| v.is_finite() && *v > EPS);
    if !finite(&[ms, mr]) || !finite(&cs) || !finite(&cr) {
        return Cdl::neutral();
    }
    let k = ((mr / ms) as f32).clamp(K_MIN, K_MAX);
    let g = [cr[0] / cs[0], cr[1] / cs[1], cr[2] / cs[2]];
    let gl = LUMA[0] as f64 * g[0] + LUMA[1] as f64 * g[1] + LUMA[2] as f64 * g[2];
    if !(gl.is_finite() && gl > EPS) {
        return Cdl::neutral();
    }
    let slope = g.map(|gc| (k * ((gc / gl) as f32).clamp(GAIN_MIN, GAIN_MAX)).powf(1.0 / 2.4));
    Cdl {
        slope,
        ..Cdl::neutral()
    }
}
