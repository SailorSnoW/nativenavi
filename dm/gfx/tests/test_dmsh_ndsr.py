"""A kernel's HMMA.16816 network on simdgroup matrices (dm/gfx/tools/dmsh_ndsr.py; shaders.md, "agl's NDSR networks on simdgroup matrices").
The game's shaders are not here: a synthetic kernel computes a network of their kind (patches of blocks over a window, weight matrices in PTX fragment order, ReLU between
blocks) in the shape the translator and spirv-cross write it (straight-line declarations, the helper's 18 operands, its flags), and goes through dmsh_rewrite.hmma_msl as every
translated shader does. On the CPU: the pass reads it under two schedules of the calls (plain operands; TensorPass's chain slots, A reuse and interleaved patches) and in other
shapes (both D words read, window words at a half's address, values of the middle read after the calls), its plan of tiles computes each call's products in the call's order,
and what it cannot prove is refused, the source left as it was. With DMSH_TEST_GPU=1, on this Mac's GPU: each translated kernel against the rewritten one, bit for bit on
random weights and windows."""
from pathlib import Path
import os
import random
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

TOOLS = Path(__file__).resolve().parents[1] / 'tools'
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import dmsh_chain, dmsh_ndsr, dmsh_rewrite   # noqa: E402
from test_dmsh_hmma import HEAD, HELPER   # noqa: E402  (the helper as spirv-cross writes it, which hmma_msl rewrites)

GROUPS = 6   # threadgroups the GPU check runs
PATCHES, BLOCKS = 8, 3
BARRIER = dmsh_ndsr.BARRIER


