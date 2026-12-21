//! Image loading, area downsampling and PNG encoding. Pixels are display-encoded, 0..1.

use std::path::Path;

#[derive(Clone, Debug)]
pub struct Image {
    pub width: u32,
    pub height: u32,
    pub pixels: Vec<[f32; 3]>,
}

/// Load any supported image as RGB f32 in 0..1 (alpha dropped, grey expanded).
pub fn load(path: &Path) -> Result<Image, String> {
    let dynimg = image::open(path).map_err(|e| format!("failed to load {}: {e}", path.display()))?;
    let rgb = dynimg.to_rgb32f();
    let (width, height) = rgb.dimensions();
    let pixels = rgb
        .pixels()
        .map(|p| [p.0[0].clamp(0.0, 1.0), p.0[1].clamp(0.0, 1.0), p.0[2].clamp(0.0, 1.0)])
        .collect();
    Ok(Image { width, height, pixels })
}

/// For each destination index, the (source index, weight) pairs of an exact area (box) filter.
fn axis_weights(src: usize, dst: usize) -> Vec<Vec<(usize, f32)>> {
    let scale = src as f64 / dst as f64;
    (0..dst)
        .map(|d| {
            let lo = d as f64 * scale;
            let hi = ((d + 1) as f64 * scale).min(src as f64);
            let first = lo.floor() as usize;
            let last = (hi.ceil() as usize).min(src);
            (first..last)
                .filter_map(|s| {
                    let w = (hi.min(s as f64 + 1.0) - lo.max(s as f64)) / scale;
                    (w > 0.0).then_some((s, w as f32))
                })
                .collect()
        })
        .collect()
}

/// Area-filter downsample so the long edge is at most `max_edge`. No-op if already within.
pub fn downsample(img: &Image, max_edge: u32) -> Image {
    let long = img.width.max(img.height);
    if max_edge == 0 || long <= max_edge {
        return img.clone();
    }
    let ratio = max_edge as f64 / long as f64;
    let nw = ((img.width as f64 * ratio).round() as u32).max(1);
    let nh = ((img.height as f64 * ratio).round() as u32).max(1);
    let (w, h, nw_u, nh_u) = (img.width as usize, img.height as usize, nw as usize, nh as usize);

    let xw = axis_weights(w, nw_u);
    let mut tmp = vec![[0f32; 3]; nw_u * h];
    for y in 0..h {
        let row = &img.pixels[y * w..(y + 1) * w];
        for (x, ws) in xw.iter().enumerate() {
            let mut acc = [0f32; 3];
            for &(s, wt) in ws {
                for k in 0..3 {
                    acc[k] += row[s][k] * wt;
                }
            }
            tmp[y * nw_u + x] = acc;
        }
    }
    let yw = axis_weights(h, nh_u);
    let mut out = vec![[0f32; 3]; nw_u * nh_u];
    for (y, ws) in yw.iter().enumerate() {
        for x in 0..nw_u {
            let mut acc = [0f32; 3];
            for &(s, wt) in ws {
                let p = tmp[s * nw_u + x];
                for k in 0..3 {
                    acc[k] += p[k] * wt;
                }
            }
            out[y * nw_u + x] = acc;
        }
    }
    Image { width: nw, height: nh, pixels: out }
}

/// Encode as an 8-bit RGB PNG.
pub fn to_png_bytes(img: &Image) -> Vec<u8> {
    let raw: Vec<u8> = img
        .pixels
        .iter()
        .flat_map(|p| p.map(|v| (v.clamp(0.0, 1.0) * 255.0).round() as u8))
        .collect();
    let buf = image::RgbImage::from_raw(img.width, img.height, raw)
        .expect("pixel buffer matches dimensions");
    let mut out = std::io::Cursor::new(Vec::new());
    buf.write_to(&mut out, image::ImageFormat::Png)
        .expect("PNG encoding to memory cannot fail");
    out.into_inner()
}
