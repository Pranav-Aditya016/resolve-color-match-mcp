//! Color-distribution matchers operating on OKLab samples.

pub mod linear;
pub mod sliced_ot;

pub trait Matcher: Send + Sync {
    /// Mapped position (OKLab) of each `src` sample; same length as `src`.
    fn transport(&self, src: &[[f32; 3]], reference: &[[f32; 3]]) -> Vec<[f32; 3]>;
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum MatcherKind {
    SlicedOt,
    Linear,
}

impl MatcherKind {
    pub fn build(&self, seed: u64) -> Box<dyn Matcher> {
        match self {
            MatcherKind::SlicedOt => Box::new(sliced_ot::SlicedOt { seed }),
            MatcherKind::Linear => Box::new(linear::LinearMatcher),
        }
    }

    pub fn parse(s: &str) -> Result<Self, String> {
        match s {
            "sliced_ot" => Ok(MatcherKind::SlicedOt),
            "linear" => Ok(MatcherKind::Linear),
            other => Err(format!(
                "unknown matcher '{other}' (expected 'sliced_ot' or 'linear')"
            )),
        }
    }
}
