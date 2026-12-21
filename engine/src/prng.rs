//! Small deterministic PRNG (SplitMix64) for reproducible fixtures and sampling.

pub struct SplitMix64 {
    state: u64,
}

impl SplitMix64 {
    pub fn new(seed: u64) -> Self {
        Self { state: seed }
    }

    pub fn next_u64(&mut self) -> u64 {
        self.state = self.state.wrapping_add(0x9E37_79B9_7F4A_7C15);
        let mut z = self.state;
        z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
        z ^ (z >> 31)
    }

    /// Uniform in [0, 1).
    pub fn next_f32(&mut self) -> f32 {
        // 24 random bits -> exactly representable, never reaches 1.0.
        (self.next_u64() >> 40) as f32 / (1u32 << 24) as f32
    }

    /// Standard normal sample (Box-Muller).
    pub fn gauss(&mut self) -> f32 {
        let u1 = (1.0 - self.next_f32()).max(f32::MIN_POSITIVE); // (0, 1]
        let u2 = self.next_f32();
        (-2.0 * u1.ln()).sqrt() * (std::f32::consts::TAU * u2).cos()
    }

    /// Random orthonormal 3x3 basis (rows), via Gram-Schmidt on gaussian vectors.
    pub fn rotation(&mut self) -> [[f32; 3]; 3] {
        loop {
            let mut m = [[0f32; 3]; 3];
            let mut ok = true;
            for i in 0..3 {
                let mut v = [self.gauss(), self.gauss(), self.gauss()];
                for prev in m.iter().take(i) {
                    let d: f32 = (0..3).map(|k| v[k] * prev[k]).sum();
                    for k in 0..3 {
                        v[k] -= d * prev[k];
                    }
                }
                let n = (v[0] * v[0] + v[1] * v[1] + v[2] * v[2]).sqrt();
                if n < 1e-3 {
                    ok = false;
                    break;
                }
                m[i] = [v[0] / n, v[1] / n, v[2] / n];
            }
            if ok {
                return m;
            }
        }
    }
}
