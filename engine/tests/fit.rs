use colormatch_engine::color::{
    display_to_linear, lab_chroma, lab_hue_deg, linear_to_display, linear_to_oklab, oklab_to_linear,
};
use colormatch_engine::fit::{fit, FitOptions, FitResult, Source};
use colormatch_engine::image_io::Image;
use colormatch_engine::lut::Lut3;
use colormatch_engine::prng::SplitMix64;

const W: u32 = 240;
const H: u32 = 160;

fn lab_to_display(lab: [f32; 3]) -> [f32; 3] {
    oklab_to_linear(lab).map(|v| linear_to_display(v.clamp(0.0, 1.0)))
}

fn display_to_lab(p: [f32; 3]) -> [f32; 3] {
    linear_to_oklab(p.map(display_to_linear))
}

fn polar(l: f32, chroma: f32, hue_deg: f32) -> [f32; 3] {
    let h = hue_deg.to_radians();
    [l, chroma * h.cos(), chroma * h.sin()]
}

/// Test scene in OKLab: luminance gradient along x with a low-chroma hue sweep along y,
/// plus six saturated colour blobs and a little gaussian noise.
fn scene_lab(seed: u64) -> Vec<[f32; 3]> {
    // (cx, cy, radius, L, chroma, hue)
    let blobs: [(f32, f32, f32, f32, f32, f32); 6] = [
        (40.0, 40.0, 22.0, 0.55, 0.12, 15.0),
        (110.0, 35.0, 20.0, 0.85, 0.12, 100.0),
        (190.0, 45.0, 24.0, 0.65, 0.12, 145.0),
        (50.0, 115.0, 22.0, 0.70, 0.10, 195.0),
        (125.0, 120.0, 20.0, 0.45, 0.12, 265.0),
        (200.0, 120.0, 22.0, 0.60, 0.12, 330.0),
    ];
    let mut rng = SplitMix64::new(seed);
    let mut out = Vec::with_capacity((W * H) as usize);
    for y in 0..H {
        for x in 0..W {
            let (fx, fy) = (x as f32, y as f32);
            let mut lab = polar(0.2 + 0.7 * fx / (W - 1) as f32, 0.03, 360.0 * fy / H as f32);
            for &(cx, cy, r, l, c, h) in &blobs {
                if (fx - cx).hypot(fy - cy) < r {
                    lab = polar(l, c, h);
                }
            }
            lab[0] += 0.01 * rng.gauss();
            lab[1] += 0.005 * rng.gauss();
            lab[2] += 0.005 * rng.gauss();
            out.push(lab);
        }
    }
    out
}

fn image_from_lab(lab: &[[f32; 3]]) -> Image {
    Image {
        width: W,
        height: H,
        pixels: lab.iter().map(|&p| lab_to_display(p)).collect(),
    }
}

fn scene() -> Image {
    image_from_lab(&scene_lab(7))
}

/// Same scene with a green cast: linear G x 1.2.
fn green_cast(img: &Image) -> Image {
    Image {
        width: img.width,
        height: img.height,
        pixels: img
            .pixels
            .iter()
            .map(|p| {
                let mut l = p.map(display_to_linear);
                l[1] = (l[1] * 1.2).min(1.0);
                l.map(linear_to_display)
            })
            .collect(),
    }
}

fn max_dev_from_identity(lut: &Lut3) -> f32 {
    let id = Lut3::identity(lut.size);
    lut.data
        .iter()
        .zip(&id.data)
        .flat_map(|(a, b)| (0..3).map(move |k| (a[k] - b[k]).abs()))
        .fold(0.0, f32::max)
}

fn mean_lab(pixels: &[[f32; 3]]) -> [f32; 3] {
    let mut m = [0f64; 3];
    for &p in pixels {
        let lab = display_to_lab(p);
        for k in 0..3 {
            m[k] += lab[k] as f64;
        }
    }
    let n = pixels.len() as f64;
    [(m[0] / n) as f32, (m[1] / n) as f32, (m[2] / n) as f32]
}

fn cast_fit() -> (Image, FitResult) {
    let reference = scene();
    let src = green_cast(&reference);
    let res = fit(&src, &reference, &FitOptions::default());
    (reference, res)
}

fn luma(p: [f32; 3]) -> f32 {
    0.2126 * p[0] + 0.7152 * p[1] + 0.0722 * p[2]
}

#[test]
fn source_parse() {
    assert_eq!(Source::parse("rec709").unwrap(), Source::Rec709);
    assert_eq!(Source::parse("hlg").unwrap(), Source::Hlg);
    assert!(Source::parse("slog3").is_err());
}

#[test]
fn self_match_is_identity() {
    let img = scene();
    let res = fit(&img, &img, &FitOptions::default());
    let dev = max_dev_from_identity(&res.lut);
    println!(
        "self_match: max |lut - identity| = {dev:.5}, slope = {:?}",
        res.balance.slope
    );
    assert!(dev < 0.02, "max deviation {dev}");
    for s in res.balance.slope {
        assert!((s - 1.0).abs() < 1e-3, "slope {:?}", res.balance.slope);
    }
}

