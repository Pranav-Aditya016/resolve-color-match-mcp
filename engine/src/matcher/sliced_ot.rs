//! Iterated random-rotation sliced optimal transport (1-D quantile matching per axis).

use super::Matcher;
use crate::prng::SplitMix64;
use rayon::prelude::*;

const ITERATIONS: usize = 64;
const MAX_REF: usize = 20_000;

pub struct SlicedOt {
    pub seed: u64,
}

/// Deterministic stride subsample of at most `max` points.
fn subsample(p: &[[f32; 3]], max: usize) -> Vec<[f32; 3]> {
    if p.len() <= max {
        return p.to_vec();
    }
    (0..max).map(|i| p[i * p.len() / max]).collect()
}

fn dot(p: &[f32; 3], d: &[f32; 3]) -> f32 {
    p[0] * d[0] + p[1] * d[1] + p[2] * d[2]
}

/// Linearly interpolated quantile of a sorted slice at `u` in [0,1].
fn quantile(sorted: &[f32], u: f32) -> f32 {
    let m = sorted.len();
    let pos = (u * m as f32 - 0.5).clamp(0.0, (m - 1) as f32);
    let lo = pos.floor() as usize;
    let hi = (lo + 1).min(m - 1);
    let f = pos - lo as f32;
    sorted[lo] * (1.0 - f) + sorted[hi] * f
}

impl Matcher for SlicedOt {
    fn transport(&self, src: &[[f32; 3]], reference: &[[f32; 3]]) -> Vec<[f32; 3]> {
        let mut x = src.to_vec();
        let n = x.len();
        if n == 0 || reference.is_empty() {
            return x;
        }
        let r = subsample(reference, MAX_REF);
        let mut rng = SplitMix64::new(self.seed);
        for _ in 0..ITERATIONS {
            let rot = rng.rotation();
            for d in rot.iter() {
                let px: Vec<f32> = x.par_iter().map(|p| dot(p, d)).collect();
                let mut pr: Vec<f32> = r.par_iter().map(|p| dot(p, d)).collect();
                pr.par_sort_unstable_by(|a, b| a.total_cmp(b));
                // stable rank order of x along d (index tie-break => deterministic)
                let mut order: Vec<u32> = (0..n as u32).collect();
                order.par_sort_unstable_by(|&a, &b| {
                    px[a as usize]
                        .total_cmp(&px[b as usize])
                        .then(a.cmp(&b))
                });
                let mut delta = vec![0f32; n];
                // ranks are distinct, so each slot is written exactly once
                let deltas: Vec<(u32, f32)> = order
                    .par_iter()
                    .enumerate()
                    .map(|(rank, &i)| {
                        let u = (rank as f32 + 0.5) / n as f32;
                        (i, quantile(&pr, u) - px[i as usize])
                    })
                    .collect();
                for (i, dv) in deltas {
                    delta[i as usize] = dv;
                }
                x.par_iter_mut().zip(delta.par_iter()).for_each(|(p, &dv)| {
                    p[0] += d[0] * dv;
                    p[1] += d[1] * dv;
                    p[2] += d[2] * dv;
                });
            }
        }
        x
    }
}