class Synthetic:
    """A network's kernel in the translator's shape. schedule: 'plain' (every operand a word, C = 0 by the flag) or 'chained' (TensorPass's flags: a chain's first call keeps D in
    accumulator slot k, its second takes C from there; a call with the previous call's A reuses it; two patches' chains interleaved in slots 0 and 2). mutate: one change of the
    graph or of its form. both: the last calls' two D words are read. halves: odd patches' window words start at a half (two 16-bit loads joined). mid: the epilogue reads a
    ReLU word and D words of the middle. reuse: the epilogue stores into the window's array and reads it"""

    def __init__(self, schedule='plain', mutate=None, both=False, halves=False, mid=False, reuse=True, blocks=BLOCKS):
        self.n, self.lines, self.mutate = 1000, [], mutate
        self.schedule, self.both, self.halves, self.mid, self.reuse, self.blocks = schedule, both, halves, mid, reuse, blocks

    def v(self, ty, expr):
        self.n += 1; name = f'_{self.n}'; self.lines.append(f'    {ty} {name} = {expr};'); return name

    def word_of(self, ty_expr):
        f = self.v('float', ty_expr)
        return self.v('int', f'as_type<int>({f})')

    def call(self, A, B, C, fl):
        args = [self.v('int', f'as_type<int>({self.lane})'), self.v('int', f'int({self.sg}) << 8')]
        args += [self.v('int', x) for x in A] + [self.v('int', x) for x in B] + [self.v('int', x) for x in C] + [self.v('int', str(fl))] + [self.v('int', '0') for _ in range(6)]
        self.n += 1; d1 = f'_{self.n}'; self.lines.append(f'    int {d1};')
        self.n += 1; r = f'_{self.n}'
        self.lines.append(f'    int {r} = dmsh_hmma16816_f16({", ".join(args)}, {d1}, _34);')
        self.calls += 1
        return r, d1

    def load16(self, byte):   # the translator's 16-bit load from shared memory: the word shifted by the address's low bits
        idx = self.v('uint', f'uint(int(uint({byte}) >> uint(2)))')
        sh = self.v('int', f'{self.v("int", f"{byte} & 3")} << 3')
        f = self.v('float', f'as_type<float>(_29[int({idx})])')
        return self.v('int', f'int({self.v("uint", f"uint(int(uint(as_type<int>({f})) >> uint({sh})))")}) & 65535')

    def window(self, base, off, half):
        if not half:
            a = self.v('uint', f'uint(int(uint({base} + {off}) >> uint(2)))')
            return self.word_of(f'as_type<float>(_29[int({a})])')
        lo, hi = self.load16(self.v('int', f'{base} + {off + 2}')), self.load16(self.v('int', f'{base} + {off + 4}'))
        b = [self.v('int', f'int({self.v("uint", f"extract_bits(uint({w}), {8 * k}u, 8u)")}) & 255') for w in (lo, hi) for k in (0, 1)]
        w = b[0]
        for k in (1, 2, 3): w = self.v('int', f'{w} | {self.v("int", f"{b[k]} << {8 * k}")}')
        return w

    def source(self):
        L = self.lines
        L.append('    threadgroup spvUnsafeArray<uint, 1408> _29;')
        L.append('    threadgroup spvUnsafeArray<uint, 1024> _34;')
        lid = self.v('uint', 'gl_LocalInvocationID.x')
        for i in range(11):   # the prologue: the window, 1408 words, 11 a thread
            idx = self.v('uint', f'{lid} + {128 * i}u')
            val = self.v('uint', f'win_in._m0[gl_WorkGroupID.x * 1408u + {idx}]')
            L.append(f'    _29[int({idx})] = {val};')
        self.lane = self.v('uint', 'gl_SubgroupInvocationID') if self.mutate != 'lane' else lid
        self.sg = self.v('uint', f'{lid} >> 5u')
        g = self.v('uint', f'{self.lane} >> 2u'); t = self.v('uint', f'{self.lane} & 3u')
        base = self.v('int', f'(int({self.sg}) * 6 + int({g})) * 144 + int({t}) * 4')
        W = {}
        def weights(j):   # matrix j's four words of this lane, one 16-byte load
            if j not in W:
                ix = self.v('uint', f'uint((int({self.lane}) * 16 + {dmsh_ndsr.MATRIX * j}) >> 2)')
                L.append(f'    packed_uint4 _dmw{j} = *(const device packed_uint4*)&wts._m0[int({ix})];')
                W[j] = [self.word_of(f'as_type<float>(_dmw{j}.{c})') for c in 'xyzw']
            return W[j]
        for j in range(2): weights(j)   # some loads before the barrier, the rest where the core first needs them
        L.append(BARRIER)
        self.calls = 0
        S = {}
        for p in range(PATCHES):   # block 0's window words, read before the second barrier (the epilogue reuses the array after it)
            if self.mutate == 'store' and p == 4: L.append(f'    _29[int({lid})] = 0u;')
            for nb in (0, 1):
                for k in (0, 16):
                    off = 12 * p + 1152 * nb + k + (4 if self.mutate == 'window' and p == 3 and nb == 1 and k == 16 else 0)
                    S[p, nb, k] = self.window(base, off, self.halves and p & 1)
        L.append(BARRIER)
        gid = None
        X = {p: [(S[p, nb, 0], S[p, nb, 16]) for nb in (0, 1)] for p in range(PATCHES)}
        outs, mids = {}, []
        pairs = [(p, p + 1) for p in range(0, PATCHES, 2)] if self.schedule == 'chained' else [(p,) for p in range(PATCHES)]
        for ps in pairs:
            for b in range(self.blocks):
                last = b == self.blocks - 1
                if b == 1 and gid is None: gid = self.v('uint', 'gl_WorkGroupID.x * 128u + gl_LocalInvocationID.x')   # a value of the epilogue's, in the core: kept
                Gd = {}
                for p in ps:
                    for gr in (0, 1):
                        j = 4 * b + 2 * gr + (1 if self.mutate == 'weight' and p == 5 and b == 1 and gr == 1 else 0)
                        for nb in (0, 1):
                            reuse = self.schedule == 'chained' and nb == 1
                            Gd[p, gr, nb] = self.call(weights(j), X[p][nb], ('0', '0'), 8 | (1 if reuse else 0) | (16 if self.mutate == 'adirect' and p == 2 else 0))
                Y = {p: [] for p in ps}
                for nh in ((0,) if last else (0, 1)):
                    order = (1, 0) if self.mutate == 'order' and b == 2 else (0, 1)
                    if self.schedule == 'chained':   # first calls of both patches into slots 0 and 2, then the second calls from them
                        for p in ps:
                            gr = order[0]; k = 2 * ps.index(p)
                            G0, G1 = Gd[p, gr, 0], Gd[p, gr, 1]
                            self.call((G0[0], G0[1], G1[0], G1[1]), weights(4 * b + 2 * gr + 1)[2 * nh:2 * nh + 2], ('0', '0'), 8 | 4 | (k // 2) << 8)
                        for p in ps:
                            gr = order[1]; k = 2 * ps.index(p)
                            G0, G1 = Gd[p, gr, 0], Gd[p, gr, 1]
                            Y[p].append(self.call((G0[0], G0[1], G1[0], G1[1]), weights(4 * b + 2 * gr + 1)[2 * nh:2 * nh + 2], ('0', '0'), 2 | (k // 2) << 8))
                    else:
                        for p in ps:
                            c = None
                            for gr in order:
                                G0, G1 = Gd[p, gr, 0], Gd[p, gr, 1]
                                c = self.call((G0[0], G0[1], G1[0], G1[1]), weights(4 * b + 2 * gr + 1)[2 * nh:2 * nh + 2], c or ('0', '0'), 0 if c else 8)
                            Y[p].append(c)
                for p in ps:
                    if not last:
                        X[p] = [(self.relu(Y[p][0][nb], p == 2 and b == 1 and nb == 0), self.relu(Y[p][1][nb])) for nb in (0, 1)]
                        if b == 1: outs.setdefault('block1', Y[p][0][0])
                        if self.mid and b == 0 and p in (1, 6): mids += [X[p][1][0], Gd[p, 1, 0][1], Y[p][1][1]]
                    else: outs[p] = Y[p][0]
        copies = {p: self.v('int', outs[p][0]) for p in range(0, PATCHES, 2)}   # some results copied in the core, the others read straight from their call
        epi = [f'    _29[int({lid})] = uint({outs[0][0]});', BARRIER] if self.reuse else []   # the epilogue reuses the window's array, after the second barrier
        words = []
        for p in range(PATCHES):
            w = copies.get(p, outs[p][0])
            if self.mutate == 'final' and p == 6: w = outs['block1']
            words.append(w)
            if self.both: words.append(outs[p][1])
        words += mids
        self.words = len(words) + 1
        for i, w in enumerate(words): epi.append(f'    out._m0[{gid} * {self.words}u + {i}u] = uint({w});')
        epi.append(f'    out._m0[{gid} * {self.words}u + {len(words)}u] = ' + (f'_29[int(({lid} + 1u) & 127u)];' if self.reuse else '7u;'))
        params = ('device const W& wts [[buffer(0)]], device const W& win_in [[buffer(1)]], device W& out [[buffer(2)]], uint3 gl_LocalInvocationID [[thread_position_in_threadgroup]], '
                  'uint3 gl_WorkGroupID [[threadgroup_position_in_grid]], uint gl_SubgroupInvocationID [[thread_index_in_simdgroup]]')
        return (HEAD + 'struct W { uint _m0[1]; };\n' + HELPER + f'\nkernel void main0({params})\n{{\n' + '\n'.join(L + epi) + '\n}\n')

    def relu(self, d, bad=False):   # the translated ReLU of a D word's two halves, as spirv-cross writes it
        h = []
        for c in 'xy':
            v = self.v('float', f'float2(as_type<half2>(uint({d}))).{c}')
            sh = self.v('int', f'as_type<int>({v}) << 1')
            z = self.v('bool', f'{sh} == 0')
            m = self.v('float', f'precise::max({v}, {"0.5" if bad and self.mutate == "relu" else "0.0"})')
            h.append(self.v('float', f'{z} ? 0.0 : {m}'))
        u = self.v('uint', f'as_type<uint>(half2(float2({h[0]}, {h[1]})))')
        return self.v('int', f'int({u})')


def translated(**kw):
    s = Synthetic(**kw)
    return dmsh_rewrite.hmma_msl(s.source()), s.words


# every shape the pass takes: (arguments, HMMA calls, words a thread reads of them)
SHAPES = ((dict(), 176, 8), (dict(schedule='chained'), 176, 8), (dict(both=True), 176, 16), (dict(halves=True), 176, 8), (dict(mid=True, schedule='chained'), 176, 14),
          (dict(reuse=False), 176, 8), (dict(blocks=4, both=True, halves=True), 240, 16),
          (dict(mutate='weight'), 176, 8), (dict(mutate='window'), 176, 8), (dict(mutate='order'), 176, 8), (dict(mutate='final'), 176, 9), (dict(schedule='chained', mutate='order'), 176, 8))


def f16(x): return struct.unpack('<e', struct.pack('<e', x))[0]


class Recognition(unittest.TestCase):
    def test_the_shapes_are_rewritten(self):
        for kw, calls, words in SHAPES:
            with self.subTest(**kw):
                src, _ = translated(**kw)
                self.assertEqual(src.count('dmsh_hmma16816_f16(') - 1, calls)
                out, info = dmsh_ndsr.network(src, [128, 1, 1])
                self.assertEqual({k: info['network'][k] for k in ('calls', 'words')}, {'calls': calls, 'words': words}, info)
                body = out[out.index('kernel void main0'):]
                self.assertNotIn('dmsh_hmma16816_f16(', body)
                self.assertNotRegex(body, r'\b_34\b')   # the helper's scratch and matrices go with the calls
                self.assertNotIn('dm_acc', body)
                self.assertEqual(body.count('    _29[int('), 12 if kw.get('reuse', True) else 11)   # the window's fill and the epilogue's store stay
                self.assertEqual(dmsh_ndsr.network(out, [128, 1, 1]), (out, None))   # its kernel calls no HMMA any more

    def test_what_is_not_proven_is_refused(self):
        for kw, why in ((dict(mutate='relu'), 'unknown origin'), (dict(mutate='lane'), 'lane'), (dict(mutate='adirect'), 'FlagADirect'), (dict(mutate='store'), 'between the calls\' reads')):
            with self.subTest(**kw):
                src, _ = translated(**kw)
                out, info = dmsh_ndsr.network(src, [128, 1, 1])
                self.assertEqual(out, src)
                self.assertIn(why, info.get('refused', ''), info)

    def test_other_kernels(self):
        src, _ = translated()
        self.assertIn('local size', dmsh_ndsr.network(src, [64, 1, 1])[1]['refused'])
        self.assertIn('tg_spill', dmsh_ndsr.network(src, [128, 1, 1], spill=40000)[1]['refused'])
        base = re.search(r'int (_\d+) = [^;]*\* 144 \+', src).group(1)
        twice = src.replace(BARRIER, f'{BARRIER}\n    {base} = 5;', 1)   # the window's address assigned again
        self.assertIn('written more than once', dmsh_ndsr.network(twice, [128, 1, 1])[1]['refused'])
        plain = HEAD + 'kernel void main0(device uint* o [[buffer(0)]])\n{\n    o[0] = 1u;\n}\n'
        self.assertEqual(dmsh_ndsr.network(plain, [128, 1, 1]), (plain, None))

    def test_the_plan_computes_each_call(self):
        """Every tile of the plan against the calls' own arithmetic (D word i = rnd(rnd(a_i . b0^T + c_i) + a_(2+i) . b1^T), 8 products a sum), on random leaves; a tile the
        plan holds transposed is that matrix transposed, with its sums in the same order"""
        rnd = random.Random(7)
        for kw in (dict(), dict(schedule='chained', mid=True), dict(blocks=4, both=True, halves=True), dict(mutate='final')):
            with self.subTest(**kw):
                a = dmsh_ndsr.analyse(translated(**kw)[0], [128, 1, 1])
                terms = a['graph'].terms
                ops, where = dmsh_ndsr.plan(a['graph'], [t for _, t in a['taps']])
                leaf = {}
                def value(t):   # a term as the lanes hold it
                    if t in leaf: return leaf[t]
                    x = terms[t]
                    if x[0] == 'Z': m = [[0.0] * 8 for _ in range(8)]
                    elif x[0] in 'WS': m = [[f16(rnd.uniform(-1, 1)) for _ in range(8)] for _ in range(8)]
                    elif x[0] == 'R': m = [[max(v, 0.0) for v in row] for row in value(x[1])]
                    else:
                        h, i = terms[x[1]], x[2]
                        A, A2, B0, B1, C = value(h[1 + i]), value(h[3 + i]), value(h[5]), value(h[6]), value(h[7 + i])
                        m = [[f16(f16(sum(A[r][k] * B0[c][k] for k in range(8)) + C[r][c]) + sum(A2[r][k] * B1[c][k] for k in range(8))) for c in range(8)] for r in range(8)]
                    leaf[t] = m
                    return m
                got = {}
                def held(n):   # an operand of the plan: computed by it, or a leaf loaded as asked
                    if n in got: return got[n]
                    self.assertIn(terms[n[0]][0], 'ZWS', 'an operand used before the plan computes it')
                    m = value(n[0])
                    return [list(r) for r in zip(*m)] if n[1] else m
                for op in ops:
                    if op[0] == 'relu': m = [[max(v, 0.0) for v in row] for row in held(op[2])]
                    else:
                        C, L0, L1, R0, R1 = (held(n) for n in op[2:])
                        m = [[f16(f16(sum(L0[r][k] * R0[k][c] for k in range(8)) + C[r][c]) + sum(L1[r][k] * R1[k][c] for k in range(8))) for c in range(8)] for r in range(8)]
                    want = value(op[1][0])
                    self.assertEqual(m, [list(r) for r in zip(*want)] if op[1][1] else want)
                    got[op[1]] = m
                for _, t in a['taps']: self.assertIn(where[t], got)
                self.assertEqual(len(got), len(ops))   # nothing computed twice in one orientation

    def test_the_evaluator(self):   # the integer forms of spirv-cross the addresses use, per thread
        th = dmsh_ndsr.Threads({'_1': 'as_type<float>(gl_LocalInvocationID.x)', '_2': '(spvMulExtended<_9, uint>(as_type<uint>(_1), 2369637129u))._m1',
                                '_3': 'uint(int(uint(int(_2)) >> uint(4)))', '_4': 'int(_3) * (-29)', '_5': '6 & (as_type<int>(_1) * 2)', '_6': '-5 >> 1'},
                               {'_1': 'float', '_2': 'uint', '_3': 'uint', '_4': 'int', '_5': 'int', '_6': 'int'})
        x = list(range(dmsh_ndsr.THREADS))
        self.assertEqual(th.var('_3')[1], tuple(v // 29 for v in x))   # the compiler's division by 29
        self.assertEqual(th.var('_4')[1], tuple((-29 * (v // 29)) & 0xffffffff for v in x))
        self.assertEqual(th.var('_5')[1], tuple(6 & (2 * v) for v in x))
        self.assertEqual(th.var('_6')[1], (0xfffffffd,) * dmsh_ndsr.THREADS)   # arithmetic shift of an int
        with self.assertRaises(dmsh_ndsr.Refused): dmsh_ndsr.Threads({'_1': 'float(gl_LocalInvocationID.x) + 1.0'}, {'_1': 'float'}).var('_1')


RUNNER = r'''
#import <Metal/Metal.h>
#include <stdio.h>
#include <string.h>
// run <orig.metallib> <new.metallib> <weights> <window> <groups> <words a thread>: the outputs of the translated kernel and of the rewritten one, compared word for word
int main(int argc, char **argv) {
    @autoreleasepool {
        id<MTLDevice> dev = MTLCreateSystemDefaultDevice(); id<MTLCommandQueue> q = [dev newCommandQueue];
        NSData *wd = [NSData dataWithContentsOfFile:@(argv[3])], *xd = [NSData dataWithContentsOfFile:@(argv[4])]; int G = atoi(argv[5]), NW = atoi(argv[6]);
        id<MTLBuffer> wb = [dev newBufferWithBytes:wd.bytes length:wd.length options:0], xb = [dev newBufferWithBytes:xd.bytes length:xd.length options:0];
        size_t on = (size_t)G * 128 * NW * 4; id<MTLBuffer> out[2]; id<MTLComputePipelineState> ps[2];
        for (int v = 0; v < 2; v++) {
            NSError *e = nil; id<MTLLibrary> lib = [dev newLibraryWithURL:[NSURL fileURLWithPath:@(argv[1 + v])] error:&e]; if (!lib) { printf("library: %s\n", e.description.UTF8String); return 2; }
            ps[v] = [dev newComputePipelineStateWithFunction:[lib newFunctionWithName:@"main0"] error:&e]; if (!ps[v]) { printf("pipeline: %s\n", e.description.UTF8String); return 2; }
            out[v] = [dev newBufferWithLength:on options:MTLResourceStorageModeShared]; memset(out[v].contents, 0xcd, on);
        }
        id<MTLCommandBuffer> cb = [q commandBuffer]; id<MTLComputeCommandEncoder> en = [cb computeCommandEncoder];
        for (int v = 0; v < 2; v++) {
            [en setComputePipelineState:ps[v]]; [en setBuffer:wb offset:0 atIndex:0]; [en setBuffer:xb offset:0 atIndex:1]; [en setBuffer:out[v] offset:0 atIndex:2];
            [en dispatchThreadgroups:MTLSizeMake(G, 1, 1) threadsPerThreadgroup:MTLSizeMake(128, 1, 1)];
        }
        [en endEncoding]; [cb commit]; [cb waitUntilCompleted];
        if (cb.error) { printf("GPU: %s\n", cb.error.description.UTF8String); return 2; }
        const uint32_t *a = out[0].contents, *b = out[1].contents; long d = 0, unwritten = 0, zero = 0;
        for (size_t i = 0; i < on / 4; i++) { d += a[i] != b[i]; unwritten += a[i] == 0xcdcdcdcd; zero += (a[i] & 0x7fff7fff) == 0; }
        printf("words %zu different %ld unwritten %ld\nzero %ld\n", on / 4, d, unwritten, zero);
        return 0;
    }
}
'''


def halves(values): return b''.join(struct.pack('<e', v) for v in values)


@unittest.skipUnless(os.environ.get('DMSH_TEST_GPU') == '1' and shutil.which('xcrun'), 'set DMSH_TEST_GPU=1 on a Mac with Xcode (on GitHub\'s virtual Macs the pipeline does not compile)')
class OnTheGPU(unittest.TestCase):
    def test_bit_exact_with_the_translated_calls(self):
        rnd = random.Random(1937)
        weights = halves(rnd.choice((0.0, -0.0)) if rnd.random() < 0.05 else rnd.uniform(-0.25, 0.25) for _ in range(16 * 256))
        window = halves(rnd.uniform(0.0, 1.2) if rnd.random() > 0.02 else rnd.choice((0.0, -0.0, -0.5)) for _ in range(GROUPS * 1408 * 2))
        with tempfile.TemporaryDirectory(prefix='ndsr_') as d:
            d = Path(d)
            (d / 'w.bin').write_bytes(weights); (d / 'x.bin').write_bytes(window)
            (d / 'run.m').write_text(RUNNER)
            subprocess.run(['clang', '-fobjc-arc', '-O1', str(d / 'run.m'), '-framework', 'Metal', '-framework', 'Foundation', '-o', str(d / 'run')], check=True)
            for kw, _, _ in SHAPES:
                with self.subTest(**kw):
                    src, nw = translated(**kw)
                    new, info = dmsh_ndsr.network(src, [128, 1, 1])
                    self.assertIn('network', info)
                    for name, text in (('orig', src), ('new', new)):
                        (d / f'{name}.metal').write_text(text)
                        r = subprocess.run(dmsh_chain.MAC_METAL + [str(d / f'{name}.metal'), '-o', str(d / f'{name}.air')], capture_output=True, text=True)
                        self.assertEqual(r.returncode, 0, r.stderr[-3000:])
                        subprocess.run(['xcrun', '-sdk', 'macosx', 'metallib', str(d / f'{name}.air'), '-o', str(d / f'{name}.metallib')], check=True)
                    r = subprocess.run([str(d / 'run'), str(d / 'orig.metallib'), str(d / 'new.metallib'), str(d / 'w.bin'), str(d / 'x.bin'), str(GROUPS), str(nw)], capture_output=True, text=True)
                    self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                    head, zero = r.stdout.split('\n')[:2]
                    self.assertEqual(head.split(), ['words', str(GROUPS * 128 * nw), 'different', '0', 'unwritten', '0'], r.stdout)
                    self.assertLess(int(zero.split()[1]), GROUPS * 128 * nw // 4, r.stdout)   # the network's output is not mostly zeros (ReLU of everything)


if __name__ == '__main__':
    unittest.main()
