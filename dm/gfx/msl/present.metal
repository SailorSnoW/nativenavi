// The present: the frame drawn into the drawable, cropped. One fragment function per route (nvn_present.inc present_route), from the window's format and the drawable's:
//   fs             an 8-bit window into an 8-bit drawable: the stored bytes (the SDR present)
//   fs_srgb_linear an 8-bit window into the RGBA16Float HDR drawable: sRGB decoded, SDR white at 1.0 (the SDR picture as it is)
//   fs_pq_linear   a PQ (BT.2100) window into the HDR drawable: PQ decoded, / the paper white vi reports (1.0), BT.2020 to BT.709 (extended: not clipped)
//   fs_pq_to_sdr   a PQ window into an 8-bit drawable or capture: the same, clipped to 1 and sRGB encoded
#include <metal_stdlib>
using namespace metal;
struct V { float4 p [[position]]; float2 uv; };
vertex V vs(uint id [[vertex_id]]) { float2 uv = float2((id << 1) & 2, id & 2); V o; o.p = float4(uv * float2(2, -2) + float2(-1, 1), 0, 1); o.uv = uv; return o; }
// rect: the crop in texture coordinates; edge: its first and last texel centres; hdr.x: the paper white W in nits (nvn_present.inc present_uniforms)
struct Crop { float4 rect; float4 edge; float4 hdr; };
// Minified pictures: the filter widens to at most 3 texels a pixel (6 texels an axis, 3 bilinear fetches; 9 in 2D, 4 up to 2:1); smaller ones alias a little again
constant float MINIFY_SCALE_MAX = 3;
// a radius-1 tent in pixels as shown: never negative, so two texels of it are exact as one bilinear fetch
static float tent(float x) { return max(1.0 - abs(x), 0.0); }
// texels a and a + 1 of the tent around p (texels) at scale s as one fetch at their weighted centroid, kept within the crop's texel centres [lo, hi]; returns their weight
static float minify_pair(int a, int last, float p, float s, float lo, float hi, float inv_size, thread float &pos) {
    float wa = tent((float(a) + 0.5 - p) / s);
    float wb = a + 1 <= last ? tent((float(a) + 1.5 - p) / s) : 0.0;
    float w = wa + wb;
    pos = clamp(float(a) + 0.5 + (w > 1e-6 ? wb / w : 0.5), lo, hi) * inv_size;
    return w;
}
// up to 3 fetches for one axis (pos in uv, wgt normalized), in registers: an indexed array spills to the stack on Apple GPUs. A non-minified axis takes one tap.
static void minify_axis(float step, float p, float lo, float hi, float inv_size, thread float3 &pos, thread float3 &wgt) {
    if (step < 1.001) { pos = float3(clamp(p, lo, hi) * inv_size, 0.0, 0.0); wgt = float3(1.0, 0.0, 0.0); return; }
    float s = min(step, MINIFY_SCALE_MAX);
    int i0 = int(floor(p - 0.5 - s)) + 1, last = min(int(ceil(p - 0.5 + s)) - 1, i0 + 5);
    float p0 = 0.0, p1 = 0.0, p2 = 0.0;
    float w0 = minify_pair(i0, last, p, s, lo, hi, inv_size, p0);
    float w1 = i0 + 2 <= last ? minify_pair(i0 + 2, last, p, s, lo, hi, inv_size, p1) : 0.0;
    float w2 = i0 + 4 <= last ? minify_pair(i0 + 4, last, p, s, lo, hi, inv_size, p2) : 0.0;
    float wsum = w0 + w1 + w2;
    if (wsum <= 1e-6) { pos = float3(clamp(p, lo, hi) * inv_size, 0.0, 0.0); wgt = float3(1.0, 0.0, 0.0); return; }
    pos = float3(p0, p1, p2);
    wgt = float3(w0, w1, w2) / wsum;
}
static float4 sample_row(texture2d<float> t, sampler s, float3 px, float3 wx, float py) {
    float4 r = wx.x * t.sample(s, float2(px.x, py));
    if (wx.y > 0.0) r += wx.y * t.sample(s, float2(px.y, py));
    if (wx.z > 0.0) r += wx.z * t.sample(s, float2(px.z, py));
    return r;
}
// At its size or larger: one bilinear tap. Smaller (2560x1440 on a 1080p screen, or a small window): a separable tent over each pixel's footprint, as one tap weighs the
// texels by where the pixel's centre falls (stair-stepped, crawling edges; past 2:1 texels skipped). edge: the crop's first and last texel centres (uv).
// Alpha is 1: the Switch's scan-out ignores the swapchain's, and a non-opaque layer (front_mac.m layer_opaque_sync) would blend it with the window.
// Every route samples through it, so the HDR routes filter the stored values (sRGB or PQ codes) as fs does.
static float4 src_sample(V in, texture2d<float> t, sampler s, constant Crop& c) {
    float2 uv = in.uv * c.rect.zw + c.rect.xy;
    float2 size = float2(t.get_width(), t.get_height());
    float2 step = abs(float2(dfdx(uv.x), dfdy(uv.y))) * size;   // texels per pixel: uv is linear, the derivatives exact
    if (step.x < 1.001 && step.y < 1.001) return float4(t.sample(s, clamp(uv, c.edge.xy, c.edge.zw)).rgb, 1.0);
    float2 inv_size = 1.0 / size, p = uv * size;
    float2 lo = min(c.edge.xy, c.edge.zw) * size, hi = max(c.edge.xy, c.edge.zw) * size;
    float3 px, wx, py, wy;
    minify_axis(step.x, p.x, lo.x, hi.x, inv_size.x, px, wx);
    minify_axis(step.y, p.y, lo.y, hi.y, inv_size.y, py, wy);
    float4 sum = wy.x * sample_row(t, s, px, wx, py.x);
    if (wy.y > 0.0) sum += wy.y * sample_row(t, s, px, wx, py.y);
    if (wy.z > 0.0) sum += wy.z * sample_row(t, s, px, wx, py.z);
    return float4(sum.rgb, 1.0);
}
fragment float4 fs(V in [[stage_in]], texture2d<float> t [[texture(0)]], sampler s [[sampler(0)]], constant Crop& c [[buffer(0)]]) { return src_sample(in, t, s, c); }

