"""Vertex outputs and pixel inputs declared as wide as their pair component writes (dmsh_varying.py): the widths from the vertex SPHs, the two source
rewrites, and, with the Metal compiler, that the narrowed pair links in every vertex variant while a narrowed side does not link with a float4 one."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

TOOLS = Path(__file__).resolve().parents[1] / 'tools'
sys.path.insert(0, str(TOOLS))
import dmsh_entry
import dmsh_pull
import dmsh_side
import dmsh_varying
import pso_offline


def sph(written):
    """An SPH whose output map names {location: component mask}"""
    b = bytearray(0x80)
    for n, m in written.items(): b[0x36 + n // 2] |= m << (4 * (n % 2))
    return bytes(b)


VS = '''#include <metal_stdlib>
using namespace metal;
struct main0_out
{
    float4 gl_Position [[position]];
    float4 m_1 [[user(locn1)]];
    float4 m_2 [[user(locn2)]];
    float4 m_3 [[user(locn3)]];
    float4 m_5 [[user(locn5)]];
    float4 dm_pad7 [[user(locn7)]];
};
struct main0_in
{
    float4 m_0 [[attribute(0)]];
};
vertex main0_out main0(main0_in in [[stage_in]])
{
    main0_out out = {};
    out.dm_pad7 = float4(0.0, 0.0, 0.0, 1.0);
    out.m_1 = float4(0.0, 0.0, 0.0, 1.0);
    out.m_2 = float4(0.0, 0.0, 0.0, 1.0);
    out.m_3 = float4(0.0, 0.0, 0.0, 1.0);
    out.m_5 = float4(0.0, 0.0, 0.0, 1.0);
    out.gl_Position = in.m_0;
    out.m_1.x = in.m_0.x;
    out.m_1.y = in.m_0.y;
    if (in.m_0.w < 0.0) return out;
    out.m_2.x = in.m_0.z;
    out.m_2.y = in.m_0.y;
    out.m_2.z = in.m_0.x;
    out.m_3.x = out.m_2.z * 2.0;
    out.m_3.w = in.m_0.w;
    out.m_5.x = in.m_0.x;
    return out;
}
'''
PS = '''#include <metal_stdlib>
using namespace metal;
struct main0_out
{
    float4 m_9 [[color(0)]];
};
struct main0_in
{
    float4 m_11 [[user(locn1)]];
    float4 m_12 [[user(locn2), flat]];
    float4 m_13 [[user(locn3)]];
    float4 m_17 [[user(locn7), center_no_perspective]];
};
static main0_out dm_body_main0(main0_in in)
{
    main0_out out = {};
    float4 all = in.m_12;
    out.m_9 = float4(in.m_11.x + in.m_11.w, all.z + all.w, in.m_13.w, in.m_17.x + in.m_17.w);
    return out;
}
fragment main0_out main0(main0_in in [[stage_in]])
{
    return dm_body_main0(in);
}
'''
W = {1: 2, 2: 3, 5: 1, 7: 1}   # 3 is written to its w: four components, no entry
USED = {1, 2, 3, 7}


class Widths(unittest.TestCase):
    def test_the_highest_component_a_vertex_shader_of_the_component_writes(self):
        members = [('vs', sph({1: 0b0011, 2: 0b0001, 3: 0b1001})), ('vs', sph({2: 0b0111, 5: 0b0001})), ('ps', sph({}))]
        self.assertEqual(dmsh_varying.widths(members), {1: 2, 2: 3, 5: 1})

    def test_pixel_shaders_do_not_change_it(self):   # a pixel shader that reads its inputs by index names no component it reads
        ps = bytearray(0x80); ps[0x18:0x38] = b'\xff' * 0x20
        self.assertEqual(dmsh_varying.widths([('vs', sph({1: 0b0011})), ('ps', bytes(ps))]), {1: 2})

    def test_a_mesh_shader_keeps_its_component_as_it_is(self):
        self.assertIsNone(dmsh_varying.widths([('vs', sph({1: 1})), ('ps', sph({})), ('ms', sph({1: 1}))]))


class Build(unittest.TestCase):
    def test_every_pixel_unit_is_narrowed_last_and_recorded_as_cut(self):
        b = (TOOLS / 'dmsh_build.py').read_text()
        ps = b[b.index('def ps_libraries('):]
        ps = ps[:ps.index('\npc_of, loc = {}, {}')]
        self.assertIn('unit = late_discard(key, unit)\n        unit = dmsh_varying.pixel(unit, VARYING.get(key))', ps)
        self.assertIn('plain = late_discard(key, full)\n    plain = dmsh_varying.pixel(plain, VARYING.get(key))', ps)
        self.assertIn('return {}, plain is not full', ps)   # the stored source is then not the library's: the Metal cache must not pair them (chain_metal_cut)


class Pixel(unittest.TestCase):
    def test_inputs_at_their_widths_and_reads_of_four_components(self):
        out = dmsh_varying.pixel(PS, W)
        self.assertIn('    float2 m_11 [[user(locn1)]];', out)
        self.assertIn('    float3 m_12 [[user(locn2), flat]];', out)
        self.assertIn('    float4 m_13 [[user(locn3)]];', out)
        self.assertIn('    float m_17 [[user(locn7), center_no_perspective]];', out)
        self.assertIn('float4 all = float4(in.m_12, 1.0);', out)
        self.assertIn('float4(in.m_11, 0.0, 1.0).x + float4(in.m_11, 0.0, 1.0).w', out)
        self.assertIn('float4(in.m_17, 0.0, 0.0, 1.0).x + float4(in.m_17, 0.0, 0.0, 1.0).w', out)
        self.assertIn('in.m_13.w', out)

    def test_nothing_to_narrow_returns_the_source_itself(self):
        for w in (None, {}, {9: 2}): self.assertIs(dmsh_varying.pixel(PS, w), PS)

    def test_refuses_what_it_cannot_narrow(self):
        with self.assertRaisesRegex(ValueError, 'location 1 is a float3'): dmsh_varying.pixel(PS.replace('float4 m_11', 'float3 m_11'), W)
        with self.assertRaisesRegex(ValueError, 'another name'): dmsh_varying.pixel(PS.replace('float4 all = in.m_12;', 'float4 all = other.m_12;'), W)


class Vertex(unittest.TestCase):
    def setUp(self):
        self.full = VS   # as dmsh_build.py finish does: main0 alone, then the depth and discard entry points from the narrowed source
        single, self.out = dmsh_entry.vs_depth(dmsh_varying.vertex(VS, W, USED))
        self.out += dmsh_entry.vs_discard(single)

    def test_outputs_at_their_widths_and_none_no_partner_declares(self):
        head = self.out[:self.out.index('struct main0_in')]
        self.assertIn('    float2 m_1 [[user(locn1)]];', head)
        self.assertIn('    float3 m_2 [[user(locn2)]];', head)
        self.assertIn('    float4 m_3 [[user(locn3)]];', head)
        self.assertIn('    float dm_pad7 [[user(locn7)]];', head)
        self.assertNotIn('locn5', head)

    def test_every_entry_point_computes_in_locals_and_copies_out_at_each_return(self):
        self.assertEqual(self.out.count('float4 dm_o_m_2 = float4(0.0, 0.0, 0.0, 1.0);'), 3)   # main0, main0_z, main0_discard
        self.assertIn('dm_o_m_5.x = in.m_0.x;', self.out)
        self.assertIn('out.m_3.x = dm_o_m_2.z * 2.0;', self.out)
        back = '{ out.m_1 = dm_o_m_1.xy; out.m_2 = dm_o_m_2.xyz; out.dm_pad7 = dm_o_dm_pad7.x; '
        self.assertEqual(self.out.count(back + 'return out; }'), 2)   # main0_z
        self.assertEqual(self.out.count(back + dmsh_side.VS_DEPTH + '\n    return out; }'), 2)   # main0
        self.assertIn('if (in.m_0.w < 0.0) ' + back, self.out)
        self.assertNotIn('out.m_5', self.out)

    def test_the_three_vertex_libraries_still_come_from_one_compile(self):
        pull, _ = dmsh_pull.variant(self.out)
        dmsh_side.vs_unit(self.out[:self.out.index('\nvertex void main0_discard(')], pull)   # raises when main0 is not main0_z with the depth line

    def test_nothing_to_narrow_returns_the_source_itself(self):
        self.assertIs(dmsh_varying.vertex(self.full, {}, {1, 2, 3, 5, 7}), self.full)

    def test_refuses_a_write_its_sph_does_not_name(self):
        with self.assertRaisesRegex(ValueError, 'm_1 is written past the 2 components'):
            dmsh_varying.vertex(self.full.replace('out.m_1.y = in.m_0.y;', 'out.m_1.z = in.m_0.y;'), W, USED)
        with self.assertRaisesRegex(ValueError, 'm_2 is written past'):
            dmsh_varying.vertex(self.full.replace('out.m_2.x = in.m_0.z;', 'out.m_2 = in.m_0;'), W, USED)
        for line in ('out.m_1.y += in.m_0.y;', 'out.m_1[2] = in.m_0.y;', 'out.m_1.xyz = in.m_0.xyz;', 'out.m_1 *= 2.0;'):
            with self.assertRaisesRegex(ValueError, 'm_1 is written past'): dmsh_varying.vertex(self.full.replace('out.m_1.y = in.m_0.y;', line), W, USED)
        with self.assertRaisesRegex(ValueError, 'm_2 is passed whole'):
            dmsh_varying.vertex(self.full.replace('out.m_2.x = in.m_0.z;', 'f(out.m_2);'), W, USED)
        dmsh_varying.vertex(self.full.replace('out.m_5.x = in.m_0.x;', 'out.m_5 = in.m_0;\n    if (out.m_1.x <= out.m_1.y) out.m_1.xy = in.m_0.yx;'), W, USED)   # m_5 is dropped
        with self.assertRaisesRegex(ValueError, 'outside the entry points'):
            dmsh_varying.vertex(self.full.replace('struct main0_in', 'static void f(main0_out& o) { o.m_1.x = 0.0; }\nstruct main0_in'), W, USED)

    @unittest.skipUnless(shutil.which('xcrun'), 'needs the Metal compiler')
    def test_the_narrowed_pair_links_and_a_float4_side_does_not(self):
        if subprocess.run(['xcrun', '-sdk', 'macosx', 'metal-tt', '-version'], capture_output=True).returncode: self.skipTest('no Metal toolchain')
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        pull, meta = dmsh_pull.variant(self.out)
        self.assertIsNotNone(pull, meta)
        ps = dmsh_varying.pixel(PS, W)
        for name, text in [('v_b', self.out), ('v_bp', pull), ('f_b', ps), ('wide_b', PS)]:
            msl, air, lib = [root / (name + ext) for ext in ('.metal', '.air', '.metallib')]
            msl.write_text(text)
            r = subprocess.run(['xcrun', '-sdk', 'macosx', 'metal', '-c', '-fpreserve-invariance', '-fmodules-cache-path=' + str(root / 'modules'), msl, '-o', air], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            subprocess.run(['xcrun', '-sdk', 'macosx', 'metallib', air, '-o', lib], check=True, capture_output=True)

        def link(name, pixel):
            bases = [(v, entry, pixel, 'main0') for v in ('v_b', 'v_bp') for entry in ('main0', 'main0_z')]
            plan = pso_offline.script(root, bases)
            for base, desc in zip(bases, plan['pipeline_descriptors']['render_pipeline_descriptors']):
                if base[0] == 'v_b':
                    desc['vertex_descriptor'] = {'attributes': [{'format': 'Float4', 'offset': 0, 'buffer_index': 0}], 'layouts': [{'stride': 16, 'step_function': 'PerVertex', 'step_rate': 1}]}
            script = root / (name + '.mtl4-json'); script.write_text(json.dumps(plan))
            return subprocess.run(['xcrun', '-sdk', 'macosx', 'metal-tt', '-arch', 'applegpu_g13s', '-macos-version-min', pso_offline.os_min_default(), script, '-o', root / (name + '.mtl4a')],
                                  env=dict(os.environ, TMPDIR=str(root)), capture_output=True, text=True)
        r = link('narrow', 'f_b')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = link('mixed', 'wide_b')
        self.assertTrue(r.returncode or 'mismatching' in r.stdout + r.stderr, 'a float4 pixel input linked with a narrower vertex output')


if __name__ == '__main__': unittest.main()
