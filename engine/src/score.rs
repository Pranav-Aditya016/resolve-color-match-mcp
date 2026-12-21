//! Distribution distance score: mean 1-D Wasserstein-1 over random directions.

use crate::prng::SplitMix64;
use rayon::prelude::*;

const MAX_QUANTILES: usize = 2048;

fn sorted_projection(p: &[[f32; 3]], d: &[f32; 3]) -> Vec<f32> {
    let mut v: Vec<f32> = p.iter().map(|q| q[0] * d[0] + q[1] * d[1] + q[2] * d[2]).collect();
    v.sort_unstable_by(|a, b| a.total_cmp(b));
    v
}

/// Quantile (linear interpolation) of sorted `s` at `(i + 0.5) / len`.
fn resample(s: &[f32], len: usize) -> Vec<f32> {
    let m = s.len();
    (0..len)
        .map(|i| {
            let pos = ((i as f32 + 0.5) / len as f32 * m as f32 - 0.5).clamp(0.0, (m - 1) as f32);
            let lo = pos.floor() as usize;
            let hi = (lo + 1).min(m - 1);
            let f = pos - lo as f32;
            s[lo] * (1.0 - f) + s[hi] * f
        })
        .collect()
}

/// Mean sliced Wasserstein-1 distance between point sets `a` and `b`.
pub fn sliced_w(a: &[[f32; 3]], b: &[[f32; 3]], dirs: usize, seed: u64) -> f32 {
    if a.is_empty() || b.is_empty() || dirs == 0 {
        return 0.0;
    }
    let mut rng = SplitMix64::new(seed);
    let directions: Vec<[f32; 3]> = (0..dirs).map(|_| rng.rotation()[0]).collect();
    let len = a.len().max(b.len()).min(MAX_QUANTILES);
    let total: f64 = directions
        .par_iter()
        .map(|d| {
            let qa = resample(&sorted_projection(a, d), len);
            let qb = resample(&sorted_projection(b, d), len);
            qa.iter().zip(&qb).map(|(x, y)| (x - y).abs() as f64).sum::<f64>() / len as f64
        })
        .collect::<Vec<f64>>()
        .iter()
        .sum();
    (total / dirs as f64) as f32
}
