use colormatch_engine::image_io::{self, Image};
use colormatch_engine::lut::Lut3;
use colormatch_engine::prng::SplitMix64;

fn rand_rgb(rng: &mut SplitMix64) -> [f32; 3] {
    [rng.next_f32(), rng.next_f32(), rng.next_f32()]
}

#[test]
fn identity_apply() {
    let lut = Lut3::identity(33);
    let mut rng = SplitMix64::new(1);
    for _ in 0..500 {
        let c = rand_rgb(&mut rng);
        let o = lut.apply(c);
        for k in 0..3 {
            assert!((o[k] - c[k]).abs() <= 1e-5, "{c:?} -> {o:?}");
        }
    }
}

#[test]
fn cube_roundtrip() {
    let lut = Lut3::identity(17);
    let text = lut.to_cube("x");
    assert!(text.contains("LUT_3D_SIZE 17"));
    assert!(text.contains("TITLE \"x\""));
    assert!(text.contains("DOMAIN_MIN 0 0 0"));
    assert!(text.contains("DOMAIN_MAX 1 1 1"));
    let data_lines = text
        .lines()
        .filter(|l| l.split_whitespace().count() == 3 && l.chars().next().map_or(false, |c| c.is_ascii_digit()))
        .count();
    assert_eq!(data_lines, 17 * 17 * 17);
    let back = Lut3::from_cube(&text).unwrap();
    assert_eq!(back.size, 17);
    assert_eq!(back.data.len(), lut.data.len());
    for (a, b) in lut.data.iter().zip(&back.data) {
        for k in 0..3 {
            assert!((a[k] - b[k]).abs() <= 1e-6);
        }
    }
}

#[test]
fn cube_order_red_fastest() {
    let text = Lut3::identity(33).to_cube("t");
    let lines: Vec<&str> = text
        .lines()
        .filter(|l| l.chars().next().map_or(false, |c| c.is_ascii_digit()))
        .collect();
    assert_eq!(lines[1], "0.031250 0.000000 0.000000");
}

#[test]
fn tetrahedral_exact_on_nodes() {
    let n = 5;
    let mut rng = SplitMix64::new(7);
    let mut lut = Lut3::identity(n);
    for v in lut.data.iter_mut() {
        *v = rand_rgb(&mut rng);
    }
    for b in 0..n {
        for g in 0..n {
            for r in 0..n {
                let want = lut.data[r + g * n + b * n * n];
                let got = lut.apply([
                    r as f32 / (n - 1) as f32,
                    g as f32 / (n - 1) as f32,
                    b as f32 / (n - 1) as f32,
                ]);
                assert_eq!(got, want, "node {r},{g},{b}");
            }
        }
    }
}

#[test]
fn load_odd_formats() {
    let dir = std::env::temp_dir().join(format!("cm_lut_io_{}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();

    let p16 = dir.join("rgb16.png");
    image::ImageBuffer::<image::Rgb<u16>, Vec<u16>>::from_pixel(4, 3, image::Rgb([65535, 32768, 0]))
        .save(&p16)
        .unwrap();
    let img = image_io::load(&p16).unwrap();
    assert_eq!((img.width, img.height), (4, 3));
    assert!((img.pixels[0][0] - 1.0).abs() < 1e-4);
    assert!((img.pixels[0][1] - 0.5).abs() < 1e-3);

    let pg = dir.join("grey8.png");
    image::GrayImage::from_pixel(2, 2, image::Luma([128])).save(&pg).unwrap();
    let img = image_io::load(&pg).unwrap();
    for p in &img.pixels {
        assert!(p.iter().all(|v| (0.0..=1.0).contains(v)));
        assert!((p[0] - p[1]).abs() < 1e-6 && (p[1] - p[2]).abs() < 1e-6);
    }

    let pa = dir.join("rgba.png");
    image::RgbaImage::from_pixel(2, 2, image::Rgba([255, 0, 0, 0])).save(&pa).unwrap();
    let img = image_io::load(&pa).unwrap();
    assert_eq!(img.pixels[0], [1.0, 0.0, 0.0]);

    let err = image_io::load(&dir.join("missing.png")).unwrap_err();
    assert!(err.contains("missing.png"), "{err}");
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn downsample_long_edge() {
    let mut rng = SplitMix64::new(3);
    let pixels: Vec<[f32; 3]> = (0..2000 * 1000).map(|_| rand_rgb(&mut rng)).collect();
    let img = Image { width: 2000, height: 1000, pixels };
    let mean = |im: &Image| {
        let mut s = [0f64; 3];
        for p in &im.pixels {
            for k in 0..3 {
                s[k] += p[k] as f64;
            }
        }
        s.map(|v| v / im.pixels.len() as f64)
    };
    let small = image_io::downsample(&img, 512);
    assert_eq!((small.width, small.height), (512, 256));
    let (a, b) = (mean(&img), mean(&small));
    for k in 0..3 {
        assert!((a[k] - b[k]).abs() < 1e-3, "{a:?} {b:?}");
    }
    let same = image_io::downsample(&small, 512);
    assert_eq!((same.width, same.height), (512, 256));
    let png = image_io::to_png_bytes(&small);
    assert_eq!(&png[1..4], b"PNG");
}
