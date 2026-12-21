//! Python bindings (PyO3). Built only with the `python` feature.

use std::path::Path;
use std::time::Instant;

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict};

use crate::fit::{fit as run_fit, FitOptions, Source};
use crate::image_io;
use crate::matcher::MatcherKind;

fn sanitize_title(title: &str) -> String {
    title
        .chars()
        .map(|c| match c {
            '"' => '\'',
            '\n' | '\r' => ' ',
            c => c,
        })
        .collect()
}

#[pyfunction]
#[pyo3(signature = (src_path, ref_path, strength=0.85, protect_skin=true, source="rec709", matcher="sliced_ot", lut_size=33, title="ColorMatch"))]
#[allow(clippy::too_many_arguments)]
fn fit<'py>(
    py: Python<'py>,
    src_path: &str,
    ref_path: &str,
    strength: f32,
    protect_skin: bool,
    source: &str,
    matcher: &str,
    lut_size: usize,
    title: &str,
) -> PyResult<Bound<'py, PyDict>> {
    if !(0.0..=1.0).contains(&strength) {
        return Err(PyValueError::new_err(format!(
            "strength must be within [0, 1], got {strength}"
        )));
    }
    if !(2..=129).contains(&lut_size) {
        return Err(PyValueError::new_err(format!(
            "lut_size must be within [2, 129], got {lut_size}"
        )));
    }
    let src_kind = Source::parse(source).map_err(PyValueError::new_err)?;
    let matcher_kind = MatcherKind::parse(matcher).map_err(PyValueError::new_err)?;
    let opts = FitOptions {
        strength,
        protect_skin,
        source: src_kind,
        matcher: matcher_kind,
        lut_size,
        ..FitOptions::default()
    };
    let title = sanitize_title(title);
    let (sp, rp) = (src_path.to_owned(), ref_path.to_owned());

    let (res, cube, png, elapsed_ms) = py
        .detach(move || -> Result<_, String> {
            let t0 = Instant::now();
            let src = image_io::load(Path::new(&sp))?;
            let reference = image_io::load(Path::new(&rp))?;
            let res = run_fit(&src, &reference, &opts);
            let cube = res.lut.to_cube(&title);
            let png = image_io::to_png_bytes(&res.preview);
            Ok((res, cube, png, t0.elapsed().as_secs_f64() * 1000.0))
        })
        .map_err(PyValueError::new_err)?;

    let out = PyDict::new(py);
    out.set_item("cube_text", cube)?;
    let cdl = PyDict::new(py);
    cdl.set_item("slope", res.balance.slope.to_vec())?;
    cdl.set_item("offset", res.balance.offset.to_vec())?;
    cdl.set_item("power", res.balance.power.to_vec())?;
    cdl.set_item("saturation", res.balance.saturation)?;
    out.set_item("balance_cdl", cdl)?;
    out.set_item("preview_png", PyBytes::new(py, &png))?;
    let score = PyDict::new(py);
    score.set_item("match_pct", res.score.match_pct)?;
    score.set_item("sw_before", res.score.sw_before)?;
    score.set_item("sw_after", res.score.sw_after)?;
    out.set_item("score", score)?;
    out.set_item("source", source)?;
    out.set_item("elapsed_ms", elapsed_ms)?;
    Ok(out)
}

#[pymodule]
fn colormatch_engine(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(fit, m)?)?;
    Ok(())
}
