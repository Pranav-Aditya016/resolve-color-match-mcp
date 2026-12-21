//! Monge-Kantorovich linear map between two gaussian approximations.

use super::Matcher;
use crate::linalg::{mul, sym_pow, Mat3};

#[derive(Clone, Debug)]
pub struct LinearMap {
    pub a: [[f32; 3]; 3],
    pub mu_s: [f32; 3],
    pub mu_r: [f32; 3],
}

fn mean_cov(p: &[[f32; 3]]) -> ([f64; 3], Mat3) {
    let n = p.len().max(1) as f64;
    let mut m = [0f64; 3];
    for q in p {
        for k in 0..3 {
            m[k] += q[k] as f64;
        }
    }
    for v in m.iter_mut() {
        *v /= n;
    }
    let mut c = [[0f64; 3]; 3];
    for q in p {
        let d = [q[0] as f64 - m[0], q[1] as f64 - m[1], q[2] as f64 - m[2]];
        for i in 0..3 {
            for j in 0..3 {
                c[i][j] += d[i] * d[j];
            }
        }
    }
    for i in 0..3 {
        for j in 0..3 {
            c[i][j] /= n;
        }
        c[i][i] += 1e-5;
    }
    (m, c)
}

impl LinearMap {
    pub fn fit(src: &[[f32; 3]], reference: &[[f32; 3]]) -> LinearMap {
        let (ms, cs) = mean_cov(src);
        let (mr, cr) = mean_cov(reference);
        let s_half = sym_pow(&cs, 0.5);
        let s_inv_half = sym_pow(&cs, -0.5);
        let inner = mul(&mul(&s_half, &cr), &s_half);
        let a = mul(&mul(&s_inv_half, &sym_pow(&inner, 0.5)), &s_inv_half);
        let mut af = [[0f32; 3]; 3];
        for i in 0..3 {
            for j in 0..3 {
                af[i][j] = a[i][j] as f32;
            }
        }
        LinearMap {
            a: af,
            mu_s: [ms[0] as f32, ms[1] as f32, ms[2] as f32],
            mu_r: [mr[0] as f32, mr[1] as f32, mr[2] as f32],
        }
    }

    pub fn map(&self, p: [f32; 3]) -> [f32; 3] {
        let d = [p[0] - self.mu_s[0], p[1] - self.mu_s[1], p[2] - self.mu_s[2]];
        let mut o = self.mu_r;
        for i in 0..3 {
            o[i] += self.a[i][0] * d[0] + self.a[i][1] * d[1] + self.a[i][2] * d[2];
        }
        o
    }
}

pub struct LinearMatcher;

impl Matcher for LinearMatcher {
    fn transport(&self, src: &[[f32; 3]], reference: &[[f32; 3]]) -> Vec<[f32; 3]> {
        let map = LinearMap::fit(src, reference);
        src.iter().map(|&p| map.map(p)).collect()
    }
}
