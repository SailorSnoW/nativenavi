"""The Mac app (build_app.py --platform mac-app, pack_app.py, launcher.c): bundle layout, signature, the launcher's environment and the script's options.
A stand-in host compiled here records what it was given; no game files or Xcode needed."""
import argparse
import contextlib
import errno
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import plistlib
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import uuid
from unittest import mock

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / 'scripts/build_app.py'
spec = importlib.util.spec_from_file_location('build_app', SCRIPT)
assert spec and spec.loader
nsp = importlib.util.module_from_spec(spec); spec.loader.exec_module(nsp)
spec = importlib.util.spec_from_file_location('pack_app', REPO / 'dm/mac/pack_app.py')
assert spec and spec.loader
pack_app = importlib.util.module_from_spec(spec); spec.loader.exec_module(pack_app)
TID = '01008CF01BAAC000'
TEST_ROOT = Path(os.environ.get('NATIVENAVI_TEST_ROOT', tempfile.gettempdir()))

def module_with_import(name, defined=False):
    image = bytearray(256)
    struct.pack_into('<I', image, 4, 16)
    struct.pack_into('<4si', image, 16, b'MOD0', 16)
    struct.pack_into('<qQqQqQ', image, 32, 6, 80, 5, 128, 0, 0)
    struct.pack_into('<IBBHQQ', image, 104, 1, 0x10, 0, int(defined), 0, 0)
    name = name.encode() + b'\0'
    image[129:129 + len(name)] = name
    return image


HOST_C = r'''#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>
extern char **environ;
static void term(int s) { (void)s; _exit(3); }
int main(int argc, char **argv) {
    char p[1024]; snprintf(p, sizeof p, "%s/host_run.txt", getenv("HOME")); FILE *f = fopen(p, "w");
    for (char **e = environ; *e; e++) fprintf(f, "%s\n", *e);
    for (int i = 0; i < argc; i++) fprintf(f, "argv%d=%s\n", i, argv[i]);
    char cwd[1024]; fprintf(f, "cwd=%s\n", getcwd(cwd, sizeof cwd)); fclose(f);
    printf("standin host output\n"); fflush(stdout);
    if (getenv("STANDIN_WAIT")) { signal(SIGTERM, term); for (;;) pause(); }
    if (getenv("STANDIN_EXIT")) return atoi(getenv("STANDIN_EXIT"));
    return 7;
}
'''


class Copy(unittest.TestCase):
    def test_argument_budget(self):
        # A small exec limit exercises long, multibyte paths and a large inherited environment without thousands of files.
        srcs = [Path('/shader build') / ('\u00e9' * 80) / f'{i}_b.metallib' for i in range(100)]
        dst = Path('/Game.app/Contents/Resources/msl/b-0123456789ab')
        env = {'PACK_APP_TEST': 'x' * 4096}
        for clone in (False, True):
            with self.subTest(clone=clone), mock.patch.dict(os.environ, env, clear=True), mock.patch.object(os, 'sysconf', return_value=8192), mock.patch.object(pack_app, 'run') as run:
                pack_app.copy(iter(srcs), dst, clone)
                self.assertGreater(run.call_count, 1)
                copied = []
                flags = ['/bin/cp', '-R'] + (['-c'] if clone else ['-X'])   # a clone keeps the attributes, a copy leaves them out (cp rejects -c -X)
                for call in run.call_args_list:
                    cmd = call.args[0]
                    self.assertEqual(cmd[:len(flags)], flags); self.assertEqual(cmd[-1], dst)
                    copied.extend(cmd[len(flags):-1])
                    size = sum(len(os.fsencode(p)) + 1 for p in cmd) + sum(len(os.fsencode(f'{k}={v}')) + 1 for k, v in env.items())
                    self.assertLess(size, 8192)
                self.assertEqual(copied, srcs)

    def test_no_room_for_source(self):
        with mock.patch.object(os, 'sysconf', return_value=4096), mock.patch.dict(os.environ, {'PACK_APP_TEST': 'x' * 4096}, clear=True), mock.patch.object(pack_app, 'run') as run:
            with self.assertRaisesRegex(SystemExit, 'copy arguments exceed ARG_MAX'):
                pack_app.copy([Path('/source.metallib')], Path('/out'), False)
            run.assert_not_called()

    @unittest.skipUnless(sys.platform == 'darwin', 'exercises the macOS exec limit')
    def test_long_paths(self):
        with tempfile.TemporaryDirectory(dir=TEST_ROOT) as tmp:
            src = Path(tmp) / ('a' * 200) / ('b' * 200) / ('c' * 200); src.mkdir(parents=True)
            dst = Path(tmp) / 'out'; dst.mkdir()
            files = [src / f'{i:04d}_b.metallib' for i in range(2000)]
            for p in files: p.write_bytes(p.name.encode())
            self.assertGreater(sum(len(os.fsencode(p)) + 1 for p in files), os.sysconf('SC_ARG_MAX'))
            pack_app.copy(files, dst, False)
            self.assertEqual(sorted(p.name for p in dst.iterdir()), [p.name for p in files])
            for p in files: self.assertEqual((dst / p.name).read_bytes(), p.name.encode())


@unittest.skipUnless(sys.platform == 'darwin', 'uses macOS atomic bundle replacement')
class CloneProbe(unittest.TestCase):
    """a RomFS image is one file (os.walk of a file yields nothing); a folder is probed by its first file"""
    def test_image_and_folder(self):
        TEST_ROOT.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=TEST_ROOT) as t:
            t = Path(t)
            for d in ('romfs/sub', 'empty', 'app'): (t / d).mkdir(parents=True)
            (t / 'romfs.img').write_bytes(b'DMROMFS1'); (t / 'romfs/sub/file').write_bytes(b'file')
            if not pack_app.can_clone(t / 'romfs', t / 'app'): self.skipTest(f'no APFS clones in {TEST_ROOT}')
            self.assertTrue(pack_app.can_clone(t / 'romfs.img', t / 'app'))
            self.assertFalse(pack_app.can_clone(t / 'empty', t / 'app'))
            self.assertEqual(sorted(p.name for p in (t / 'app').iterdir()), [])


@unittest.skipUnless(sys.platform == 'darwin' and shutil.which('sips') and shutil.which('iconutil'), 'needs macOS (sips, iconutil)')
class Icon(unittest.TestCase):
    """make_icns with the real sips and iconutil: an icon sips cannot convert stops the pack naming that icon and what sips said, whether sips fails (not an image), exits 0
    without writing anything (an empty file) or cannot be started"""
    def setUp(self):
        TEST_ROOT.mkdir(parents=True, exist_ok=True)
        self.tmp = Path(tempfile.mkdtemp(dir=TEST_ROOT)); self.addCleanup(shutil.rmtree, self.tmp, True)
        self.out = self.tmp / 'AppIcon.icns'

    def refused(self, icon, said):
        with self.assertRaises(SystemExit) as e: pack_app.make_icns(str(icon), self.out)
        self.assertIn(f'sips: cannot convert the icon {icon} ({said}', str(e.exception))
        self.assertIn('--icon', str(e.exception))
        self.assertFalse(self.out.exists())
        self.assertEqual([p.name for p in self.tmp.iterdir()], [icon.name])   # no iconset left behind

    def test_not_an_image(self):   # sips exits 13
        bad = self.tmp / 'icon.jpg'; bad.write_text('not an image')
        self.refused(bad, 'Error: Cannot extract image from file.')

    def test_empty(self):   # sips warns and exits 0 without an output
        empty = self.tmp / 'icon.jpg'; empty.write_bytes(b'')
        self.refused(empty, f'Warning: {empty} not a valid file - skipping')

    def test_sips_cannot_start(self):
        bad = self.tmp / 'icon.jpg'; bad.write_text('not an image')
        with mock.patch.object(pack_app.subprocess, 'run', side_effect=FileNotFoundError(errno.ENOENT, 'No such file or directory', 'sips')):
            self.refused(bad, "[Errno 2] No such file or directory: 'sips'")

    def test_empty_output_and_stdout_fallback(self):
        bad = self.tmp / 'icon.jpg'; bad.write_text('not an image')
        def empty_out(cmd, **kw):
            Path(cmd[cmd.index('--out') + 1]).write_bytes(b'')
            return subprocess.CompletedProcess(cmd, 0, stdout='Warning: wrote empty file\n', stderr='   \n')
        with mock.patch.object(pack_app.subprocess, 'run', side_effect=empty_out):
            self.refused(bad, 'Warning: wrote empty file')

    def test_image(self):
        icon = self.tmp / 'icon.jpg'
        subprocess.run(['sips', '-s', 'format', 'jpeg', '-z', '256', '256', '/System/Library/CoreServices/CoreTypes.bundle/Contents/Resources/GenericApplicationIcon.icns',
                        '--out', icon], check=True, capture_output=True)
        pack_app.make_icns(str(icon), self.out)
        self.assertEqual(self.out.read_bytes()[:4], b'icns')


def same_stat(p, data):
    st = p.stat()
    p.write_bytes(data)
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))


