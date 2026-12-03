# dm/games/game.py's profile-key validation, on a synthetic profile: the game's upscaler shaders (the launcher's 3D upscaler) are the compute shaders its shader map found in an NDSR pack, under any name or container
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[3]
GAME = REPO / 'dm/games/game.py'
ID = '0100000000F0F000'
TSV = ('title_id\t' + ID + '\nname\tTest\nprogram_id\t' + ID + '\nmodules\tmain\nromfs_marker\tromfs.img\n'   # what a header needs beside the keys under test
       'mem_reserve\t0x100000\nmem_alias\t0x100000\nmem_stack\t0x100000\napp_pool\t0x100000\n')


def header(rows):
    """game.py header of a synthetic profile with these extra rows: (exit code, its output)"""
    with tempfile.TemporaryDirectory() as d:
        Path(d, ID).mkdir()
        (Path(d, ID) / 'game.tsv').write_text(TSV + rows)
        r = subprocess.run([sys.executable, str(GAME), 'header', ID, str(Path(d, ID) / 'game.h')],
                           env={**os.environ, 'DM_GAMES_DIR': d}, capture_output=True, text=True)
    return r.returncode, (r.stderr + r.stdout).strip()


MAP = ('# kind: evidence  Test shaders\n# column 5 records where each key first appears\npackage\tindex\tstage\tdm_ctl_sha16\tsource\n'
       'cs_other.bin\t1\tcompute\tc56db3d5a0f1b5af\t/Lib/agl/agl_resource.Nin_Ounce_NVN2.release.sarc.zs/agl_ndsr.pck#NDSR@0x124900\n'
       'cs_other.bin\t2\tcompute\t7629d857a0a93833\t/Lib/agl/agl_resource.Nin_Ounce_NVN2.debug.sarc.zs/agl_ndsr.pck#NDSR@0xeb4c0\n'
       'cs_other.bin\t3\tcompute\t7629d857a0a93833\t/Lib/agl/agl_resource.Nin_Ounce_NVN2.release.sarc.zs/agl_ndsr.pck#NDSR@0x124a00\n'   # a key twice: once
       'ps_other.bin\t4\tpixel\t0e423e497f1e3355\t/Lib/agl/agl_resource.Nin_Ounce_NVN2.release.sarc.zs/agl_ndsr.pck#NDSR@0x1247d8\n'   # the pack's draw shaders: not the upscaler
       'cs_other.bin\t5\tcompute\t0123456789abcdef\t/Lib/agl/agl_resource.Nin_Ounce_NVN2.release.sarc.zs/agl_common.sharcb#BAHS@0x40\n'
       'cs_other.bin\t6\tcompute\tfa3033d05c0a41d6\t/Lib/agl/agl_resource.Nin_Ounce_NVN2.release.sarc.zs/agl_ndsr_vr_light.pck#NDSR@0x84910\n'   # Ocarina of Time's sibling packs
       'cs_other.bin\t7\tcompute\t805f2de96bd6d78d\t/Bin/Nvn2-upper_left.ndsr#NDSR@0xc4500\n'   # the pack under another engine's name
       'cs_other.bin\t8\tcompute\tddc729bcdb4c8df9\t/data.zip/66e36a907a6b7251#NDSR@0x12da#NDSR@0xec640\n'   # nested in another container
       'cs_other.bin\t9\tcompute\tc2fc2ddd604c25e7\t/Movie/Ndve/Ndve-Nvn2-vid_seq5.dat.zs#NDSR@0x1000\n'   # the pack inside nn::ndve's movie file
       'cs_other.bin\t10\tcompute\tba079f68ae288dba\t/Movie/Ndve/Ndve-Nvn2-vid_seq5.dat.zs#NDVE@0x1423e8\n')   # that file's own movie network: not the pack's
# the upscaler that runs as a chain of dispatches: the compute shaders of agl's two variable-ratio packs; they are NDSR packs, so upscalers as well
CHAIN = ('cs_other.bin\t11\tcompute\tf8965bffbdf51d78\t/Lib/agl/agl_resource.Nin_Ounce_NVN2.release.sarc.zs/agl_ndsr_vr.pck#NDSR@0x1000\n'
         'cs_other.bin\t12\tcompute\t7c511cc23ff85d14\t/Lib/agl/agl_resource.Nin_Ounce_NVN2.release.sarc.zs/agl_ndsr_vr_light.pck#NDSR@0x2000\n'
         'ps_other.bin\t13\tpixel\t1111111111111111\t/Lib/agl/agl_resource.Nin_Ounce_NVN2.release.sarc.zs/agl_ndsr_vr.pck#NDSR@0x3000\n')


