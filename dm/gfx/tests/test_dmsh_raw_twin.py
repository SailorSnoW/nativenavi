#!/usr/bin/env python3
"""The raw twin (GlobalToStorage.TryGetRawSlot, dmsh_rewrite.raw_twin; docs/reference/shaders.md, Raw loads of a vertex shader from slots found at its pointers):
through the offline translator (synthetic Maxwell), a vertex shader's raw loads through a pointer it reads at a storage buffer's start take a slot found at that
pointer and the value of dmsh_raw_slow(); the text pass writes main0's body twice; and on this Mac's GPU the doubled function reads what the function with one
body reads, for pointers whose loads stay in the slot's pool, leave it for the next pool, cross 4 GiB or are in no pool.
Needs DMSH_TEST_XLATE (the translator); the GPU case needs DMSH_TEST_GPU=1."""
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_dmsh_storage_offset as storage_offset   # noqa: E402
from test_dmsh_storage_offset import ldg, mov_c   # noqa: E402
from test_dmsh_maxwell_ftz import EXIT, PT, RZ, code   # noqa: E402
from test_dmsh_hull_cbe import stg   # noqa: E402

TOOLS = Path(__file__).resolve().parents[1] / 'tools'
sys.path.insert(0, str(TOOLS))
from dmsh_chain import MAC_METAL   # noqa: E402
from dmsh_rewrite import raw_noinline, raw_twin   # noqa: E402

