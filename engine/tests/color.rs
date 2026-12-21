use colormatch_engine::color::*;
use colormatch_engine::prng::SplitMix64;

fn close(a: f32, b: f32, tol: f32) -> bool {
    (a - b).abs() <= tol
}

#[test]
fn oklab_white() {
    let lab = linear_to_oklab([1., 1., 1.]);
    assert!(close(lab[0], 1.0, 1e-3), "{lab:?}");
    assert!(close(lab[1], 0.0, 1e-3), "{lab:?}");
    assert!(close(lab[2], 0.0, 1e-3), "{lab:?}");
}

#[test]
fn oklab_roundtrip() {
    let mut rng = SplitMix64::new(42);
    for _ in 0..1000 {
        let c = [rng.next_f32(), rng.next_f32(), rng.next_f32()];
        let back = oklab_to_linear(linear_to_oklab(c));
        for i in 0..3 {
            assert!(close(c[i], back[i], 1e-4), "{c:?} -> {back:?}");
        }
    }
}

#[test]
fn gamma_roundtrip() {
    assert!(close(display_to_linear(0.5), 0.18946, 1e-4));
    assert!(close(linear_to_display(display_to_linear(0.5)), 0.5, 1e-4));
}

#[test]
fn hlg_monotonic_and_white() {
    let w = hlg_to_linear709([0.75; 3]);
    assert!(close(w[0], w[1], 1e-4) && close(w[1], w[2], 1e-4), "{w:?}");
    assert!(w[0] > 0.2 && w[0] < 0.35, "{w:?}");
    let mut prev = -1.0f32;
    for i in 0..=100 {
        let s = i as f32 * 0.01;
        let y = hlg_to_linear709([s; 3])[1];
        assert!(y >= prev, "not monotonic at {s}: {y} < {prev}");
        prev = y;
    }
}

#[test]
fn lab_hue_chroma() {
    assert!(close(lab_chroma([0.5, 3.0, 4.0]), 5.0, 1e-5));
    assert!(close(lab_hue_deg([0.5, 0.0, 1.0]), 90.0, 1e-3));
    let h = lab_hue_deg([0.5, 1.0, -1.0]);
    assert!((0.0..360.0).contains(&h) && close(h, 315.0, 1e-3));
}

#[test]
fn prng_rotation_orthonormal() {
    let mut rng = SplitMix64::new(7);
    let r = rng.rotation();
    for i in 0..3 {
        for j in 0..3 {
            let d: f32 = (0..3).map(|k| r[i][k] * r[j][k]).sum();
            let e = if i == j { 1.0 } else { 0.0 };
            assert!(close(d, e, 1e-4), "R·Rᵀ[{i}][{j}]={d}");
        }
    }
    let mut a = SplitMix64::new(9);
    let mut b = SplitMix64::new(9);
    for _ in 0..10 {
        assert_eq!(a.next_f32(), b.next_f32());
    }
    for _ in 0..5 {
        assert_eq!(a.gauss(), b.gauss());
    }
}
