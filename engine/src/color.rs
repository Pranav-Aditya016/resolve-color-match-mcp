//! Color math: display gamma, HLG -> linear Rec.709, Oklab.

pub fn display_to_linear(v: f32) -> f32 {
    v.max(0.0).powf(2.4)
}

pub fn linear_to_display(v: f32) -> f32 {
    v.max(0.0).powf(1.0 / 2.4)
}

const HLG_A: f32 = 0.178_832_77;
const HLG_B: f32 = 0.284_668_92;
const HLG_C: f32 = 0.559_910_73;
/// Linear value that HLG signal 0.75 (diffuse white) is mapped to.
const DIFFUSE_WHITE: f32 = 0.26;

/// BT.2100 HLG inverse OETF (signal -> scene linear, 0..1).
fn hlg_inverse_oetf(e: f32) -> f32 {
    let e = e.max(0.0);
    if e <= 0.5 {
        e * e / 3.0
    } else {
        (((e - HLG_C) / HLG_A).exp() + HLG_B) / 12.0
    }
}

/// Smooth shoulder: identity up to 1.0, then C1-continuous roll-off towards 2.0.
fn shoulder(v: f32) -> f32 {
    if v <= 1.0 {
        v
    } else {
        2.0 - (-(v - 1.0)).exp()
    }
}

/// HLG-encoded Rec.2020 signal -> display-ish linear Rec.709, with signal 0.75 at ~0.26.
pub fn hlg_to_linear709(rgb: [f32; 3]) -> [f32; 3] {
    let k = DIFFUSE_WHITE / hlg_inverse_oetf(0.75);
    let l = [
        hlg_inverse_oetf(rgb[0]) * k,
        hlg_inverse_oetf(rgb[1]) * k,
        hlg_inverse_oetf(rgb[2]) * k,
    ];
    const M: [[f32; 3]; 3] = [
        [1.660_491, -0.587_641, -0.072_850],
        [-0.124_550, 1.132_900, -0.008_349],
        [-0.018_151, -0.100_579, 1.118_730],
    ];
    let mut out = [0f32; 3];
    for i in 0..3 {
        let v = M[i][0] * l[0] + M[i][1] * l[1] + M[i][2] * l[2];
        out[i] = shoulder(v.max(0.0));
    }
    out
}

const M1: [[f32; 3]; 3] = [
    [0.412_221_47, 0.536_332_54, 0.051_445_99],
    [0.211_903_5, 0.680_699_5, 0.107_396_96],
    [0.088_302_46, 0.281_718_85, 0.629_978_7],
];
const M2: [[f32; 3]; 3] = [
    [0.210_454_26, 0.793_617_8, -0.004_072_047],
    [1.977_998_5, -2.428_592_2, 0.450_593_7],
    [0.025_904_037, 0.782_771_8, -0.808_675_77],
];
const M2_INV: [[f32; 3]; 3] = [
    [1.0, 0.396_337_78, 0.215_803_76],
    [1.0, -0.105_561_346, -0.063_854_17],
    [1.0, -0.089_484_18, -1.291_485_5],
];
const M1_INV: [[f32; 3]; 3] = [
    [4.076_741_7, -3.307_711_6, 0.230_969_94],
    [-1.268_438, 2.609_757_4, -0.341_319_4],
    [-0.004_196_086_3, -0.703_418_6, 1.707_614_7],
];

fn mul(m: &[[f32; 3]; 3], v: [f32; 3]) -> [f32; 3] {
    [
        m[0][0] * v[0] + m[0][1] * v[1] + m[0][2] * v[2],
        m[1][0] * v[0] + m[1][1] * v[1] + m[1][2] * v[2],
        m[2][0] * v[0] + m[2][1] * v[1] + m[2][2] * v[2],
    ]
}

/// Linear sRGB/Rec.709 -> Oklab [L, a, b].
pub fn linear_to_oklab(c: [f32; 3]) -> [f32; 3] {
    let lms = mul(&M1, c);
    mul(&M2, [lms[0].cbrt(), lms[1].cbrt(), lms[2].cbrt()])
}

/// Oklab [L, a, b] -> linear sRGB/Rec.709.
pub fn oklab_to_linear(lab: [f32; 3]) -> [f32; 3] {
    let p = mul(&M2_INV, lab);
    mul(&M1_INV, [p[0] * p[0] * p[0], p[1] * p[1] * p[1], p[2] * p[2] * p[2]])
}

/// Hue angle of an (L, a, b) triple in degrees, 0..360.
pub fn lab_hue_deg(lab: [f32; 3]) -> f32 {
    let h = lab[2].atan2(lab[1]).to_degrees();
    let h = if h < 0.0 { h + 360.0 } else { h };
    if h >= 360.0 { 0.0 } else { h }
}

pub fn lab_chroma(lab: [f32; 3]) -> f32 {
    lab[1].hypot(lab[2])
}