def macros(shader_map, extra=''):
    """The upscaler macros of a synthetic profile's header, with this shader map (None: none)"""
    with tempfile.TemporaryDirectory() as d:
        Path(d, ID).mkdir()
        (Path(d, ID) / 'game.tsv').write_text(TSV + extra)
        if shader_map is not None: (Path(d, ID) / 'shader_map.tsv').write_text(shader_map)
        subprocess.run([sys.executable, str(GAME), 'header', ID, str(Path(d, ID) / 'game.h')], env={**os.environ, 'DM_GAMES_DIR': d}, check=True, capture_output=True)
        return [l for l in (Path(d, ID) / 'game.h').read_text().splitlines() if 'UPSCALER' in l]


class UpscalerKeys(unittest.TestCase):
    def test_from_shader_map(self):
        sh = '#define DM_GAME_UPSCALER_SHARPNESS 1.0'
        no_chain = ['#define DM_GAME_UPSCALER_CHAIN_KEYS ""', '#define DM_GAME_UPSCALER_CHAIN_N 0']
        none = ['#define DM_GAME_UPSCALER_KEYS ""', '#define DM_GAME_UPSCALER_N 0', sh] + no_chain   # the launcher hides the setting
        self.assertEqual(macros(None), none)
        self.assertEqual(macros(MAP.split('cs_other.bin')[0]), none)
        six = ['#define DM_GAME_UPSCALER_KEYS "7629d857a0a93833,805f2de96bd6d78d,c2fc2ddd604c25e7,c56db3d5a0f1b5af,ddc729bcdb4c8df9,fa3033d05c0a41d6"', '#define DM_GAME_UPSCALER_N 6', sh]
        self.assertEqual(macros(MAP), six + ['#define DM_GAME_UPSCALER_CHAIN_KEYS "fa3033d05c0a41d6"', '#define DM_GAME_UPSCALER_CHAIN_N 1'])
        self.assertEqual(macros(MAP + CHAIN), ['#define DM_GAME_UPSCALER_KEYS "7629d857a0a93833,7c511cc23ff85d14,805f2de96bd6d78d,c2fc2ddd604c25e7,c56db3d5a0f1b5af,ddc729bcdb4c8df9,f8965bffbdf51d78,fa3033d05c0a41d6"',
                                               '#define DM_GAME_UPSCALER_N 8', sh, '#define DM_GAME_UPSCALER_CHAIN_KEYS "7c511cc23ff85d14,f8965bffbdf51d78,fa3033d05c0a41d6"', '#define DM_GAME_UPSCALER_CHAIN_N 3'])
        self.assertEqual(macros(None, 'upscaler_sharpness\t0.7\n'), ['#define DM_GAME_UPSCALER_KEYS ""', '#define DM_GAME_UPSCALER_N 0', '#define DM_GAME_UPSCALER_SHARPNESS 0.7'] + no_chain)


if __name__ == '__main__':
    unittest.main()


