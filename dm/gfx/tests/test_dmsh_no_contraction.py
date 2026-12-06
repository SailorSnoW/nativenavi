"""NoContraction float helpers (dmsh_rewrite.py no_contraction): float / float2..4 spvFAdd, spvFSub and spvFMul calls reach always-inline precise::fma overloads outside
spirv-cross's optnone templates, keeping NoContraction, Knuth TwoSum / FastTwoSum and signed zeros exact on this Mac's GPU while half calls keep the templates."""
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

TOOLS = Path(__file__).resolve().parents[1] / 'tools'
sys.path.insert(0, str(TOOLS))
import dmsh_chain   # noqa: E402
from dmsh_rewrite import no_contraction   # noqa: E402

HEAD = '''#include <metal_stdlib>
using namespace metal;

template<typename T>
[[clang::optnone]] T spvFAdd(T l, T r)
{
    return fma(T(1), l, r);
}

template<typename T>
[[clang::optnone]] T spvFSub(T l, T r)
{
    return fma(T(-1), r, l);
}

template<typename T>
[[clang::optnone]] T spvFMul(T l, T r)
{
    return fma(l, r, T(0));
}

'''

KERNEL = '''kernel void check(device const float4* input [[buffer(0)]], device uint* output [[buffer(1)]], uint i [[thread_position_in_grid]])
{
    float4 a = input[i * 3 + 0], b = input[i * 3 + 1], c = input[i * 3 + 2];
    // Separate operands so CSE cannot share the product: NoContraction must keep mul rounded before add/sub
    float nc_add = spvFAdd(a.x * b.x, c.x);
    float nc_mul = spvFMul(a.y, b.y) + c.y;
    float nc_sub = spvFSub(a.z * b.z, -c.z);
    float4 nc_vec = spvFAdd(a * b, c);
    // Knuth TwoSum and FastTwoSum (used by InstEmitAluHelper directed rounding): fast-math must not fold error to 0
    float s = spvFAdd(a.w, b.w);
    float v = spvFSub(s, a.w);
    float two_sum_err = spvFAdd(spvFSub(a.w, spvFSub(s, v)), spvFSub(b.w, v));
    float fast_two_sum_err = spvFSub(b.w, spvFSub(s, a.w));
    // Signed zero: (-0.0) * 1.0 == -0.0, (-0.0) + (-0.0) == -0.0
    float z_mul = spvFMul(c.w, a.x);
    // Half calls must keep the optnone template (precise::fma has no half overload)
    half h = spvFAdd(half(a.x), half(b.x));
    device uint* o = output + i * 10;
    o[0] = as_type<uint>(nc_add);
    o[1] = as_type<uint>(nc_mul);
    o[2] = as_type<uint>(nc_sub);
    o[3] = as_type<uint>(nc_vec.x);
    o[4] = as_type<uint>(nc_vec.y);
    o[5] = as_type<uint>(two_sum_err);
    o[6] = as_type<uint>(fast_two_sum_err);
    o[7] = as_type<uint>(z_mul);
    o[8] = as_type<ushort>(h);
    o[9] = as_type<uint>(spvFMul(a, b).w);
}
'''

RUNNER = r'''#import <Metal/Metal.h>
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
static uint32_t f2u(float f) { uint32_t u; memcpy(&u, &f, 4); return u; }
int main(int argc, char **argv) {
 @autoreleasepool {
    id<MTLDevice> d = MTLCreateSystemDefaultDevice();
    if (!d) return 2;
    NSError *err = nil;
    id<MTLLibrary> lib = [d newLibraryWithURL:[NSURL fileURLWithPath:@(argv[1])] error:&err];
    id<MTLComputePipelineState> ps = lib ? [d newComputePipelineStateWithFunction:[lib newFunctionWithName:@"check"] error:&err] : nil;
    if (!ps) { fprintf(stderr, "%s\n", err.localizedDescription.UTF8String); return 1; }
    const unsigned n = 4096;
    id<MTLBuffer> in = [d newBufferWithLength:n * 48 options:MTLResourceStorageModeShared];
    id<MTLBuffer> out = [d newBufferWithLength:n * 40 options:MTLResourceStorageModeShared];
    float *a = in.contents;
    for (unsigned i = 0; i < n; i++) {
        // (1 + 2^-13)*(1 - 2^-13) = 1 - 2^-26 -> rounds to 1.0f; uncontracted + (-1.0f) == 0.0f, contracted == -2^-26
        float x = 1.0f + ldexpf(1.0f, -13), y = 1.0f - ldexpf(1.0f, -13);
        a[12*i + 0] = x; a[12*i + 1] = x; a[12*i + 2] = x; a[12*i + 3] = 1.0f + (float)(i + 1) * 1e-3f;
        a[12*i + 4] = y; a[12*i + 5] = y; a[12*i + 6] = y; a[12*i + 7] = 1e-7f * (float)(i + 7);
        a[12*i + 8] = -1.0f; a[12*i + 9] = -1.0f; a[12*i + 10] = -1.0f; a[12*i + 11] = -0.0f;
    }
    id<MTLCommandQueue> q = [d newCommandQueue];
    id<MTLCommandBuffer> cb = [q commandBuffer];
    id<MTLComputeCommandEncoder> en = [cb computeCommandEncoder];
    [en setComputePipelineState:ps]; [en setBuffer:in offset:0 atIndex:0]; [en setBuffer:out offset:0 atIndex:1];
    [en dispatchThreadgroups:MTLSizeMake(n/64,1,1) threadsPerThreadgroup:MTLSizeMake(64,1,1)];
    [en endEncoding]; [cb commit]; [cb waitUntilCompleted];
    if (cb.status == MTLCommandBufferStatusError) { fprintf(stderr, "%s\n", cb.error.localizedDescription.UTF8String); return 1; }
    const uint32_t *b = out.contents;
    for (unsigned i = 0; i < n; i++) {
        double da = a[12*i + 3], db = a[12*i + 7];
        float s = (float)(da + db);
        uint32_t want_err = f2u((float)((da + db) - (double)s));
        uint32_t want_mul = f2u((float)(da * db));
        const uint32_t *o = b + i * 10;
        if (o[0] != 0 || o[1] != 0 || o[2] != 0 || o[3] != 0 || o[4] != 0) {
            fprintf(stderr, "contracted at %u: %08x %08x %08x %08x %08x\n", i, o[0], o[1], o[2], o[3], o[4]); return 1;
        }
        if (o[5] != want_err || o[6] != want_err) {
            fprintf(stderr, "TwoSum mismatch at %u: %08x %08x want %08x\n", i, o[5], o[6], want_err); return 1;
        }
        if (o[7] != 0x80000000u) {
            fprintf(stderr, "signed zero mismatch at %u: %08x\n", i, o[7]); return 1;
        }
        if (o[9] != want_mul) {
            fprintf(stderr, "vec mul mismatch at %u: %08x want %08x\n", i, o[9], want_mul); return 1;
        }
    }
    return 0;
 }
}
'''