class PackReuse(unittest.TestCase):
    """the real pack entry point; only the compiler, icon and signing tools are faked"""
    def setUp(self):
        TEST_ROOT.mkdir(parents=True, exist_ok=True)
        self.tmp = Path(tempfile.mkdtemp(prefix='pack-reuse-', dir=TEST_ROOT)).resolve()
        self.addCleanup(shutil.rmtree, self.tmp)
        t = self.tmp
        for d in ('patched', 'romfs/empty', 'msl', 'profile', 'font', 'aoc/1', 'pso', 'bin', 'sdk', 'source', 'host', 'tools'):
            (t / d).mkdir(parents=True)
        files = {
            'dmhost': b'host', 'patched/main.patched.bin': b'code', 'patched/main.fixups.tsv': b'fixups',
            'patched/main.gates.tsv': b'gates', 'patched/main.cuts.tsv': b'cuts', 'patched/main.obs.tsv': b'obs',
            'romfs/marker': b'game', 'msl/k.metallib': b'lib', 'msl/k.json': b'{}', 'msl/inputs.tsv': b'stamp',
            'font/nintendo_ext.ttf': b'font', 'aoc/1/data': b'dlc', 'pso/gpu.mtl4a': b'archive',
            'pso/prebuilt.tsv': b'prebuilt', 'pso/rest_pairs.tsv': b'rest', 'pso/archive.tsv': b'index',
            'pso/gpu-prewarm-00.mtl4a': b'bases', 'pso/gpu-prewarm-00.keys': b'DMPSOIX1', 'pso/prewarm.tsv': b'stamp',
            'env.txt': b'DM_TEST=1', 'split.tsv': b'split', 'icon.jpg': b'jpeg', 'source/launcher.c': b'launcher',
            'host/romfs_image.h': b'validator', 'tools/romfs.py': b'reader', 'tools/nso_syms.py': b'symbols',
            'source/Launcher.swift': b'window', 'source/LauncherView.swift': b'view', 'source/LauncherSettings.swift': b'model', 'source/LauncherRow.swift': b'rows',
            'source/LauncherSticks.swift': b'sticks', 'source/LauncherMicrophone.swift': b'microphone', 'source/LauncherPractice.swift': b'practice',
        }
        for n in pack_app.TABLES: files['profile/' + n] = n.encode()
        for n, content in files.items(): (t / n).write_bytes(content)
        for tool in ('clang', 'swiftc', 'codesign', 'other-codesign'):
            (t / 'bin' / tool).write_text('fake ' + tool); (t / 'bin' / tool).chmod(0o755)
        self.args = pack_app.parse([str(t / 'Game.app'), '--host', str(t / 'dmhost'), '--patched', str(t / 'patched'),
                                   '--romfs', str(t / 'romfs'), '--msl', str(t / 'msl'), '--tables', str(t / 'profile'), '--font', str(t / 'font'),
                                   '--aoc', str(t / 'aoc'), '--pso', str(t / 'pso'), '--pso-pairs', str(t / 'split.tsv'), '--env-file', str(t / 'env.txt'),
                                   '--title-id', TID, '--name', 'Test Game', '--marker', 'marker', '--icon', str(t / 'icon.jpg')])
        self.commands = []
        self.clang_version, self.swiftc_version, self.sdk_version = 'clang fixture 1', 'swiftc fixture 1', '27.0'
        self.clang, self.swiftc, self.sdk = t / 'bin/clang', t / 'bin/swiftc', t / 'sdk'
        self.codesign = t / 'bin/codesign'
        self.failed_tool = None
        real_run, real_which = pack_app.run, shutil.which
        def fake_run(cmd):
            cmd = [str(c) for c in cmd]; self.commands.append(cmd)
            name = Path(cmd[0]).name
            if self.failed_tool == name and (name not in ('clang', 'swiftc') or '-o' in cmd): raise SystemExit('fixture ' + name + ' failed')
            if name == 'otool': return 'cmd LC_BUILD_VERSION\n minos 14.0\n'
            if name == 'xcrun':
                if '--find' in cmd: return str(self.swiftc if 'swiftc' in cmd else self.clang) + '\n'
                if '--show-sdk-path' in cmd: return str(self.sdk) + '\n'
                if '--show-sdk-version' in cmd: return self.sdk_version + '\n'
                if 'clang' in cmd: name = 'clang'
            if name in ('clang', 'swiftc'):
                if '--version' in cmd: return (self.clang_version if name == 'clang' else self.swiftc_version) + '\n'
                out = Path(cmd[cmd.index('-o') + 1]); out.write_bytes(b'fake ' + name.encode()); out.chmod(0o755); return ''
            if name in ('codesign', 'other-codesign'): return ''
            if name == 'sips': Path(cmd[cmd.index('--out') + 1]).write_bytes(b'png'); return ''
            if name == 'iconutil': Path(cmd[cmd.index('-o') + 1]).write_bytes(b'icns'); return ''
            return real_run(cmd)
        def which(name): return str(self.codesign) if name == 'codesign' else real_which(name)
        def icon_png(jpg, size, png): fake_run(['sips', '-s', 'format', 'png', '-z', size, size, jpg, '--out', png])
        for patch in (mock.patch.object(pack_app, 'run', fake_run), mock.patch.object(pack_app, 'icon_png', icon_png), mock.patch.object(pack_app, 'HERE', t / 'source'),
                      mock.patch.object(pack_app, 'can_clone', return_value=False), mock.patch.object(shutil, 'which', which)):
            patch.start(); self.addCleanup(patch.stop)
        self.clone = pack_app.can_clone

    def pack(self):
        self.commands.clear(); self.clone.reset_mock()
        with contextlib.redirect_stdout(io.StringIO()) as output: pack_app.pack(self.args)
        return output.getvalue()

    @property
    def key(self): return Path(self.args.out + '.key')

    def assert_reused(self):
        self.assertEqual(self.pack(), f'app: {Path(self.args.out).resolve()}, reused (inputs unchanged)\n')
        self.clone.assert_not_called()
        self.assertFalse(any('-o' in c or '--sign' in c or c[0] == '/bin/cp' for c in self.commands))

    def assert_repacked(self):
        self.assertNotIn('reused (inputs unchanged)', self.pack())
        self.assertTrue(any('--sign' in c for c in self.commands))
        self.assertTrue(self.key.is_file())

    def signed(self):
        return {Path(c[-1]).name for c in self.commands if '--sign' in c}

    def test_source_identity_invalidates_reuse_and_matches_metadata(self):   # the same files from another commit, or a clean, dirty or non-git checkout
        info = Path(self.args.out) / 'Contents/Info.plist'
        with mock.patch.object(pack_app, 'source_commit') as commit:
            for i, identity in enumerate(('a' * 12, 'b' * 12, 'b' * 12 + '+dirty', None)):
                with self.subTest(identity=identity):
                    commit.return_value = identity; commit.reset_mock()
                    self.assert_repacked(); commit.assert_called_once_with()
                    if i: self.assertEqual(self.signed(), {'dmhost', Path(self.args.out).name + '.partial'})
                    self.assertEqual(plistlib.loads(info.read_bytes()).get('DMCommit'), identity)
                    commit.reset_mock(); self.assert_reused(); commit.assert_called_once_with()

    def test_retargeted_input_symlink_repacks(self):
        msl = self.tmp / 'msl'
        for name in ('left.metallib', 'right.metallib'): (msl / name).write_bytes(b'same library')
        link = msl / 'linked.metallib'; link.symlink_to('left.metallib')
        self.pack(); self.assert_reused()
        link.unlink(); link.symlink_to('right.metallib')
        self.assert_repacked()
        packed = Path(self.args.out) / 'Contents/PlugIns/ShaderLibraries.bundle/Contents/Resources/msl/msl/linked.metallib'
        self.assertEqual(os.readlink(packed), 'right.metallib')
        self.assert_reused()

    def test_unchanged_reuses_before_partial_clone_compile_and_sign(self):
        self.pack()
        partial = Path(self.args.out + '.partial'); partial.mkdir(); (partial / 'leave').write_text('untouched')
        self.assert_reused()
        self.assertEqual((partial / 'leave').read_text(), 'untouched')

    def test_each_selected_file_content_invalidates_even_with_same_stat(self):
        self.pack()
        names = ['dmhost', 'patched/main.patched.bin', 'patched/main.fixups.tsv', 'patched/main.gates.tsv', 'patched/main.cuts.tsv',
                 'patched/main.obs.tsv', 'msl/k.metallib', 'msl/k.json', 'msl/inputs.tsv', 'font/nintendo_ext.ttf',
                 'pso/gpu.mtl4a', 'pso/prebuilt.tsv', 'pso/rest_pairs.tsv', 'pso/archive.tsv', 'pso/gpu-prewarm-00.mtl4a', 'pso/gpu-prewarm-00.keys', 'pso/prewarm.tsv', 'env.txt', 'icon.jpg', 'source/launcher.c',
                 'tools/nso_syms.py', 'source/Launcher.swift', 'source/LauncherView.swift', 'source/LauncherSettings.swift', 'source/LauncherRow.swift', 'source/LauncherSticks.swift',
                 'source/LauncherMicrophone.swift', 'source/LauncherPractice.swift']
        names += ['profile/' + n for n in pack_app.TABLES]
        for name in names:
            with self.subTest(name=name):
                p = self.tmp / name; st = p.stat(); data = p.read_bytes(); p.write_bytes(bytes([data[0] ^ 1]) + data[1:])
                os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns)); self.assert_repacked()

    def test_practice_tools_are_an_input(self):   # Resources/dm/practice: added, changed, a file added, taken out
        (self.tmp / 'practice').mkdir()
        for n in ('subsdk9.patched.bin', 'subsdk9.fixups.tsv', 'X.ips', 'LICENSE'): (self.tmp / 'practice' / n).write_bytes(n.encode())
        self.pack(); self.args.practice = str(self.tmp / 'practice'); self.assert_repacked(); self.assert_reused()
        self.assertEqual((Path(self.args.out) / 'Contents/Resources/dm/practice/X.ips').read_bytes(), b'X.ips')
        for name in ('subsdk9.patched.bin', 'X.ips', 'LICENSE'):
            with self.subTest(name=name):
                p = self.tmp / 'practice' / name; st = p.stat(); data = p.read_bytes(); p.write_bytes(bytes([data[0] ^ 1]) + data[1:])
                os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns)); self.assert_repacked()
        (self.tmp / 'practice/subsdk9.gates.tsv').write_bytes(b'gates'); self.assert_repacked()
        self.args.practice = None; self.assert_repacked()
        self.assertFalse((Path(self.args.out) / 'Contents/Resources/dm/practice').exists())
        (self.tmp / 'empty').mkdir(); self.args.practice = str(self.tmp / 'empty')
        with self.assertRaisesRegex(SystemExit, 'needs a rewritten module with its fixups and an IPS'): self.pack()

    def test_romfs_and_aoc_stat_trees_include_paths_modes_and_empty_directories(self):
        self.pack()
        for name in ('romfs/marker', 'aoc/1/data'):
            with self.subTest(name=name):
                p = self.tmp / name; p.write_bytes(b'changed size'); self.assert_repacked()
                p.chmod(0o600); self.assert_repacked()
                p.with_name('added').write_bytes(b'new'); self.assert_repacked()
                p.with_name('added').rename(p.with_name('renamed')); self.assert_repacked()
        (self.tmp / 'romfs/new-empty').mkdir(); self.assert_repacked()

    def test_image_is_copied_once_and_its_changes_invalidate_reuse(self):
        import romfs_image
        source = self.tmp / 'romfs'; image = self.tmp / 'RomFS.img'
        romfs_image.pack(source, image); self.args.romfs = str(image)
        self.pack(); self.assert_reused()
        game_res = Path(self.args.out) / 'Contents/PlugIns/GameData.bundle/Contents/Resources'
        self.assertEqual((game_res / 'romfs.img').read_bytes(), image.read_bytes())
        self.assertFalse((game_res / 'romfs').exists())
        self.assertFalse((Path(self.args.out) / 'Contents/Resources/romfs.img').exists())
        (source / 'marker').write_text('new bytes'); romfs_image.pack(source, image)
        self.assert_repacked()

    def test_all_metadata_sign_identity_and_selected_paths_invalidate(self):
        self.pack()
        for name, value in [('name', 'New Game'), ('version', '2.0'), ('bundle_id', 'org.test.new'), ('category', 'public.app-category.action-games'),
                            ('lang', 'ja'), ('title_id', '0100000000000000'), ('marker', 'empty'), ('msl_name', 'custom'), ('sign', 'Fixture identity')]:
            with self.subTest(option=name): setattr(self.args, name, value); self.assert_repacked()
        for name in ('host', 'patched', 'romfs', 'msl', 'tables', 'font', 'aoc', 'pso', 'env_file', 'icon', 'pso_pairs'):
            with self.subTest(path=name):
                old = Path(getattr(self.args, name)); new = old.with_name(old.name + '-other')
                if old.is_dir(): shutil.copytree(old, new)
                else: shutil.copy2(old, new)
                setattr(self.args, name, str(new)); self.assert_repacked()

    def test_compiler_sdk_and_resolved_sign_tool_invalidate(self):
        self.pack()
        self.clang_version = 'clang fixture 2'; self.assert_repacked()
        self.clang.write_text('changed compiler'); self.assert_repacked()
        self.swiftc_version = 'swiftc fixture 2'; self.assert_repacked()
        self.swiftc.write_text('changed Swift compiler'); self.assert_repacked()
        self.sdk_version = '28.0'; self.assert_repacked()
        self.sdk = self.tmp / 'other-sdk'; self.sdk.mkdir(); self.assert_repacked()
        self.codesign = self.tmp / 'bin/other-codesign'; self.assert_repacked()
        self.codesign.write_text('changed signing tool'); self.assert_repacked()

    def test_launcher_is_linked_from_its_c_and_swift_sources(self):
        self.pack()
        c = next(c for c in self.commands if Path(c[0]).name == 'clang' and '-o' in c)
        s = next(c for c in self.commands if Path(c[0]).name == 'swiftc' and '-o' in c)
        self.assertIn('-c', c); self.assertIn('-parse-as-library', s)
        self.assertEqual(s[s.index('-o') + 1], str(Path(self.args.out).resolve().with_name('Game.app.partial') / 'Contents/MacOS/nativenavi'))
        self.assertIn(c[c.index('-o') + 1], s)
        self.assertEqual([Path(x).name for x in s if x.endswith('.swift')], ['Launcher.swift', 'LauncherView.swift', 'LauncherSettings.swift', 'LauncherRow.swift', 'LauncherSticks.swift',
                                                                            'LauncherMicrophone.swift', 'LauncherPractice.swift'])
        self.assertEqual(s[s.index('-swift-version') + 1], '6')   # strict concurrency: the entry points run on launcher.c's main thread (MainActor.assumeIsolated)
        self.assertIn('GameController', s)   # the stick test reads the controller (LauncherSticks.swift)

    def test_selected_file_modes_and_file_additions_and_removals_invalidate(self):
        self.pack()
        (self.tmp / 'dmhost').chmod(0o755); self.assert_repacked()
        for name in ('patched/new.patched.bin', 'patched/new.fixups.tsv', 'msl/new.metallib', 'font/new.ttf', 'pso/new.mtl4a'):
            (self.tmp / name).write_text('new')
        self.assert_repacked()
        dm = Path(self.args.out) / 'Contents/Resources/dm'
        self.assertEqual((dm / 'new.patched.bin').read_text(), 'new')
        (self.tmp / 'profile/c1_full.tsv').unlink(); self.assert_repacked()
        self.assertFalse((dm / 'c1_full.tsv').exists())
        (self.tmp / 'patched/new.patched.bin').unlink(); (self.tmp / 'patched/new.fixups.tsv').unlink(); self.assert_repacked()

    def test_finder_detritus_is_not_an_input_and_never_reaches_the_bundle(self):
        # exFAT keeps extended attributes in "._name" files: packed as inputs they would fail codesign
        for name in ('patched/._main.patched.bin', 'msl/._k.metallib', 'font/._nintendo_ext.ttf', 'pso/._gpu.mtl4a', 'romfs/._marker'):
            (self.tmp / name).write_bytes(b'appledouble')
        (self.tmp / 'romfs/.DS_Store').write_bytes(b'finder')
        self.pack()
        out = Path(self.args.out)
        self.assertEqual(list(out.rglob('._*')), [])
        self.assertEqual(list(out.rglob('.DS_Store')), [])
        info = plistlib.loads((out / 'Contents/Info.plist').read_bytes())
        self.assertEqual(info['DMModuleFiles'], ['main.cuts.tsv', 'main.fixups.tsv', 'main.gates.tsv', 'main.obs.tsv', 'main.patched.bin'])
        self.assertEqual(sorted(p.name for p in (out / 'Contents/Resources/dm/font').iterdir()), ['nintendo_ext.ttf'])
        self.assertEqual(sorted(p.name for p in (out / 'Contents/PlugIns/PipelineArchive.bundle/Contents/Resources/pso').iterdir()), ['archive.tsv', 'gpu-prewarm-00.keys', 'gpu-prewarm-00.mtl4a', 'gpu.mtl4a', 'prebuilt.tsv', 'prewarm.tsv', 'rest_pairs.tsv'])
        self.assert_reused()

    def test_output_path_and_optional_inputs_invalidate(self):
        self.pack()
        old = Path(self.args.out); new = old.with_name('Other.app')
        shutil.copytree(old, new); shutil.copy2(self.key, Path(str(new) + '.key'))
        self.args.out = str(new); self.assert_repacked()
        for name in ('icon', 'env_file', 'aoc', 'pso', 'pso_pairs'):
            with self.subTest(option=name): setattr(self.args, name, None); self.assert_repacked()

    def test_packer_source_content_invalidates(self):
        source = self.tmp / 'source/pack_app.py'; shutil.copy2(REPO / 'dm/mac/pack_app.py', source)
        with mock.patch.object(pack_app, '__file__', str(source)):
            self.pack(); source.write_text(source.read_text() + '\n# fixture change\n'); self.assert_repacked()

    def test_output_missing_modified_mode_time_path_and_directory_invalidate(self):
        self.pack()
        launcher = Path(self.args.out) / 'Contents/MacOS/nativenavi'
        launcher.chmod(0o644); self.assert_repacked()
        launcher.unlink(); self.assert_repacked()
        launcher.write_bytes(b'broken'); self.assert_repacked()
        st = launcher.stat(); os.utime(launcher, ns=(st.st_atime_ns, st.st_mtime_ns + 1000000000)); self.assert_repacked()
        extra = Path(self.args.out) / 'Contents/extra'; extra.mkdir(); self.assert_repacked()
        empty = Path(self.args.out) / 'Contents/PlugIns/GameData.bundle/Contents/Resources/romfs/empty'
        empty.chmod(0o700); self.assert_repacked()
        empty.rename(empty.with_name('renamed')); self.assert_repacked()
        shutil.rmtree(self.args.out); self.assert_repacked()

    def test_data_bundles_reused_only_as_the_last_pack_left_them(self):
        # a pack that changes the host clones the data bundles with their signatures; one whose files changed is made again
        self.pack()
        app, plugins = Path(self.args.out), Path(self.args.out) / 'Contents/PlugIns'
        bundles = {'GameData.bundle', 'ShaderLibraries.bundle', 'PipelineArchive.bundle', 'AddOnContent.bundle'}
        self.assertEqual({p.name for p in plugins.iterdir()}, bundles)
        (self.tmp / 'dmhost').write_bytes(b'other host')
        out = self.pack()
        for label in ('game files', 'shader libraries', 'pipeline archive', 'add-on content'): self.assertIn(f'step: {label} (reused, signed)\n', out)
        self.assertEqual(self.signed(), {'dmhost', app.name + '.partial'})
        changes = (('GameData.bundle/Contents/Resources/romfs/marker', lambda p: p.write_bytes(b'gamf')),
                   ('ShaderLibraries.bundle/Contents/Resources/msl/msl/added.metallib', lambda p: p.write_bytes(b'x')),
                   ('PipelineArchive.bundle/Contents/Resources/pso/gpu.mtl4a', Path.unlink),
                   ('AddOnContent.bundle/Contents/Resources/aoc/1/data', lambda p: p.chmod(0o600)))
        for name, change in changes:
            with self.subTest(change=name):
                change(plugins / name); out = self.pack()
                self.assertEqual(len([n for n in self.signed() if n.endswith('.bundle')]), 1)
                self.assertEqual(out.count('(reused, signed)'), 3)
        self.assertEqual((plugins / 'GameData.bundle/Contents/Resources/romfs/marker').read_bytes(), b'game')
        self.assertFalse((plugins / 'ShaderLibraries.bundle/Contents/Resources/msl/msl/added.metallib').exists())
        self.assertTrue((plugins / 'PipelineArchive.bundle/Contents/Resources/pso/gpu.mtl4a').is_file())
        self.key.unlink(); self.args.name = 'Renamed'
        self.pack(); self.assertEqual(self.signed() & bundles, bundles)

    def test_a_change_time_that_moved_alone_reuses_what_has_the_packed_bytes(self):
        # macOS moves the change time of a cloned bundle's files after the pack: such a file is compared with the key's digest, so the same bytes are reused
        def moved(paths):
            for p in paths:
                before = p.stat()
                time.sleep(0.01)
                p.chmod(before.st_mode & 0o7777)
                after = p.stat()
                self.assertNotEqual(before.st_ctime_ns, after.st_ctime_ns)
                self.assertEqual((before.st_mode, before.st_size, before.st_mtime_ns), (after.st_mode, after.st_size, after.st_mtime_ns))
        self.pack()
        app = Path(self.args.out); plugins = app / 'Contents/PlugIns'
        marker = plugins / 'GameData.bundle/Contents/Resources/romfs/marker'
        archive = plugins / 'PipelineArchive.bundle/Contents/Resources/pso/gpu.mtl4a'
        files = lambda: [p for p in plugins.rglob('*') if p.is_file()]
        self.assertEqual(json.loads(self.key.read_text())['seals']['Contents/PlugIns/GameData.bundle/Contents/Resources/romfs/marker'], hashlib.sha256(b'game').hexdigest())
        moved(files()); self.assert_reused()
        self.assertEqual(json.loads(self.key.read_text())['app'], pack_app.inventory(app))
        real, read = pack_app.digest, []
        with mock.patch.object(pack_app, 'digest', lambda p: (read.append(Path(p)), real(p))[1]): self.assert_reused()
        self.assertFalse([p for p in read if app in p.parents])
        moved(files()); (self.tmp / 'dmhost').write_bytes(b'other host'); out = self.pack()
        self.assertEqual(out.count('(reused, signed)'), 4); self.assertEqual(self.signed(), {'dmhost', app.name + '.partial'})
        same_stat(marker, b'gamf'); (self.tmp / 'dmhost').write_bytes(b'third host'); out = self.pack()
        self.assertEqual(out.count('(reused, signed)'), 3); self.assertIn('GameData.bundle', self.signed())
        self.assertEqual(marker.read_bytes(), b'game')
        same_stat(archive, b'archivf'); self.assert_repacked()
        self.assertEqual(archive.read_bytes(), b'archive')
        moved([plugins / 'GameData.bundle']); self.assert_repacked()
        with mock.patch.object(pack_app, 'SEAL_READ', 2):   # a large file takes its digest from its bundle's signature
            self.args.name = 'Large'; self.pack()
            self.assertNotIn('Contents/PlugIns/GameData.bundle/Contents/Resources/romfs/marker', json.loads(self.key.read_text())['seals'])
            moved([marker]); (self.tmp / 'dmhost').write_bytes(b'fourth host'); out = self.pack()
            self.assertEqual(out.count('(reused, signed)'), 3); self.assertIn('GameData.bundle', self.signed())
        key = json.loads(self.key.read_text())
        del key['seals']
        self.key.write_text(json.dumps(key))
        moved(files()); self.assert_repacked()
        self.assertEqual(self.signed() & {'GameData.bundle', 'ShaderLibraries.bundle', 'PipelineArchive.bundle', 'AddOnContent.bundle'}, {'GameData.bundle', 'ShaderLibraries.bundle', 'PipelineArchive.bundle', 'AddOnContent.bundle'})

    def test_a_large_input_whose_change_time_alone_moved_is_read_and_taken_as_packed(self):
        # the system moves the change times of the build folder's large files too: each is read once and compared with the recorded SHA-256
        import romfs_image
        image = self.tmp / 'RomFS.img'; romfs_image.pack(self.tmp / 'romfs', image); self.args.romfs = str(image)
        lib = self.tmp / 'cache/b-0123456789ab'; lib.mkdir(parents=True)
        for n, b in (('k_b.metallib', b'library'), ('k_b.json', b'{}'), ('k_b.metal', b'source'), ('inputs.tsv', b'stamp')): (lib / n).write_bytes(b)
        self.assertTrue(pack_app.shader_lib.pack(str(lib), say=lambda m: None)); self.args.msl = str(lib); library = self.tmp / 'cache/b-0123456789ab.img'
        archive = self.tmp / 'pso/gpu.mtl4a'
        def moved(*paths):
            for p in paths:
                before = p.stat().st_ctime_ns
                time.sleep(0.01)
                p.chmod(p.stat().st_mode & 0o7777)
                self.assertNotEqual(p.stat().st_ctime_ns, before)
        def reads():
            real, read = pack_app.digest, []
            with mock.patch.object(pack_app, 'digest', lambda p: (read.append(Path(p)), real(p))[1]): self.assert_reused()
            return {p for p in read if p in (image, library, archive)}
        self.pack()
        sources = json.loads(self.key.read_text())['sources']
        self.assertEqual({k: v['sha256'] for k, v in sources.items() if Path(k) in (image, library, archive)}, {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in (image, library, archive)})
        self.assertEqual(reads(), set())
        for p in (image, library, archive):
            with self.subTest(input=p.name):
                moved(p); self.assertEqual(reads(), {p}); self.assertEqual(reads(), set())
        moved(image, library, archive); (self.tmp / 'dmhost').write_bytes(b'other host'); out = self.pack()
        self.assertEqual(out.count('(reused, signed)'), 4); self.assertEqual(self.signed(), {'dmhost', Path(self.args.out).name + '.partial'})
        self.assertEqual(reads(), set())
        same_stat(archive, b'archivf')
        out = self.pack(); self.assertEqual(out.count('(reused, signed)'), 3); self.assertIn('PipelineArchive.bundle', self.signed())
        self.assertEqual((Path(self.args.out) / 'Contents/PlugIns/PipelineArchive.bundle/Contents/Resources/pso/gpu.mtl4a').read_bytes(), b'archivf')
        key = json.loads(self.key.read_text())
        del key['sources']
        self.key.write_text(json.dumps(key))
        out = self.pack(); self.assertEqual(out.count('(reused, signed)'), 2)
        self.assertEqual(self.signed() & {'GameData.bundle', 'ShaderLibraries.bundle', 'PipelineArchive.bundle'}, {'GameData.bundle', 'ShaderLibraries.bundle'})

    def test_microphone_metadata_matches_the_supported_import(self):
        module = self.tmp / 'patched/main.patched.bin'
        cases = (
            ('_ZN2nn5audio12ListAudioInsEPNS0_11AudioInInfoEi', False, False),
            (pack_app.nso_syms._INPUT_STREAM_OPEN, True, False),
            (pack_app.nso_syms._INPUT_STREAM_OPEN, False, True),
        )
        for name, defined, supported in cases:
            with self.subTest(name=name, defined=defined):
                module.write_bytes(module_with_import(name, defined))
                self.pack()
                info = plistlib.loads((Path(self.args.out) / 'Contents/Info.plist').read_bytes())
                self.assertEqual('NSMicrophoneUsageDescription' in info, supported)

    def test_a_pack_that_stops_leaves_the_bundles_of_the_app_in_place_reusable(self):
        # a pack stopped while signing leaves the old app, its record set aside for the bundles alone
        self.pack(); app = Path(self.args.out); aside = Path(self.args.out + '.key.replaced')
        host = (app / 'Contents/MacOS/dmhost').read_bytes()
        (self.tmp / 'dmhost').write_bytes(b'other host'); self.failed_tool = 'codesign'
        with self.assertRaisesRegex(SystemExit, 'fixture codesign failed'): self.pack()
        self.assertFalse(self.key.exists()); self.assertTrue(aside.is_file())
        self.assertEqual((app / 'Contents/MacOS/dmhost').read_bytes(), host)
        with self.assertRaisesRegex(SystemExit, 'fixture codesign failed'): self.pack()
        self.assertFalse(self.key.exists()); self.assertTrue(aside.is_file())
        (self.tmp / 'dmhost').write_bytes(b'host'); self.failed_tool = None
        out = self.pack()
        self.assertNotIn('reused (inputs unchanged)', out); self.assertEqual(out.count('(reused, signed)'), 4)
        self.assertEqual(self.signed(), {'dmhost', app.name + '.partial'})
        self.assertTrue(self.key.is_file()); self.assertFalse(aside.exists())
        self.assert_reused()
        self.failed_tool = 'codesign'; self.args.name = 'Renamed'
        with self.assertRaises(SystemExit): self.pack()
        (app / 'Contents/PlugIns/GameData.bundle/Contents/Resources/romfs/marker').write_bytes(b'gamf'); self.failed_tool = None
        out = self.pack(); self.assertEqual(out.count('(reused, signed)'), 3); self.assertIn('GameData.bundle', self.signed())

    def test_large_files_are_not_read_for_the_keys(self):
        # the shader libraries and the pipeline archive are keyed by stat: a host-only change reads none of the game's data
        self.pack(); (self.tmp / 'dmhost').write_bytes(b'other host')
        real, read = pack_app.digest, []
        with mock.patch.object(pack_app, 'digest', lambda p: (read.append(Path(p)), real(p))[1]): self.pack()
        self.assertIn(self.tmp / 'dmhost', read)
        self.assertFalse([p for p in read if p.parent in (self.tmp / 'msl', self.tmp / 'pso')])

    def test_unpacked_files_and_unselected_split_pairs_do_not_invalidate(self):
        self.pack()
        for name in ('msl/k.metal', 'msl/_b_build.json', 'msl/analysis/report.txt', 'patched/main.sites.tsv', 'profile/game.tsv',
                     'font/readme.txt', 'pso/analysis.txt', 'split.tsv'):
            p = self.tmp / name; p.parent.mkdir(exist_ok=True); p.write_text('not packed'); self.assert_reused()
        (self.tmp / 'split.tsv').unlink(); self.assert_reused()

    def test_split_pairs_fallback_is_selected_only_without_profile_pairs(self):
        (self.tmp / 'profile/pso_pairs.tsv').unlink(); self.pack()
        target = Path(self.args.out) / 'Contents/Resources/dm/pso_pairs.tsv'
        self.assertEqual(target.read_bytes(), b'split')
        (self.tmp / 'split.tsv').write_bytes(b'new split'); self.assert_repacked()
        self.assertEqual(target.read_bytes(), b'new split')

    def test_missing_selected_inputs_fail_before_reuse_or_partial_creation(self):
        self.pack()
        for name in ('dmhost', 'patched/main.fixups.tsv', 'msl/k.metallib', 'romfs/marker', 'pso/prebuilt.tsv', 'env.txt', 'icon.jpg',
                     'font', 'aoc', 'profile', 'bin/clang', 'bin/swiftc', 'sdk', 'bin/codesign', 'source/launcher.c', 'source/Launcher.swift', 'source/LauncherView.swift', 'source/LauncherRow.swift',
                     'source/LauncherSticks.swift', 'source/LauncherMicrophone.swift', 'source/LauncherPractice.swift'):
            with self.subTest(name=name):
                p = self.tmp / name; hidden = p.with_name(p.name + '.hidden'); p.rename(hidden)
                try:
                    with self.assertRaises((SystemExit, OSError)): self.pack()
                    self.assertFalse(self.key.exists())
                    self.assertFalse(Path(self.args.out + '.partial').exists())
                finally: hidden.rename(p)
                self.pack()

    def test_failed_repack_drops_key_and_keeps_old_app(self):
        self.pack()
        before = (Path(self.args.out) / 'Contents/Info.plist').read_bytes()
        for tool in ('clang', 'swiftc', 'codesign'):
            with self.subTest(tool=tool):
                self.args.name += ' changed'; self.failed_tool = tool
                with self.assertRaisesRegex(SystemExit, 'fixture'): self.pack()
                self.assertFalse(self.key.exists())
                self.assertEqual((Path(self.args.out) / 'Contents/Info.plist').read_bytes(), before)
                self.failed_tool = None
        self.assert_repacked()

    def test_failed_icon_stops_before_build_and_copies(self):
        self.failed_tool = 'sips'
        with self.assertRaisesRegex(SystemExit, 'fixture sips failed'): self.pack()
        self.assertFalse(any('-o' in c or '--sign' in c or c[0] == '/bin/cp' for c in self.commands))

    def test_failed_atomic_replacement_drops_key_and_keeps_old_app(self):
        self.pack(); before = (Path(self.args.out) / 'Contents/Info.plist').read_bytes()
        self.args.name = 'changed'
        library = types.SimpleNamespace(renamex_np=mock.Mock(return_value=-1))
        with mock.patch.object(pack_app.ctypes, 'CDLL', return_value=library), mock.patch.object(pack_app.ctypes, 'get_errno', return_value=5):
            with self.assertRaises(OSError): self.pack()
        self.assertFalse(self.key.exists())
        self.assertEqual((Path(self.args.out) / 'Contents/Info.plist').read_bytes(), before)
        self.assert_repacked()

    def test_volume_without_atomic_swap_replaces_by_moves(self):   # Mac OS Extended (Journaled): renamex_np fails with [Errno 45] on the second build into the same folder
        self.pack(); before = (Path(self.args.out) / 'Contents/Info.plist').read_bytes()
        self.args.name = 'changed'
        library = types.SimpleNamespace(renamex_np=mock.Mock(return_value=-1))
        with mock.patch.object(pack_app.ctypes, 'CDLL', return_value=library), mock.patch.object(pack_app.ctypes, 'get_errno', return_value=errno.ENOTSUP):
            self.pack()
        library.renamex_np.assert_called()
        self.assertNotEqual((Path(self.args.out) / 'Contents/Info.plist').read_bytes(), before)
        self.assertTrue(self.key.exists())
        self.assertFalse(Path(self.args.out + '.old').exists())
        self.assertIn('reused (inputs unchanged)', self.pack())

    def test_fallback_restores_the_old_app_when_a_move_fails(self):
        out, tmp = self.tmp / 'Game.app', self.tmp / 'Game.app.partial'
        for n, tree in ((out, 'old'), (tmp, 'new')): (n / 'Contents').mkdir(parents=True); (n / 'Contents/id').write_text(tree)
        real = Path.rename
        for failing in (tmp, Path(f'{out}.old')):
            with self.subTest(failing=failing.name):
                def rename(path, target, failing=failing):
                    if path == failing and (failing == tmp or target == tmp): raise OSError(errno.EIO, 'fixture')
                    return real(path, target)
                with mock.patch.object(Path, 'rename', rename), self.assertRaises(OSError): pack_app.swap_by_moves(tmp, out)
                self.assertEqual((out / 'Contents/id').read_text(), 'old')
                self.assertEqual((tmp / 'Contents/id').read_text(), 'new')
        pack_app.swap_by_moves(tmp, out)
        self.assertEqual((out / 'Contents/id').read_text(), 'new')
        self.assertEqual((tmp / 'Contents/id').read_text(), 'old')

    def test_fallback_clears_an_old_app_a_killed_build_left_aside(self):
        out, tmp, aside = self.tmp / 'Game.app', self.tmp / 'Game.app.partial', self.tmp / 'Game.app.old'
        for n, tree in ((out, 'old'), (tmp, 'new'), (aside, 'killed')): (n / 'Contents').mkdir(parents=True); (n / 'Contents/id').write_text(tree)
        pack_app.swap_by_moves(tmp, out)
        self.assertEqual((out / 'Contents/id').read_text(), 'new')
        self.assertEqual((tmp / 'Contents/id').read_text(), 'old')
        self.assertFalse(aside.exists())

    def test_failed_key_write_rolls_back_app_and_drops_key(self):
        self.pack(); before = (Path(self.args.out) / 'Contents/Info.plist').read_bytes()
        self.args.name = 'changed'
        real_replace = Path.replace
        def fail_key(path, target):
            if str(target).endswith('.app.key'): raise OSError('fixture key write failed')
            return real_replace(path, target)
        with mock.patch.object(Path, 'replace', fail_key):
            with self.assertRaisesRegex(OSError, 'fixture key write'): self.pack()
        self.assertFalse(self.key.exists())
        self.assertFalse(Path(str(self.key) + '.partial').exists())
        self.assertEqual((Path(self.args.out) / 'Contents/Info.plist').read_bytes(), before)
        self.assert_repacked()