HEADER = struct.pack('<I', 1 | 1 << 10) + bytes(0x4c)   # a vertex program's header
def ast(rs, offset): return 0xeff0 << 48 | RZ << 39 | offset << 20 | PT << 16 | RZ << 8 | rs   # AST a[offset], rs
def bra(at, to):   # BRA from instruction <at> to <to> of code(), which puts a scheduling word before each three
    def addr(k): return 8 * (k + k // 3 + 1)
    return 0xe24 << 52 | ((addr(to) - addr(at) - 8) & 0xffffff) << 20 | PT << 16 | 0xf

# c0 + 0x120 is vertex storage slot 1; its first two words hold the address the two loads go through, 16 bytes apart, into the position's x and y
POINTER = (mov_c(2, 0, 0x120), mov_c(3, 0, 0x124), ldg(4, 2), ldg(5, 2) | 4 << 20)
LOADS = (ldg(8, 4), ldg(9, 4) | 16 << 20, ast(8, 0x70), ast(9, 0x74))

# The pool table as test_dmsh_raw_last.py's, with entry 0's delta the table's own address (nvn_args.inc gmem_map). Each lane's pointer and what its two loads read
RUNNER = '''#import <Metal/Metal.h>
#include <stdio.h>
#include <string.h>
enum { POOLS = 4, WORDS = 1024, LANES = 12 };
static const uint64_t GUEST[POOLS] = {0x10000000ull, 0x10001000ull, 0x200040000ull, 0x3fffff800ull};
static const uint64_t PTR[LANES] = {0x10000000ull, 0x10000040ull, 0x10000ff0ull, 0x10000ffcull, 0x10001008ull, 0x10001ff0ull, 0x200040020ull, 0x3fffffff0ull, 0x400000000ull, 0x50000000ull, 0, 0x1fffffff8ull};
static float value(int p, uint64_t off) { return (float)((p + 1) * 4096 + (int)(off / 4)); }
static float expect(uint64_t a) { for (int p = 0; p < POOLS; p++) if (a >= GUEST[p] && a < GUEST[p] + WORDS * 4) return value(p, a - GUEST[p]); return 0; }
int main(int ac, char **av) { @autoreleasepool {
    id<MTLDevice> d = MTLCreateSystemDefaultDevice(); NSError *e = nil;
    id<MTLLibrary> l = [d newLibraryWithURL:[NSURL fileURLWithPath:@(av[1])] error:&e]; if (!l) { puts(e.description.UTF8String); return 2; }
    id<MTLComputePipelineState> ps = [d newComputePipelineStateWithFunction:[l newFunctionWithName:@"k"] error:&e]; if (!ps) { puts(e.description.UTF8String); return 2; }
    id<MTLBuffer> pool[POOLS], map = [d newBufferWithLength:8192 * 32 options:MTLResourceStorageModeShared];
    uint32_t *t = map.contents; memset(t, 0, 8192 * 32); for (int k = 1; k < 8192; k++) memset(t + k * 8, 0xff, 8);
    { uint64_t self = map.gpuAddress; memcpy(t + 4, &self, 8); }
    for (int p = 0; p < POOLS; p++) {
        pool[p] = [d newBufferWithLength:WORDS * 4 options:MTLResourceStorageModeShared]; float *w = pool[p].contents; for (int i = 0; i < WORDS; i++) w[i] = value(p, i * 4);
        uint64_t s = GUEST[p], end = s + WORDS * 4, delta = pool[p].gpuAddress - s, *ent = (uint64_t *)(t + (p + 1) * 8); ent[0] = s; ent[1] = end; ent[2] = delta;
        if ((s >> 32) == ((end - 1) >> 32)) t[(p + 1) * 8 + 7] = WORDS * 4;
    }
    uint32_t chunk = (uint32_t)(GUEST[2] >> 32) << 11 | (uint32_t)GUEST[2] >> 21; t[(chunk & 8191) * 8 + 6] = 3 | chunk << 13;
    id<MTLBuffer> ptr = [d newBufferWithLength:LANES * 8 options:MTLResourceStorageModeShared], out = [d newBufferWithLength:LANES * 8 options:MTLResourceStorageModeShared];
    memcpy(ptr.contents, PTR, sizeof PTR);
    id<MTLCommandQueue> q = [d newCommandQueue]; id<MTLCommandBuffer> c = [q commandBuffer]; id<MTLComputeCommandEncoder> ce = [c computeCommandEncoder];
    [ce setComputePipelineState:ps]; [ce setBuffer:map offset:0 atIndex:0]; [ce setBuffer:ptr offset:0 atIndex:1]; [ce setBuffer:out offset:0 atIndex:2];
    for (int p = 0; p < POOLS; p++) [ce useResource:pool[p] usage:MTLResourceUsageRead];
    [ce dispatchThreads:MTLSizeMake(LANES, 1, 1) threadsPerThreadgroup:MTLSizeMake(LANES, 1, 1)]; [ce endEncoding]; [c commit]; [c waitUntilCompleted];
    const float *got = out.contents; int bad = 0;
    for (int i = 0; i < LANES; i++) for (int k = 0; k < 2; k++) { float want = expect(PTR[i] + (uint64_t)k * 16);
        if (got[i * 2 + k] != want) { bad++; printf("pointer 0x%llx load %d: read %g, want %g\\n", PTR[i], k, got[i * 2 + k], want); } }
    printf("bad %d of %d\\n", bad, LANES * 2); return 0;
} }
'''


@unittest.skipUnless(os.environ.get('DMSH_TEST_XLATE'), 'set DMSH_TEST_XLATE to the offline translator')
class RawTwin(unittest.TestCase):
    def translate(self, *body):
        return storage_offset.StorageOffset.translate(self, dict(stage='vs'), HEADER + code(*body, EXIT))

    def test_loads_through_a_pointer_at_the_start_take_its_slot(self):
        res, msl = self.translate(*POINTER, *LOADS)
        self.assertEqual(len([n for n in res['notes'] if 'raw twin: slot 0 for the pointer at storage binding' in n]), 1, res['notes'])
        main = msl[msl.index('vertex main0_out main0'):]
        self.assertEqual(main.count('= dmsh_raw_slow()'), 2, main)   # one a load
        self.assertEqual(main.count('dmsh_raw_missed('), 1, main)
        self.assertLess(main.index('dmsh_raw_slow()'), main.index('dmsh_raw_missed('))
        self.assertRegex(msl, r'(?m)^int dmsh_raw_find\(')   # the classic lookup stays, for the second run

    def test_a_shader_that_cannot_run_twice_keeps_the_classic_loads(self):
        cases = dict(write=(*POINTER, *LOADS, stg(4, 8)),   # a store to global memory
                     loop=(*POINTER, *LOADS, bra(8, 4)))    # a back edge
        for name, body in cases.items():
            with self.subTest(name):
                res, msl = self.translate(*body)
                self.assertNotIn('dmsh_raw_slow', msl)
                self.assertNotIn('dmsh_raw_missed', msl)
                self.assertFalse([n for n in res['notes'] if 'raw twin: slot' in n], res['notes'])

    def test_the_text_pass_writes_the_body_twice(self):
        _, msl = self.translate(*POINTER, *LOADS)
        twin = raw_twin(msl)
        self.assertNotIn('= dmsh_raw_slow()', twin)
        head, redo = twin[twin.index('vertex main0_out main0'):].split('    if (dm_raw_redo)\n')
        self.assertEqual(len(re.findall(r'out\.gl_Position\.x = as_type<float>', head)), 1)
        self.assertEqual(len(re.findall(r'out\.gl_Position\.x = as_type<float>', redo)), 1)
        self.assertRegex(head, r'dm_raw_redo = dmsh_raw_missed\(_\d+\) != 0;')
        self.assertEqual(redo.count('return out;'), 1)
        self.assertEqual(raw_twin(twin), twin)

    def test_a_main_the_pass_cannot_double_keeps_one_classic_body(self):
        _, msl = self.translate(*POINTER, *LOADS)
        early = msl.replace('    out.gl_PointSize = 1.0;\n', '    out.gl_PointSize = 1.0;\n    if (out.gl_PointSize < 0.0) { return out; }\n', 1)   # a second return
        one = raw_twin(early)
        self.assertNotIn('dm_raw_redo', one)
        self.assertNotIn('= dmsh_raw_slow()', one)
        self.assertNotRegex(one, r'= dmsh_raw_missed\(')
        self.assertEqual(len(re.findall(r'int _\d+ = 1;', one)), 2, one[one.index('vertex main0_out main0'):])
        plain = msl.replace('= dmsh_raw_slow()', '= 1')
        self.assertEqual(raw_twin(plain), plain)   # nothing to do without the translator's marks

    @unittest.skipUnless(os.environ.get('DMSH_TEST_GPU') == '1' and shutil.which('xcrun') and sys.platform == 'darwin', 'set DMSH_TEST_GPU=1 on a Mac with Xcode')
    def test_both_forms_read_the_same_on_gpu(self):
        _, msl = self.translate(*POINTER, *LOADS)
        msl = raw_noinline(msl)
        table = re.search(r'dmsh_raw_missed\(_\d+\);', msl) and re.search(r', \(\*spvDescriptorSet0\.(\w+)\), _\d+', msl[msl.index('vertex main0_out main0'):]).group(1)
        source = re.search(r'\(\*spvDescriptorSet0\.(\w+)\)\._m0\[0\]', msl).group(1)
        self.assertNotEqual(table, source)
        ty = re.search(r'const device (_\d+)\* %s \[\[id' % table, msl).group(1)
        forms = dict(twin=raw_twin(msl), one=re.sub(r'    int _\d+ = dmsh_raw_missed\(_\d+\);\n', '', msl).replace('= dmsh_raw_slow()', '= 1'))
        self.assertIn('dm_raw_redo', forms['twin'])
        for name, src in forms.items():
            src = src.replace('vertex main0_out main0(constant spvDescriptorSetBuffer0& spvDescriptorSet0 [[buffer(0)]])', f'static main0_out dm_main(const device {ty}& dm_src, const device {ty}& dm_map)')
            src = src.replace(f'(*spvDescriptorSet0.{table})', 'dm_map').replace(f'(*spvDescriptorSet0.{source})', 'dm_src')
            src += (f'\nkernel void k(const device {ty}& map [[buffer(0)]], const device uint* ptr [[buffer(1)]], device float2* out [[buffer(2)]], uint id [[thread_position_in_grid]])\n'
                    f'{{\n    main0_out o = dm_main(*reinterpret_cast<const device {ty}*>(ptr + id * 2u), map);\n    out[id] = o.gl_Position.xy;\n}}\n')
            with self.subTest(name), tempfile.TemporaryDirectory() as w:
                w = Path(w)
                (w / 'k.metal').write_text(src)
                r = subprocess.run(MAC_METAL + [str(w / 'k.metal'), '-o', str(w / 'k.air')], capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr[-3000:])
                subprocess.run(['xcrun', '-sdk', 'macosx', 'metallib', str(w / 'k.air'), '-o', str(w / 'k.metallib')], check=True)
                (w / 'r.m').write_text(RUNNER)
                subprocess.run(['clang', '-fobjc-arc', '-framework', 'Metal', '-framework', 'Foundation', str(w / 'r.m'), '-o', str(w / 'r')], check=True, capture_output=True)
                out = subprocess.run([str(w / 'r'), str(w / 'k.metallib')], capture_output=True, text=True)
                self.assertIn('bad 0 of 24', out.stdout, out.stdout + out.stderr)


if __name__ == '__main__':
    unittest.main()