#[test]
fn removes_colour_cast() {
    let (reference, res) = cast_fit();
    let pm = mean_lab(&res.preview.pixels);
    let rm = mean_lab(&reference.pixels);
    println!(
        "cast: preview a,b = ({:.4}, {:.4}), ref a,b = ({:.4}, {:.4}), match_pct = {:.1}, sw {:.4} -> {:.4}, slope {:?}",
        pm[1], pm[2], rm[1], rm[2], res.score.match_pct, res.score.sw_before, res.score.sw_after,
        res.balance.slope
    );
    assert!((pm[1] - rm[1]).abs() < 0.01, "a: {} vs {}", pm[1], rm[1]);
    assert!((pm[2] - rm[2]).abs() < 0.01, "b: {} vs {}", pm[2], rm[2]);
    assert!(
        res.score.match_pct > 70.0,
        "match_pct {}",
        res.score.match_pct
    );
}

#[test]
fn smooth_lut() {
    let (_, res) = cast_fit();
    let lut = &res.lut;
    let n = lut.size;
    let at = |r: usize, g: usize, b: usize| lut.data[r + g * n + b * n * n];
    let mut worst = 0f32;
    for b in 0..n {
        for g in 0..n {
            for r in 0..n {
                let c = at(r, g, b);
                let nbrs = [
                    (r + 1 < n).then(|| at(r + 1, g, b)),
                    (g + 1 < n).then(|| at(r, g + 1, b)),
                    (b + 1 < n).then(|| at(r, g, b + 1)),
                ];
                for q in nbrs.into_iter().flatten() {
                    for k in 0..3 {
                        worst = worst.max((q[k] - c[k]).abs());
                    }
                }
            }
        }
    }
    println!("smooth: max adjacent-node difference = {worst:.4}");
    assert!(worst < 0.1, "max adjacent difference {worst}");
}

#[test]
fn strength_zero_identity() {
    let reference = scene();
    let src = green_cast(&reference);
    let opts = FitOptions {
        strength: 0.0,
        ..FitOptions::default()
    };
    let res = fit(&src, &reference, &opts);
    let dev = max_dev_from_identity(&res.lut);
    assert!(dev <= 1e-6, "max deviation {dev}");
    assert_eq!(
        res.balance.slope, [1.0; 3],
        "strength 0 must give a neutral balance"
    );
}

const SKIN_X: std::ops::Range<u32> = 150..230;
const SKIN_Y: std::ops::Range<u32> = 20..100;

fn in_skin(i: usize) -> bool {
    let (x, y) = (i as u32 % W, i as u32 / W);
    // inset by 2 px to keep clear of the patch edge
    (SKIN_X.start + 2..SKIN_X.end - 2).contains(&x)
        && (SKIN_Y.start + 2..SKIN_Y.end - 2).contains(&y)
}

fn skin_case(protect: bool) -> (f32, f32) {
    let mut src_lab = scene_lab(11);
    let mut rng = SplitMix64::new(99);
    let skin = polar(0.7, 0.08, 55.0);
    for y in SKIN_Y {
        for x in SKIN_X {
            let i = (y * W + x) as usize;
            src_lab[i] = [
                skin[0] + 0.01 * rng.gauss(),
                skin[1] + 0.004 * rng.gauss(),
                skin[2] + 0.004 * rng.gauss(),
            ];
        }
    }
    let src = image_from_lab(&src_lab);
    // strongly teal reference: whole scene pushed towards hue ~200 deg
    let teal = polar(0.0, 0.08, 200.0);
    let ref_lab: Vec<[f32; 3]> = scene_lab(13)
        .iter()
        .map(|p| [p[0], p[1] + teal[1], p[2] + teal[2]])
        .collect();
    let reference = image_from_lab(&ref_lab);
    let opts = FitOptions {
        protect_skin: protect,
        ..FitOptions::default()
    };
    let res = fit(&src, &reference, &opts);

    let patch = |pixels: &[[f32; 3]]| -> Vec<[f32; 3]> {
        pixels
            .iter()
            .enumerate()
            .filter(|(i, _)| in_skin(*i))
            .map(|(_, &p)| p)
            .collect()
    };
    let balanced: Vec<[f32; 3]> = patch(&src.pixels)
        .iter()
        .map(|&p| res.balance.apply(p))
        .collect();
    let hue_bal = lab_hue_deg(mean_lab(&balanced));
    let hue_src = lab_hue_deg(mean_lab(&patch(&src.pixels)));
    let out = mean_lab(&patch(&res.preview.pixels));
    let hue_out = lab_hue_deg(out);
    let wrap = |d: f32| (d + 540.0).rem_euclid(360.0) - 180.0;
    println!(
        "skin protect={protect}: src hue {hue_src:.1}, balanced hue {hue_bal:.1}, preview hue {hue_out:.1} (chroma {:.3}); LUT shift {:.1}, total shift {:.1}",
        lab_chroma(out),
        wrap(hue_out - hue_bal),
        wrap(hue_out - hue_src)
    );
    (wrap(hue_out - hue_bal).abs(), wrap(hue_out - hue_src).abs())
}