class Sign(unittest.TestCase):
    def setUp(self):
        self.app = Path(tempfile.mkdtemp(dir=TEST_ROOT)).resolve() / 'Game.app'; self.addCleanup(shutil.rmtree, self.app.parent)
        (self.app / 'Contents/MacOS').mkdir(parents=True)
        self.bundles = [self.app / 'Contents/PlugIns' / f'{n}.bundle' for n in ('GameData', 'ShaderLibraries')]
        for b in self.bundles: b.mkdir(parents=True)

    def test_new_bundles_are_signed_at_once_and_one_codesign_refuses_again_alone(self):
        # codesign reads a bundle on one core: the new data bundles' runs overlap; one refused for a copied file's Finder information is signed again after the others
        calls, lock, together = [], threading.Lock(), threading.Barrier(2, timeout=20)
        def run(cmd):
            target = Path(str(cmd[-1])).name
            if str(cmd[0]) != 'codesign': return ''
            with lock: calls.append(target); n = calls.count(target)
            if target.endswith('.bundle') and n == 1:
                together.wait()   # times out unless both runs are under way
                if target == 'ShaderLibraries.bundle': raise SystemExit('codesign failed (1): resource fork, Finder information, or similar detritus not allowed')
            return ''
        with mock.patch.object(pack_app, 'run', run), mock.patch.object(pack_app.subprocess, 'run') as cleared:
            pack_app.sign(self.app, '-', 'codesign', self.bundles)
        self.assertEqual(sorted(calls[:2]), ['GameData.bundle', 'ShaderLibraries.bundle'])
        self.assertEqual(calls[2:], ['ShaderLibraries.bundle', 'dmhost', 'Game.app'])
        self.assertEqual([c.args[0][:2] for c in cleared.call_args_list], [['xattr', '-cr']])

    def test_another_failure_stops_the_pack(self):
        def run(cmd):
            if Path(str(cmd[-1])).name == 'GameData.bundle': raise SystemExit('codesign failed (1): no identity found')
            return ''
        with mock.patch.object(pack_app, 'run', run), self.assertRaisesRegex(SystemExit, 'no identity found'): pack_app.sign(self.app, 'X', 'codesign', self.bundles)

    def test_no_new_bundle(self):   # a pack that reused them all: the host, then the app
        calls = []
        with mock.patch.object(pack_app, 'run', lambda cmd: calls.append(Path(str(cmd[-1])).name) or ''): pack_app.sign(self.app, '-', 'codesign')
        self.assertEqual(calls, ['dmhost', 'Game.app'])


