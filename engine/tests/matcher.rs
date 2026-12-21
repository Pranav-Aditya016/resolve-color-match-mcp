use colormatch_engine::matcher::linear::LinearMap;
use colormatch_engine::matcher::MatcherKind;
use colormatch_engine::prng::SplitMix64;
use colormatch_engine::score::sliced_w;

fn gauss_cloud(n: usize, mean: [f32; 3], sigma: [f32; 3], seed: u64) -> Vec<[f32; 3]> {
    let mut rng = SplitMix64::new(seed);
    (0..n)
        .map(|_| {
            [
                mean[0] + sigma[0] * rng.gauss(),
                mean[1] + sigma[1] * rng.gauss(),
                mean[2] + sigma[2] * rng.gauss(),
            ]
        })
        .collect()
}

fn mean_cov(p: &[[f32; 3]]) -> ([f64; 3], [[f64; 3]; 3]) {
    let n = p.len() as f64;
    let mut m = [0f64; 3];
    for q in p {
        for k in 0..3 {
            m[k] += q[k] as f64 / n;
        }
    }
    let mut c = [[0f64; 3]; 3];
    for q in p {
        for i in 0..3 {
            for j in 0..3 {
                c[i][j] += (q[i] as f64 - m[i]) * (q[j] as f64 - m[j]) / n;
            }
        }
    }
    (m, c)
}

#[test]
fn linear_matches_moments() {
    let src = gauss_cloud(5000, [0.5, 0.0, 0.0], [0.05, 0.05, 0.05], 1);
    let mut reference = gauss_cloud(5000, [0.7, 0.03, -0.02], [0.08, 0.03, 0.02], 2);
    // add correlation
    for p in reference.iter_mut() {
        p[1] += 0.4 * (p[0] - 0.7);
    }
    let map = LinearMap::fit(&src, &reference);
    let out: Vec<[f32; 3]> = src.iter().map(|&p| map.map(p)).collect();
    let (mo, co) = mean_cov(&out);
    let (mr, cr) = mean_cov(&reference);
    for k in 0..3 {
        assert!((mo[k] - mr[k]).abs() < 1e-3, "mean {k}: {} vs {}", mo[k], mr[k]);
        for j in 0..3 {
            assert!((co[k][j] - cr[k][j]).abs() < 2e-3, "cov {k}{j}");
        }
    }
}

#[test]
fn linear_identity() {
    let src = gauss_cloud(4000, [0.5, 0.0, 0.0], [0.05, 0.05, 0.05], 3);
    let map = LinearMap::fit(&src, &src);
    for i in 0..3 {
        for j in 0..3 {
            let e = if i == j { 1.0 } else { 0.0 };
            assert!((map.a[i][j] - e).abs() < 1e-3, "a[{i}][{j}]={}", map.a[i][j]);
        }
    }
}

#[test]
fn sliced_ot_reduces_distance() {
    let src = gauss_cloud(4000, [0.5, 0.0, 0.0], [0.05, 0.05, 0.05], 4);
    let mut reference = gauss_cloud(4000, [0.6, 0.0, 0.0], [0.03, 0.03, 0.03], 5);
    for (i, p) in reference.iter_mut().enumerate() {
        p[1] += if i % 2 == 0 { 0.08 } else { -0.08 };
    }
    let out = MatcherKind::SlicedOt.build(7).transport(&src, &reference);
    assert_eq!(out.len(), src.len());
    let before = sliced_w(&src, &reference, 64, 11);
    let after = sliced_w(&out, &reference, 64, 11);
    assert!(after < 0.15 * before, "before {before} after {after}");
}

#[test]
fn sliced_ot_identity() {
    let src = gauss_cloud(4000, [0.5, 0.0, 0.0], [0.05, 0.05, 0.05], 6);
    let out = MatcherKind::SlicedOt.build(7).transport(&src, &src);
    let mut d = 0f64;
    for (a, b) in src.iter().zip(&out) {
        d += (0..3).map(|k| ((a[k] - b[k]) as f64).powi(2)).sum::<f64>().sqrt();
    }
    d /= src.len() as f64;
    assert!(d < 2e-3, "mean displacement {d}");
}

#[test]
fn deterministic() {
    let src = gauss_cloud(3000, [0.5, 0.0, 0.0], [0.05, 0.05, 0.05], 8);
    let reference = gauss_cloud(3000, [0.6, 0.02, 0.0], [0.03, 0.04, 0.02], 9);
    let a = MatcherKind::SlicedOt.build(5).transport(&src, &reference);
    let b = MatcherKind::SlicedOt.build(5).transport(&src, &reference);
    assert_eq!(a, b);
    let la = MatcherKind::Linear.build(5).transport(&src, &reference);
    let lb = MatcherKind::Linear.build(5).transport(&src, &reference);
    assert_eq!(la, lb);
    assert!(MatcherKind::parse("sliced_ot").is_ok());
    assert!(MatcherKind::parse("linear").is_ok());
    assert!(MatcherKind::parse("bogus").is_err());
}