class BuildModules(unittest.TestCase):
    """Versions of a game with different modules (a base game with main subsdk0 sdk, an update with main subsdk0 subsdk1 sdk): each build row's own modules, in the load order
    of modules, go into the header for the host (main.c profile_modules picks the row of main's build), `game.py modules` gives the same list for a folder of rewritten modules, and a
    module a row names that modules does not list stays unloaded"""
    ROWS = ('modules\tmain subsdk0 subsdk1 sdk\n'
            'build\tv0\t1.0.0\tmain=' + 'a' * 32 + '\tsubsdk0=' + 'b' * 32 + '\tsdk=' + 'c' * 32 + '\n'
            'build\tv917504\t1.8.0\tmain=' + 'd' * 32 + '\tsubsdk1=' + 'e' * 32 + '\tsubsdk0=' + 'f' * 32 + '\tsdk=' + '1' * 32 + '\n')

    def run_game(self, rows, *args):
        with tempfile.TemporaryDirectory() as d:
            Path(d, ID).mkdir()
            (Path(d, ID) / 'game.tsv').write_text(TSV.replace('modules\tmain\n', '') + rows)
            args = [a.replace('{d}', d) for a in args]
            mods = Path(d, 'patched'); mods.mkdir()
            (mods / 'main.fixups.tsv').write_text('# PATCH_OFF\t0x1000\n# BUILD_ID\t' + 'd' * 32 + '\n')
            r = subprocess.run([sys.executable, str(GAME), *args], env={**os.environ, 'DM_GAMES_DIR': d}, capture_output=True, text=True)
            text = Path(d, 'game.h').read_text() if Path(d, 'game.h').exists() else ''
        return r, text

    def test_header_rows(self):
        r, text = self.run_game(self.ROWS, 'header', ID, '{d}/game.h')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('#define DM_GAME_MODULES {"main", "subsdk0", "subsdk1", "sdk"}', text)
        self.assertIn('#define DM_GAME_BUILD_MODULES {"' + 'a' * 32 + '", "main subsdk0 sdk"}, {"' + 'd' * 32 + '", "main subsdk0 subsdk1 sdk"}', text)

    def test_modules_of_a_rewritten_folder(self):
        r, _ = self.run_game(self.ROWS, 'modules', ID, '{d}/patched')
        self.assertEqual((r.returncode, r.stdout.strip()), (0, 'main subsdk0 subsdk1 sdk'), r.stderr)   # main's build is 1.8.0's
        r, _ = self.run_game(self.ROWS.replace('d' * 32, '2' * 32), 'modules', ID, '{d}/patched')
        self.assertEqual((r.returncode, r.stdout.strip()), (0, 'main subsdk0 subsdk1 sdk'), r.stderr)   # no row for its build: the profile's modules

    def test_modules_in_a_folder(self):
        sys.path.insert(0, str(REPO / 'dm/games'))
        import game
        with tempfile.TemporaryDirectory() as d:
            Path(d, ID).mkdir(); (Path(d, ID) / 'game.tsv').write_text(TSV.replace('modules\tmain\n', '') + self.ROWS)
            g = game.Game(Path(d, ID))
            for name in ('main', 'sdk', 'subsdk0'): Path(d, name).write_bytes(b'')
            self.assertEqual(g.modules_in(d), ['main', 'subsdk0', 'sdk'])
            self.assertEqual(g.build_modules()['a' * 32], ['main', 'subsdk0', 'sdk'])

    def test_unlisted_module_not_loaded(self):
        r, text = self.run_game(self.ROWS.replace('subsdk1=', 'subsdk2='), 'header', ID, '{d}/game.h')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('{"' + 'd' * 32 + '", "main subsdk0 sdk"}', text)


