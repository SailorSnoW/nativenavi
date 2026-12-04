"""The launcher's settings (dm/games/settings.tsv through dm/games/settings.py): rows by profile, sections (the window's tabs) and groups, toggle values and the strict format;
the meta column's optional fields, and the written list against docs/launcher.schema.json, the contract front ends read."""
import importlib.util
import json
import os
import re
import struct
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location('launcher_settings', ROOT / 'dm/games/settings.py')
assert spec and spec.loader
settings = importlib.util.module_from_spec(spec)
spec.loader.exec_module(settings)

OOT = '0400486024DEC000'
PERFORMANCE_NVN = ['DM_PRESENT_SNAP', 'DM_PSO_MTL4', 'DM_PSO_PREBUILD', 'DM_NVN_ENC_THREAD', 'DM_FPS_HOLD', 'DM_METAL_HUD']


def build(gid):
    with tempfile.TemporaryDirectory() as tmp, patch.object(settings.nacp, 'languages', return_value=['en-US']):
        return {s['env']: s for s in settings.build(gid, tmp, Path(tmp) / 'control.nacp')['settings']}


def rows_with_languages(listed):   # the settings rows, by variable, of a game whose control data lists these languages
    with tempfile.TemporaryDirectory() as tmp, patch.object(settings.nacp, 'languages', return_value=listed), patch.dict(os.environ, {'DM_LANG': 'en-US'}):
        return {s['env']: s for s in settings.build(OOT, tmp, Path(tmp) / 'control.nacp')['settings']}


