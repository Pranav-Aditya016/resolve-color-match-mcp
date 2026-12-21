//! 3D LUT with tetrahedral interpolation and .cube (de)serialisation.

use crate::image_io::Image;

/// Cube LUT; index `r + g*size + b*size*size` (red fastest, as in .cube).
#[derive(Clone, Debug)]
pub struct Lut3 {
    pub size: usize,
    pub data: Vec<[f32; 3]>,
}

impl Lut3 {
    pub fn identity(size: usize) -> Lut3 {
        let d = (size.max(2) - 1) as f32;
        let mut data = Vec::with_capacity(size * size * size);
        for b in 0..size {
            for g in 0..size {
                for r in 0..size {
                    data.push([r as f32 / d, g as f32 / d, b as f32 / d]);
                }
            }
        }
        Lut3 { size, data }
    }

    /// Tetrahedral interpolation; input clamped to [0,1].
    pub fn apply(&self, rgb: [f32; 3]) -> [f32; 3] {
        let n = self.size;
        let maxi = (n - 1) as f32;
        let mut i0 = [0usize; 3];
        let mut i1 = [0usize; 3];
        let mut f = [0f32; 3];
        for k in 0..3 {
            let v = if rgb[k].is_nan() { 0.0 } else { rgb[k].clamp(0.0, 1.0) } * maxi;
            let lo = (v.floor() as usize).min(n - 1);
            i0[k] = lo;
            i1[k] = (lo + 1).min(n - 1);
            f[k] = v - lo as f32;
        }
        let at = |r: usize, g: usize, b: usize| self.data[r + g * n + b * n * n];
        let c000 = at(i0[0], i0[1], i0[2]);
        let c111 = at(i1[0], i1[1], i1[2]);
        // Walk from c000 to c111 adding axes in descending order of fraction.
        let mut order = [0usize, 1, 2];
        order.sort_by(|&a, &b| f[b].partial_cmp(&f[a]).unwrap_or(std::cmp::Ordering::Equal));
        let mut idx = i0;
        let mut prev = c000;
        let mut out = [0f32; 3];
        let mut prev_w = 1.0f32;
        // out = c000*(1-f0) + sum over steps of c_step * (f_prev - f_cur) + c111 * f_last
        for &ax in &order {
            idx[ax] = i1[ax];
            let c = at(idx[0], idx[1], idx[2]);
            let w = prev_w - f[ax];
            for k in 0..3 {
                out[k] += prev[k] * w;
            }
            prev = c;
            prev_w = f[ax];
        }
        for k in 0..3 {
            out[k] += c111[k] * prev_w;
        }
        out
    }

    pub fn apply_image(&self, img: &Image) -> Image {
        Image {
            width: img.width,
            height: img.height,
            pixels: img.pixels.iter().map(|&p| self.apply(p)).collect(),
        }
    }

    pub fn to_cube(&self, title: &str) -> String {
        let mut s = String::with_capacity(self.data.len() * 27 + 128);
        s.push_str(&format!("TITLE \"{}\"\n", title.replace('"', "'")));
        s.push_str(&format!("LUT_3D_SIZE {}\n", self.size));
        s.push_str("DOMAIN_MIN 0 0 0\nDOMAIN_MAX 1 1 1\n");
        for v in &self.data {
            s.push_str(&format!("{:.6} {:.6} {:.6}\n", v[0], v[1], v[2]));
        }
        s
    }

    pub fn from_cube(text: &str) -> Result<Lut3, String> {
        let mut size: Option<usize> = None;
        let mut data: Vec<[f32; 3]> = Vec::new();
        for (ln, raw) in text.lines().enumerate() {
            let line = raw.trim();
            if line.is_empty() || line.starts_with('#') || line.starts_with("TITLE") {
                continue;
            }
            let mut it = line.split_whitespace();
            let first = it.next().unwrap_or("");
            match first {
                "LUT_3D_SIZE" => {
                    let n: usize = it
                        .next()
                        .and_then(|t| t.parse().ok())
                        .ok_or_else(|| format!("line {}: bad LUT_3D_SIZE", ln + 1))?;
                    if n < 2 {
                        return Err(format!("line {}: LUT_3D_SIZE must be >= 2", ln + 1));
                    }
                    size = Some(n);
                }
                "DOMAIN_MIN" | "DOMAIN_MAX" => {
                    let v: Vec<f32> = it.filter_map(|t| t.parse().ok()).collect();
                    let want = if first == "DOMAIN_MIN" { 0.0 } else { 1.0 };
                    if v.len() != 3 || v.iter().any(|&x| x != want) {
                        return Err(format!("line {}: unsupported {first}", ln + 1));
                    }
                }
                "LUT_1D_SIZE" => return Err("1D LUTs are not supported".into()),
                _ => {
                    let mut v = [0f32; 3];
                    for (k, t) in std::iter::once(first).chain(it).enumerate() {
                        if k >= 3 {
                            return Err(format!("line {}: too many values", ln + 1));
                        }
                        v[k] = t
                            .parse()
                            .map_err(|_| format!("line {}: bad number '{t}'", ln + 1))?;
                    }
                    data.push(v);
                }
            }
        }
        let size = size.ok_or("missing LUT_3D_SIZE")?;
        if data.len() != size * size * size {
            return Err(format!(
                "expected {} data lines, found {}",
                size * size * size,
                data.len()
            ));
        }
        Ok(Lut3 { size, data })
    }
}