class SpeedrunTable(unittest.TestCase):   # speedrun.tsv → DM_GAME_SR_*
    NODE = 'node\t0x8\t0x1c\t0x10\t0x10\t0x8\t0x24\n'
    START = 'start\tConfirmationNewGame.module\t19\tPa_Button_00\tA\n'
    END = 'end\tGameSystemActor.event.root\t277\t0x80000\tY\tFinalBattleField_DefeatGanonStart\n'
    EVENT = 'event\t33fa6c2c23848282a77e8b88a0a93f48\t0x4e243e0\nevents\t0x68\t0xeb8\t0xeb0\t0xf18\t0x8\t0x254\ncutscene\t1\t2\n'

    def header(self, table):
        with tempfile.TemporaryDirectory() as d:
            Path(d, ID).mkdir()
            (Path(d, ID) / 'game.tsv').write_text(TSV)
            if table is not None: (Path(d, ID) / 'speedrun.tsv').write_text('# a comment\n' + table)
            r = subprocess.run([sys.executable, str(GAME), 'header', ID, str(Path(d, ID) / 'game.h')], env={**os.environ, 'DM_GAMES_DIR': d}, capture_output=True, text=True)
            return r.returncode, (r.stderr + r.stdout).strip(), Path(d, ID, 'game.h').read_text() if Path(d, ID, 'game.h').exists() else ''

    def test_rows(self):
        code, out, text = self.header(self.NODE + self.START + self.END)
        self.assertEqual(code, 0, out)
        self.assertIn('#define DM_GAME_SR_NODE 0x8, 0x1c, 0x10, 0x10, 0x8, 0x24', text)
        self.assertIn('#define DM_GAME_SR_STARTS {"ConfirmationNewGame.module", 19, "Pa_Button_00", 0}', text)
        self.assertIn('#define DM_GAME_SR_ENDS {"GameSystemActor.event.root", 277, 0x80000u, 3, 0x8b3406ccu}', text)   # Y is NpadButton bit 3; the flag's MurmurHash3
        self.assertIn('#define DM_GAME_SR_LOAD {0, 0, -1, 0, 0}', text)   # no load row: no time without loads
        self.assertIn('#define DM_GAME_SR_NEVENT_BUILDS 0', text)
        self.assertIn('#define DM_GAME_SR_CUTSCENES -1', text)   # no event rows: Hide during gameplay shows the timer through loads alone
        code, out, text = self.header(self.NODE + self.START + self.END + self.EVENT)
        self.assertEqual(code, 0, out)
        self.assertIn('#define DM_GAME_SR_EVENT_BUILDS {"33fa6c2c23848282a77e8b88a0a93f48", 0x4e243e0}', text)
        self.assertIn('#define DM_GAME_SR_NEVENT_BUILDS 1', text)
        self.assertIn('#define DM_GAME_SR_EVENT 0x68, 0xeb8, 0xeb0, 0xf18, 0x8, 0x254', text)
        self.assertIn('#define DM_GAME_SR_CUTSCENES 1, 2', text)
        code, out, text = self.header(self.NODE + self.START + self.END.replace('FinalBattleField_DefeatGanonStart', '0x8b3406cc')
                                      + 'load\tBeforeChangeBanc.module\t5\t19\tAfterChangeBanc.module\t82\n')
        self.assertEqual(code, 0, out)
        self.assertIn('#define DM_GAME_SR_ENDS {"GameSystemActor.event.root", 277, 0x80000u, 3, 0x8b3406ccu}', text)
        self.assertIn('#define DM_GAME_SR_LOAD {"BeforeChangeBanc.module", 5, 19, "AfterChangeBanc.module", 82}', text)

    def test_no_table(self):
        code, out, text = self.header(None)
        self.assertEqual(code, 0, out)
        self.assertIn('#define DM_GAME_SR_NSTARTS 0', text)
        self.assertIn('#define DM_GAME_SR_STARTS {0}', text)

    def test_refused(self):
        load = 'load\tBeforeChangeBanc.module\t5\t19\tAfterChangeBanc.module\t82\n'
        for table, why in ((self.START + self.END, 'no node row'), (self.NODE + self.START, 'both start and end'),
                           (self.NODE + load, 'both start and end'), (load, 'no node row'),
                           (self.NODE + self.NODE + self.START + self.END, 'more than one node row'),
                           (self.NODE + self.START + self.END + load + load, 'more than one load row'),
                           (self.NODE.replace('0x8', '-1', 1) + self.START + self.END, 'must not be negative'),
                           (self.NODE + self.START.replace('\t19\t', '\t70000\t') + self.END, '0 to 65535'),
                           (self.NODE + self.START.replace('\tA\n', '\tQ\n') + self.END, 'a key is one of'),
                           (self.NODE + self.START + self.END.replace('0x80000', '0'), 'nonzero 32-bit'),
                           (self.NODE + self.START + self.END.replace('FinalBattleField_DefeatGanonStart', '0x0'), 'nonzero 32-bit'),
                           (self.NODE + 'stop\tx\n', 'a row is node, start, end, load, event, events or cutscene'),
                           (self.NODE + self.START + self.END + self.EVENT.split('\n', 1)[1], 'event rows and a cutscene row'),
                           (self.NODE + self.START + self.END + self.EVENT.replace('cutscene\t1\t2\n', ''), 'event rows and a cutscene row'),
                           (self.NODE + self.START + self.END + self.EVENT.replace('events\t0x68\t0xeb8\t0xeb0\t0xf18\t0x8\t0x254\n', ''), 'need an events row'),
                           (self.NODE + self.EVENT, 'need a timer'),
                           (self.NODE + self.START + self.END + self.EVENT + self.EVENT.split('\n', 1)[0] + '\n', 'has an event row already'),
                           (self.NODE + self.START + self.END + self.EVENT.replace('33fa6c2c', '33FA6C2C'), '32 lowercase hex digits'),
                           (self.NODE + self.START + self.END + self.EVENT.replace('0x4e243e0', '0'), 'nonzero 32-bit'),
                           (self.NODE + self.START + self.END + 'events\t0x68\t0xeb8\t0xeb0\t0xf18\t0x8\t0x254\n', 'event rows and a cutscene row'),
                           (self.NODE + self.START + self.END + self.EVENT.replace('\t0x254', '\t-4'), '0 to 65535'),
                           (self.NODE + self.START + self.END + 'load\tBeforeChangeBanc.module\t5\t300\tAfterChangeBanc.module\t82\n', 'a UI type is 0 to 255'),
                           (self.NODE + self.START + self.END + 'load\tBeforeChangeBanc.module\t5\t19\tAfterChangeBanc.module\tx\n', 'an AINB file name and a node index')):
            code, out, _ = self.header(table)
            self.assertNotEqual(code, 0, table)
            self.assertIn(why, out)

    def test_ocarina_speedrun_builds(self):
        import importlib.util
        sys.path.insert(0, str(REPO / 'dm/games'))
        sys.path.insert(0, str(REPO / 'dm/tools'))
        import game
        g = game.load('0400486024DEC000')
        mains = {row['main'] for row in g.builds().values() if 'main' in row}
        self.assertEqual({b for b, _ in game.speedrun(g)['events']}, mains)
        self.assertEqual({b for b, _, _ in game.gamedata(g)['builds']}, mains)
        spec = importlib.util.spec_from_file_location('oot_patches_check', REPO / 'dm/games/0400486024DEC000/patches.py')
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertEqual({b for b, caps in mod.CAPABILITIES.items() if 'SPEEDRUN' in caps}, mains)