@unittest.skipUnless(sys.platform == 'darwin' and shutil.which('codesign'), 'needs macOS (clang, codesign, sips, iconutil)')
class App(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(dir=TEST_ROOT)).resolve()
        t = cls.tmp
        (t / 'host.c').write_text(HOST_C)
        subprocess.run(['xcrun', 'clang', '-arch', 'arm64', '-o', t / 'dmhost', t / 'host.c'], check=True)
        for d in ('patched', 'romfs/region_common/audio', 'cache/b-0123456789ab', 'profile', 'font', 'aoc/1', 'bin', 'home'): (t / d).mkdir(parents=True)
        for n, b in (('main.patched.bin', b'code'), ('main.fixups.tsv', b'f'), ('main.gates.tsv', b'g'), ('main.cuts.tsv', b'c'), ('main.obs.tsv', b'o'), ('main.changed.tsv', b'w'), ('main.sites.tsv', b's'), ('build_src.sha256', b'h')):
            (t / 'patched' / n).write_bytes(b)
        (t / 'romfs/region_common/audio/edward.bfsar').write_bytes(b'snd')
        (t / 'practice').mkdir()
        for n in ('subsdk9.patched.bin', 'subsdk9.fixups.tsv', 'subsdk9.gates.tsv', 'subsdk9.cuts.tsv', 'subsdk9.obs.tsv', 'subsdk9.changed.tsv', 'subsdk9.sites.tsv', 'build_src.sha256',
                  'E0F3CCFAF50065AE4EA01EB5AEB13B1A45DA3348.ips', 'LICENSE'):
            (t / 'practice' / n).write_bytes(n.encode())
        (t / 'cache/b-0123456789ab/k_b.metallib').write_bytes(b'lib'); (t / 'cache/b-0123456789ab/inputs.tsv').write_text('# stamp\n')
        (t / 'cache/b-0123456789ab/k_b.json').write_text('{}'); (t / 'cache/b-0123456789ab/k_b.metal').write_text('msl'); (t / 'cache/b-0123456789ab/_b_build.json').write_text('[]')
        (t / 'cache/cas').mkdir()
        for n in ('shader_map.tsv', 'pso_manifest.tsv', 'c1_full.tsv', 'game.tsv'): (t / 'profile' / n).write_text(n)
        (t / 'profile/shader_pairs.tsv').write_text('vertex-key\tpixel-key\n'); (t / 'profile/pso_pairs.tsv').write_text('other-vertex\tother-pixel\n')
        (t / 'font/nintendo_ext.ttf').write_bytes(b'ttf')
        (t / 'aoc/1/x').write_bytes(b'dlc')
        (t / 'pso').mkdir(); (t / 'pso/applegpu_g14s.mtl4a').write_bytes(b'arch'); (t / 'pso/prebuilt.tsv').write_text('chain\t0123456789ab\n'); (t / 'pso/key.x').write_text('not for the app')
        (t / 'env.txt').write_text('# baked in\nDM_BAKED=1\nDM_BOTH=bundle\n')
        (t / 'launcher.json').write_text('{"game": "x", "settings": []}\n')
        subprocess.run(['sips', '-s', 'format', 'jpeg', '-z', '256', '256', '/System/Library/CoreServices/CoreTypes.bundle/Contents/Resources/GenericApplicationIcon.icns',
                        '--out', t / 'icon.jpg'], check=True, capture_output=True)
        (t / 'bin/osascript').write_text('#!/bin/sh\necho "$@" > "$HOME/alert.txt"\nprintf "%s\\0" "$@" > "$HOME/alert.args"\n'
                                       '/usr/bin/osacompile -o "$HOME/alert.scpt" "$1" "$2" 2> "$HOME/alert.error"\n')
        (t / 'bin/osascript').chmod(0o755)
        cls.app = t / 'Game - Test.app'
        cls.args = pack_app.parse([str(cls.app), '--host', str(t / 'dmhost'), '--patched', str(t / 'patched'), '--practice', str(t / 'practice'), '--romfs', str(t / 'romfs'), '--msl', str(t / 'cache/b-0123456789ab'),
                                   '--tables', str(t / 'profile'), '--font', str(t / 'font'), '--aoc', str(t / 'aoc'), '--pso', str(t / 'pso'), '--env-file', str(t / 'env.txt'), '--settings', str(t / 'launcher.json'), '--title-id', TID.lower(),
                                   '--name', 'Game: Test', '--version', '1.0.1', '--lang', 'fr', '--marker', 'region_common/audio/edward.bfsar', '--icon', str(t / 'icon.jpg'),
                                   '--category', 'public.app-category.games'])
        # bundle variants share the launcher sources: the linker output is kept so each pack signs its own copy
        build_launcher = pack_app.build_launcher
        launcher = t / 'launcher-fixture'
        launcher_inputs = None

        def build_fixture(out, *inputs):
            nonlocal launcher_inputs
            if inputs == launcher_inputs:
                shutil.copy(launcher, out)
            else:
                build_launcher(out, *inputs)
                shutil.copy(out, launcher)
                launcher_inputs = inputs

        cls.enterClassContext(mock.patch.object(pack_app, 'build_launcher', build_fixture))
        with contextlib.redirect_stdout(io.StringIO()): pack_app.pack(cls.args)

    @classmethod
    def tearDownClass(cls): shutil.rmtree(cls.tmp)

    def launch(self, wait=False, app=None, args=(), **env):
        home = self.tmp / 'home'
        e = dict(HOME=str(home), PATH=f'{self.tmp / "bin"}:/usr/bin:/bin', **{'DM_LAUNCHER': '0', **env})   # never the settings window in a test
        if wait: e['STANDIN_WAIT'] = '1'
        return subprocess.Popen([(app or self.app) / 'Contents/MacOS/nativenavi', *args], env=e, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    def host_run(self):
        out = {}
        for ln in (self.tmp / 'home/host_run.txt').read_text().splitlines():
            k, _, v = ln.partition('='); out[k] = v
        return out

    def test_layout(self):
        c = self.app / 'Contents'
        self.assertFalse(self.app.with_name(self.app.name + '.partial').exists())
        self.assertEqual(sorted(p.name for p in (c / 'MacOS').iterdir()), ['dmhost', 'nativenavi'])
        self.assertEqual(sorted(p.name for p in (c / 'Resources/dm').iterdir()),
                         ['c1_full.tsv', 'env.txt', 'font', 'launcher.json', 'main.changed.tsv', 'main.cuts.tsv', 'main.fixups.tsv', 'main.gates.tsv', 'main.obs.tsv', 'main.patched.bin', 'practice', 'pso_manifest.tsv', 'pso_pairs.tsv',
                          'shader_map.tsv', 'shader_pairs.tsv'])
        self.assertEqual(sorted(p.name for p in (c / 'Resources/dm/practice').iterdir()),
                         ['E0F3CCFAF50065AE4EA01EB5AEB13B1A45DA3348.ips', 'LICENSE', 'subsdk9.changed.tsv', 'subsdk9.cuts.tsv', 'subsdk9.fixups.tsv', 'subsdk9.gates.tsv', 'subsdk9.obs.tsv', 'subsdk9.patched.bin'])
        self.assertEqual((c / 'Resources/dm/practice/subsdk9.patched.bin').read_bytes(), b'subsdk9.patched.bin')
        self.assertNotIn('subsdk9.patched.bin', plistlib.loads((c / 'Info.plist').read_bytes())['DMModuleFiles'])
        plugins = c / 'PlugIns'
        self.assertEqual([p.name for p in (plugins / 'ShaderLibraries.bundle/Contents/Resources/msl').iterdir()], ['b-0123456789ab.img'])
        sys.path.insert(0, str(Path(__file__).resolve().parents[1])); import romfs
        msl = romfs.Path(plugins / 'ShaderLibraries.bundle/Contents/Resources/msl/b-0123456789ab.img')
        self.assertEqual(sorted(p.name for p in msl.iterdir()), ['inputs.tsv', 'k_b.json', 'k_b.metallib'])
        self.assertEqual((msl / 'k_b.metallib').read_bytes(), b'lib')
        self.assertTrue((plugins / 'GameData.bundle/Contents/Resources/romfs/region_common/audio/edward.bfsar').is_file())
        self.assertTrue((plugins / 'AddOnContent.bundle/Contents/Resources/aoc/1/x').is_file()); self.assertTrue((c / 'Resources/dm/font/nintendo_ext.ttf').is_file())
        self.assertEqual(sorted(p.name for p in (plugins / 'PipelineArchive.bundle/Contents/Resources/pso').iterdir()), ['applegpu_g14s.mtl4a', 'prebuilt.tsv'])
        self.assertEqual((c / 'Resources/AppIcon.icns').read_bytes()[:4], b'icns')
        for name in ('romfs', 'romfs.img', 'msl', 'aoc', 'pso'):
            self.assertFalse((c / 'Resources' / name).exists() or (c / 'Resources' / name).is_symlink())

    def test_pipeline_pair_tables(self):   # the pipeline prebuild reads them beside DM_NVN_SHMAP
        dm = self.app / 'Contents/Resources/dm'
        self.assertEqual((dm / 'shader_pairs.tsv').read_text(), 'vertex-key\tpixel-key\n')
        self.assertEqual((dm / 'pso_pairs.tsv').read_text(), 'other-vertex\tother-pixel\n')

    def test_split_pso_pairs(self):   # a profile without pso_pairs.tsv: the shader split's copy (--pso-pairs); the profile's own wins
        with tempfile.TemporaryDirectory(dir=TEST_ROOT) as d, mock.patch.object(pack_app, 'sign', lambda *a: None), mock.patch('sys.stdout'):
            d = Path(d); (d / 'profile').mkdir(); (d / 'profile/shader_map.tsv').write_text('m'); (d / 'split.tsv').write_text('split-vertex\tsplit-pixel\n')
            a = types.SimpleNamespace(**vars(self.args)); a.out = str(self.tmp / 'Split.app'); a.icon = None; a.tables = str(d / 'profile'); a.pso_pairs = str(d / 'split.tsv')
            pack_app.pack(a)
            self.assertEqual((self.tmp / 'Split.app/Contents/Resources/dm/pso_pairs.tsv').read_text(), 'split-vertex\tsplit-pixel\n')
            a.out = str(self.tmp / 'Own.app'); a.tables = self.args.tables; pack_app.pack(a)
            self.assertEqual((self.tmp / 'Own.app/Contents/Resources/dm/pso_pairs.tsv').read_text(), 'other-vertex\tother-pixel\n')

    def test_info_plist(self):
        p = plistlib.loads((self.app / 'Contents/Info.plist').read_bytes())
        self.assertEqual((p['CFBundleExecutable'], p['CFBundleName'], p['CFBundleIdentifier'], p['CFBundleShortVersionString']), ('nativenavi', 'Game: Test', 'org.nativenavi.01008cf01baac000', '1.0.1'))
        self.assertEqual((p['DMTitleID'], p['DMLanguage'], p['DMRomfsMarker'], p['CFBundleIconFile']), (TID, 'fr', 'region_common/audio/edward.bfsar', 'AppIcon'))
        self.assertIs(p['LSSupportsGameMode'], False)   # macOS's Game Mode holds the GPU at its lowest clock (frame-rate.md)
        self.assertNotIn('DMSettings', p)   # the launcher reads launcher.json itself
        self.assertRegex(p['DMCommit'], r'^[0-9a-f]{12}(\+dirty)?$')
        self.assertEqual(p['DMChain'], '0123456789ab')

    def test_library_given_as_its_image(self):
        lib = self.tmp / 'packed/b-0123456789ab'
        shutil.copytree(self.tmp / 'cache/b-0123456789ab', lib)
        self.assertTrue(pack_app.shader_lib.pack(lib, say=lambda s: None))
        self.assertFalse(lib.exists())
        app = self.tmp / 'Image.app'
        with contextlib.redirect_stdout(io.StringIO()):
            pack_app.pack(types.SimpleNamespace(**{**vars(self.args), 'out': str(app), 'msl': f'{lib}.img'}))
        contents = app / 'Contents'
        msl = contents / 'PlugIns/ShaderLibraries.bundle/Contents/Resources/msl'
        self.assertEqual([p.name for p in msl.iterdir()], ['b-0123456789ab.img'])
        self.assertEqual(plistlib.loads((contents / 'Info.plist').read_bytes())['DMChain'], '0123456789ab')
        self.assertFalse((contents / 'Resources/msl').exists() or (contents / 'Resources/msl').is_symlink())
        subprocess.run(['codesign', '--verify', '--deep', '--strict', app], check=True, capture_output=True)

    def test_packed_language_is_the_lists(self):   # --lang a game lacks: the Game language row's default (settings.py: the game's first)
        with tempfile.TemporaryDirectory(dir=TEST_ROOT) as d:
            listed = Path(d) / 'launcher.json'
            listed.write_text(json.dumps({'game': TID, 'settings': [{'env': 'DM_LANG', 'kind': 'choice', 'section': 'Game', 'label': 'Game language', 'note': '', 'default': 'ja',
                                                                      'options': [['ja', 'Japanese'], ['ko', 'Korean']]}]}))
            a = types.SimpleNamespace(**vars(self.args)); a.settings = str(listed)
            self.assertEqual(pack_app.info_plist(a, '14.0', None)['DMLanguage'], 'ja')
            a.settings = None
            self.assertEqual(pack_app.info_plist(a, '14.0', None)['DMLanguage'], 'fr')

    def test_saved_choices(self):
        """launcher.<VAR> in the app's preferences domain, then launcher.json's defaults, on a start without the window as with it: after the launch environment and both env.txt files;
        DM_SAVED_CHOICES=0 ignores them, and nothing is saved"""
        domain = f'org.nativenavi.test.{uuid.uuid4().hex}'   # never a real game's domain
        listed = {'schema': 1, 'game': TID, 'settings': [
            {'env': 'DM_FPS_TARGET', 'kind': 'choice', 'section': 'Game', 'label': 'Frame rate', 'note': '', 'default': '60', 'options': [['30', '30 fps'], ['60', '60 fps']]},
            {'env': 'DM_RUMBLE_GAIN', 'kind': 'range', 'section': 'Game', 'label': 'Rumble strength', 'note': '', 'default': '1.0', 'min': 0.5, 'max': 1.0, 'step': 0.05},
            {'env': 'DM_FPS_HOLD', 'kind': 'toggle', 'section': 'Performance', 'label': 'Hold', 'note': '', 'default': 'on', 'on': 'on', 'off': 'off'},
            {'env': 'DM_PSO_MTL4', 'kind': 'toggle', 'section': 'Performance', 'label': 'Metal 4', 'note': '', 'default': '1'},
            {'env': 'DM_LANG', 'kind': 'choice', 'section': 'Game', 'label': 'Language', 'note': '', 'default': 'fr', 'options': [['fr', 'French'], ['ja', 'Japanese']]},
            {'env': 'DM_BOTH', 'kind': 'choice', 'section': 'Game', 'label': 'Both', 'note': '', 'default': 'bundle', 'options': [['bundle', 'b'], ['player', 'p'], ['saved', 's']]},
            {'env': 'DM_BAKED', 'kind': 'toggle', 'section': 'Game', 'label': 'Baked', 'note': '', 'default': '1', 'on': '1', 'off': '0'}]}
        sup = self.tmp / f'home/Library/Application Support/NativeNavi/{TID}'; sup.mkdir(parents=True, exist_ok=True); (sup / 'env.txt').write_text('DM_BOTH=player\n')

        def pack(name, settings):
            (self.tmp / f'{name}.json').write_text(json.dumps(settings))
            a = types.SimpleNamespace(**vars(self.args)); a.out = str(self.tmp / f'{name}.app'); a.icon = None; a.bundle_id = domain; a.settings = str(self.tmp / f'{name}.json')
            with mock.patch.object(pack_app, 'sign', lambda *x: None), mock.patch('sys.stdout'): pack_app.pack(a)
            return self.tmp / f'{name}.app'

        def run(app, args=(), **env):
            p = self.launch(app=app, args=args, **env); out = p.communicate(timeout=30)[0].decode()
            self.assertEqual(p.returncode, 7, out)
            return self.host_run()

        def save(key, *value): subprocess.run(['defaults', 'write', domain, f'launcher.{key}', *value], check=True)
        try:
            app = pack('Saved', listed)
            for key, value in [('DM_FPS_TARGET', '30'), ('DM_RUMBLE_GAIN', '0.75'), ('DM_FPS_HOLD', 'maybe'), ('DM_LANG', 'ja'), ('DM_BOTH', 'saved'), ('DM_BAKED', '0')]: save(key, '-string', value)
            save('DM_OPMODE', '-string', '0')
            r = run(app)
            self.assertEqual((r['DM_FPS_TARGET'], r['DM_RUMBLE_GAIN'], r['DM_FPS_HOLD'], r['DM_PSO_MTL4']), ('30', '0.75', 'on', '1'))   # a value the toggle never takes: its default
            self.assertEqual(r['DM_LANG'], 'ja')
            self.assertEqual((r['DM_BOTH'], r['DM_BAKED']), ('player', '1'))
            self.assertNotIn('DM_OPMODE', r)
            self.assertEqual((r['DM_ENV_FILE_KEYS'], r['DM_ENV_LAUNCH_KEYS']), ('DM_BOTH DM_BAKED', ''))
            self.assertNotEqual(subprocess.run(['defaults', 'read', domain, 'launcher.DM_PSO_MTL4'], capture_output=True).returncode, 0)   # a default is not saved
            r = run(app, DM_FPS_TARGET='60', DM_RUMBLE_GAIN='0.5', DM_PSO_MTL4='0')
            self.assertEqual((r['DM_FPS_TARGET'], r['DM_RUMBLE_GAIN'], r['DM_PSO_MTL4']), ('60', '0.5', '0'))
            self.assertEqual(r['DM_ENV_LAUNCH_KEYS'], 'DM_FPS_TARGET DM_RUMBLE_GAIN DM_PSO_MTL4')
            r = run(app, args=['--no-launcher'], DM_LAUNCHER='1')
            self.assertEqual((r['DM_FPS_TARGET'], r['DM_PSO_MTL4']), ('30', '1'))
            self.assertEqual(subprocess.run(['defaults', 'read', domain, 'launcher.DM_FPS_TARGET'], capture_output=True, text=True).stdout.strip(), '30')
            subprocess.run(['defaults', 'write', domain, 'window.show', '-bool', 'false'], check=True)
            r = run(app, DM_LAUNCHER='1')   # "Show this window at launch" off
            self.assertEqual((r['DM_FPS_TARGET'], r['DM_PSO_MTL4']), ('30', '1'))
            subprocess.run(['defaults', 'delete', domain, 'window.show'], check=True)
            r = run(app, DM_SAVED_CHOICES='0')
            self.assertEqual((r['DM_FPS_TARGET'], r['DM_RUMBLE_GAIN'], r['DM_LANG']), ('60', '1.0', 'fr'))
            self.assertEqual(subprocess.run(['defaults', 'read', domain, 'launcher.DM_FPS_TARGET'], capture_output=True, text=True).stdout.strip(), '30')
            save('DM_RUMBLE_GAIN', '-float', '0.75')   # not a string
            self.assertEqual(run(app)['DM_RUMBLE_GAIN'], '1.0')
            save('DM_RUMBLE_GAIN', '-string', ' 0.75')
            self.assertEqual(run(app)['DM_RUMBLE_GAIN'], '1.0')
            save('DM_RUMBLE_GAIN', '-string', '0x1p-1')   # hex (Setting.accepts)
            self.assertEqual(run(app)['DM_RUMBLE_GAIN'], '1.0')
            listed['settings'][0]['options'] = [['60', '60 fps']]; listed['settings'][0]['default'] = '60'
            r = run(pack('Rebuilt', listed))
            self.assertEqual((r['DM_FPS_TARGET'], r['DM_LANG']), ('60', 'ja'))   # the new build's default; the other saved choices still hold
            self.assertIn('saved choice DM_FPS_TARGET=30 ignored', (self.tmp / f'home/Library/Logs/NativeNavi/{TID}.log').read_text())
        finally:
            subprocess.run(['defaults', 'delete', domain], capture_output=True)
            Path(os.path.expanduser(f'~/Library/Preferences/{domain}.plist')).unlink(missing_ok=True)

    def test_takes_nxnative_folder(self):
        """a first start with no folder of its own copies the one an nxnative build left, and the old domain's saved choices"""
        tag = uuid.uuid4().hex; domain, old_domain = f'org.nativenavi.test.{tag}', f'org.nxnative.test.{tag}'   # never a real game's domain
        sup_root = self.tmp / 'home/Library/Application Support'; sup, old = sup_root / f'NativeNavi/{TID}', sup_root / f'nxnative/{TID}'
        for d in (sup, sup_root / 'NativeNavi/system', sup_root / 'nxnative'): shutil.rmtree(d, ignore_errors=True)
        (old / 'save').mkdir(parents=True); (old / 'save/progress.bin').write_bytes(b'link'); (old / 'env.txt').write_text('DM_BOTH=player\n')
        (sup_root / 'nxnative/system').mkdir(); (sup_root / 'nxnative/system/MiiDatabase.dat').write_bytes(b'mii')
        a = types.SimpleNamespace(**vars(self.args)); a.out = str(self.tmp / 'Taken.app'); a.icon = None; a.bundle_id = domain

        def read(dom, key): return subprocess.run(['defaults', 'read', dom, key], capture_output=True, text=True).stdout.strip()
        try:
            with mock.patch.object(pack_app, 'sign', lambda *x: None), mock.patch('sys.stdout'): pack_app.pack(a)
            for key, value in [('launcher.DM_FPS_TARGET', '30'), ('window.advanced', '1')]: subprocess.run(['defaults', 'write', old_domain, key, '-string', value], check=True)
            subprocess.run(['defaults', 'write', domain, 'window.advanced', '-string', '0'], check=True)
            p = self.launch(app=Path(a.out)); out = p.communicate(timeout=30)[0].decode(); self.assertEqual(p.returncode, 7, out)
            self.assertEqual((sup / 'save/progress.bin').read_bytes(), b'link'); self.assertEqual((sup_root / 'NativeNavi/system/MiiDatabase.dat').read_bytes(), b'mii')
            r = self.host_run(); self.assertEqual((r['DM_BOTH'], r['DM_SAVE']), ('player', str(sup / 'save')))
            self.assertEqual((read(domain, 'launcher.DM_FPS_TARGET'), read(domain, 'window.advanced')), ('30', '0'))
            self.assertTrue((old / 'save/progress.bin').is_file()); self.assertEqual(read(old_domain, 'launcher.DM_FPS_TARGET'), '30')
            self.assertFalse(sup.with_name(sup.name + '.partial').exists())
            log = (self.tmp / f'home/Library/Logs/NativeNavi/{TID}.log').read_text()
            self.assertIn(f'{sup} taken from {old}', log); self.assertIn(f'1 saved choices taken from {old_domain}', log)
            (old / 'env.txt').write_text('DM_BOTH=saved\n')
            p = self.launch(app=Path(a.out)); p.communicate(timeout=30)
            self.assertEqual(self.host_run()['DM_BOTH'], 'player')
            self.assertNotIn('taken from', (self.tmp / f'home/Library/Logs/NativeNavi/{TID}.log').read_text())
        finally:
            for d in (domain, old_domain):
                subprocess.run(['defaults', 'delete', d], capture_output=True)
                Path(os.path.expanduser(f'~/Library/Preferences/{d}.plist')).unlink(missing_ok=True)
            shutil.rmtree(sup_root / 'nxnative', ignore_errors=True)

    def test_signed(self):   # ad-hoc, host and bundle, never the hardened runtime (it refuses the executable memory the host makes for the game's code)
        for target in (self.app, self.app / 'Contents/MacOS/dmhost'):
            subprocess.run(['codesign', '--verify', '--strict', target], check=True, capture_output=True)
            d = subprocess.run(['codesign', '-dv', target], capture_output=True, text=True).stderr
            self.assertIn('Signature=adhoc', d); self.assertNotIn('runtime', d.split('CodeDirectory', 1)[1].split('\n')[0])

    def test_launch(self):
        home = self.tmp / 'home'; sup = home / f'Library/Application Support/NativeNavi/{TID}'; logs = home / 'Library/Logs/NativeNavi'
        sup.mkdir(parents=True, exist_ok=True); (sup / 'env.txt').write_text('DM_BOTH=player\n')
        p = self.launch(DM_LANG='ja'); p.communicate(timeout=30)
        self.assertEqual(p.returncode, 7)
        r, res, plugins = self.host_run(), self.app / 'Contents/Resources', self.app / 'Contents/PlugIns'
        self.assertEqual(r['argv0'], str(self.app / 'Contents/MacOS/dmhost')); self.assertEqual(r['argv1'], str(res / 'dm'))
        self.assertEqual((r['DM_ROMFS'], r['DM_MSL_DIR'], r['DM_NVN_SHMAP'], r['DM_FONT_DIR'], r['DM_AOC_DIR']),
                         (str(plugins / 'GameData.bundle/Contents/Resources/romfs'), str(plugins / 'ShaderLibraries.bundle/Contents/Resources/msl'),
                          str(res / 'dm/shader_map.tsv'), str(res / 'dm/font'), str(plugins / 'AddOnContent.bundle/Contents/Resources/aoc')))
        self.assertEqual(r['DM_PSO_BUNDLE'], str(plugins / 'PipelineArchive.bundle/Contents/Resources/pso'))
        self.assertEqual((r['DM_SAVE'], r['DM_TEMP'], r['DM_ROOT'], r['cwd']), (str(sup / 'save'), str(sup / 'temp'), str(sup), str(sup)))
        self.assertEqual((r['DM_WINDOW'], r['DM_AUDIO'], r['DM_LANG']), ('1', '1', 'ja'))
        self.assertEqual((r['DM_BAKED'], r['DM_BOTH']), ('1', 'player'))
        self.assertTrue((sup / 'save').is_dir()); self.assertTrue((sup / 'temp').is_dir())
        self.assertIn('standin host output', (logs / f'{TID}.log').read_text())
        p = self.launch(); p.communicate(timeout=30)
        self.assertIn('standin host output', (logs / f'{TID}.prev.log').read_text())
        self.assertEqual(self.host_run()['DM_LANG'], 'fr')

    def test_sigterm(self):   # forwarded to the host, whose exit code comes back
        p = self.launch(wait=True)
        for _ in range(100):
            if (self.tmp / 'home/host_run.txt').exists() and 'STANDIN_WAIT' in self.host_run(): break
            time.sleep(0.05)
        time.sleep(0.2)
        p.send_signal(signal.SIGTERM); p.communicate(timeout=30)
        self.assertEqual(p.returncode, 3)

    def test_save_in_use(self):   # the host's exit when another process holds the save's lock: the player is told
        alert = self.tmp / 'home/alert.txt'; alert.unlink(missing_ok=True)
        p = self.launch(STANDIN_EXIT='75'); p.communicate(timeout=30)
        self.assertEqual(p.returncode, 75)
        self.assertIn('Another copy of the game is playing on this save', alert.read_text())
        alert.unlink()
        p = self.launch(); p.communicate(timeout=30)
        self.assertEqual(p.returncode, 7); self.assertFalse(alert.exists())

    def test_missing_data(self):
        broken = self.tmp / 'Broken.app'; shutil.rmtree(broken, ignore_errors=True)
        subprocess.run(['/bin/cp', '-R', self.app, broken], check=True)
        shutil.rmtree(broken / 'Contents/PlugIns/GameData.bundle/Contents/Resources/romfs')
        (self.tmp / 'home/alert.txt').unlink(missing_ok=True)
        p = subprocess.run([broken / 'Contents/MacOS/nativenavi'], env=dict(HOME=str(self.tmp / 'home'), PATH=f'{self.tmp / "bin"}:/usr/bin:/bin'), capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 1)
        self.assertIn('game data inside this app is missing', (self.tmp / 'home/alert.txt').read_text())

    def test_smb_link_placeholders(self):
        # Older apps copied to SMB can leave 1,067-byte XSym regular files in Contents/Resources; launcher reads signed data bundles directly.
        broken = self.tmp / 'SMB.app'; shutil.rmtree(broken, ignore_errors=True)
        shutil.copytree(self.app, broken, symlinks=True)
        res, plugins = broken / 'Contents/Resources', broken / 'Contents/PlugIns'
        for name in ('romfs', 'romfs.img', 'msl', 'aoc', 'pso'):
            (res / name).write_bytes(b'XSym\n' + b'0' * 1062)
        p = self.launch(app=broken); p.communicate(timeout=30)
        self.assertEqual(p.returncode, 7)
        paths = self.host_run()
        for variable, bundle, name in (('DM_ROMFS', 'GameData', 'romfs'), ('DM_MSL_DIR', 'ShaderLibraries', 'msl'),
                                       ('DM_AOC_DIR', 'AddOnContent', 'aoc'), ('DM_PSO_BUNDLE', 'PipelineArchive', 'pso')):
            self.assertEqual(paths[variable], str(plugins / f'{bundle}.bundle/Contents/Resources' / name))
        sys.path.insert(0, str(Path(__file__).resolve().parents[1])); import romfs_image
        game_res = plugins / 'GameData.bundle/Contents/Resources'
        romfs_image.pack(game_res / 'romfs', game_res / 'romfs.img')
        shutil.rmtree(game_res / 'romfs')
        p = self.launch(app=broken); p.communicate(timeout=30)
        self.assertEqual(p.returncode, 7)
        self.assertEqual(self.host_run()['DM_ROMFS'], str(game_res / 'romfs.img'))

    def test_legacy_resources_layout_fallback(self):
        # Older pre-data-bundle apps with real folders directly in Contents/Resources still launch cleanly.
        legacy = self.tmp / 'Legacy.app'; shutil.rmtree(legacy, ignore_errors=True)
        shutil.copytree(self.app, legacy)
        res, plugins = legacy / 'Contents/Resources', legacy / 'Contents/PlugIns'
        for bundle, name in (('GameData', 'romfs'), ('ShaderLibraries', 'msl'), ('AddOnContent', 'aoc'), ('PipelineArchive', 'pso')):
            shutil.move(plugins / f'{bundle}.bundle/Contents/Resources' / name, res / name)
        shutil.rmtree(plugins)
        p = self.launch(app=legacy); p.communicate(timeout=30)
        self.assertEqual(p.returncode, 7)
        paths = self.host_run()
        for variable, name in (('DM_ROMFS', 'romfs'), ('DM_MSL_DIR', 'msl'), ('DM_AOC_DIR', 'aoc'), ('DM_PSO_BUNDLE', 'pso')):
            self.assertEqual(paths[variable], str(res / name))

    def test_data_bundles(self):
        # the game's files sit directly in signed nested bundles, with no symlinks in Resources; the app's signature holds them by hash
        self.assertFalse((Path(self.app) / 'Contents/Resources/romfs').exists() or (Path(self.app) / 'Contents/Resources/romfs').is_symlink())
        self.assertTrue((Path(self.app) / 'Contents/PlugIns/GameData.bundle/Contents/Resources/romfs').is_dir())
        self.assertFalse((Path(self.app) / 'Contents/PlugIns/GameData.bundle/Contents/MacOS').exists())
        self.assertEqual(len(json.loads(Path(f'{self.app}.key').read_text())['data']['GameData']), 64)
        subprocess.run(['codesign', '--verify', '--strict', self.app], check=True, capture_output=True)
        seal = plistlib.loads((Path(self.app) / 'Contents/_CodeSignature/CodeResources').read_bytes())['files2']
        self.assertIn('cdhash', seal['PlugIns/GameData.bundle'])
        self.assertFalse(any(k.startswith('PlugIns/GameData.bundle/') for k in seal))

    def test_data_bundles_repacked(self):
        out, host = self.tmp / 'Repack.app', self.tmp / 'host-other'
        subprocess.run(['xcrun', 'clang', '-arch', 'arm64', '-O1', '-o', host, self.tmp / 'host.c'], check=True)
        args = argparse.Namespace(**{**vars(self.args), 'out': str(out)})
        def pack():
            with contextlib.redirect_stdout(io.StringIO()) as o: pack_app.pack(args)
            subprocess.run(['codesign', '--verify', '--deep', '--strict', out], check=True, capture_output=True)
            return o.getvalue()
        pack(); args.host = str(host)
        self.assertEqual(pack().count('(reused, signed)'), 4)
        data = out / 'Contents/PlugIns/GameData.bundle/Contents/Resources/romfs/region_common/audio/edward.bfsar'; data.write_bytes(b'snf')
        self.assertEqual(pack().count('(reused, signed)'), 3)
        self.assertEqual(data.read_bytes(), b'snd')

    def test_data_bundles_repacked_after_their_change_times_moved(self):
        # codesign's CodeResources SHA-256 of a large file is the key's digest: a moved change time alone reuses the app
        out, host, romfs = self.tmp / 'Moved.app', self.tmp / 'host-moved', self.tmp / 'romfs-large'
        subprocess.run(['xcrun', 'clang', '-arch', 'arm64', '-O2', '-o', host, self.tmp / 'host.c'], check=True)
        shutil.copytree(self.tmp / 'romfs', romfs)
        large = os.urandom(pack_app.SEAL_READ + 1); (romfs / 'region_common/audio/edward.bfsar').write_bytes(large)
        args = argparse.Namespace(**{**vars(self.args), 'out': str(out), 'romfs': str(romfs)})
        def pack():
            with contextlib.redirect_stdout(io.StringIO()) as o: pack_app.pack(args)
            subprocess.run(['codesign', '--verify', '--deep', '--strict', out], check=True, capture_output=True)
            return o.getvalue()
        def moved():
            for p in (out / 'Contents/PlugIns').rglob('*'):
                if p.is_file(): p.chmod(p.stat().st_mode & 0o7777)
        data = out / 'Contents/PlugIns/GameData.bundle/Contents/Resources/romfs/region_common/audio/edward.bfsar'
        pack()
        self.assertEqual(json.loads(Path(f'{out}.key').read_text())['seals'][str(data.relative_to(out))], hashlib.sha256(large).hexdigest())
        with mock.patch.object(pack_app, 'digest', side_effect=pack_app.digest) as read:
            moved(); self.assertIn('reused (inputs unchanged)', pack())
        self.assertIn(mock.call(data), read.call_args_list)
        moved(); args.host = str(host)
        self.assertEqual(pack().count('(reused, signed)'), 4)
        st = data.stat(); data.write_bytes(large[::-1]); os.utime(data, ns=(st.st_atime_ns, st.st_mtime_ns)); args.host = str(self.tmp / 'dmhost')
        self.assertEqual(pack().count('(reused, signed)'), 3)
        self.assertEqual(data.read_bytes(), large)

    def test_missing_modules(self):
        for missing in (('main.patched.bin',), ('main.fixups.tsv',), ('main.patched.bin', 'main.fixups.tsv')):
            with self.subTest(missing=missing):
                broken = self.tmp / 'Missing module.app'; shutil.rmtree(broken, ignore_errors=True)
                shutil.copytree(self.app, broken)
                for name in missing: (broken / 'Contents/Resources/dm' / name).unlink()
                home = self.tmp / 'home'
                for name in ('alert.txt', 'host_run.txt'): (home / name).unlink(missing_ok=True)
                p = subprocess.run([broken / 'Contents/MacOS/nativenavi'], env=dict(HOME=str(home), PATH=f'{self.tmp / "bin"}:/usr/bin:/bin'),
                                   capture_output=True, text=True, timeout=30)
                self.assertEqual(p.returncode, 1)
                self.assertFalse((home / 'host_run.txt').exists())
                self.assertIn('game data inside this app is missing', (home / 'alert.txt').read_text())

    def test_alert_title(self):
        broken = self.tmp / 'Quoted name.app'; shutil.copytree(self.app, broken)
        title = 'Game "Test" \\ Edition'
        plist = broken / 'Contents/Info.plist'
        info = plistlib.loads(plist.read_bytes()); info['CFBundleName'] = title; plist.write_bytes(plistlib.dumps(info))
        shutil.rmtree(broken / 'Contents/PlugIns/GameData.bundle/Contents/Resources/romfs')
        home = self.tmp / 'home'
        (home / 'alert.scpt').unlink(missing_ok=True)
        p = subprocess.run([broken / 'Contents/MacOS/nativenavi'], env=dict(HOME=str(home), PATH=f'{self.tmp / "bin"}:/usr/bin:/bin'),
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 1)
        self.assertTrue((home / 'alert.scpt').exists(), (home / 'alert.error').read_text())
        args = (home / 'alert.args').read_bytes().decode().split('\0')[:-1]
        self.assertEqual(args[2], title)
        self.assertIn('game data inside this app is missing', args[3])

    def test_relocated(self):   # run with the entire build folder unavailable
        with tempfile.TemporaryDirectory(dir=TEST_ROOT) as dst:
            dst = Path(dst).resolve(); moved = dst / self.app.name; home = dst / 'home'; home.mkdir()
            self.app.rename(moved)
            hidden = self.tmp.with_name(self.tmp.name + '.unavailable')
            try:
                self.tmp.rename(hidden)
                p = subprocess.run([moved / 'Contents/MacOS/nativenavi'], env=dict(HOME=str(home), PATH='/usr/bin:/bin'), capture_output=True, timeout=30)
                self.assertEqual(p.returncode, 7)
                ran = (home / 'host_run.txt').read_text()
                self.assertIn(f'argv1={moved}/Contents/Resources/dm\n', ran)
                self.assertIn(f'DM_MSL_DIR={moved}/Contents/PlugIns/ShaderLibraries.bundle/Contents/Resources/msl\n', ran)
                self.assertNotIn(str(self.tmp), ran)
            finally:
                if hidden.exists(): hidden.rename(self.tmp)
                moved.rename(self.app)

    def test_pack_missing_fixups(self):
        with tempfile.TemporaryDirectory(dir=TEST_ROOT) as src:
            src = Path(src); (src / 'main.patched.bin').write_bytes(b'code')
            a = types.SimpleNamespace(**vars(self.args)); a.patched = str(src); a.out = str(self.tmp / 'Incomplete.app')
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaisesRegex(SystemExit, 'no rewriter fixups'):
                pack_app.pack(a)
            self.assertFalse(Path(a.out).exists())

    def test_pack_practice_row_without_the_tools(self):   # a settings list offering Practice tools for an app packed without --practice: refused, nothing written
        with tempfile.TemporaryDirectory(dir=TEST_ROOT) as d:
            listed = Path(d) / 'launcher.json'
            listed.write_text(json.dumps({'game': TID, 'settings': [{'env': 'DM_PRACTICE', 'kind': 'toggle', 'section': 'Practice', 'label': 'Practice tools', 'note': '', 'default': '0', 'on': '1', 'off': '0'}]}))
            a = types.SimpleNamespace(**vars(self.args)); a.settings = str(listed); a.practice = None; a.out = str(self.tmp / 'NoPractice.app')
            with contextlib.redirect_stdout(io.StringIO()) as o, self.assertRaisesRegex(SystemExit, 'offers DM_PRACTICE, and the app would not carry the practice tools'):
                pack_app.pack(a)
            self.assertEqual(o.getvalue(), ''); self.assertFalse(Path(a.out).exists())
            self.assertEqual(pack_app.selected_inputs(types.SimpleNamespace(**{**vars(a), 'practice': self.args.practice}))[1][0].parent, Path(self.args.practice))

    def test_pack_bad_archive(self):   # a pipeline archive folder without its archive or stamp is refused before anything is copied
        with tempfile.TemporaryDirectory(dir=TEST_ROOT) as src:
            src = Path(src); (src / 'prebuilt.tsv').write_text('chain\t0123456789ab\n')
            a = types.SimpleNamespace(**vars(self.args)); a.pso = str(src); a.out = str(self.tmp / 'NoArchive.app')
            with contextlib.redirect_stdout(io.StringIO()) as o, self.assertRaisesRegex(SystemExit, 'no pipeline archive with its prebuilt.tsv'):
                pack_app.pack(a)
            self.assertEqual(o.getvalue(), ''); self.assertFalse(Path(a.out).exists())

    def test_copies_count_archive(self):   # another volume: the archive's bytes count in the free-space check
        a = types.SimpleNamespace(**vars(self.args)); a.out = str(self.tmp / 'Full.app')
        msls = sum(p.stat().st_size for pat in pack_app.MSL_FILES for p in Path(a.msl).glob(pat) if p.is_file() and p.name != '_b_build.json')
        pso = sum(p.stat().st_size for pat in pack_app.PSO_FILES for p in Path(a.pso).glob(pat))
        with mock.patch.object(pack_app, 'can_clone', lambda *a: False), mock.patch.object(pack_app, 'tree_bytes', lambda d: 0), \
             mock.patch.object(shutil, 'disk_usage', lambda p: types.SimpleNamespace(free=(1 << 30) + msls + pso - 1)), mock.patch.object(pack_app.vol_space, 'important_bytes', lambda p: None), contextlib.redirect_stdout(io.StringIO()) as o:
            with self.assertRaisesRegex(SystemExit, 'the app needs'): pack_app.pack(a)
        self.assertEqual(o.getvalue(), ''); self.assertFalse(Path(a.out).exists())

    def test_each_source_probed(self):   # only the files off the app's volume count in the free-space check
        a = types.SimpleNamespace(**vars(self.args)); a.out = str(self.tmp / 'Split.app')
        romfs, probed, counted = (self.tmp / 'romfs').resolve(), [], []
        def can_clone(src, dst): probed.append(src); return src == romfs
        def tree_bytes(d): counted.append(d); return 0
        lists = sum(p.stat().st_size for d, pats in (('patched', pack_app.MODULE_FILES), ('practice', pack_app.PRACTICE_FILES), ('msl', pack_app.MSL_FILES), ('pso', pack_app.PSO_FILES))
                    for pat in pats for p in (self.tmp / d).glob(pat) if p.is_file() and p.name != '_b_build.json')
        with mock.patch.object(pack_app, 'can_clone', can_clone), mock.patch.object(pack_app, 'tree_bytes', tree_bytes), \
             mock.patch.object(shutil, 'disk_usage', lambda p: types.SimpleNamespace(free=(1 << 30) + lists - 1)), mock.patch.object(pack_app.vol_space, 'important_bytes', lambda p: None), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(SystemExit, 'the app needs'): pack_app.pack(a)
        self.assertEqual(len(probed), 6); self.assertEqual(counted, [(self.tmp / 'aoc').resolve()])

    def test_copies(self):   # another volume (no APFS clone): plain copies, the same layout; a new app replaces the old one whole
        with mock.patch.object(pack_app, 'can_clone', lambda *a: False), mock.patch.object(pack_app, 'sign', lambda *a: None), mock.patch('sys.stdout'):
            a = types.SimpleNamespace(**vars(self.args)); a.out = str(self.tmp / 'Copy.app'); a.icon = None
            (self.tmp / 'Copy.app/Contents/stale').mkdir(parents=True)
            pack_app.pack(a)
        self.assertTrue((self.tmp / 'Copy.app/Contents/PlugIns/GameData.bundle/Contents/Resources/romfs/region_common/audio/edward.bfsar').is_file())
        self.assertFalse((self.tmp / 'Copy.app/Contents/stale').exists()); self.assertFalse((self.tmp / 'Copy.app/Contents/Resources/AppIcon.icns').exists())


class Script(unittest.TestCase):
    def test_options(self):
        a = nsp.parse_args(['--platform', 'mac-app', '--mac-sign', 'Developer ID Application: X (T)', '-o', '/tmp/x.app'])
        self.assertEqual((a.platform, a.mac_sign, a.out), ('mac-app', 'Developer ID Application: X (T)', '/tmp/x.app'))

    def test_app_name(self):
        self.assertEqual(nsp.mac_app_name('The Legend of Zelda: Echoes of Wisdom'), 'The Legend of Zelda - Echoes of Wisdom')
        self.assertEqual(nsp.mac_app_name('AC/DC'), 'AC - DC'); self.assertEqual(nsp.mac_app_name(':'), 'NativeNavi')

    def pack_cmd(self, **kw):
        ran, tmp = [], Path(tempfile.mkdtemp(dir=TEST_ROOT)); self.addCleanup(shutil.rmtree, tmp); self.said = []; self.settings_env = {}; self.metal_tt = []; self.stage_seen: list[str] = []
        if kw.get('work'): tmp = kw['work']
        out = tmp / 'G.app'; shutil.rmtree(out, ignore_errors=True)
        def fake_run(cmd, log, env=None, cwd=None, on_line=None, fatal=True):
            ran.append([str(c) for c in cmd])
            if len(cmd) == 1:   # the host's prebuild tool in the bundle form (DM_PSO_PREBUILD=tool, DM_PSO_PREBUILD_OUT)
                assert env is not None
                self.tool_env = env; self.assertFalse(fatal); self.stage_seen = sorted(os.listdir(env['DM_PSO_ARCHIVE']))
                if kw.get('prebake_fail'): return 1
                o = Path(env['DM_PSO_PREBUILD_OUT']); o.mkdir(parents=True, exist_ok=True)
                for i in range(3):
                    (o / f'applegpu_g14s-prewarm-{i:02d}.mtl4a').write_bytes(b'bases%d' % i); (o / f'applegpu_g14s-prewarm-{i:02d}.keys').write_bytes(b'DMPSOIX1')
                (o / 'prewarm.tsv').write_text('chain\tx\n')
                for i in range(3 if kw.get('scripts', True) else 0):   # each period as a pipelines script, whose libraries are named by their SHA-256 (the host loads them from memory)
                    libs = [{'label': h, 'path': '_Path_not_available_for_lib_from_data_with_UUID_' + h} for j, h in enumerate(kw.get('lib_hashes', [])) if j <= i]
                    (o / f'prewarm-{i:02d}.mtl4-json').write_text(json.dumps({'libraries': libs, 'function_descriptors': {}}))
                return
            if cmd[:3] == ['xcrun', '-sdk', 'macosx'] and cmd[3] == 'metal-tt':
                self.metal_tt.append(cmd); self.assertFalse(fatal)
                if kw.get('metal_tt_fail') in (cmd[5], (cmd[5], Path(cmd[8]).stem)): return 1
                Path(cmd[-1]).write_bytes(b'bases for ' + cmd[5].encode()); return
            if str(cmd[1]).endswith('dm/games/settings.py'):
                self.settings_env = env; Path(cmd[-1]).write_text('{}'); return
            if str(cmd[1]).endswith('pso_offline.py'):
                o = Path(cmd[cmd.index('--out') + 1]); o.mkdir(parents=True, exist_ok=True)
                if kw.get('pso_fail'):
                    self.assertFalse(fatal); (o / 'applegpu_g14s.mtl4a.partial').write_bytes(b'half'); return 1
                if not kw.get('no_bases'):
                    for gpu in cmd[cmd.index('--gpu') + 1].split(','): (o / f'{gpu if gpu.startswith("applegpu_") else "applegpu_" + gpu}.mtl4a').write_bytes(b'arch')
                for ln in kw.get('pso_lines', ()):
                    assert on_line is not None; on_line(ln)
                return
            assert on_line is not None
            (out / 'Contents/MacOS').mkdir(parents=True); (out / 'Contents/MacOS/dmhost').write_bytes(b'x')
            on_line('step: launcher and host (clones of the game files)')
            on_line(f'app: {out}')
        g = types.SimpleNamespace(table=lambda n: tmp / 'profile' / n, get={'app_category': 'public.app-category.games', 'romfs_marker': 'a/b', **kw.get('profile', {})}.get)
        g.id = '01008CF01BAAC000'
        self.prog = mock.Mock()
        real_run = subprocess.run
        def sw_vers(cmd, *a, **k): return subprocess.CompletedProcess(cmd, 0, '26.1\n', '') if cmd[0] == 'sw_vers' else real_run(cmd, *a, **k)
        with mock.patch.object(nsp, 'run', fake_run), mock.patch.object(nsp, 'PROG', self.prog), mock.patch.object(subprocess, 'run', sw_vers), mock.patch.object(nsp, 'chain_of', lambda repo: '0123456789ab'), \
             mock.patch.object(nsp, 'mac_gpu_arch', lambda *a: 'applegpu_g14s'), mock.patch.object(nsp, 'say', self.said.append):
            nsp.mac_app(sys.executable, REPO, out, 0x01008CF01BAAC000, tmp, tmp / 'ex', tmp / 'patched', tmp / 'dmhost', tmp / 'font', tmp / 'shader/cache',
                        kw.get('aoc'), 'en-US', g, 'Game', '1.0.0', 'org.nativenavi.01008cf01baac000', None, kw.get('sign', ''), {}, tmp, gpus=kw.get('gpus', ''), prebake=kw.get('prebake', False),
                        practice=kw.get('practice'))
        self.pso_cmd = next((c for c in ran if len(c) > 1 and c[1].endswith('pso_offline.py')), None)
        self.settings_cmd = next(c for c in ran if len(c) > 1 and c[1].endswith('dm/games/settings.py'))
        c = ran[-1]; return {c[i]: c[i + 1] for i in range(3, len(c) - 1) if c[i].startswith('--')}, tmp

    def test_pack_command(self):
        o, tmp = self.pack_cmd()
        self.assertNotIn('--pso-pairs', o)
        (tmp / 'shader').mkdir(); (tmp / 'shader/pso_pairs.tsv').write_text('v\tf\n')
        o, _ = self.pack_cmd(work=tmp)
        self.assertEqual(o['--pso-pairs'], str(tmp / 'shader/pso_pairs.tsv'))
        o, tmp = self.pack_cmd()
        self.assertEqual((o['--msl'], o['--romfs'], o['--tables'], o['--title-id'], o['--sign'], o['--marker']),
                         (str(tmp / 'shader/cache/b-0123456789ab'), str(tmp / 'ex/RomFS'), str(tmp / 'profile'), TID, '-', 'a/b'))
        self.assertNotIn('--aoc', o); self.assertNotIn('--icon', o)
        self.assertNotIn('--pso', o)
        self.assertEqual(o['--settings'], str(tmp / 'app/launcher.json'))
        self.assertEqual(self.settings_cmd[2:], ['01008CF01BAAC000', str(tmp / 'patched'), str(tmp / 'ex/control.nacp'), str(tmp / 'app/launcher.json')])
        self.assertEqual(self.settings_env['DM_LANG'], 'en-US')
        o, tmp = self.pack_cmd(aoc=Path('/x/aoc'), sign='Developer ID Application: X (T)')
        self.assertEqual((o['--aoc'], o['--sign']), ('/x/aoc', 'Developer ID Application: X (T)'))
        self.assertNotIn('--practice', o)
        o, tmp = self.pack_cmd(practice=Path('/x/patched/practice'))
        self.assertEqual(o['--practice'], '/x/patched/practice')

    def test_pso_archive(self):   # an NVN game with shader pairs: its pipeline archive for this Mac's GPU goes into the app
        tmp = Path(tempfile.mkdtemp(dir=TEST_ROOT)); self.addCleanup(shutil.rmtree, tmp)
        (tmp / 'profile').mkdir(); (tmp / 'profile/shader_pairs.tsv').write_text('v\tf\n')
        o, _ = self.pack_cmd(work=tmp)
        self.assertEqual(o['--pso'], str(tmp / 'pso/mac'))
        p = self.pso_cmd; assert p is not None; self.assertTrue(p[1].endswith('dm/gfx/tools/pso_offline.py'))
        self.assertEqual({p[i]: p[i + 1] for i in range(2, len(p) - 1) if p[i].startswith('--')},
                         {'--game': '01008CF01BAAC000', '--msl': str(tmp / 'shader/cache/b-0123456789ab'), '--out': str(tmp / 'pso/mac'), '--work': str(tmp / 'pso/mac-work'),
                          '--gpu': 'applegpu_g14s'})
        self.assertFalse(any('does not name this Mac' in m for m in self.said))
        o, _ = self.pack_cmd(work=tmp, pso_lines=['pso_offline: applegpu_g14s: batch 1/1: 10 bases, compiling or checking cache', 'pso_offline: applegpu_g14s: batch 1/1: ready (compiled)',
                                                  'pso_offline: applegpu_g14s: merging 1 batches'])
        self.assertIn(mock.call(step='applegpu_g14s: compiling', done=1, total=1, unit='batches'), self.prog.set.call_args_list)
        self.assertIn(mock.call(step='applegpu_g14s: merging 1 batches (metal-pack)'), self.prog.set.call_args_list)
        o, _ = self.pack_cmd(work=tmp, gpus='g16s')
        self.assertEqual(o['--pso'], str(tmp / 'pso/mac'))
        self.assertTrue(any('does not name this Mac\'s GPU (applegpu_g14s)' in m for m in self.said))
        o, _ = self.pack_cmd(work=tmp, gpus='applegpu_g14s,g16s'); self.assertFalse(any('does not name this Mac' in m for m in self.said))
        o, _ = self.pack_cmd(work=tmp, gpus='none')
        self.assertNotIn('--pso', o); self.assertIsNone(self.pso_cmd)
        shutil.rmtree(tmp / 'pso')
        o, _ = self.pack_cmd(work=tmp, no_bases=True)
        self.assertNotIn('--pso', o); self.assertIsNotNone(self.pso_cmd)

    def prebake_work(self):
        tmp = Path(tempfile.mkdtemp(dir=TEST_ROOT)); self.addCleanup(shutil.rmtree, tmp); self.tool_env = None
        lib = tmp / 'shader/cache/b-0123456789ab'; lib.mkdir(parents=True)
        for n in ('ab12cd34', 'ef56ab78', 'unused'): (lib / f'{n}.metallib').write_bytes(b'metallib ' + n.encode())
        self.lib_hashes = [hashlib.sha256(b'metallib ' + n.encode()).hexdigest().upper() for n in ('ab12cd34', 'ef56ab78')]
        (tmp / 'profile').mkdir(); (tmp / 'profile/shader_pairs.tsv').write_text('v\tf\n')
        (tmp / 'profile/pso_manifest.tsv').write_text('S\tk\t0\nC\tc\nR\t00aa\nR\t00bb\n')
        return tmp

    def test_prebake(self):   # --prebake: the host's prebuild tool makes the prewarm list's pipelines into the app's pso/ folder
        tmp = self.prebake_work()
        self.assertIs(nsp.PREBAKE, True)
        o, _ = self.pack_cmd(work=tmp, prebake=False)
        self.assertIsNone(self.tool_env); self.assertEqual(sorted(p.name for p in (tmp / 'pso/mac').iterdir()), ['applegpu_g14s.mtl4a'])
        (tmp / 'pso/mac-prewarm-work').mkdir(parents=True); (tmp / 'pso/mac-prewarm-work/00000-1.mtl4a').write_bytes(b'old'); (tmp / 'pso/mac-prewarm-work/key').write_text('other\n')
        o, _ = self.pack_cmd(work=tmp, prebake=True, profile={'depth_mode': 'zero'}, lib_hashes=self.lib_hashes)
        self.assertEqual(self.stage_seen, ['key'])
        self.assertFalse((tmp / 'pso/mac-prewarm-work').exists())
        e = self.tool_env; assert e is not None
        self.assertEqual((e['DM_PSO_PREBUILD'], e['DM_PSO_ARCHIVE'], e['DM_PSO_PREBUILD_OUT'], e['DM_PSO_BUNDLE'], e['DM_MSL_DIR'], e['DM_NVN_SHMAP'], e['DM_PSO_PREBUILD_DEPTH'], e['DM_PSO_MANIFEST']),
                         ('tool', str(tmp / 'pso/mac-prewarm-work'), str(tmp / 'pso/mac-prewarm'), str(tmp / 'pso/mac'), str(tmp / 'shader/cache'), str(tmp / 'profile/shader_map.tsv'), 'zero',
                          str(tmp / 'profile/pso_manifest.tsv')))
        self.assertEqual(o['--pso'], str(tmp / 'pso/mac'))
        self.assertEqual(sorted(p.name for p in (tmp / 'pso/mac').iterdir()),
                         ['applegpu_g14s-prewarm-00.keys', 'applegpu_g14s-prewarm-00.mtl4a', 'applegpu_g14s-prewarm-01.keys', 'applegpu_g14s-prewarm-01.mtl4a',
                          'applegpu_g14s-prewarm-02.keys', 'applegpu_g14s-prewarm-02.mtl4a', 'applegpu_g14s.mtl4a', 'prewarm.tsv'])
        self.assertEqual(os.stat(tmp / 'pso/mac/applegpu_g14s-prewarm-01.mtl4a').st_ino, os.stat(tmp / 'pso/mac-prewarm/applegpu_g14s-prewarm-01.mtl4a').st_ino)
        self.tool_env = None
        for f in (tmp / 'pso/mac').glob('*-prewarm-*'): f.unlink()
        o, _ = self.pack_cmd(work=tmp, prebake=True, profile={'depth_mode': 'zero'})
        self.assertIsNone(self.tool_env); self.assertEqual(len(list((tmp / 'pso/mac').glob('*-prewarm-*.mtl4a'))), 3)
        self.assertTrue(any('prewarm pipelines: reused' in m for m in self.said))
        o, _ = self.pack_cmd(work=tmp, prebake=True)
        self.assertNotIn('DM_PSO_PREBUILD_DEPTH', self.tool_env or {})
        (tmp / 'profile/pso_manifest.tsv').write_text('M\t-\t00cc\n')
        self.tool_env = None; self.pack_cmd(work=tmp, prebake=True); self.assertIsNotNone(self.tool_env)

    def test_prebake_leaves_its_files_in_place(self):
        # the packer keys the archive folder's files by their times, and a link made again has a new change time: an unchanged build must leave the links in place
        tmp = self.prebake_work(); pso, made = tmp / 'pso/mac', tmp / 'pso/mac-prewarm'
        self.pack_cmd(work=tmp, prebake=True, lib_hashes=self.lib_hashes)
        state = lambda: {p.name: (p.stat().st_ino, p.stat().st_ctime_ns) for p in pso.iterdir() if '-prewarm-' in p.name or p.name == 'prewarm.tsv'}
        before = state(); self.assertEqual(len(before), 7); time.sleep(0.02)
        self.tool_env = None; self.pack_cmd(work=tmp, prebake=True); self.assertIsNone(self.tool_env)
        self.assertEqual(state(), before)
        (pso / 'applegpu_g14s-prewarm-07.mtl4a').write_bytes(b'an earlier build')
        other = pso / 'applegpu_g14s-prewarm-01.mtl4a'; other.unlink(); other.write_bytes(b'other')
        copy = pso / 'applegpu_g14s-prewarm-02.keys'; copy.unlink(); shutil.copyfile(made / copy.name, copy); kept = copy.stat().st_ino
        self.pack_cmd(work=tmp, prebake=True)
        self.assertFalse((pso / 'applegpu_g14s-prewarm-07.mtl4a').exists())
        self.assertEqual(other.stat().st_ino, (made / other.name).stat().st_ino)
        self.assertEqual(copy.stat().st_ino, kept)
        rest = lambda d: {n: v for n, v in d.items() if n not in (other.name, copy.name)}
        self.assertEqual(rest(state()), rest(before))
        (tmp / 'profile/pso_manifest.tsv').write_text('S\tk\t0\n')
        self.pack_cmd(work=tmp, prebake=True)
        self.assertEqual(sorted(p.name for p in pso.iterdir()), ['applegpu_g14s.mtl4a'])

    def test_prebake_shader_inputs_in_folder_and_image(self):
        # A new inputs stamp (dmsh_chain.inputs) runs the prebake again, whether the library is a folder or an image.
        for packed in (False, True):
            with self.subTest(packed=packed):
                tmp = self.prebake_work(); lib = tmp / 'shader/cache/b-0123456789ab'
                (lib / 'inputs.tsv').write_text('game\tfixture\ninputs\tbefore\n')
                if packed: self.assertTrue(nsp.shader_lib.pack(lib, say=lambda _: None))
                self.pack_cmd(work=tmp, prebake=True)
                self.assertIsNotNone(self.tool_env)
                self.tool_env = None
                self.pack_cmd(work=tmp, prebake=True)
                self.assertIsNone(self.tool_env)
                if packed: nsp.shader_lib.expand(lib)
                (lib / 'inputs.tsv').write_text('game\tfixture\ninputs\tafter\n')
                if packed: self.assertTrue(nsp.shader_lib.pack(lib, say=lambda _: None))
                self.pack_cmd(work=tmp, prebake=True)
                self.assertIsNotNone(self.tool_env)

    def test_prebake_other_gpus(self):   # --gpu naming more GPUs: the tool's pipelines scripts become each one's prewarm archives, through metal-tt
        tmp = self.prebake_work()
        o, _ = self.pack_cmd(work=tmp, prebake=True, gpus='g14s,g15s', lib_hashes=self.lib_hashes)
        names = sorted(p.name for p in (tmp / 'pso/mac').iterdir())
        self.assertEqual([n for n in names if n.startswith('applegpu_g15s')], ['applegpu_g15s-prewarm-00.keys', 'applegpu_g15s-prewarm-00.mtl4a', 'applegpu_g15s-prewarm-01.keys', 'applegpu_g15s-prewarm-01.mtl4a',
                                                                        'applegpu_g15s-prewarm-02.keys', 'applegpu_g15s-prewarm-02.mtl4a', 'applegpu_g15s.mtl4a'])
        for i in range(3):   # with this Mac's index of the same period, the file leads the lookup over an earlier build's device files
            self.assertEqual((tmp / f'pso/mac/applegpu_g15s-prewarm-{i:02d}.keys').read_bytes(), (tmp / f'pso/mac/applegpu_g14s-prewarm-{i:02d}.keys').read_bytes())
        self.assertEqual([n for n in names if not n.startswith('applegpu_')], ['prewarm.tsv'])
        self.assertEqual(len(self.metal_tt), 3)
        c = self.metal_tt[0]
        self.assertEqual((c[4], c[5], c[6], c[7]), ('-arch', 'applegpu_g15s', '-macos-version-min', '26.0'))
        self.assertEqual((Path(c[8]).name, Path(c[10]).name), ('prewarm-00.mtl4-json', 'applegpu_g15s-prewarm-00.mtl4a'))
        script = json.loads((tmp / 'pso/mac-prewarm/prewarm-02.mtl4-json').read_text())
        self.assertEqual([Path(lib['path']).name for lib in script['libraries']], [h + '.metallib' for h in self.lib_hashes])
        self.assertEqual(Path(script['libraries'][1]['path']).parent, tmp / 'pso/mac-prewarm/libraries')
        self.assertFalse((tmp / 'pso/mac-prewarm/libraries').exists())
        self.assertTrue(any('prewarm pipelines for applegpu_g15s: 3 of 3 files' in m for m in self.said))
        self.metal_tt.clear(); self.tool_env = None
        for f in (tmp / 'pso/mac').glob('*-prewarm-*'): f.unlink()
        self.pack_cmd(work=tmp, prebake=True, gpus='g14s,g15s', lib_hashes=self.lib_hashes)
        self.assertEqual((self.tool_env, self.metal_tt, len(list((tmp / 'pso/mac').glob('applegpu_g15s-prewarm-*.mtl4a')))), (None, [], 3))
        (tmp / 'pso/mac/applegpu_g15s.mtl4a').unlink()
        self.pack_cmd(work=tmp, prebake=True, gpus='g14s', lib_hashes=self.lib_hashes)
        self.assertEqual((self.tool_env, self.metal_tt), (None, []))
        self.assertEqual(list((tmp / 'pso/mac').glob('applegpu_g15s-*')) + list((tmp / 'pso/mac-prewarm').glob('applegpu_g15s-*')), [])

    @unittest.skipUnless(shutil.which('xcrun'), 'needs Xcode and Metal')
    def test_prebake_other_gpus_cut_library(self):   # metal-tt needs a library of its own for a specialized function that is not its library's first (main0_z)
        tmp = Path(tempfile.mkdtemp(dir=TEST_ROOT)); self.addCleanup(shutil.rmtree, tmp)
        src = '#include <metal_stdlib>\nusing namespace metal;\nconstant bool dm_border_off [[function_constant(216)]];\nstruct V { float4 p [[position]]; };\n' + ''.join(
            'vertex V %s(uint id [[vertex_id]]) { V o; o.p = float4(float(id), 0, is_function_constant_defined(dm_border_off) && dm_border_off ? %d.5 : 1, 1); return o; }\n' % (e, n)
            for n, e in enumerate(('main0', 'main0_z')))
        (tmp / 'v.metal').write_text(src)
        r = subprocess.run(['xcrun', '-sdk', 'macosx', 'metal', '-c', str(tmp / 'v.metal'), '-o', str(tmp / 'v.air')], capture_output=True, text=True)
        if r.returncode: self.skipTest('no Metal compiler: ' + r.stderr[-200:])
        lib = tmp / 'lib'; lib.mkdir()
        subprocess.run(['xcrun', '-sdk', 'macosx', 'metallib', str(tmp / 'v.air'), '-o', str(lib / 'v_bp.metallib')], check=True, capture_output=True)
        h = hashlib.sha256((lib / 'v_bp.metallib').read_bytes()).hexdigest().upper()
        fds = [{'label': 'A' * 64, 'name': 'main0', 'library': h}, {'label': 'B' * 64, 'name': 'main0_z', 'library': h}]
        out = tmp / 'out'; out.mkdir()
        (out / 'prewarm-00.mtl4-json').write_text(json.dumps({'libraries': [{'label': h, 'path': '_Path_not_available_for_lib_from_data_with_UUID_' + h}], 'function_descriptors': {
            'library_function_descriptors': fds, 'specialized_function_descriptors': [{'label': 'S' + str(i), 'function_descriptor': 'fnd:' + f['label']} for i, f in enumerate(fds)]}}))
        sys.path.insert(0, str(REPO / 'dm/gfx/tools')); import pso_offline as po
        real = nsp.prewarm_script_libraries(out, [out / 'prewarm-00.mtl4-json'], lib, po)
        d = json.loads((out / 'prewarm-00.mtl4-json').read_text())
        self.assertEqual({f['name']: f['library'] for f in d['function_descriptors']['library_function_descriptors']}, {'main0': h, 'main0_z': h + '@main0_z'})
        self.assertEqual({x['label']: Path(x['path']).name for x in d['libraries']}, {h: h + '.metallib', h + '@main0_z': h + '@main0_z.metallib'})
        self.assertEqual(po.constants(real / (h + '@main0_z.metallib')), {'main0_z': ('dm_border_off',)})

    def test_prebake_other_gpus_failures(self):   # a period whose build fails for a GPU, or a missing library, leaves those pipelines to that GPU's first start
        tmp = self.prebake_work()
        self.pack_cmd(work=tmp, prebake=True, gpus='g14s,g15s,g17s', lib_hashes=self.lib_hashes, metal_tt_fail='applegpu_g15s')
        names = sorted(p.name for p in (tmp / 'pso/mac').iterdir())
        self.assertEqual([n for n in names if n.startswith('applegpu_g15s-')], [])
        self.assertEqual(len([n for n in names if n.startswith('applegpu_g17s-prewarm-') and n.endswith('.mtl4a')]), 3)
        self.assertTrue(any('prewarm pipelines for applegpu_g15s: metal-tt failed on prewarm-00.mtl4-json, prewarm-01.mtl4-json, prewarm-02.mtl4-json' in m for m in self.said))
        self.assertFalse((tmp / 'pso/mac-prewarm.key').exists())
        shutil.rmtree(tmp / 'pso'); self.metal_tt.clear()
        self.pack_cmd(work=tmp, prebake=True, gpus='g14s,g15s', lib_hashes=self.lib_hashes, metal_tt_fail=('applegpu_g15s', 'prewarm-01'))
        self.assertEqual(sorted(p.name for p in (tmp / 'pso/mac').glob('applegpu_g15s-*')),
                         ['applegpu_g15s-prewarm-00.keys', 'applegpu_g15s-prewarm-00.mtl4a', 'applegpu_g15s-prewarm-02.keys', 'applegpu_g15s-prewarm-02.mtl4a'])
        self.assertFalse((tmp / 'pso/mac-prewarm.key').exists())
        self.tool_env = None; self.metal_tt.clear()
        self.pack_cmd(work=tmp, prebake=True, gpus='g14s,g15s', lib_hashes=self.lib_hashes)
        self.assertIsNone(self.tool_env); self.assertEqual(len(self.metal_tt), 3)
        self.assertEqual(len(list((tmp / 'pso/mac').glob('applegpu_g15s-prewarm-*.mtl4a'))), 3); self.assertTrue((tmp / 'pso/mac-prewarm.key').exists())
        shutil.rmtree(tmp / 'pso'); self.metal_tt.clear()
        self.pack_cmd(work=tmp, prebake=True, gpus='g14s,g15s', lib_hashes=['0' * 64])
        self.assertEqual(self.metal_tt, []); self.assertEqual(len(list((tmp / 'pso/mac').glob('applegpu_g14s-prewarm-*.mtl4a'))), 3)
        self.assertTrue(any('are not in' in m and 'those GPUs build them on their first start' in m for m in self.said))
        shutil.rmtree(tmp / 'pso'); self.metal_tt.clear()
        self.pack_cmd(work=tmp, prebake=True, gpus='g14s,g15s', scripts=False)
        self.assertEqual(self.metal_tt, []); self.assertEqual(len(list((tmp / 'pso/mac').glob('applegpu_g14s-prewarm-*.mtl4a'))), 3)

    def test_prebake_skipped_or_failed(self):   # no list rows, no pipeline archive or a failed tool leave the app as it was
        tmp = self.prebake_work()
        (tmp / 'profile/pso_manifest.tsv').write_text('S\tk\t0\nC\tc\n')
        self.pack_cmd(work=tmp, prebake=True); self.assertIsNone(self.tool_env)
        self.assertTrue(any('prewarm pipelines: none' in m for m in self.said))
        (tmp / 'profile/pso_manifest.tsv').write_text('R\t00aa\n')
        o, _ = self.pack_cmd(work=tmp, prebake=True, gpus='none'); self.assertIsNone(self.tool_env); self.assertNotIn('--pso', o)
        shutil.rmtree(tmp / 'pso', ignore_errors=True)
        o, _ = self.pack_cmd(work=tmp, prebake=True, prebake_fail=True)
        self.assertEqual(o['--pso'], str(tmp / 'pso/mac')); self.assertEqual([p.name for p in (tmp / 'pso/mac').glob('*prewarm*')], [])
        self.assertFalse((tmp / 'pso/mac-prewarm').exists()); self.assertTrue(any('prewarm pipelines: the host' in m for m in self.said))

    def test_prebake_option(self):
        self.assertTrue(nsp.parse_args(['--platform', 'mac-app', '--prebake']).prebake)
        self.assertIsNone(nsp.parse_args(['--platform', 'mac-app']).prebake)

    def test_pso_archive_failure_is_a_warning(self):   # without the archive the app builds the bases on its first start
        tmp = Path(tempfile.mkdtemp(dir=TEST_ROOT)); self.addCleanup(shutil.rmtree, tmp)
        (tmp / 'profile').mkdir(); (tmp / 'profile/shader_pairs.tsv').write_text('v\tf\n')
        o, _ = self.pack_cmd(work=tmp, pso_fail=True)
        self.assertNotIn('--pso', o)
        self.assertIn(mock.call('failed, the app is packed without one', warn=True), self.prog.end.call_args_list)
        self.assertNotIn(mock.call(ok=False), self.prog.end.call_args_list)
        self.assertTrue(any(m.startswith('[RED] pipeline archive: pso_offline.py failed') for m in self.said))
        self.assertFalse((tmp / 'pso/mac').exists())

    def test_run_not_fatal_returns_the_exit_code(self):
        log = Path(tempfile.mkdtemp(dir=TEST_ROOT)); self.addCleanup(shutil.rmtree, log)
        with mock.patch.object(nsp, 'PROG', mock.Mock()) as prog:
            self.assertEqual(nsp.run([sys.executable, '-c', 'print("last"); raise SystemExit(3)'], log / 'x.log', fatal=False), 3)
            self.assertNotIn(mock.call(ok=False), prog.end.call_args_list)
            self.assertIn('last', prog.say.call_args[0][0])
            self.assertEqual(nsp.run([sys.executable, '-c', 'pass'], log / 'x.log'), 0)
            with self.assertRaises(nsp.BuildError): nsp.run([sys.executable, '-c', 'raise SystemExit(3)'], log / 'x.log')


class SeenShaders(unittest.TestCase):   # --seen-shaders: the keys, the partial library beside the full one
    CHAIN = '0123456789ab'

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(dir=TEST_ROOT)); self.addCleanup(shutil.rmtree, self.tmp)
        self.sh = self.tmp / 'shader'; self.sh.mkdir(); self.logs = self.tmp / 'logs'; self.ran = []; self.said = []
        self.g = types.SimpleNamespace(table=lambda n: self.tmp / n, dir=self.tmp, id='G', get=lambda k, d=None: d)
        (self.tmp / 'shader_map.tsv').write_text('# c\npackage\tindex\tstage\tkey\tsource\n' + ''.join(f'p.bin\t{i}\tvs\t{k}\tsrc\n' for i, k in enumerate(self.keys('a', 'b', 'c', 'd'))))
        (self.tmp / 'shader_seen.tsv').write_text('# the keys\nkey\tstage\n' + ''.join(f'{k}\tpixel\n' for k in self.keys('a', 'f')))
        for cm in (mock.patch.object(nsp, 'run', self.fake_run), mock.patch.object(nsp, 'PROG', mock.Mock()), mock.patch.object(nsp, 'say', self.said.append),
                   mock.patch.object(nsp, 'fingerprint', lambda *a, **k: repr(a)), mock.patch.object(nsp, 'chain_of', lambda repo: self.CHAIN), mock.patch.object(nsp, 'shader_regressions', self.no_call('shader_regressions'))):
            cm.__enter__(); self.addCleanup(cm.__exit__, None, None, None)

    @staticmethod
    def keys(*letters): return [c * 16 for c in letters]

    def no_call(self, what): return lambda *a, **k: self.ran.append([what])

    def fake_run(self, cmd, log, env=None, cwd=None, on_line=None):   # own_compilers.py <pkg> <out> [keys], which leaves one library
        self.ran.append(([str(c) for c in cmd], env))
        log.parent.mkdir(exist_ok=True); log.write_text('shaders 1: ok 1\n')
        d = Path(cmd[3]) / f'b-{self.CHAIN}'; d.mkdir(parents=True, exist_ok=True); (d / 'k_b.metallib').write_bytes(b'x')
        if not cmd[4:]: (d / 'inputs.tsv').write_text('inputs\tI\n')

    def seen(self, *logs): return nsp.seen_keys(self.g, self.sh, logs)

    def build(self, seen=None, pkg='P'):
        self.ran.clear()
        return nsp.build_shaders(sys.executable, REPO, self.sh, REPO / 'dm/gfx/tools/dmsh_xlate_bin/dmsh_xlate', {'WORK': str(self.tmp)}, self.logs, self.g, pkg, seen=seen)

    def test_option(self):
        self.assertTrue(nsp.parse_args(['--seen-shaders']).seen_shaders); self.assertFalse(nsp.parse_args(['--no-seen-shaders']).seen_shaders)
        self.assertIsNone(nsp.parse_args([]).seen_shaders); self.assertFalse(nsp.SEEN_SHADERS)

    def test_keys_from_the_list_and_the_logs(self):
        a, b, c, d = self.keys('a', 'b', 'c', 'd')
        log = self.tmp / 'host.log'; log.write_text(f'[dm] [nvn-mtl] [RED] shader {b} (pixel) failed to load: build the shaders\n[dm] [nvn-mtl] [RED] failed to load shader {c}_b: cannot open /x/{c}_b.metallib\n'
                                                     f'[dm] [RED] failed to load shader {"e" * 16}_b: cannot open\n[RED] failed to load the readable-tile version {d}_b\n')
        self.assertEqual(self.seen(log, self.tmp / 'no-such.log'), [a, b, c])
        self.assertEqual((self.sh / 'partial-keys.txt').read_text().split(), [a, b, c])
        self.assertTrue(any('3 of 4 shaders' in m and 'the rest will not draw' in m and '2 that earlier runs reported' in m for m in self.said))

    def test_earlier_additions_stay(self):   # a shader that loads no longer shows in the next log
        a, b, c = self.keys('a', 'b', 'c')
        log = self.tmp / 'host.log'; log.write_text(f'[RED] shader {b} (pixel) failed to load: x\n'); self.assertEqual(self.seen(log), [a, b])
        log.write_text(f'[RED] shader {c} (pixel) failed to load: x\n'); self.assertEqual(self.seen(log), [a, b, c])

    def test_no_key_stops(self):   # the builder takes no keys for the whole map
        (self.tmp / 'shader_seen.tsv').write_text('key\tstage\n' + self.keys('f')[0] + '\tpixel\n')
        with self.assertRaisesRegex(nsp.BuildError, 'build the whole map, without --seen-shaders'): self.seen()

    def test_logs_read(self):
        with mock.patch.dict(os.environ, {'HOME': '/h'}):
            self.assertEqual(nsp.seen_logs(Path('/w'), 0x0400A3A01EE4C000), (Path('/w/run/host.log'), Path('/h/Library/Logs/NativeNavi/0400A3A01EE4C000.log'), Path('/h/Library/Logs/NativeNavi/0400A3A01EE4C000.prev.log')))

    def test_partial_library(self):
        a, b = self.keys('a', 'b')
        old = self.sh / 'partial/b-000000000000'; old.mkdir(parents=True); (old / 'old_b.metallib').write_bytes(b'x')
        with mock.patch.object(nsp, 'chain_tables', self.no_call('chain_tables')), mock.patch.object(nsp, 'prune_stale_chains', self.no_call('prune_stale_chains')), mock.patch.object(nsp, 'prune_shader_cache', self.no_call('prune_shader_cache')), \
             mock.patch.object(nsp, 'stale_shaders', self.no_call('stale_shaders')):
            self.assertEqual(self.build([a, b]), self.sh / 'partial')
            self.assertEqual(len(self.ran), 1, self.ran)
            cmd, env = self.ran[0]
            self.assertEqual(cmd[2:], [str(self.sh / 'pkg'), str(self.sh / 'partial'), a, b])
            self.assertEqual(env['DMSH_CAS'], str(self.sh / 'cache')); self.assertNotIn('IOSOUT', env); self.assertNotIn('DMSH_TARGETS', env)
            self.assertTrue(Path(env['DMSH_CAS']).is_dir())   # a missing path would be opened as a database file
            self.assertFalse(old.exists()); self.assertTrue((self.sh / f'partial/b-{self.CHAIN}/k_b.metallib').is_file())
            self.assertFalse((self.sh / f'partial/b-{self.CHAIN}/inputs.tsv').exists()); self.assertFalse((self.tmp / 'c1_full.tsv').exists())   # no stamp: unlisted shaders are not proven safe
            self.assertEqual(self.build([a, b]), self.sh / 'partial'); self.assertEqual(self.ran, [])
            self.build([a]); self.assertEqual(self.ran[0][0][4:], [a])
            self.build([a], 'Q'); self.assertEqual(len(self.ran), 1)

    def test_full_library_untouched_by_a_partial_build(self):
        a, = self.keys('a')
        lib = self.sh / f'cache/b-{self.CHAIN}'; lib.mkdir(parents=True); (lib / 'k_b.metallib').write_bytes(b'x'); (lib / 'inputs.tsv').write_text('inputs\tI\n')
        kmac = self.sh / f'mac-b-{self.CHAIN}.key'; kmac.write_text('K\nnote\n')
        self.build([a])
        self.assertEqual(kmac.read_text(), 'K\nnote\n'); self.assertTrue((lib / 'inputs.tsv').is_file()); self.assertTrue((lib / 'k_b.metallib').is_file())

    def test_full_build_mentions_it_and_replaces_the_partial_library(self):
        self.build(self.keys('a'))
        self.assertFalse(any('--seen-shaders builds only' in m for m in self.said))
        with mock.patch.object(nsp, 'chain_tables', lambda *a: True), mock.patch.object(nsp, 'stale_shaders', lambda *a: None), mock.patch.object(nsp, 'prune_stale_chains'), mock.patch.object(nsp, 'prune_shader_cache'):
            self.assertEqual(self.build(), self.sh / 'cache')
        self.assertEqual(self.ran[0][0][2:], [str(self.sh / 'pkg'), str(self.sh / 'cache')])
        self.assertNotIn('DMSH_CAS', self.ran[0][1])
        self.assertTrue(any('building the whole shader map, 4 shaders' in m and '--seen-shaders builds only the 2' in m for m in self.said))
        self.assertFalse((self.sh / 'partial').exists())

    def test_full_build_recovers_a_cache_written_at_the_folder_path(self):
        cache, name = self.sh / 'cache', 'metallib/mac/abcd.metallib'
        old = nsp.shader_cache.Store(cache)
        try: old.put(name, b'compiled')
        finally: old.close()
        with mock.patch.object(nsp, 'chain_tables', lambda *a: True), mock.patch.object(nsp, 'stale_shaders', lambda *a: None), mock.patch.object(nsp, 'prune_stale_chains'), mock.patch.object(nsp, 'prune_shader_cache'):
            self.assertEqual(self.build(), cache)
        self.assertFalse((self.sh / 'partial-cache.db').exists())
        current = nsp.shader_cache.for_chain(cache, self.CHAIN)
        try: self.assertEqual(current.get(name), b'compiled')
        finally: current.close()

    def test_full_build_of_a_game_without_a_list_says_nothing(self):
        (self.tmp / 'shader_seen.tsv').unlink()
        with mock.patch.object(nsp, 'chain_tables', lambda *a: True), mock.patch.object(nsp, 'stale_shaders', lambda *a: None), mock.patch.object(nsp, 'prune_stale_chains'), mock.patch.object(nsp, 'prune_shader_cache'):
            self.build()
        self.assertFalse(any('--seen-shaders' in m for m in self.said))

    def run_cmd(self, **kw):
        game = self.tmp / 'ex'; game.mkdir(exist_ok=True); (game / 'RomFS').mkdir(exist_ok=True)
        return nsp.mac_run(self.tmp, game, self.tmp / 'patched', self.tmp / 'dmhost', self.tmp / 'font', self.sh / 'partial', None, 'en-US', {}, self.logs, self.g, **kw)

    def test_run_command(self):   # keeps its log for the next partial build; the bases go into an archive of their own, its stamp cleared
        self.assertNotIn('tee', self.run_cmd()); self.assertNotIn('DM_PSO_ARCHIVE', self.run_cmd())
        stamp = self.tmp / 'run/pso_archive_partial/prebuilt.tsv'; stamp.parent.mkdir(parents=True); stamp.write_text('chain\n')
        cmd = self.run_cmd(partial=True)
        self.assertTrue(cmd.endswith(f'2>&1 | tee {self.tmp}/run/host.log')); self.assertIn(f'DM_PSO_ARCHIVE={self.tmp}/run/pso_archive_partial', cmd); self.assertFalse(stamp.exists())

    def test_pack_takes_the_partial_folder(self):   # the app and its pipeline archive read b-<chain> of the folder build_shaders returned
        ran = []
        def fake_run(cmd, log, env=None, cwd=None, on_line=None, fatal=True):
            ran.append([str(c) for c in cmd])
            if str(cmd[1]).endswith('settings.py'): Path(cmd[-1]).write_text('{}')
            if str(cmd[1]).endswith('pso_offline.py'):
                o = Path(cmd[cmd.index('--out') + 1]); o.mkdir(parents=True, exist_ok=True); (o / 'applegpu_g14s.mtl4a').write_bytes(b'a')
            if on_line: (self.tmp / 'G.app/Contents/MacOS').mkdir(parents=True, exist_ok=True); (self.tmp / 'G.app/Contents/MacOS/dmhost').write_bytes(b'x')
        (self.tmp / 'shader_pairs.tsv').write_text('v\tf\n')
        with mock.patch.object(nsp, 'run', fake_run), mock.patch.object(nsp, 'mac_gpu_arch', lambda *a: 'applegpu_g14s'):
            nsp.mac_app(sys.executable, REPO, self.tmp / 'G.app', 0x01008CF01BAAC000, self.tmp, self.tmp / 'ex', self.tmp / 'patched', self.tmp / 'dmhost', self.tmp / 'font', self.sh / 'partial',
                        None, 'en-US', self.g, 'Game', '1.0.0', 'org.x', None, '', {}, self.tmp)
        lib = str(self.sh / f'partial/b-{self.CHAIN}')
        pso = next(c for c in ran if c[1].endswith('pso_offline.py')); pack = ran[-1]
        self.assertEqual(pso[pso.index('--msl') + 1], lib); self.assertEqual(pack[pack.index('--msl') + 1], lib)


if __name__ == '__main__':
    unittest.main()
