"""CI builds with the toolchain the project supports: the Xcode that .github/workflows/tests.yml names in DEVELOPER_DIR is the one README tells players to install and the NSP
script names beside dmsh_chain.lock, and every macOS job of every workflow runs on the GitHub image of that Xcode (xcode-<major>) with that DEVELOPER_DIR. The host job
compares the image's Metal compiler with the lock itself (own_compilers.py --check-metal); this test keeps the names in step (own_compilers.py's stop message too), so raising
the toolchain is one change in all of them. No Xcode or network needed."""
from pathlib import Path
import re
import unittest

REPO = Path(__file__).resolve().parents[3]


class Toolchain(unittest.TestCase):
    def setUp(self):
        self.workflow = (REPO / '.github/workflows/tests.yml').read_text()
        m = re.search(r'DEVELOPER_DIR: /Applications/Xcode_(\d+\.\d+)\.app/Contents/Developer', self.workflow)
        if m is None: self.fail('tests.yml: DEVELOPER_DIR names no /Applications/Xcode_<version>.app')
        self.xcode = m.group(1)

    def test_every_macos_job_runs_on_that_xcodes_image(self):
        self.assertTrue(re.findall(r'runs-on: (\S+)', self.workflow), 'tests.yml: no runs-on')
        image = f'xcode-{self.xcode.split(".")[0]}'
        for wf in sorted((REPO / '.github/workflows').glob('*.yml')):
            text = wf.read_text()
            mac = {r for r in re.findall(r'runs-on: (\S+)', text) if r.startswith(('macos-', 'xcode-'))}
            with self.subTest(workflow=wf.name):
                if mac: self.assertEqual(sorted(mac), [image], f'{wf.name}: every macOS job runs on {image} (Xcode {self.xcode})')
                for d in re.findall(r'DEVELOPER_DIR: (\S+)', text):
                    self.assertEqual(d, f'/Applications/Xcode_{self.xcode}.app/Contents/Developer', f'{wf.name}: DEVELOPER_DIR is not tests.yml\'s Xcode {self.xcode}')
                if mac: self.assertIn('DEVELOPER_DIR: ', text, f'{wf.name}: a macOS job without DEVELOPER_DIR builds with the image\'s default Xcode')

    def test_readme_names_the_same_xcode(self):
        readme = (REPO / 'README.md').read_text()
        named = re.findall(r'\[Xcode\]\([^)]*\) (\d+\.\d+)', readme)
        self.assertEqual(set(named), {self.xcode}, f'README.md: the Xcode to install is not CI\'s {self.xcode}')
        self.assertEqual(set(re.findall(r'Xcode[ -](\d+\.\d+)', readme)), {self.xcode}, f'README.md: an Xcode it names (the side-by-side one too) is not CI\'s {self.xcode}')

    def test_metal_stop_names_the_same_xcode(self):   # own_compilers.py's stop message: the Xcode to install and select
        named = re.findall(r"XCODE_VERSION = '(\d+\.\d+)'", (REPO / 'dm/gfx/tools/own_compilers.py').read_text())
        self.assertEqual(named, [self.xcode], f'dm/gfx/tools/own_compilers.py: XCODE_VERSION is not CI\'s {self.xcode}')

    def test_nsp_script_names_the_same_xcode(self):
        named = re.findall(r'Xcode (\d+\.\d+)', (REPO / 'scripts/build_app.py').read_text())
        self.assertTrue(named, 'scripts/build_app.py names no Xcode version')
        self.assertEqual(set(named), {self.xcode}, f'scripts/build_app.py: the tested Xcode is not CI\'s {self.xcode}')

    def test_chain_lock_has_no_missing_tools(self):   # tool_lock.py --update-lock without MetalToolchain must not commit 'missing' into dmsh_chain.lock
        lock = dict(l.split('\t', 1) for l in (REPO / 'dm/gfx/tools/dmsh_chain.lock').read_text().splitlines() if '\t' in l and not l.startswith('#'))
        for key in ('dmsh_xlate', 'xlate_source', 'spirv-cross', 'metal_macosx'):
            self.assertIn(key, lock)
            self.assertNotEqual(lock[key], 'missing', f'dm/gfx/tools/dmsh_chain.lock: {key} is missing')
            if key.startswith('metal_'): self.assertIn('metal version', lock[key], f'dm/gfx/tools/dmsh_chain.lock: {key} is not a Metal compiler version')


if __name__ == '__main__':
    unittest.main()