static float3 srgb_eotf(float3 e) { return select(pow((e + 0.055f) / 1.055f, float3(2.4f)), e / 12.92f, e <= float3(0.04045f)); }
static float3 srgb_oetf(float3 l) { return select(1.055f * pow(l, float3(1.0f / 2.4f)) - 0.055f, l * 12.92f, l <= float3(0.0031308f)); }
// BT.2020 linear to BT.709 linear (BT.2087), column-major
constant float3x3 M_BT2020_TO_BT709 = float3x3(float3(1.6604910f, -0.1245505f, -0.0181508f), float3(-0.5876411f, 1.1328999f, -0.1005789f), float3(-0.0728499f, -0.0083494f, 1.1187297f));
// SMPTE ST 2084: PQ code (0..1) to nits (0..10000)
constant float PQ_M1 = 2610.0f / 16384.0f, PQ_M2 = 2523.0f / 4096.0f * 128.0f, PQ_C1 = 3424.0f / 4096.0f, PQ_C2 = 2413.0f / 4096.0f * 32.0f, PQ_C3 = 2392.0f / 4096.0f * 32.0f;
static float3 pq_eotf(float3 pq) {
    float3 e = pow(max(pq, 0.0f), float3(1.0f / PQ_M2));
    return 10000.0f * pow(max(e - PQ_C1, 0.0f) / max(PQ_C2 - PQ_C3 * e, 1e-20f), float3(1.0f / PQ_M1));
}
static float3 pq_linear(V in, texture2d<float> t, sampler s, constant Crop& c) { return M_BT2020_TO_BT709 * (pq_eotf(src_sample(in, t, s, c).rgb) / c.hdr.x); }
fragment float4 fs_srgb_linear(V in [[stage_in]], texture2d<float> t [[texture(0)]], sampler s [[sampler(0)]], constant Crop& c [[buffer(0)]]) {
    return float4(srgb_eotf(saturate(src_sample(in, t, s, c).rgb)), 1);
}
// A colour outside BT.709 keeps its negative values, which the HDR layer's extended linear sRGB shows as the colour the game drew
fragment float4 fs_pq_linear(V in [[stage_in]], texture2d<float> t [[texture(0)]], sampler s [[sampler(0)]], constant Crop& c [[buffer(0)]]) {
    return float4(pq_linear(in, t, s, c), 1);
}
fragment float4 fs_pq_to_sdr(V in [[stage_in]], texture2d<float> t [[texture(0)]], sampler s [[sampler(0)]], constant Crop& c [[buffer(0)]]) {
    return float4(srgb_oetf(saturate(pq_linear(in, t, s, c))), 1);
}