/// Hue shift of the whole grade: original src patch -> preview patch (balance + LUT).
#[test]
fn skin_protected() {
    let (_, on) = skin_case(true);
    let (_, off) = skin_case(false);
    assert!(on <= 10.0, "protected hue shift {on}");
    assert!(off > 10.0, "unprotected hue shift {off}");
}

#[test]
fn black_frame_finite() {
    let src = Image {
        width: W,
        height: H,
        pixels: vec![[0.01; 3]; (W * H) as usize],
    };
    let res = fit(&src, &scene(), &FitOptions::default());
    assert!(res
        .lut
        .data
        .iter()
        .flatten()
        .all(|v| v.is_finite() && (0.0..=1.0).contains(v)));
    let dev = max_dev_from_identity(&res.lut);
    println!("black frame: max |lut - identity| = {dev:.4}");
    assert!(dev < 0.15, "max deviation {dev}");
    assert!(res.score.match_pct.is_finite());
}

#[test]
fn noisy_black_frame() {
    let mut rng = SplitMix64::new(5);
    let src = Image {
        width: W,
        height: H,
        pixels: (0..W * H)
            .map(|_| [0; 3].map(|_| (0.01 + 0.003 * rng.gauss()).clamp(0.0, 1.0)))
            .collect(),
    };
    let res = fit(&src, &scene(), &FitOptions::default());
    assert!(res
        .lut
        .data
        .iter()
        .flatten()
        .all(|v| v.is_finite() && (0.0..=1.0).contains(v)));
    let dev = max_dev_from_identity(&res.lut);
    println!("noisy black frame: max |lut - identity| = {dev:.4}");
    assert!(dev < 0.15, "max deviation {dev}");
}

#[test]
fn hlg_source_brightens() {
    let reference = scene();
    let opts = FitOptions {
        source: Source::Hlg,
        strength: 0.0,
        ..FitOptions::default()
    };
    let res = fit(&reference, &reference, &opts);
    let o = res.lut.apply([0.75; 3]);
    println!("hlg 0.75 -> {o:?}");
    assert!(
        (o[0] - o[1]).abs() < 1e-3 && (o[1] - o[2]).abs() < 1e-3,
        "not neutral: {o:?}"
    );
    assert!((0.5..=0.75).contains(&o[1]), "{o:?}");
    for s in res.balance.slope {
        assert_eq!(s, 1.0);
    }
}

#[test]
fn grey_axis_monotonic() {
    let (_, res) = cast_fit();
    let mut prev = -1.0f32;
    for i in 0..=400 {
        let t = i as f32 / 400.0;
        let l = luma(res.lut.apply([t; 3]));
        assert!(l >= prev - 1e-6, "luma drops at t={t}: {prev} -> {l}");
        prev = l;
    }
}

#[test]
fn deterministic() {
    let (_, a) = cast_fit();
    let (_, b) = cast_fit();
    assert_eq!(a.lut.data, b.lut.data);
    assert_eq!(a.score.match_pct, b.score.match_pct);
}

#[test]
fn empty_reference_is_identity() {
    let src = scene();
    let empty = Image {
        width: 0,
        height: 0,
        pixels: vec![],
    };
    let res = fit(&src, &empty, &FitOptions::default());
    assert!(max_dev_from_identity(&res.lut) <= 1e-6);
    assert!(res.lut.data.iter().flatten().all(|v| v.is_finite()));
}

/// Release-mode timing at production size: `cargo test --release --test fit -- --ignored --nocapture`.
#[test]
#[ignore]
fn timing_1080p() {
    let mut rng = SplitMix64::new(3);
    let mk = |w: u32, h: u32, red: f32, rng: &mut SplitMix64| Image {
        width: w,
        height: h,
        pixels: (0..w * h)
            .map(|i| {
                let (x, y) = ((i % w) as f32 / w as f32, (i / w) as f32 / h as f32);
                [
                    red * x,
                    y,
                    (0.5 * (x + y) + 0.05 * rng.gauss()).clamp(0.0, 1.0),
                ]
            })
            .collect(),
    };
    let src = mk(1920, 1080, 1.0, &mut rng);
    let reference = mk(1200, 800, 0.7, &mut rng);
    let t = std::time::Instant::now();
    let res = fit(&src, &reference, &FitOptions::default());
    let ms = t.elapsed().as_secs_f64() * 1000.0;
    println!(
        "fit 1920x1080 + 1200x800: {ms:.0} ms (match {:.1}%)",
        res.score.match_pct
    );
}