class SavesTable(unittest.TestCase):   # saves.tsv → DM_GAME_SAVE_*
    ROWS = ('slot\tslot_\n', 'caption\tcaption.sav\n', 'format\t0x01020304\t0x20\n', 'autosave\t0x25f03caa\n',
            'time\t0x9811a3f7\t0xdfd840d3\t0xbd46f485\t0x23f3d75e\t0x27853bf7\n')

    def header(self, table):
        with tempfile.TemporaryDirectory() as d:
            Path(d, ID).mkdir()
            (Path(d, ID) / 'game.tsv').write_text(TSV)
            if table is not None: (Path(d, ID) / 'saves.tsv').write_text('# a comment\n' + table)
            r = subprocess.run([sys.executable, str(GAME), 'header', ID, str(Path(d, ID) / 'game.h')], env={**os.environ, 'DM_GAMES_DIR': d}, capture_output=True, text=True)
            return r.returncode, (r.stderr + r.stdout).strip(), Path(d, ID, 'game.h').read_text() if Path(d, ID, 'game.h').exists() else ''

    def test_rows(self):
        code, out, text = self.header(''.join(self.ROWS))
        self.assertEqual(code, 0, out)
        for line in ('#define DM_GAME_SAVE_SLOT "slot_"', '#define DM_GAME_SAVE_CAPTION "caption.sav"', '#define DM_GAME_SAVE_MAGIC 0x01020304u',
                     '#define DM_GAME_SAVE_ENTRIES 0x20', '#define DM_GAME_SAVE_AUTOSAVE 0x25f03caau',
                     '#define DM_GAME_SAVE_TIME 0x9811a3f7u, 0xdfd840d3u, 0xbd46f485u, 0x23f3d75eu, 0x27853bf7u'):
            self.assertIn(line, text)

    def test_no_table(self):   # no practice saves: the host refuses DM_PRACTICE_SAVE with a red line
        code, out, text = self.header(None)
        self.assertEqual(code, 0, out)
        self.assertIn('#define DM_GAME_SAVE_SLOT ""', text)
        self.assertIn('#define DM_GAME_SAVE_TIME 0x00000000u, 0x00000000u, 0x00000000u, 0x00000000u, 0x00000000u', text)

    def test_refused(self):
        rows = ''.join(self.ROWS)
        for table, why in ((rows.replace(self.ROWS[3], ''), 'no autosave row'), (rows + self.ROWS[0], 'more than one slot row'),
                           (rows + self.ROWS[2], 'more than one format row'), (rows.replace('slot_', '../x'), 'is a file name'),
                           (rows.replace('\t0x20\n', '\t0x24\n'), '8-aligned'), (rows.replace('\t0x20\n', '\t0x8\n'), '8-aligned'),
                           (rows.replace('0x25f03caa', '0'), 'nonzero 32-bit'), (rows.replace('\t0x27853bf7', ''), 'a row is slot, caption, format'),
                           (rows + 'slots\tx\n', 'a row is slot, caption, format'), (rows.replace('0x01020304', 'magic'), 'must be a number')):
            code, out, _ = self.header(table)
            self.assertNotEqual(code, 0, table)
            self.assertIn(why, out)