def _has_metal():
    if not shutil.which('xcrun'): return False
    return subprocess.run(['xcrun', '-sdk', 'macosx', 'metal', '--version'], capture_output=True).returncode == 0


class NoContraction(unittest.TestCase):
    def test_overloads_follow_helpers(self):
        out = no_contraction(HEAD + KERNEL)
        for name, expr in (('spvFAdd', 'precise::fma(float(1.0f), l, r)'),
                           ('spvFSub', 'precise::fma(float(-1.0f), r, l)'),
                           ('spvFMul', 'precise::fma(l, r, float(-0.0f))')):
            self.assertIn(f'[[clang::optnone]] T {name}(T l, T r)', out)
            self.assertIn(f'static inline __attribute__((always_inline)) float {name}(float l, float r) {{ return {expr}; }}', out)
            self.assertIn(f'float4 {name}(float4 l, float4 r)', out)
        self.assertTrue(out.endswith(KERNEL))
        self.assertEqual(no_contraction(out), out)

    def test_no_helper_changed_helper_or_two_helpers_unchanged(self):
        one_add = HEAD[:HEAD.index('\ntemplate<typename T>\n[[clang::optnone]] T spvFSub')] + '\n'
        for src in (KERNEL,
                    one_add.replace('fma(T(1), l, r)', 'l + r') + KERNEL,
                    one_add.replace('[[clang::optnone]] ', '') + KERNEL,
                    HEAD + HEAD + KERNEL):
            self.assertEqual(no_contraction(src), src)

    @unittest.skipUnless(_has_metal() and shutil.which('clang'), 'needs Xcode Metal toolchain and clang')
    def test_gpu_preserves_no_contraction_and_two_sum(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'test.metal').write_text(no_contraction(HEAD + KERNEL))
            (root / 'run.m').write_text(RUNNER)
            subprocess.run(['clang', '-fobjc-arc', '-O1', str(root / 'run.m'), '-framework', 'Metal', '-framework', 'Foundation', '-o', str(root / 'run')], check=True, capture_output=True)
            for opt in ('-O1', '-O2'):
                cmd = [opt if a == '-O1' else a for a in dmsh_chain.mac_metal()]
                subprocess.run(cmd + [str(root / 'test.metal'), '-o', str(root / 'test.air')], check=True, capture_output=True)
                subprocess.run(['xcrun', '-sdk', 'macosx', 'metallib', str(root / 'test.air'), '-o', str(root / 'test.metallib')], check=True, capture_output=True)
                r = subprocess.run([str(root / 'run'), str(root / 'test.metallib')], capture_output=True, text=True)
                if r.returncode == 2: self.skipTest('no Metal device')
                self.assertEqual(r.returncode, 0, f'{opt}: {r.stdout}{r.stderr}')

    @unittest.skipUnless(_has_metal(), 'needs Xcode Metal toolchain')
    def test_only_half_keeps_optnone_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'test.metal').write_text(no_contraction(HEAD + KERNEL))
            cmd = [a for a in dmsh_chain.mac_metal() if a != '-c'] + ['-S', '-emit-llvm']
            subprocess.run(cmd + [str(root / 'test.metal'), '-o', str(root / 'test.ll')], check=True, capture_output=True)
            ll = (root / 'test.ll').read_text()
            body = ll[ll.index('@check('):]
            body = body[:body.index('\n}\n')]
            calls = re.findall(r'call [^@]*@(\S*spvF(?:Add|Sub|Mul)\S*)\(', body)
            self.assertEqual(len(calls), 1, calls)
            self.assertIn('Dh', calls[0])   # half


if __name__ == '__main__':
    unittest.main()