class LauncherSettingsTests(unittest.TestCase):
    def test_game_language_row_offers_the_games_own_or_every_language_when_unknown(self):
        self.assertNotIn('DM_LANG', rows_with_languages(['ja']))   # one language: nothing to pick
        s = rows_with_languages(['en-US', 'ja'])['DM_LANG']
        self.assertEqual((s['options'], s['note']), ([['en-US', 'American English'], ['ja', 'Japanese']], ''))
        s = rows_with_languages([])['DM_LANG']   # no control data: a dump, a NUP without a NACP
        self.assertEqual(s['options'], [list(l) for l in settings.nacp.LANGUAGES])
        self.assertEqual((s['default'], s['note']), ('en-US', settings.UNKNOWN_LANGUAGES))

    def test_upscaling_is_opt_in(self):
        s = build(OOT)['DM_PRESENT_UPSCALE']
        self.assertEqual((s['kind'], s['section'], s['default']), ('choice', 'Graphics', 'off'))
        self.assertEqual(s['options'], [['off', 'Standard'], ['metalfx', 'MetalFX']])

    def test_hdr_is_listed_only_when_main_imports_the_hdr_query(self):
        """vi-hdr: main imports nn::vi::QueryDisplayHdrStatus, as the host's dm_game_imports reads it (nvn_present.inc mtl_hdr_game_native)"""
        schema = json.loads((ROOT / 'docs/launcher.schema.json').read_text(encoding='utf-8'))
        for case, files, listed in [
                ('no modules', {}, False),
                ('main imports it', {'main.patched.bin': module(HDR_QUERY)}, True),
                ('main imports another vi call', {'main.patched.bin': module('_ZN2nn2vi11OpenDisplayEPPNS0_7DisplayEPKc')}, False),
                ('main defines it', {'main.patched.bin': module(HDR_QUERY, defined=True)}, False),
                ('only another module imports it', {'main.patched.bin': module('x'), 'subsdk0.patched.bin': module(HDR_QUERY)}, False)]:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp, patch.object(settings.nacp, 'languages', return_value=['en-US']):
                for name, data in files.items(): (Path(tmp) / name).write_bytes(data)
                out = settings.build(OOT, tmp, Path(tmp) / 'control.nacp')
                rows = {s['env']: s for s in out['settings']}
                self.assertEqual('DM_HDR' in rows, listed)
                if listed:   # the host reads 0 and 2 (nvn_present.inc hdr_mode_parse): upstream's 1, an inverse tone map, is not offered
                    s = rows['DM_HDR']
                    self.assertEqual((s['kind'], s['section'], s['default']), ('choice', 'Graphics', '0'))
                    self.assertEqual(s['options'], [['0', 'Off'], ['2', "Game's HDR"]])
                self.assertEqual(conforms(out, schema, schema), [])

    def test_launcher_and_host_ask_for_the_same_hdr_query(self):   # settings.py's vi-hdr and nvn_present.inc mtl_hdr_game_native
        self.assertTrue(HDR_QUERY.startswith(settings.VI_HDR_QUERY))
        names = set(re.findall(r"""['"](_ZN2nn2vi\d+QueryDisplayHdr\w*)['"]""", (ROOT / 'dm/gfx/nvn/nvn_present.inc').read_text(encoding='utf-8')))
        self.assertEqual(names, {settings.VI_HDR_QUERY})

    def test_rumble_strength_stops_at_the_hosts_ceiling(self):   # settings.tsv's slider and haptics_apple.m's RUMBLE_GAIN_MAX
        host = re.search(r'#define RUMBLE_GAIN_MAX (\d+(?:\.\d+)?)f', (ROOT / 'dm/host/haptics_apple.m').read_text(encoding='utf-8'))
        if host is None: self.fail('haptics_apple.m defines no RUMBLE_GAIN_MAX')
        s = build(OOT)['DM_RUMBLE_GAIN']
        self.assertEqual((s['kind'], s['min'], s['max'], s['default']), ('range', 0, float(host.group(1)), '1.0'))
        self.assertGreaterEqual(s['max'], 12)   # the gain that felt right in this game on a genuine Pro Controller

    def test_frame_buffering_follows_the_profile(self):
        s = build(OOT)['DM_PRESENT_SNAP']
        self.assertEqual((s['kind'], s['section'], s['default']), ('toggle', 'Performance', '0'))   # the profile has no present_snap
        self.assertIn('latency', s['note'])

    def test_sections_keep_the_host_defaults(self):
        oot = build(OOT)
        self.assertEqual([e for e, s in oot.items() if s['section'] == 'Performance'], PERFORMANCE_NVN)
        # nvn_archive.inc pso4_on: on; nvn_rec.h rec_on: on by default
        self.assertEqual((oot['DM_PSO_MTL4']['default'], oot['DM_PSO_PREBUILD']['default'], oot['DM_NVN_ENC_THREAD']['default'], oot['DM_METAL_HUD']['default']), ('1', '1', '1', '0'))
        self.assertEqual(list(dict.fromkeys(s['section'] for s in oot.values())), ['Graphics', 'Controls', 'General', 'Performance'])
        self.assertIn('DM_FPS_HOLD', oot)   # a frame step (fps_target), as the Frame rate row
        self.assertIn('first start', oot['DM_PSO_PREBUILD']['note'])   # it runs once in the prepare step, before the first frame

    def test_hold_frames_takes_on_and_off(self):   # the host reads DM_FPS_HOLD as on / off (hle_nvn.c), not 1 / 0
        s = build(OOT)['DM_FPS_HOLD']
        self.assertEqual((s['on'], s['off'], s['default']), ('on', 'off', 'on'))
        s = build(OOT)['DM_RUMBLE']
        self.assertEqual((s['on'], s['off']), ('1', '0'))

    def test_the_mac_front_ends_rows(self):   # the window's Display mode (front_mac.m reads 1 or 0); Switch 2 controllers (pad_switch2_apple.m)
        mac = build(OOT)
        self.assertFalse({'DM_SHOW_FPS', 'DM_TOUCH_HAPTICS', 'DM_PICTURE_FIT', 'DM_SCREEN_ASPECT'} & set(mac))   # no other front end's switches
        self.assertTrue({'DM_RUMBLE', 'DM_METAL_HUD', 'DM_FULLSCREEN', 'DM_SW2'} <= set(mac))
        s = mac['DM_FULLSCREEN']
        self.assertEqual((s['kind'], s['default'], s['options'], s['level']), ('choice', '0', [['0', 'Window'], ['1', 'Fullscreen']], 'basic'))

    def test_practice_tools_only_in_an_app_that_carries_them(self):   # the packing script's practice_tools folder, which pack_app.py's --practice puts in Resources/dm/practice
        self.assertNotIn('DM_PRACTICE', build(OOT))   # no practice/: a build with --no-practice, or a release without a patch for main
        with tempfile.TemporaryDirectory() as tmp, patch.object(settings.nacp, 'languages', return_value=['en-US']):
            tools = Path(tmp) / settings.PRACTICE_DIR; tools.mkdir()
            (tools / 'subsdk9.patched.bin').write_bytes(b'code')
            self.assertNotIn('DM_PRACTICE', [s['env'] for s in settings.build(OOT, tmp, Path(tmp) / 'control.nacp')['settings']])   # a module without its IPS
            (tools / 'E0F3CCFAF50065AE4EA01EB5AEB13B1A45DA3348.ips').write_bytes(b'PATCH')
            listed = settings.build(OOT, tmp, Path(tmp) / 'control.nacp')['settings']
        s = {r['env']: r for r in listed}['DM_PRACTICE']
        self.assertEqual((s['kind'], s['section'], s['group'], s['default'], s['on'], s['off'], s['level']), ('toggle', 'Speedrun', 'Practice', '0', '1', '0', 'basic'))   # hle_practice.c loads them on 1 only
        self.assertIn('right stick down', s['note'])   # how the menu opens (sloperinaGZ's USAGE.md)
        self.assertEqual(list(dict.fromkeys(r['section'] for r in listed)), ['Graphics', 'Controls', 'Speedrun', 'General', 'Performance'])

    def test_written_list_follows_the_schema(self):
        schema = json.loads((ROOT / 'docs/launcher.schema.json').read_text(encoding='utf-8'))
        with tempfile.TemporaryDirectory() as tmp, patch.object(settings.nacp, 'languages', return_value=['en-US']):
            self.assertEqual(conforms(settings.build(OOT, tmp, Path(tmp) / 'control.nacp'), schema, schema), [])

    def test_meta_fields_and_the_schema_version(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(settings.nacp, 'languages', return_value=['en-US', 'ja']):
            (Path(tmp) / 'main.fixups.tsv').write_text('# SPEEDRUN\t1\n')
            listed = settings.build(OOT, tmp, Path(tmp) / 'control.nacp')
        rows = {s['env']: s for s in listed['settings']}
        self.assertEqual(listed['schema'], 1)
        self.assertEqual([e for e, s in rows.items() if s.get('level') == 'basic'], ['DM_FULLSCREEN', 'DM_OPMODE', 'DM_FPS_TARGET', 'DM_PAD_DEADZONE', 'DM_RUMBLE', 'DM_SPEEDRUN', 'DM_SPEEDRUN_HIDE', 'DM_LANG', 'DM_DISCORD'])
        self.assertNotIn('DM_SPEEDRUN', build(OOT))   # an unregistered build without SPEEDRUN in main.fixups.tsv offers no dead timer
        self.assertNotIn('DM_SPEEDRUN_HIDE', build(OOT))
        self.assertEqual(rows['DM_RUMBLE_GAIN']['needs'], 'DM_RUMBLE=1')
        self.assertEqual([rows[e]['group'] for e in ('DM_RUMBLE', 'DM_RUMBLE_GAIN', 'DM_RUMBLE_MIN', 'DM_SPEEDRUN', 'DM_SPEEDRUN_HIDE')], ['Rumble'] * 3 + ['Timer'] * 2)
        self.assertEqual((rows['DM_SPEEDRUN_HIDE']['needs'], rows['DM_SPEEDRUN_HIDE']['default']), ('DM_SPEEDRUN=1', '0'))   # drawn under the timer's row, off as tested
        self.assertFalse({'level', 'needs', 'test', 'group'} & set(rows['DM_METAL_HUD']), 'a row without meta has no optional fields')

    def test_stick_dead_zone_row_carries_the_stick_test(self):   # DM_PAD_DEADZONE: the host reads it as dm_pad_deadzone() (dm_input.h); the window's stick test draws it (test=sticks)
        s = build(OOT)['DM_PAD_DEADZONE']
        self.assertEqual((s['kind'], s['section'], s['default'], s['min'], s['max'], s['step'], s['level'], s['test']),
                         ('range', 'Controls', '0', 0.0, 0.5, 0.01, 'basic', 'sticks'))
        self.assertIn('dead zone', s['note'])

    def test_meta_is_strict(self):
        self.assertEqual(settings.meta('level=basic; needs=DM_RUMBLE=1; test=sticks; group=Rumble', 1), {'level': 'basic', 'needs': 'DM_RUMBLE=1', 'test': 'sticks', 'group': 'Rumble'})
        self.assertEqual(settings.meta('', 1), {})
        for bad, why in [('colour=red', 'unknown meta key'), ('level', 'unknown meta key'), ('level=basic;level=basic', 'twice'),
                         ('level=advanced', 'does not match'), ('needs=DM_RUMBLE', 'does not match'), ('needs=rumble=1', 'does not match'),
                         ('test=axes', 'does not match'), ('group=rumble', 'does not match'), ('group=', 'does not match')]:
            with self.subTest(bad=bad), self.assertRaises(SystemExit) as e:
                settings.meta(bad, 1)
            self.assertIn(why, str(e.exception))

    def test_meta_keys_agree_with_the_docs_and_the_schema(self):
        """A key is added in settings.py's META, docs/frontends.md and docs/launcher.schema.json together"""
        schema = json.loads((ROOT / 'docs/launcher.schema.json').read_text(encoding='utf-8'))
        fields = schema['$defs']['setting']['properties']
        docs = (ROOT / 'docs/frontends.md').read_text(encoding='utf-8')
        for key in settings.META:
            with self.subTest(key=key):
                self.assertIn(key, fields)
                self.assertNotIn(key, schema['$defs']['setting']['required'], 'a meta field is optional')
                self.assertRegex(docs, rf'- `{key}` \(optional\)')
        self.assertEqual(schema['properties']['schema']['const'], settings.SCHEMA)

    def test_schema_1_takes_new_sections_but_not_new_kinds(self):
        """A section is a heading a reader draws by its name, so a new one stays schema 1; a new kind would not"""
        schema = json.loads((ROOT / 'docs/launcher.schema.json').read_text(encoding='utf-8'))
        row = {'env': 'DM_X', 'kind': 'toggle', 'section': 'Picture', 'label': 'X', 'note': '', 'default': '1', 'on': '1', 'off': '0'}
        self.assertEqual(conforms({'schema': 1, 'game': OOT, 'settings': [row]}, schema, schema), [])
        self.assertNotEqual(conforms({'schema': 1, 'game': OOT, 'settings': [{**row, 'kind': 'slider'}]}, schema, schema), [])

    def test_table_format_is_strict(self):
        good = 'DM_X\ttoggle\t-\t0\talways\tGeneral\tX\t\tgroup=Main\n'
        for bad, why in [('DM_X\ttoggle\t-\t0\talways\tGeneral\tX\t\tlevel=basic\textra\n', 'columns'),
                         ('DM_X\ttoggle\t-\t0\talways\tGeneral\tX\t\tneeds=DM_NOPE=1\n', 'no row sets'),
                         ('DM_Y\ttoggle\t-\t0\talways\tGeneral\tY\t\tneeds=DM_X=on; group=Main\n', 'never takes'),
                         ('DM_Y\ttoggle\t-\t0\talways\tGeneral\tY\t\tneeds=DM_X=1\n', 'section and group'),   # under its main row: the same card
                         ('DM_Y\ttoggle\t-\t0\talways\tControls\tY\t\tneeds=DM_X=1; group=Main\n', 'section and group'),
                         ('DM_X\ttoggle\t-\t0\talways\tX\n', 'columns'), ('DM_X\ttoggle\t-\t0\talways\tsecret\tX\n', 'section'),
                         ('DM_X\ttoggle\ton\t0\talways\tGeneral\tX\n', 'toggle values'), ('DM_X\ttoggle\t-\t2\talways\tGeneral\tX\n', 'defaults to 0 or 1')]:
            with self.subTest(why=why), tempfile.TemporaryDirectory() as tmp:
                (Path(tmp) / 'settings.tsv').write_text('# header\n' + good + bad, encoding='utf-8')
                with patch.object(settings, 'HERE', Path(tmp)), \
                        patch.object(settings.nacp, 'languages', return_value=['en-US']), self.assertRaises(SystemExit) as e:
                    settings.build(OOT, tmp, Path(tmp) / 'control.nacp')
                self.assertIn(why, str(e.exception))


HDR_QUERY = '_ZN2nn2vi21QueryDisplayHdrStatusEPbPNS0_15HdrOutputFormatEPtPKNS0_7DisplayE'


def module(symbol, defined=False):
    """A rewritten module's image as nso_syms.dynsyms reads it: the MOD0 offset at +4, MOD0 with the dynamic table's offset, DT_STRTAB and DT_SYMTAB,
    the null symbol and one symbol, undefined (an import) unless defined"""
    img = bytearray(0x200)
    struct.pack_into('<I', img, 4, 0x10)
    img[0x10:0x14] = b'MOD0'; struct.pack_into('<i', img, 0x14, 0x40 - 0x10)
    struct.pack_into('<qQqQqQ', img, 0x40, 5, 0x130, 6, 0x100, 0, 0)
    struct.pack_into('<IBBHQQ', img, 0x118, 1, 0x12, 0, 1 if defined else 0, 0, 0)
    return bytes(img[:0x131]) + symbol.encode() + b'\0'


def conforms(value, node, root, at='$'):
    """The JSON Schema keywords launcher.schema.json uses (type, required, properties, items, enum, const, pattern, $ref, allOf with
    if / then), as a list of problems: enough to hold the written lists to the contract without a jsonschema package"""
    if '$ref' in node: return conforms(value, root['$defs'][node['$ref'].rsplit('/', 1)[1]], root, at)
    problems = []
    kinds = {'object': dict, 'array': list, 'string': str, 'integer': int, 'number': (int, float)}
    if 'type' in node and not isinstance(value, kinds[node['type']]): return [f'{at}: not a {node["type"]}']
    if 'const' in node and value != node['const']: problems.append(f'{at}: not {node["const"]!r}')
    if 'enum' in node and value not in node['enum']: problems.append(f'{at}: not one of {node["enum"]}')
    if 'pattern' in node and not re.search(node['pattern'], value): problems.append(f'{at}: does not match {node["pattern"]}')
    if isinstance(value, dict):
        problems += [f'{at}: no {k}' for k in node.get('required', []) if k not in value]
        for k, v in value.items():
            if k in node.get('properties', {}): problems += conforms(v, node['properties'][k], root, f'{at}.{k}')
        for rule in node.get('allOf', []):
            if not conforms(value, rule['if'], root, at): problems += conforms(value, rule['then'], root, at)
    if isinstance(value, list) and 'items' in node:
        for i, v in enumerate(value): problems += conforms(v, node['items'], root, f'{at}[{i}]')
    return problems


if __name__ == '__main__':
    unittest.main()
