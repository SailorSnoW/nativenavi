#!/usr/bin/env python3
# Regression harness for changes to the chain, the host or the tools, on this Mac's builds of the game (CI has no game files and no Metal 4): compares a BASELINE
# revision with a CANDIDATE; the report holds only numbers, hashes, shader keys, normalized [RED] texts and timings (docs/development.md#the-regression-harness).
#
# Usage: python3 scripts/regress.py check    [--baseline REV] [--candidate REV|worktree] [--quick] [--games ID,...] [--no-smoke] [--out DIR]
#        python3 scripts/regress.py baseline [--rev REV] [--quick] [--games ID,...] [--runs N]
#        python3 scripts/regress.py chain    [--baseline REV] [--candidate REV|worktree] [--games ID,...]          (static checks only)
#        python3 scripts/regress.py list                                                                       (games, routes, baselines, last green chain)
#        python3 scripts/regress.py capture  [--rev REV] [--games ID,...] [--repeat N]                     (each route's capture frame and its replay noise)
#        python3 scripts/regress.py replay   [--baseline REV] [--candidate REV|worktree] [--games ID,...] [--repeat N]   (those captures replayed by two revisions)
#   REV: a git revision; worktree = this checkout, uncommitted and untracked files included. check: baseline = merge base of HEAD and main, candidate = worktree;
#   baseline: --rev main. Each revision is checked out once into <root>/trees/<id> (git worktree); its chain, host and rewriter are used.
#   --root (REGRESS_ROOT; required): trees and public reports; game-derived files stay in <game folder>/<id>-work/regress/.
#   --games-dir (REGRESS_GAMES; required): the folder of the game folders, each with its <id>_build (build_app.py --platform mac). A build takes part when dm/games
#   has its profile and, for runs, a route dm/games/<id>/smoke.tsv. --build (REGRESS_BUILD), in its place: the game's build folder under any name (the launcher's
#   ~/Library/Developer/NativeNavi/Build, a --work-dir); it is the build of the one profile in dm/games, and its harness files go in <that folder>/<id>-work/regress/.
#   REGRESS_SKIP=ID,...: left out unless --games names them. --lock FILE (DM_MEASURE_LOCK): bench.py's lock.
#   --record (check / baseline): a profile with PASS or CHANGED and boot runs without failures gets its row per mode in dm/games/<id>/validated.tsv:
#     quick <TAB> chain=157e1b96c8da commit=4f2a9c01d3+dirty date=2026-10-27 machine=Mac14,6 macos=26.1
#   A red game keeps its row; no route, --no-smoke or a derived profile writes nothing.
#
# Per game:
# 1. Chain (static): each revision's shader build, shader by shader: built or failed (shader_regressions.py's rule; new failing shaders apart), SHA-256 of the MSL, the
#    reflection without chain fields and the variant libraries; kept per chain, package, profile inputs and compilers (prune_chains), cached in DMSH_CAS. Then the
#    vertex / pixel interface of the pipeline bases pso_offline.py would archive: one [[user(locnN)]] mismatch makes metal-tt refuse the whole archive.
# 2. Smoke: the game in the Mac host from a copy of the route's save with its buttons, under a watchdog: the frame it must reach, crash, hang (DM_CTL "dump" into the log,
#    threads sampled into hang_sample.txt), prepare time, new [RED] lines (normalized; shaders missing from the chain build are one kind, MISSING_LIB), frame times
#    (DM_NVN_TSV), peak footprint, screenshot hashes. Full mode runs the pipeline prebuild first (DM_PSO_PREBUILD=tool); --quick does not.
#    Route, dm/games/<id>/smoke.tsv, key <TAB> value: save (a folder of the game folder, `run` = <id>_build/run/save, `new` = empty), keys (DM_KEYS), secs (full run),
#    quick (default 60), reach (<frame>@<seconds>), window (<start> <TAB> <length>: the frame-time window), shots (seconds, comma-separated), hang (seconds without
#    a frame, default 20); secs, quick, reach, window and shots are seconds of play, counted from the first frame, prebuild (on / off, default on), capture (the frame `capture` records).
# 3. Baselines: `baseline` records a revision's runs in regress/baselines/<commit>/; `check` records a missing one first.
# 4. Replay (GPU only): the capture (DM_NVN_CAPTURE, wall clock, DM_PSO_HYBRID=0, no prebuild) replayed --repeat times by each revision's nvn_replay with its libraries.
#    `capture` stores its noise (most pixels a fresh replay differs from the live frame) in regress/captures/. A candidate beyond TOL replay_noise_x × noise while the
#    baseline stays within is a REGRESSION; a capture a revision cannot replay is an ERROR.
#
# report.json and report.md go in --out (default <root>/reports/<date-time>-<command>/). Status, worst first: ERROR (the harness could not check it), NEW-FAIL (what worked
# fails), REGRESSION (new [RED] lines, a screenshot, frame time, memory or prepare time beyond TOL), CHANGED (MSL or numbers differ), PASS; "known": failures the baseline has too.
# Exit status: 0 = no regression, 1 = NEW-FAIL or REGRESSION in some game, 2 = a harness error.
import argparse, collections, concurrent.futures as cf, ctypes, datetime, fcntl, hashlib, importlib.util, json, math, os, re, shutil, signal, struct, subprocess, sys, threading, time, traceback
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None: raise ImportError(f'cannot load {path}')
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    return mod


bench = load_module('bench', REPO / 'scripts/bench.py')
shader_regressions = load_module('shader_regressions', REPO / 'dm/gfx/tools/shader_regressions.py')
proc_group = load_module('proc_group', REPO / 'dm/tools/proc_group.py')
tree_tar = load_module('tree_tar', REPO / 'dm/tools/tree_tar.py')
shader_cache = load_module('shader_cache', REPO / 'dm/tools/shader_cache.py')
shader_lib = load_module('shader_lib', REPO / 'dm/tools/shader_lib.py')
rewrite_outputs = load_module('rewrite_outputs', REPO / 'dm/tools/rewrite_outputs.py')
dmsh_mtlcache = load_module('dmsh_mtlcache', REPO / 'dm/gfx/tools/dmsh_mtlcache.py')
rfs = shader_lib.romfs
ROOT = Path(os.environ.get('REGRESS_ROOT', ''))
GAMES = Path(os.environ.get('REGRESS_GAMES', ''))
BUILD: Path | None = None   # --build
REWRITER = ('dm/tools/patch_nso.py', 'dm/tools/jump_solver.py', 'dm/tools/nso.py', 'dm/tools/nso_code.py', 'dm/tools/nso_asm.py', 'dm/tools/nso_syms.py', 'dm/tools/nso_match.py', 'dm/tools/sdk_patches.py')
HEAVY_EXE = {'clang', 'make', 'xcodebuild', 'ld', 'ld64', 'swift-frontend', 'dotnet', 'metal', 'metal-tt', 'air-tt', 'applegpu-nt', 'dmsh_xlate', 'spirv-cross', 'cargo', 'rustc'}   # jobs that skew a measurement
HEAVY_PY = r'(dmsh_build|shader_split|own_compilers|patch_nso)\.py'
# from runs of one revision against itself
TOL = {'fps_pct': 10.0, 'p99_pct': 30.0, 'p99_ms': 4.0, 'footprint_pct': 15.0, 'footprint_mb': 300.0, 'prepare_s': 10.0, 'prepare_x': 1.5, 'prebuild_x': 1.5, 'prebuild_s': 30.0,
       'dhash_bits': 12, 'rgb_diff': 12.0,
       'replay_noise_x': 2.0,   # a few replays see less than the whole spread
       'missing_libs_x': 2.0, 'missing_libs': 500}


class HarnessError(Exception):
    pass


VALIDATED = 'validated.tsv'
VALIDATED_HEAD = ('# The chain this game was last green on in scripts/regress.py check / baseline --record (one row per mode, the latest of each). Written by the harness, committed with the pull request.\n'
                  '# mode <TAB> chain=<DMSH_CHAIN> commit=<short SHA>[+dirty] date=<UTC day> machine=<model> macos=<version>. No game data.\n')
GREEN = ('PASS', 'CHANGED')


def chain_version(root=None):
    m = re.search(r'#define\s+DMSH_CHAIN\s+"([^"]+)"', (Path(root or REPO) / 'dm/gfx/nvn/dmsh_chain.h').read_text())
    return m.group(1) if m else None


def read_validated(f):
    out = {}
    if Path(f).is_file():
        for line in Path(f).read_text().splitlines():
            if not line.strip() or line.startswith('#') or '\t' not in line: continue
            mode, val = line.split('\t', 1)
            out[mode] = dict(w.split('=', 1) for w in val.split() if '=' in w)
    return out


def record_validated(a, rep, tree, games):
    """Every other game keeps what it had"""
    mode = rep.get('mode')
    if not getattr(a, 'record', False) or mode not in ('quick', 'full'): return []
    v, hw = chain_version(tree.path), rep.get('machine') or {}
    row = {'chain': v, 'commit': tree.commit[:10] + ('+dirty' if tree.dirty else ''), 'date': datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%d'),
           'machine': (hw.get('model') or 'unknown').replace(' ', '_'), 'macos': (hw.get('macos') or 'unknown').replace(' ', '_')}
    written = []
    profiles = {g.id for g in games if not g.derived}
    for gid, gr in rep['games'].items():
        d = REPO / 'dm/games' / gid
        sm = gr.get('smoke') or {}
        runs = sm.get('candidate' if rep['command'] == 'check' else 'baseline') or []
        # a crash or missed frame shared with the baseline is still a failed boot
        if gr['status'] not in GREEN or not runs or any(run_failures(r, sm['route']) for r in runs): continue
        if gid not in profiles or not d.is_dir(): continue
        rows = read_validated(d / VALIDATED); rows[mode] = row
        try:
            (d / VALIDATED).write_text(VALIDATED_HEAD + ''.join(f'{m}\t' + ' '.join(f'{k}={x}' for k, x in rows[m].items()) + '\n' for m in ('quick', 'full') if m in rows))
        except OSError as e:
            raise HarnessError(f'{gid}: could not record {VALIDATED} (the regression report was saved): {e}') from e
        written.append(gid); say(f'  {gid}: recorded green on chain {v} ({mode}) in dm/games/{gid}/{VALIDATED}')
    return written


def say(msg):
    print(msg, flush=True)


def sh(cmd, **kw):
    kw.setdefault('capture_output', True); kw.setdefault('text', True)
    return subprocess.run([str(c) for c in cmd], **kw)


def git(*a, cwd=None):
    r = sh(['git', *a], cwd=REPO if cwd is None else cwd)
    if r.returncode: raise HarnessError(f'git {" ".join(a)}: {r.stderr.strip()[-300:]}')
    return r.stdout.strip()


def sha256_file(p, h=None):
    h = h or hashlib.sha256()
    with rfs.open(p, 'rb') as f:
        while chunk := f.read(1 << 20): h.update(chunk)
    return h


def digest(paths, extra=b'', root=None):
    h = hashlib.sha256(extra)
    for p in paths:
        h.update((Path(p).relative_to(root).as_posix() if root else Path(p).name).encode() + b'\0')
        if rfs.isfile(p): sha256_file(p, h)
        else: h.update(b'missing')
        h.update(b'\0')
    return h.hexdigest()


def disk_free_gb(path='/System/Volumes/Data'):
    st = os.statvfs(path); return st.f_bavail * st.f_frsize / 1e9


def clean_metal_cache():
    m = load_module('clean_metal_cache', REPO / 'scripts/clean_metal_cache.py')
    try: n, size, _, _ = m.clean(say=say)
    except OSError as e: say(f'[RED] Metal build folders not cleaned: {e}'); return
    if n: say(f'Metal build folders: {n} idle ones removed, {size / 1e9:.1f} GB')


def check_disk(min_gb, clean=False):
    """clean: remove Metal's idle build folders first; they go anyway when the disk is under the limit"""
    free = disk_free_gb()
    if clean or free < min_gb: clean_metal_cache(); free = disk_free_gb()
    if free < min_gb: raise HarnessError(f'the internal disk has {free:.1f} GB free, under {min_gb} GB (Metal caches land there): stopped')
    return free



class Tree:
    """A commit, or this checkout's working tree (a stash commit of its tracked changes, its untracked files copied over)"""
    def __init__(self, rev):
        self.rev, self.dirty, untracked, udigest = rev, False, [], ''
        if rev == 'worktree':
            head = git('rev-parse', 'HEAD')
            status = git('status', '--porcelain', '--untracked-files=all')
            self.sha = (git('stash', 'create') or head) if status else head
            untracked = [u for u in git('ls-files', '--others', '--exclude-standard', '-z').split('\0') if u]
            self.dirty = bool(status)
            udigest = digest([REPO / u for u in untracked], root=REPO) if untracked else ''
            self.id = self.sha[:12] + (f'-u{udigest[:8]}' if udigest else '')
            self.commit = head
        else:
            self.sha = git('rev-parse', '--verify', rev + '^{commit}'); self.id = self.sha[:12]; self.commit = self.sha
        self.path = ROOT / 'trees' / self.id
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.parent / f'{self.id}.lock'
        marker = self.path.parent / f'{self.id}.ready'
        with open(lock_path, 'a+') as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            ready = (self.path / '.git').exists()
            if ready and untracked:
                try: ready = marker.read_text().strip() == udigest
                except OSError: ready = False
            if not ready:
                marker.unlink(missing_ok=True)
                tmp = marker.with_name(marker.name + '.part')
                try:
                    shutil.rmtree(self.path, ignore_errors=True)
                    sh(['git', 'worktree', 'prune'], cwd=REPO)
                    git('worktree', 'add', '--detach', str(self.path), self.sha)
                    for u in untracked:
                        dst = self.path / u
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(REPO / u, dst)
                    if untracked:
                        got = digest([self.path / u for u in untracked], root=self.path)
                        if got != udigest:
                            raise HarnessError(f'{self.id}: untracked snapshot changed while copying ({got[:8]} != {udigest[:8]})')
                        tmp.write_text(udigest + '\n')
                        os.replace(tmp, marker)
                except BaseException:
                    tmp.unlink(missing_ok=True)
                    shutil.rmtree(self.path, ignore_errors=True)
                    sh(['git', 'worktree', 'prune'], cwd=REPO)
                    raise

    def py(self, code, env=None, stdin=None):
        r = sh([sys.executable, '-c', code], cwd=self.path, env=env, input=stdin)
        if r.returncode: raise HarnessError(f'{self.id}: {r.stderr.strip()[-400:]}')
        return r.stdout.strip()

    def describe(self):
        return {'rev': self.rev, 'sha': self.commit, **({'dirty': True, 'snapshot': self.sha} if self.dirty else {})}



def game_root(g):
    return g.folder / f'{g.id}-work' / 'regress'


class Game:
    def __init__(self, folder, build, gid=None):   # gid: a build folder not named after its title (--build), which is then its own game folder
        self.folder, self.build, self.id = folder, build, (gid or build.name[:16]).upper()
        self.name = re.sub(r'\s*\[[0-9A-Fa-f]{16}\]\s*$', '', folder.name)
        # a version whose unpacked files were removed (a build folder trimmed to one version keeps the other's patched_v<N> tables) cannot run
        rewritten = list(build.glob('patched_v*'))
        self.patched = bench.newest([p for p in rewritten if (build / 'extract' / p.name.removeprefix('patched_')).is_dir()] or rewritten)
        self.ver = self.patched.name.removeprefix('patched_') if self.patched else None
        self.split = (build / 'shader/pkg').is_dir()
        # the build's own profile only when the packing script derived it
        own = build / 'profile' / self.id
        self.derived = (own / 'game.tsv').is_file() and (build / 'profile' / f'{self.id}.derived.key').is_file()

    def romfs(self):
        r = bench.rfs.source(self.build / 'extract' / self.ver)
        return r if r.is_dir() else bench.rfs.source(bench.newest(self.build.glob('extract/v*')))

    def route(self):
        f = REPO / 'dm/games' / self.id / 'smoke.tsv'
        if not f.is_file() and self.derived: f = self.build / 'profile' / self.id / 'smoke.tsv'
        return read_route(f) if f.is_file() else None

    def env(self, tree):   # shader tools write profile tables: a copy keeps the revision tree and the player's build untouched
        env = dict(os.environ, DM_GAME=self.id)
        prof = self.profile_dir(tree)
        env.update(DM_GAMES_DIR=str(prof.parent), DM_GAMES_FIRST='1')
        if not (prof / 'pso_pairs.tsv').is_file():
            pairs = self.build / 'shader/pso_pairs.tsv'
            if pairs.is_file(): env['DM_PSO_PAIRS'] = str(pairs)
        return env

    def profile_dir(self, tree):
        src = (self.build / 'profile' if self.derived else tree.path / 'dm/games') / self.id
        skip = {VALIDATED}   # validated.tsv is a result, not an input
        # a shader-only derived profile links the checkout's patches.py (build_app.py derive_profile): a copy under DM_GAMES_DIR would claim the tree's builds a second time
        if self.derived and (src / 'patches.py').is_symlink(): skip.add('patches.py')
        key = digest(sorted(p for p in src.glob('*') if p.is_file() and p.name not in skip))[:16]
        dst = game_root(self) / 'profiles' / key / self.id
        if not (dst / 'game.tsv').is_file(): shutil.copytree(src, dst, ignore=shutil.ignore_patterns(*sorted(skip)))
        return dst


def read_route(f):
    r = {'save': 'run', 'keys': '', 'secs': 90.0, 'quick': 60.0, 'reach': None, 'window': None, 'shots': [], 'hang': 20.0, 'prebuild': 'on', 'capture': None}
    for ln in f.read_text().splitlines():
        if not ln.strip() or ln.startswith('#'): continue
        c = ln.split('\t'); k, v = c[0].strip(), [x.strip() for x in c[1:]]
        if not v: raise HarnessError(f'{f}: {k} has no value')
        if k in ('secs', 'quick', 'hang'): r[k] = float(v[0])
        elif k == 'reach': n, _, t = v[0].partition('@'); r[k] = (int(n), float(t))
        elif k == 'window': r[k] = (float(v[0]), float(v[1]))
        elif k == 'shots': r[k] = sorted(float(x) for x in v[0].split(',') if x)
        elif k == 'capture': r[k] = int(v[0])
        elif k in ('save', 'keys', 'prebuild'): r[k] = v[0]
        else: raise HarnessError(f'{f}: unknown key {k!r}')
    return r


def own_build():
    """--build: the folder is the build of the one profile this checkout has"""
    assert BUILD is not None
    ids = sorted(p.parent.name for p in (REPO / 'dm/games').glob('*/game.tsv') if re.fullmatch(r'[0-9A-Fa-f]{16}', p.parent.name))
    if len(ids) != 1: raise HarnessError(f'--build takes the build of the one profile in dm/games, which has {len(ids)}: name the builds with --games-dir')
    g = Game(BUILD, BUILD, ids[0])
    if not ((BUILD / 'tools/dmhost').is_file() and g.patched and g.split):
        raise HarnessError(f'{BUILD} is not a Mac build of {g.id}: no tools/dmhost, patched_v* or shader/pkg in it (scripts/build_app.py --platform mac)')
    return g


def where():
    return BUILD if BUILD is not None else GAMES


def find_games(want=None):
    found = {}
    if BUILD is not None:
        g = own_build(); found[g.id] = g
    for folder in sorted(GAMES.iterdir()) if BUILD is None and GAMES.is_dir() else []:
        if not folder.is_dir(): continue
        for b in folder.glob('*_build'):
            if re.fullmatch(r'[0-9A-Fa-f]{16}_build', b.name) and (b / 'tools/dmhost').is_file():
                g = Game(folder, b)
                # another project's build: no revision here can translate or run it
                if g.patched and g.split and (REPO / 'dm/games' / g.id / 'game.tsv').is_file(): found[g.id] = g
    for s in [x.strip().upper() for x in os.environ.get('REGRESS_SKIP', '').split(',') if x.strip()]:
        if not want or s not in [w.upper() for w in want]: found.pop(s, None)
    if want:
        missing = [w for w in want if w.upper() not in found]
        if missing: raise HarnessError(f'no Mac build of {", ".join(missing)} under {where()} (found: {", ".join(found) or "none"})')
        return [found[w.upper()] for w in want]
    return list(found.values())



def toolchain_fp():
    out = []
    for cmd in (['xcrun', '-sdk', 'macosx', 'metal', '--version'], ['xcrun', '-sdk', 'macosx', '--show-sdk-build-version']):
        r = sh(cmd)
        if 'metal' in cmd and (getattr(r, 'returncode', 0) != 0 or not r.stdout):
            r = sh(['xcrun', '--kill-cache', *cmd[1:]])
        out.append(r.stdout + r.stderr)
    return hashlib.sha256('\0'.join(dmsh_mtlcache.drop_host_lines(o) for o in out).encode()).hexdigest()   # as the compile cache keys the compiler: not the mount or the build Mac's macOS


def chain_key(tree, g, tools):
    v, inp = json.loads(tree.py("import sys, json; sys.path.insert(0, 'dm/gfx/tools'); import dmsh_chain as c; g = c.load_game(); print(json.dumps([c.version(), c.inputs(g)]))", g.env(tree)))
    side = digest([tree.path / 'dm/gfx/tools' / f for f in ('c1_guard.py', 'cb_extent.py', 'dmsh_mtlcache.py', 'dmsh_pch.py', 'own_compilers.py', 'tool_lock.py')] + [tree.path / 'dm/games/game.py'])
    pkg = g.build / 'shader/pkg'
    sources = digest(sorted(p for p in pkg.rglob('*') if p.is_file()), root=pkg)
    pairs = g.profile_dir(tree) / 'pso_pairs.tsv'
    if not pairs.is_file(): pairs = g.build / 'shader/pso_pairs.tsv'
    side += digest([pairs])
    env = g.env(tree)
    selected = env.get('SPIRV_CROSS', str(tree.path / 'dm/gfx/tools/spirv_cross_bin/spirv-cross'))
    side += digest([Path(shutil.which(selected, path=env.get('PATH')) or selected)])
    return v, inp, f'{CHAIN_KIND}-{v}-{inp}-{hashlib.sha256((tools + side + sources).encode()).hexdigest()[:16]}'


CHAIN_KIND = 'nvn'
CHAIN_KEEP, CHAIN_KEEP_HOURS = 3, 24
WORK_FOLDERS = set()


def chain_build(tree, g, a):
    v, inp, key = chain_key(tree, g, a.tools_fp)
    out = game_root(g) / 'chain' / key
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out.parent / f'{key}.lock', 'w') as lk:   # another regress.py building the same key is waited for, then reused
        try: fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            say(f'  {g.id}: another process is building chain {key}: waiting for it'); fcntl.flock(lk, fcntl.LOCK_EX)
        with regression_cache(g, a): built = chain_build_locked(tree, g, a, v, inp, key, out)
    WORK_FOLDERS.add(game_root(g).parent)
    prune_chains(g)
    return built


def prune_chains(g):
    """Kept: the CHAIN_KEEP used last, any used in the last CHAIN_KEEP_HOURS (another session may run from it without a lock), those of the newest
    CHAIN_KEEP baselines. A build's <key>.lock is rewritten at each use, so its time is the last use. Only names of the form chain_key gives go"""
    root = game_root(g) / 'chain'
    def used(p):
        lock = p.with_name(p.name + '.lock')
        return max(p.stat().st_mtime, lock.stat().st_mtime if lock.exists() else 0)
    try: builds = sorted((p for p in root.iterdir() if p.is_dir() and re.fullmatch(CHAIN_KIND + r'-[0-9a-f]+-.+', p.name)), key=used, reverse=True)
    except OSError: return []
    keep = {p.name for p in builds[:CHAIN_KEEP]} | {p.name for p in builds if time.time() - used(p) < CHAIN_KEEP_HOURS * 3600}
    try: stored = sorted((game_root(g) / 'baselines').glob('*/chain.json'), key=lambda p: p.stat().st_mtime, reverse=True)[:CHAIN_KEEP]
    except OSError: stored = []
    for f in stored:
        try: keep.add(json.loads(f.read_text())['key'])
        except (OSError, ValueError, KeyError): pass
    old, gone = [p for p in builds if p.name not in keep], []
    if old: say(f'  {g.id}: removing {len(old)} old chain builds (kept: the {CHAIN_KEEP} used last)')
    for p in old:
        lock = p.with_name(p.name + '.lock')
        try:
            with open(lock, 'a') as lk:
                try: fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError: continue
                shutil.rmtree(p)
                lock.unlink(missing_ok=True)
            gone.append(p.name)
        except OSError as e: say(f'  [RED] {g.id}: could not remove the old chain build {p}: {e}')
    return gone


def chain_cache(g):
    """The player's cache is only a read-only fallback, never copied or repaired here"""
    return game_root(g) / 'cas.db'


def shader_cache_limit(g, a):
    """Recomputed after a build, so a larger new library raises the automatic limit."""
    explicit = getattr(a, 'shader_cache_gb', None)
    if explicit is not None: return int(explicit * (1 << 30))
    images = list((g.build / 'shader/cache').glob('b-*.img')) + list((game_root(g) / 'chain').glob('*/b-*.img'))
    largest = 0
    for p in images:
        try: largest = max(largest, p.stat().st_size)
        except FileNotFoundError: pass
    return max(8 << 30, 4 * largest)


def regression_cache(g, a):
    return shader_cache.bounded(chain_cache(g), lambda: shader_cache_limit(g, a), say)


def shader_cache_gb(value):
    try: n = float(value)
    except ValueError: raise argparse.ArgumentTypeError('the shader cache limit must be a number in GiB') from None
    if not math.isfinite(n) or n < 1 / 1024: raise argparse.ArgumentTypeError('the shader cache limit must be at least 1 MiB (0.0009765625 GiB)')
    return n


def chain_lib(out):
    return shader_lib.view(next(p for p in sorted(out.glob('b-*')) if not p.name.endswith('.part')))


def chain_build_locked(tree, g, a, v, inp, key, out):
    jobs = a.jobs
    mf = out / 'manifest.json'
    if mf.is_file():
        m = json.loads(mf.read_text()); m['secs'] = 0
        lib = shader_lib.view(out / f'b-{v}')
        if m.get('hashes') != NVN_HASHES and (lib / '_b_build.json').is_file():
            say(f'  {g.id}: hashing the outputs of chain {v} again (manifest hashes {m.get("hashes", 1)} → {NVN_HASHES})')
            m['shaders'] = nvn_manifest(lib, jobs); m['hashes'] = NVN_HASHES
            mf.write_text(json.dumps({k: x for k, x in m.items() if k != 'secs'}, indent=0))
        # again: the archive planner and depth mode change without the chain
        m['interface'] = interface_check(tree, g, out); shader_lib.pack(out / f'b-{v}', say)
        return m, out
    out.mkdir(parents=True, exist_ok=True); tmp = game_root(g) / 'tmp'; tmp.mkdir(exist_ok=True)
    env = g.env(tree); env.update(WORK=str(tmp), TMPDIR=str(tmp) + '/', J=str(jobs))
    t0 = time.time(); log = out / 'build.log'
    done = (out / 'built.ok').is_file()
    tools_dir = tree.path / 'dm/gfx/tools'
    env.update(XLATE=str(tools_dir / 'dmsh_xlate_bin/dmsh_xlate'), DMSH_CAS=str(chain_cache(g)))
    lib = out / f'b-{v}'
    if not done:
        say(f'  {g.id}: chain {v} (inputs {inp}) of {tree.id}: translating the shaders ({jobs} workers) → {out}')
        command = [sys.executable, REPO / 'dm/tools/shader_cache.py', '--run', '--readonly', g.build / 'shader/cache', tools_dir / 'own_compilers.py', g.build / 'shader/pkg', out]
        rc, paused = run_heavy(command, log, tree.path, env, a, f'{g.id} shader build')
        t0 += paused
        if rc or not (shader_lib.view(lib) / '_b_build.json').is_file():
            raise HarnessError(f'{g.id}: dmsh_build.py of {tree.id} failed (exit {rc}); last lines of {log}:\n' + ''.join(collections.deque(open(log, errors='replace'), maxlen=8)))
        prof = out / 'profile'; prof.mkdir(exist_ok=True)
        for src in g.profile_dir(tree).glob('*.tsv'): shutil.copyfile(src, prof / src.name)
        (out / 'built.ok').write_text(f'{tree.id}\n')
    say(f'  {g.id}: hashing the outputs of chain {v}')
    shaders = nvn_manifest(shader_lib.view(lib), jobs)
    st = collections.Counter(s['st'] for s in shaders.values())
    m = {'key': key, 'kind': CHAIN_KIND, 'chain': v, 'inputs': inp, 'tree': tree.id, 'game': g.id, 'total': len(shaders), 'ok': st['ok'], 'failed': len(shaders) - st['ok'],
         'failed_by_status': {k: n for k, n in st.items() if k != 'ok'}, 'build_secs': round(time.time() - t0, 1), 'shaders': shaders}
    m['interface'] = interface_check(tree, g, out); m['hashes'] = NVN_HASHES
    mf.write_text(json.dumps(m, indent=0))
    shader_lib.pack(out / f'b-{v}', say)
    m['secs'] = m['build_secs']
    return m, out


NVN_HASHES = 3   # a reused manifest of another number is hashed again


def refl_load(p):
    """Parse a reflection's JSON dict, or None when it does not read or is malformed"""
    try: j = json.loads(rfs.Path(p).read_bytes())
    except (OSError, ValueError): return None
    return j if isinstance(j, dict) else None


def refl_canon_obj(j):
    """Canonical JSON bytes of a parsed reflection dict without the chain stamps (chain, chain_metal, chain_compiler)"""
    if j is None: return None
    clean = {k: v for k, v in j.items() if k not in ('chain', 'chain_metal', 'chain_compiler')}
    return json.dumps(clean, sort_keys=True).encode()


def refl_canon(p):
    """A reflection's JSON without the chain stamps (chain, chain_metal, chain_compiler), which every chain change rewrites; None when it does not read"""
    return refl_canon_obj(refl_load(p))


def refl_hash(p):
    j = refl_canon(p)
    return j and hashlib.sha256(j).hexdigest()[:16]


def refl_losses_obj(j):
    """{deleted: {type: the accesses the translator deleted}, lost: {name: 1 for each entry point the library built without}}, each only when there are some (shader_regressions.losses)"""
    if j is None: return {}
    deleted, lost = shader_regressions.losses(j)
    return {**({'deleted': dict(deleted)} if deleted else {}), **({'lost': dict(lost)} if lost else {})}


def nvn_manifest(lib, jobs):
    files = collections.defaultdict(list)
    for n in rfs.os.listdir(lib):
        m = re.match(r'([0-9a-f]{16})_b', n)
        if m: files[m.group(1)].append(n)
    rows = json.loads((lib / '_b_build.json').read_text())
    def one(r):
        k = r['key']; names = sorted(files.get(k, ()))
        e = {'st': r['st'], **({'err': r['err'][:160]} if r['st'] != 'ok' else {})}
        if (lib / f'{k}_b.metal').is_file(): e['msl'] = sha256_file(lib / f'{k}_b.metal').hexdigest()[:16]
        base_refl = lib / f'{k}_b.json'
        if base_refl.is_file():
            j = refl_load(base_refl)
            canon = refl_canon_obj(j)
            e.update(refl=canon and hashlib.sha256(canon).hexdigest()[:16], **refl_losses_obj(j))
        var = [n for n in names if n not in (f'{k}_b.metal', f'{k}_b.json', f'{k}_b.metallib')]
        if var:
            h = hashlib.sha256()
            for n in var:   # metallibs as bytes: the only output of some variants, and the same MSL compiles to the same bytes
                h.update(n[16:].encode())
                j = refl_canon(lib / n) if n.endswith('.json') else None
                if j is None: sha256_file(lib / n, h)
                else: h.update(j)
            e['var'] = h.hexdigest()[:16]
        return k, e
    with cf.ThreadPoolExecutor(max(2, jobs)) as ex: return dict(ex.map(one, rows))



STRUCT = re.compile(r'struct\s+(\w+)\s*\{(.*?)\n\};', re.S)
FIELD = re.compile(r'([\w:<>, ]+?)\s+(\w+)(?:\s*\[\d+\])?\s*\[\[([^\]]*)\]\]\s*;')


def msl_io(src, entry, stage):
    m = re.search(r'\b(vertex|fragment)\s+(\w+)\s+' + re.escape(entry) + r'\s*\(', src)
    if not m: return None
    if stage == 'vs': name = m.group(2)
    else:
        sig = src[m.end():src.find('\n{', m.end())]
        n = re.search(r'(\w+)\s+\w+\s*\[\[stage_in\]\]', sig)
        name = n.group(1) if n else 'void'
    if name == 'void': return {}
    body = next((b for n, b in STRUCT.findall(src) if n == name), '')
    out = {}
    for ty, _, attrs in FIELD.findall(body):
        u = re.search(r'user\((locn\d+)\)', attrs)
        if u: out[u.group(1)] = ty.strip()
    return out


def interface_check(tree, g, out):
    """Pairs whose pixel shader reads a [[user(locnN)]] input the vertex shader does not write or writes with another type, among the bases pso_offline.plan
    would archive: one refused pipeline fails the whole archive"""
    lib = chain_lib(out); chain = shader_lib.name_of(lib)[2:]
    prof = g.profile_dir(tree)
    pairs = [prof / 'shader_pairs.tsv', prof / 'pso_pairs.tsv' if (prof / 'pso_pairs.tsv').is_file() else g.build / 'shader/pso_pairs.tsv']
    po = tree.path / 'dm/gfx/tools/pso_offline.py'
    if not po.is_file(): return {'checked': 0, 'note': 'no pso_offline.py in this revision', 'bad': []}
    env = g.env(tree)
    # in the tree's own process, so the revisions never share sys.modules
    todo = [tuple(pr) for pr in json.loads(tree.py(
        "import json, sys; sys.path.insert(0, 'dm/gfx/tools'); import pso_offline as po; "
        "print(json.dumps(po.read_pairs(po.pair_text(json.load(sys.stdin)))))",
        env, stdin=json.dumps([str(p) for p in pairs if p.is_file()])))]
    zero = depth_zero(g, tree)
    keys = {k for pr in todo for k in pr}
    def load(k):
        try: return k, json.loads((lib / f'{k}_b.json').read_bytes()), (lib / f'{k}_b.metal').read_text(errors='replace')
        except (OSError, ValueError): return k, None, None
    with cf.ThreadPoolExecutor(8) as ex: got = {k: (j, src) for k, j, src in ex.map(load, keys)}
    cache, suspects = {}, {}
    def io(k, entry, stage):
        if (k, entry) not in cache: cache[k, entry] = msl_io(got[k][1], entry, stage) if got[k][1] else None
        return cache[k, entry]
    checked = 0
    for vk, fk in todo:
        vj, fj = got[vk][0], got[fk][0]
        if not vj or not fj or vj.get('chain') != chain or fj.get('chain') != chain: continue
        ve = vj['entry_z'] if zero and vj.get('entry_z') else vj.get('entry'); fe = fj.get('entry') or 'main0'
        vo, fi = io(vk, ve, 'vs'), io(fk, fe, 'ps'); checked += 1
        if vo is None or fi is None: continue
        miss = sorted((l for l in fi if l not in vo), key=lambda l: int(l[4:]))
        ty = [f'{l} {vo[l]}/{fi[l]}' for l in sorted(fi, key=lambda l: int(l[4:])) if l in vo and vo[l] != fi[l]]
        if miss or ty: suspects[vk, fk] = {'vs': vk, 'entry': ve, 'ps': fk, 'missing': miss, 'type': ty}
    bases = json.loads(tree.py(
        "import json, sys; sys.path.insert(0, 'dm/gfx/tools'); import pso_offline as po; "
        "lib, chain, pairs, zero = json.load(sys.stdin); "
        "print(json.dumps(po.plan(lib, chain, [tuple(p) for p in pairs], zero)[0]))",
        env, stdin=json.dumps([str(lib), chain, [list(pr) for pr in suspects], zero]))) if suspects else []
    planned = {(vl[:16], fl[:16]) for vl, _, fl, _ in bases}
    return {'checked': checked, 'bad': [x for pr, x in suspects.items() if pr in planned], 'not_in_archive': len(suspects) - len(planned & suspects.keys())}


def chain_diff(b, c):
    bs, cs = b['shaders'], c['shaders']
    common = bs.keys() & cs.keys()
    rows = lambda m: [{'key': k, 'st': v['st'], 'err': v.get('err', '')} for k, v in sorted(m.items())]
    nf = [{'key': k, 'status': st, 'error': err} for k, st, err in shader_regressions.lost(rows(bs), rows(cs))]
    af = [{'key': k, 'status': cs[k]['st'], 'error': cs[k].get('err', '')} for k in sorted(cs.keys() - bs.keys()) if cs[k]['st'] != 'ok']
    npass = [k for k in sorted(common) if bs[k]['st'] != 'ok' and cs[k]['st'] == 'ok']
    ch = collections.Counter(); keys = []
    for k in sorted(common):
        if bs[k]['st'] != 'ok' or cs[k]['st'] != 'ok': continue
        d = [label for f, label in (('msl', 'msl'), ('refl', 'reflection'), ('var', 'variants')) if bs[k].get(f) != cs[k].get(f)]
        ch.update(d)
        if d: keys.append(k)
    out = {'newly_failing': nf, 'added_failing': af, 'newly_passing': npass, 'changed': {'msl': ch['msl'], 'reflection': ch['reflection'], 'variants': ch['variants'], 'shaders': len(keys), 'keys': keys[:200]},
           'added': len(cs.keys() - bs.keys()), 'removed': len(bs.keys() - cs.keys())}
    bi, ci = b.get('interface'), c.get('interface')
    if bi is not None or ci is not None:
        sig = lambda x: (x['vs'], x['entry'], x['ps'])
        old = {sig(x) for x in (bi or {}).get('bad', [])}
        cb = (ci or {}).get('bad', [])
        out['interface'] = {'baseline': len((bi or {}).get('bad', [])), 'candidate': len(cb), 'checked': (ci or {}).get('checked'),
                            'new': [x for x in cb if sig(x) not in old], 'known': [x for x in cb if sig(x) in old][:50]}
    out['losses'] = loss_diff(bs, cs)
    return out


LOSS_TEXT = {'deleted': 'bindless accesses the translator deleted', 'lost': 'extra entry points the library built without'}


def loss_diff(bs, cs):
    """Shader by shader, not by totals: a fix in one shader must not hide a new loss in another."""
    def total(m, kind): return sum(sum(e.get(kind, {}).values()) for e in m.values())
    out = {}
    for kind in LOSS_TEXT:
        rose = [k for k, e in sorted(cs.items()) if any(n > bs.get(k, {}).get(kind, {}).get(t, 0) for t, n in e.get(kind, {}).items())]
        out[kind] = {'baseline': total(bs, kind), 'candidate': total(cs, kind), 'rose': len(rose), 'held': sum(1 for e in cs.values() if e.get(kind)) - len(rose),
                     'keys': [{'key': k, 'baseline': bs.get(k, {}).get(kind, {}), 'candidate': cs[k][kind]} for k in rose[:200]]}
    return out


def loss_levels(loss, levels, known):
    for kind, text in LOSS_TEXT.items():
        x = loss[kind]
        if x['rose']: levels['NEW-FAIL'].append(f"{x['rose']} shaders with more {text} than in the baseline")
        if x['held']: known.append(f"{x['held']} shaders with {text}")
        if x['candidate'] < x['baseline']: levels['CHANGED'].append(f"{text}: {x['baseline']} → {x['candidate']}")


def build_summary(m):
    return {k: m.get(k) for k in ('key', 'chain', 'inputs', 'total', 'ok', 'failed', 'failed_by_status')} | {'secs': m.get('secs', 0)}



def host_for(tree, g, jobs):   # make decides what to rebuild (every source, header, codec and the compiler flags); the copy is keyed by the binary it made
    t0 = time.time(); env = g.env(tree); hd = tree.path / 'dm/host'
    per_title = f'gen/{g.id}/dmhost'
    log = game_root(g) / 'tmp' / f'host-{tree.id}-{g.id}.log'; log.parent.mkdir(parents=True, exist_ok=True)
    with open(hd / '.regress-host.lock', 'w') as lk:   # one tree's games share its objects
        fcntl.flock(lk, fcntl.LOCK_EX)
        target = per_title if sh(['make', '-n', '-s', f'GAME={g.id}', per_title], cwd=hd, env=env).returncode == 0 else 'dmhost'   # an older revision's Makefile has no per-game binary
        built = hd / target
        before = (built.stat().st_mtime_ns, built.stat().st_size) if built.is_file() else None
        say(f'  {g.id}: building the host of {tree.id}')
        with open(log, 'w') as f:
            r = subprocess.run(['make', f'GAME={g.id}', f'-j{jobs}', target], cwd=hd, env=env, stdout=f, stderr=subprocess.STDOUT)
            if r.returncode: raise HarnessError(f'{g.id}: the host of {tree.id} does not build (see {log})')
        if not built.is_file(): raise HarnessError(f'{g.id}: make did not produce {target} for {tree.id} (see {log})')
        after = (built.stat().st_mtime_ns, built.stat().st_size)
        key = sha256_file(built).hexdigest()[:16]
        dst = game_root(g) / 'host' / key / 'dmhost'
        reused_bin = dst.is_file()
        if not reused_bin:
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_name(f'dmhost.partial.{os.getpid()}.{threading.get_ident()}')
            try:
                if sh(['cp', '-c', built, tmp]).returncode: shutil.copy2(built, tmp)
                os.replace(tmp, dst)
            except BaseException:
                tmp.unlink(missing_ok=True); raise
    return dst, key, 0 if (reused_bin and before == after) else round(time.time() - t0, 1)

def rewriter_key(tree):
    return digest([tree.path / f for f in REWRITER] + sorted((tree.path / 'dm/games').glob('*/patches.py')))[:16]


def build_modules_key(patched):
    p = Path(patched)
    files = sorted(f for f in p.iterdir() if f.is_file()) if p.is_dir() else []
    return 'build-' + digest(files, p.name.encode())[:16]


def modules_complete(dst, names):
    return (dst / '.done').is_file() and not rewrite_outputs.missing(dst, names)


def modules_for(tree, g, rewrite, jobs):
    if not rewrite: return g.patched, build_modules_key(g.patched)
    mods = g.env(tree)
    if not g.derived:
        # with both on the path each build's cuts would register twice
        mods.pop('DM_GAMES_DIR', None)
        mods.pop('DM_GAMES_FIRST', None)
    names = tree.py(f"import sys; sys.path.insert(0, 'dm/games'); import game; print(' '.join(game.load({g.id!r}).words('modules')))", mods).split()
    exefs = g.build / 'extract' / g.ver / 'ExeFS'
    src = {m: exefs / m for m in names if m == 'main' or (exefs / m).is_file()}
    extra_patches = [p for d in mods.get('DM_GAMES_DIR', '').split(os.pathsep) if d for p in sorted(Path(d).glob('*/patches.py'))]
    # patch_nso.py reads the build rows of the tree's profile, never DM_GAMES_DIR's
    try: own = [l for l in (tree.path / 'dm/games' / Path(mods.get('DM_GAME') or '-').name / 'game.tsv').read_text(encoding='utf-8').splitlines() if l.startswith('build\t')]
    except OSError: own = []
    try:
        import capstone
        cs_ver = capstone.__version__
    except ImportError:
        cs_ver = 'missing'
    meta = json.dumps({'rev': rewriter_key(tree), 'modules': list(src), 'capstone': cs_ver, 'env': {k: mods.get(k) for k in ('DM_GAME', 'DM_PATCH_FRONT')}, 'profile': own,
                       'extra_patches': [f'{p.parent.name}/{p.name}' for p in extra_patches]}, sort_keys=True).encode()
    key = digest(extra_patches + list(src.values()), meta)[:16]
    dst = game_root(g) / 'patched' / key / g.patched.name
    if modules_complete(dst, src): return dst, key
    tmp = dst.with_name(f'{dst.name}.partial.{os.getpid()}')
    shutil.rmtree(tmp, ignore_errors=True); tmp.mkdir(parents=True)
    say(f'  {g.id}: rewriting {len(src)} modules with the rewriter of {tree.id}')
    # each rewrite in a group of its own: patch_nso.py forks a worker pool, which a failed sibling or an interrupt stops with it
    groups, todo, stop_sig = {}, list(src), signal.SIGTERM
    try:
        while todo or groups:
            while todo and len(groups) < jobs:
                m = todo.pop(0); f = open(tmp / f'rewrite_{m}.log', 'w')
                try: grp = proc_group.Group([sys.executable, str(tree.path / 'dm/tools/patch_nso.py'), str(src[m]), str(tmp), m], env=mods, stdout=f, stderr=subprocess.STDOUT)
                except BaseException:
                    f.close(); raise
                groups[m] = (grp, f)
            for m in [m for m, (grp, _) in groups.items() if grp.p.poll() is not None]:
                grp, f = groups[m]
                if grp.p.returncode: raise HarnessError(f'{g.id}: patch_nso.py of {tree.id} failed on {m} (see {tmp / f"rewrite_{m}.log"})')
                groups.pop(m)
                try:
                    rc = grp.finish()
                    if grp.stragglers:
                        os.write(f.fileno(), f'[RED] patch_nso.py exited, but {proc_group.describe(grp.stragglers)} still ran {grp.drain:g} s later and was stopped: what it writes may be incomplete\n'.encode())
                except BaseException:
                    groups[m] = (grp, f); raise
                finally:
                    if m not in groups: f.close()
                if rc or grp.stragglers: raise HarnessError(f'{g.id}: patch_nso.py of {tree.id} failed on {m} (see {tmp / f"rewrite_{m}.log"})')
            if todo or groups: time.sleep(0.2)
    except KeyboardInterrupt:
        stop_sig = signal.SIGINT; raise
    finally:
        try: proc_group.stop_all([grp for grp, _ in groups.values()], stop_sig)
        finally:
            for _, f in groups.values(): f.close()
    if missing := rewrite_outputs.missing(tmp, src):
        shutil.rmtree(tmp, ignore_errors=True)
        raise HarnessError(f'{g.id}: patch_nso.py of {tree.id} finished without writing {", ".join(missing)}')
    (tmp / '.done').write_text('')
    # another harness may have finished the same key meanwhile
    if dst.exists():
        if modules_complete(dst, src):
            shutil.rmtree(tmp, ignore_errors=True)
            return dst, key
        shutil.rmtree(dst, ignore_errors=True)
    try:
        tmp.rename(dst)
    except OSError:
        if not modules_complete(dst, src): raise
        shutil.rmtree(tmp, ignore_errors=True)
    return dst, key



def heavy_jobs():
    r = sh(['ps', '-axo', 'pid=,ppid=,stat=,%cpu=,command=']); out = []; rows = {}
    for ln in r.stdout.splitlines():
        pid, ppid, stat, cpu, cmd = (ln.split(None, 4) + ['', '', '', ''])[:5]
        try: usage = float(cpu)
        except ValueError: usage = None
        if pid.isdigit() and ppid.isdigit(): rows[int(pid)] = (int(ppid), stat, usage, cmd)
    def managed(pid):
        seen, cooperative = set(), False
        while pid in rows and pid not in seen:
            seen.add(pid)
            parent, _, _, command = rows[pid]
            if pid == os.getpid(): return True
            if re.search(r'(?:dmsh_build|own_compilers)\.py', command): cooperative = True
            if re.search(r'(?:^|[/\s])regress\.py(?:\s|$)', command): return cooperative
            pid = parent
        return False
    for pid, (parent, stat, cpu, cmd) in rows.items():
        words = cmd.split(); exe = os.path.basename(words[0]) if words else ''
        if managed(pid) or stat.startswith('T') or not (exe in HEAVY_EXE or re.search(HEAVY_PY, cmd)): continue
        # MSBuild reuse workers outlive their build: a sleeping zero-CPU orphan is idle
        if exe == 'dotnet' and parent == 1 and stat.startswith('S') and cpu == 0 and any(w.endswith('/MSBuild.dll') for w in words[1:]) and '/nodemode:1' in words and '/nodeReuse:true' in words: continue
        out.append(f'{pid} {cmd}')
    return out


def wait_idle(limit):
    t0, said = time.time(), False
    while time.time() - t0 < limit:
        jobs = heavy_jobs()
        if not jobs: return True
        if not said: say(f'    waiting for other jobs to end ({len(jobs)}: {", ".join(j.split(None, 1)[1][:40] for j in jobs[:3])})'); said = True
        time.sleep(5)
    say('    other jobs still run: measuring anyway (marked busy)'); return False


def take_lock(lock, what):
    if not lock: return
    if lock.exists(): say(f'    taking the measuring lock {lock}')
    bench.wait_lock(lock, f'regress.py {what}')


HEAVY_POLL = 2


def run_heavy(cmd, log, cwd, env, a, what):
    """Stopped (SIGSTOP) while another process holds the measuring lock, so it never skews someone else's measurement. A group process still running
    proc_group.DRAIN s after the job's own exit is stopped and fails the job. → (exit status, seconds paused)"""
    paused, t_pause = 0.0, None
    with open(log, 'w') as f, proc_group.Group(cmd, cwd=cwd, env=env, stdout=f, stderr=subprocess.STDOUT) as g:
        while g.p.poll() is None:
            held = bench.lock_holder(a.pause_lock) if a.pause_lock else None
            if held is not None and t_pause is None:
                g.pause(); t_pause = time.time(); say(f'    {what}: paused while process {held} holds the measuring lock')
            elif held is None and t_pause is not None:
                g.resume(); paused += time.time() - t_pause; t_pause = None; say(f'    {what}: resumed')
            try: g.p.wait(HEAVY_POLL)
            except subprocess.TimeoutExpired: pass
        if t_pause is not None: paused += time.time() - t_pause
        rc = g.finish()
        if g.stragglers:   # the job's descriptor shares the log's offset
            msg = f'[RED] the job exited, but {proc_group.describe(g.stragglers)} still ran {g.drain:g} s later and was stopped: what it writes may be incomplete\n'
            os.write(f.fileno(), msg.encode())
    if g.stragglers: say(f'    {what}: ' + msg.removeprefix('[RED] ').rstrip()); rc = rc or 1
    return rc, round(paused)



_libproc = ctypes.CDLL('/usr/lib/libproc.dylib')


def footprint(pid):   # RUSAGE_INFO_V4
    buf = ctypes.create_string_buffer(512)
    if _libproc.proc_pid_rusage(pid, 4, buf) != 0: return None
    v = struct.unpack_from('<16x35Q', buf.raw)
    return v[7], v[28]


# which shaders a run asks for depends on its timing: one counted kind. A library Metal could not load stays its own kind.
MISSING_LIB = 'shader library missing from the chain build'
MISSING_RE = re.compile(r'failed to load shader [^\s:]*(: (cannot open|no reflection json)|$)|shader [^\s:]* \(\w+\) failed to load: build the shaders'
                        r'|pulling library of [^\s:]* not usable \(no library: cannot open')


def red_messages(line):
    """A message written past LOG's stream lock (dm/host/dm.h) can land before another line's newline, so two messages share a line"""
    return ['[RED] ' + re.sub(r'\[dm\](\s*\[[\w-]+\])*\s*$', '', m).strip() for m in line.split('[RED]')[1:]]


def normalize_red(line):
    s = line.split('[RED]', 1)[1].strip()
    s = re.sub(r'(/[^\s:;,()\'"]+)(\s+\S*/[^\s:;,()\'"]+)*', '<path>', s)
    s = re.sub(r'\b0x[0-9a-fA-F]+\b', '#', s)   # %#x prints 0 for zero ("x1=0" against "x1=0x1")
    s = re.sub(r'(?<![0-9a-fA-F])[0-9a-f]{16}(?![0-9a-fA-F])', '<key>', s)   # no word boundary before "_b"
    s = re.sub(r'\d+(\.\d+)?', '#', s)
    return MISSING_LIB if MISSING_RE.match(s) else s[:200]


def red_counts(r):
    return collections.Counter(r.get('red', {}))


def read_log(text):
    red = collections.Counter(normalize_red(m) for l in text.splitlines() if '[RED]' in l for m in red_messages(l))
    crash = next((l.strip()[:160] for l in text.splitlines() if 'CRASH sig=' in l), None)
    m = re.findall(r'pipeline prepare: \d+ lines .*? in ([\d.]+) s on', text)
    pb = None
    d = re.findall(r'pipeline prebuild done: (\d+) pairs, (\d+) bases built, (\d+) already archived, (\d+) left to the draws, (\d+) failed, ([\d.]+) s', text)
    if d: pb = dict(zip(('pairs', 'built', 'archived', 'left', 'failed', 'secs'), map(float, d[-1]))) | {'done': True}
    else:
        p = re.findall(r'pipeline prebuild: (\d+) of (\d+) pairs, (\d+) built, (\d+) already archived, (\d+) left to the draws, (\d+) failed, ([\d.]+) s', text)
        if p: pb = {'pairs': float(p[-1][1]), 'built': float(p[-1][2]), 'archived': float(p[-1][3]), 'failed': float(p[-1][5]), 'secs': float(p[-1][6]), 'done': False, 'at': float(p[-1][0])}
    return red, crash, float(m[-1]) if m else None, pb


def pipeline_status(text, zero):
    """No depth line means unknown, not GL: a route that never initializes NVN gives no evidence."""
    modes = re.findall(r'\[(?:nvn-mtl|nvn)\] depth mode:? near=(0|-w)\b', text)
    return {'depth_profile': 'zero' if zero else 'gl', 'depth_runtime': list(dict.fromkeys('zero' if m == '0' else 'gl' for m in modes)),
            'stamp_mismatch': bool(re.search(r'pipeline archive bundled with the app: made for [^\n]*, this run needs ', text))}


def crash_report(t0):
    d = Path.home() / 'Library/Logs/DiagnosticReports'
    for p in sorted(d.glob('dmhost*.ips'), key=lambda p: p.stat().st_mtime, reverse=True) if d.is_dir() else []:
        if p.stat().st_mtime < t0: break
        try:
            body = json.loads(p.read_text(errors='replace').split('\n', 1)[1])
            e = body.get('exception', {}); return {'type': e.get('type'), 'signal': e.get('signal'), 'report': p.name}
        except (ValueError, IndexError): return {'report': p.name}
    return None


def thumb(png, w, h):   # sips: no Python imaging package needed
    bmp = png.with_name(f'{png.stem}.{w}x{h}.bmp')
    r = sh(['sips', '-s', 'format', 'bmp', '-z', h, w, png, '--out', bmp])
    if r.returncode or not bmp.is_file(): return None
    b = bmp.read_bytes(); bmp.unlink()
    off, bw, bh, bpp = struct.unpack_from('<I', b, 10)[0], *struct.unpack_from('<iiHH', b, 18)[:2], struct.unpack_from('<H', b, 28)[0]
    bpx, stride = bpp // 8, (bw * bpp // 8 + 3) & ~3
    px = []
    for y in range(abs(bh)):
        row = off + ((abs(bh) - 1 - y) if bh > 0 else y) * stride
        px += [(b[row + x * bpx + 2], b[row + x * bpx + 1], b[row + x * bpx]) for x in range(bw)]
    return px


def shot_hashes(png):
    """dHash (64 bits, of a 9 × 8 thumbnail) and a 16 × 16 RGB thumbnail (kept in the baseline, not the report)"""
    a, t = thumb(png, 9, 8), thumb(png, 16, 16)
    if not a or not t: return None
    g = [0.299 * r + 0.587 * gg + 0.114 * bb for r, gg, bb in a]
    bits = ''.join('1' if g[y * 9 + x] > g[y * 9 + x + 1] else '0' for y in range(8) for x in range(8))
    return {'dhash': f'{int(bits, 2):016x}', 'rgb16': bytes(c for p in t for c in p).hex()}


def shot_distance(a, b):
    bits = bin(int(a['dhash'], 16) ^ int(b['dhash'], 16)).count('1')
    x, y = bytes.fromhex(a['rgb16']), bytes.fromhex(b['rgb16'])
    return bits, round(sum(abs(p - q) for p, q in zip(x, y)) / len(x), 2)


def save_source(g, route):
    """`run`: a copy of <id>_build/run/save frozen at its first use in regress/save-run (the build's own save changes whenever someone plays)"""
    if route['save'] == 'new': return None
    if route['save'] != 'run': return g.folder / route['save']
    frozen = game_root(g) / 'save-run'
    if not frozen.is_dir():
        shutil.copytree(g.build / 'run/save', frozen.with_name('save-run.partial'), symlinks=True, dirs_exist_ok=True); frozen.with_name('save-run.partial').rename(frozen)
    return frozen


def save_digest(d):
    return digest(sorted(p for p in Path(d).rglob('*') if p.is_file()), root=d)[:16] if d else 'new'


def smoke_context(g, art, route, a, hardware):
    env = {k: v for k, v in os.environ.items() if k.startswith(('DM_', 'DMSH_', 'XLATE_'))}
    # checks 2: whether the profile's depth matched; 3: route seconds count from the first frame (a cached run of an earlier number is recorded again)
    return json.loads(json.dumps({'checks': 3, 'route': route, 'save': save_digest(save_source(g, route)), 'host': art['host_key'], 'modules': art['modules_key'], 'chain': art['manifest']['key'],
                                 'profile': digest(sorted(art['profile'].glob('*.tsv'))), 'machine': hardware, 'tools': a.tools_fp, 'env': env, 'overrides': a.env,
                                 'no_hud': a.no_hud, 'runs': a.runs, 'prebuild_limit': a.prebuild_limit, 'prebuild_hang': a.prebuild_hang}))


def run_env(g, art, route, outdir, a):
    lib, prof = art['lib'], art['profile']
    shutil.rmtree(outdir, ignore_errors=True); outdir.mkdir(parents=True)
    save, temp = outdir / 'save', outdir / 'temp'
    src_save = save_source(g, route)
    if src_save and not src_save.is_dir(): raise HarnessError(f'the route\'s save {src_save} does not exist (dm/games/{g.id}/smoke.tsv, save)')
    if src_save: shutil.copytree(src_save, save, symlinks=True)
    else: save.mkdir()
    temp.mkdir()
    env = dict(os.environ, DM_ROOT=str(g.build), DM_ROMFS=str(g.romfs()), DM_SAVE=str(save), DM_TEMP=str(temp), DM_MSL_DIR=str(lib), DM_FONT_DIR=str(g.build / 'font'),
               DM_WINDOW='1', DM_WINDOW_TOP='1', DM_FOCUS_KEEP='1', DM_AUDIO='0', DM_DISCORD='0', DM_METAL_HUD='0' if a.no_hud else '1', DM_CTL=str(outdir / 'ctl'), TMPDIR=str(game_root(g) / 'tmp') + '/')
    env.update(DM_NVN_SHMAP=str(prof / 'shader_map.tsv'), DM_NVN_TSV=str(outdir / 'frames.tsv'), DM_NVN_TSV_CALLS='0')
    if not (prof / 'pso_pairs.tsv').is_file() and (g.build / 'shader/pso_pairs.tsv').is_file(): env['DM_PSO_PAIRS'] = str(g.build / 'shader/pso_pairs.tsv')
    if (g.build / 'aoc').is_dir(): env['DM_AOC_DIR'] = str(g.build / 'aoc')
    for kv in a.env: k, _, v = kv.partition('='); env[k] = v
    return env, src_save


def smoke_run(g, tree, art, route, quick, outdir, a):
    host, modules = art['host'], art['modules']
    secs = route['quick'] if quick else route['secs']
    env, src_save = run_env(g, art, route, outdir, a)
    res = {'secs': secs, 'host': art['host_key'], 'modules': art['modules_key'], 'save': save_digest(src_save)}
    prebuild = not quick and route['prebuild'] == 'on'
    if prebuild:
        penv = dict(env, DM_PSO_PREBUILD='tool'); penv.pop('DM_WINDOW', None)
        if g.get_depth_zero: penv['DM_PSO_PREBUILD_DEPTH'] = 'zero'
        r = run_watched([host], penv, outdir, outdir / 'prebuild.log', a, limit=a.prebuild_limit, hang=a.prebuild_hang, kind='prebuild', what=f'{g.id} prebuild')
        _, _, _, pb = read_log((outdir / 'prebuild.log').read_text(errors='replace'))
        res['prebuild'] = (pb or {}) | {'wall_s': r['wall'], 'exit': r['exit'], 'hang': r['hang_at_s'] is not None, 'hang_sample': r['hang_sample']}
    env['DM_KEYS'] = route['keys']
    if not prebuild: env['DM_PSO_PREBUILD'] = '0'
    shots = [t for t in route['shots'] if t < secs - 1]
    # a cold start prepares pipelines before its first frame (265 s on an M4), which the route's seconds of play leave out
    r = run_watched([host, modules], env, outdir, outdir / 'log.txt', a, limit=secs, hang=route['hang'], kind='game', what=f'{g.id} smoke', shots=shots,
                    frames=outdir / 'frames.tsv', start_limit=max(secs, a.prebuild_limit))
    text = (outdir / 'log.txt').read_text(errors='replace')
    red, crash_line, prep, _ = read_log(text)
    res['pipeline'] = pipeline_status(text, g.get_depth_zero)
    res.update(exit=r['exit'], hang_at_s=r['hang_at_s'], hang_sample=r['hang_sample'], hang_dump='state dump (DM_CTL dump)' in text, first_frame_s=r['first_frame_s'], max_frame=r['max_frame'], peak_footprint_mb=r['peak_mb'], busy=r['busy'],
               prepare_s=prep, red=dict(red), crash=None, covered=text.count('front end: window covered'))
    if crash_line or (r['exit'] not in (None, 0)):
        res['crash'] = {'line': normalize_red('[RED] ' + crash_line) if crash_line else None, **(crash_report(r['t0']) or {})}
    if route['reach']:
        n, t = route['reach']
        res['reached'] = (r['frame_at'](t) >= n) if t <= secs else None
    else: res['reached'] = r['max_frame'] > 0
    if (outdir / 'frames.tsv').is_file():
        shift = r['first_frame_s'] or 0.0   # the frame rows count from the process start, a route from the first frame
        w0, wl = route['window'] or (secs / 2, secs / 2 - 2)
        w0 += shift
        w1 = min(w0 + wl, shift + secs - 1)
        if w1 > w0:
            s = bench.summary(*bench.frames(outdir / 'frames.tsv', w0, w1), w1 - w0, 1000.0 / 60)
            res.update({k: s.get(k) for k in ('fps', 'frame_p50', 'frame_p99', 'frame_max', 'dropped', 'over_budget')}, window=[round(w0, 1), round(w1, 1)])
    res['shots'] = {}
    for t in shots:
        p = outdir / f'shot_{t:g}s.png'
        h = shot_hashes(p) if p.is_file() else None
        if h: res['shots'][f'{t:g}'] = h
    return res


def hang_evidence(p, cwd):
    """DM_CTL "dump" into the log (an older host reads it as a press of no button) and every host thread's stack (macOS sample)"""
    with open(cwd / 'ctl', 'a') as c: c.write('dump\n')
    time.sleep(1.5)   # the host polls DM_CTL every 100 ms
    out = cwd / 'hang_sample.txt'
    try: r = subprocess.run(['sample', str(p.pid), '3', '-file', str(out)], capture_output=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired): return None
    return out.name if r.returncode == 0 and out.is_file() else None


def run_watched(cmd, env, cwd, log, a, limit, hang, kind, what, shots=(), frames=None, until=None, start_limit=None):
    """kind: what counts as progress, 'prebuild' (the log grows) or 'game' (a new row in the DM_NVN_TSV file). A game's limit and shots count from its first frame; start_limit (default limit) bounds the start before it"""
    check_disk(a.min_free_gb)
    busy = not wait_idle(a.wait_idle)
    take_lock(a.lock, what)
    p = caf = None; t0w = time.time(); t0 = time.monotonic()
    st = {'max_frame': -1, 'first': None, 'last_new': None, 'hang': None, 'peak': 0, 'pos': 0, 'logpos': 0, 'frame_t': [], 'upos': 0, 'until': None, 'sample': None}
    try:
        (cwd / 'ctl').write_text('')
        with open(log, 'w') as lf: p = subprocess.Popen([str(c) for c in cmd], cwd=cwd, env=env, stdout=lf, stderr=subprocess.STDOUT)
        caf = subprocess.Popen(['caffeinate', '-d', '-i', '-w', str(p.pid)])
        todo = list(shots); last_fp = 0
        start_cap = limit if start_limit is None else start_limit
        while p.poll() is None:
            el = time.monotonic() - t0
            # a game's limit is seconds of play: the prepare before its first frame (prepare_s) varies by minutes; start_cap bounds a start that never presents one
            if kind == 'prebuild':
                if el >= limit: break
            elif st['first'] is None:
                if el >= start_cap: break
            elif el - st['first'] >= limit:
                break
            if until and log.is_file():
                with open(log, errors='replace') as fh:
                    fh.seek(st['upos']); chunk = fh.read(); cut = chunk.rfind('\n') + 1; st['upos'] += len(chunk[:cut].encode())
                m = re.search(until, chunk[:cut])
                if m: st['until'] = m.group(0); break
            new = False
            if frames is not None and frames.is_file():
                with open(frames, errors='replace') as fh:
                    fh.seek(st['pos']); chunk = fh.read(); cut = chunk.rfind('\n') + 1; st['pos'] += len(chunk[:cut].encode())
                for ln in chunk[:cut].splitlines():
                    c = ln.split('\t')
                    if len(c) == 3 and c[1] == '@t_s' and c[0].isdigit() and int(c[0]) > st['max_frame']: st['max_frame'] = int(c[0]); new = True
            elif kind == 'prebuild':
                sz = log.stat().st_size if log.is_file() else 0
                if sz != st['logpos']: st['logpos'] = sz; new = True
            if new:
                st['last_new'] = el; st['frame_t'].append((el, st['max_frame']))
                if st['first'] is None and kind != 'prebuild': st['first'] = el
            # from the first frame too: timed from the process start, a shot lands elsewhere on the title's moving camera when the prepare's length varies
            base = 0.0 if kind == 'prebuild' else st['first']
            while base is not None and todo and el - base >= todo[0]:
                with open(cwd / 'ctl', 'a') as c: c.write(f'shot {cwd}/shot_{todo.pop(0):g}s.png\n')
            if (st['first'] is not None or kind == 'prebuild') and st['last_new'] is not None and el - st['last_new'] > hang:
                st['hang'] = round(st['last_new'], 1); break
            if el - last_fp >= 1:
                fp = footprint(p.pid); last_fp = el
                if fp: st['peak'] = max(st['peak'], fp[0], fp[1])
            time.sleep(0.25)
        if p.poll() is None:
            fp = footprint(p.pid)
            if fp: st['peak'] = max(st['peak'], fp[0], fp[1])
            if st['hang'] is not None: st['sample'] = hang_evidence(p, cwd)
    finally:
        if p is not None and p.poll() is None:
            p.send_signal(signal.SIGTERM)
            try: p.wait(10)
            except subprocess.TimeoutExpired: p.kill(); p.wait()
            stopped = True
        else: stopped = False
        if caf is not None and caf.poll() is None: caf.terminate()
        if a.lock and bench.lock_holder(a.lock) == os.getpid(): a.lock.unlink(missing_ok=True)
    rc = None if stopped or p is None else p.returncode
    ft = st['frame_t']
    t0f = st['first'] or 0.0
    def frame_at(t):
        best = -1
        for e, n in ft:
            if e - t0f <= t: best = n
        return best
    return {'exit': rc, 'hang_at_s': st['hang'], 'first_frame_s': round(st['first'], 1) if st['first'] is not None else None, 'max_frame': st['max_frame'],
            'peak_mb': round(st['peak'] / 1048576) if st['peak'] else None, 'frame_at': frame_at, 't0': t0w, 'wall': round(time.monotonic() - t0, 1), 'busy': busy,
            'until': st['until'], 'hang_sample': st['sample']}



def med(xs):
    xs = [x for x in xs if x is not None]
    return sorted(xs)[len(xs) // 2] if xs else None


def run_failures(r, route):
    f = []
    if r.get('crash'): f.append('crash' + (f" ({r['crash'].get('signal') or r['crash'].get('type') or r['crash'].get('line') or ''})"))
    elif r.get('exit') is not None: f.append(f"exited before the end of the route (exit {r['exit']})")
    if r.get('hang_at_s') is not None: f.append(f"hang (no frame after {r['hang_at_s']} s)")
    if r.get('reached') is False and route.get('reach'): f.append(f"frame {route['reach'][0]} not reached by {route['reach'][1]:g} s (max {r.get('max_frame')})")
    if r.get('max_frame', -1) < 0: f.append('no frame')
    pipeline = r.get('pipeline') or {}
    for mode in pipeline.get('depth_runtime', []):
        if mode != pipeline['depth_profile']: f.append(f"profile depth_mode {pipeline['depth_profile']} disagrees with runtime depth_mode {mode}: rebuild the pipeline archive with the observed mode")
    if pipeline.get('stamp_mismatch'): f.append('bundled pipeline archive stamp does not match this run (chain, depth or pairs): rebuild the archive')
    pb = r.get('prebuild')
    if pb:
        if pb.get('exit') != 0: f.append(f"prebuild did not exit successfully (exit {pb.get('exit')})")
        if pb.get('hang') or (pb.get('done') is False): f.append(f"prebuild did not finish ({pb.get('at', '?')} of {pb.get('pairs', '?')} pairs)")
        if pb.get('failed'): f.append(f"prebuild: {pb['failed']:g} pairs failed")
    for t in route.get('shots', []):
        if t < r.get('secs', float('inf')) - 1 and f'{t:g}' not in r.get('shots', {}): f.append(f'screenshot at {t:g} s missing')
    return f


def smoke_diff(base, cand, route):
    newfail, regress, changed, known = [], [], [], []
    # matched by kind: the numbers in parentheses are each run's own; the words stay, so another signal or exit status is new
    kind = lambda x: re.sub(r'\(([^)]*)\)', lambda m: '(' + re.sub(r'(?<!exit )(?<![\w-])-?\d+(\.\d+)?(?![\w])', '#', m.group(1)) + ')', x)
    bf = set(kind(x) for r in base for x in run_failures(r, route)); cf_ = [x for r in cand for x in run_failures(r, route)]
    for x in dict.fromkeys(cf_):
        (known if kind(x) in bf else newfail).append(x)
    d = {}
    bc, cc = [red_counts(r) for r in base], [red_counts(r) for r in cand]
    bred = set(k for c in bc for k in c)
    nr = collections.Counter()
    for c in cc:
        for k, n in c.items():
            if k not in bred: nr[k] += n
    d['new_red'] = [{'text': k, 'count': n} for k, n in nr.most_common(30)]
    if nr: regress.append(f'{len(nr)} new [RED] line kinds')
    gone = bred - set(k for c in cc for k in c) if cand else set()
    if gone: changed.append(f'{len(gone)} [RED] line kinds gone'); d['gone_red'] = sorted(gone)[:30]
    b, c = med(x[MISSING_LIB] for x in bc), med(x[MISSING_LIB] for x in cc)   # the count moves by hundreds from run to run: only a jump is news
    d['missing_libs'] = [b, c]
    if b is not None and c is not None and MISSING_LIB in bred and c > b * TOL['missing_libs_x'] and c - b > TOL['missing_libs']: changed.append(f'missing shader libraries {b:g} → {c:g} per run')
    def pct(k):
        b, c = med(r.get(k) for r in base), med(r.get(k) for r in cand)
        if b in (None, 0) or c is None: return None, b, c
        return round((c - b) / b * 100, 1), b, c
    p, b, c = pct('fps'); d['fps_p50_change_pct'] = p
    if p is not None and p < -TOL['fps_pct']: regress.append(f'fps {b:g} → {c:g} ({p:+g} %)')
    elif p is not None and abs(p) > TOL['fps_pct']: changed.append(f'fps {b:g} → {c:g} ({p:+g} %)')
    p, b, c = pct('frame_p99'); d['frame_p99_change_pct'] = p
    if p is not None and b is not None and c is not None and p > TOL['p99_pct'] and c - b > TOL['p99_ms']: regress.append(f'frame p99 {b:g} → {c:g} ms ({p:+g} %)')
    p, b, c = pct('peak_footprint_mb'); d['peak_footprint_change_pct'] = p
    if p is not None and b is not None and c is not None and p > TOL['footprint_pct'] and c - b > TOL['footprint_mb']: regress.append(f'peak footprint {b:g} → {c:g} MB ({p:+g} %)')
    b, c = med(r.get('prepare_s') for r in base), med(r.get('prepare_s') for r in cand)
    d['prepare_change_s'] = round(c - b, 2) if b is not None and c is not None else None
    if b is not None and c is not None and c > b * TOL['prepare_x'] and c - b > TOL['prepare_s']: regress.append(f'prepare step {b:g} → {c:g} s')
    b, c = med((r.get('prebuild') or {}).get('wall_s') for r in base), med((r.get('prebuild') or {}).get('wall_s') for r in cand)
    d['prebuild_change_s'] = round(c - b, 1) if b is not None and c is not None else None
    if b and c and c > b * TOL['prebuild_x'] and c - b > TOL['prebuild_s']: regress.append(f'prebuild {b:g} → {c:g} s')
    d['shots'] = {}
    for t in sorted({t for r in cand for t in r.get('shots', {})}, key=float):
        bs = [r['shots'][t] for r in base if t in r.get('shots', {})]; cs = [r['shots'][t] for r in cand if t in r.get('shots', {})]
        if not bs or not cs: continue
        noise = max([shot_distance(x, y)[1] for i, x in enumerate(bs) for y in bs[i + 1:]] or [0])
        nearest = [(min((shot_distance(x, y) for x in bs), key=lambda v: v[1]), y) for y in cs]
        (bits, diff), shot = max(nearest, key=lambda v: v[0][1])
        d['shots'][t] = {'dhash_bits': bits, 'rgb_diff': diff, 'baseline_noise': noise, 'dhash': shot['dhash']}
        if diff > max(TOL['rgb_diff'], 2 * noise) and bits > TOL['dhash_bits'] // 2 or bits > TOL['dhash_bits'] and diff > TOL['rgb_diff'] / 2: regress.append(f'screenshot at {t} s differs (dHash {bits} bits, RGB {diff})')
        elif diff > TOL['rgb_diff'] / 2: changed.append(f'screenshot at {t} s moved (RGB {diff})')
    return {'NEW-FAIL': newfail, 'REGRESSION': regress, 'CHANGED': changed}, known, d


LEVELS = ['ERROR', 'NEW-FAIL', 'REGRESSION', 'CHANGED', 'PASS']


def worst(*levels):
    return min(levels, key=LEVELS.index) if levels else 'PASS'


def settle(g, gr, levels):
    gr['status'] = worst(*[k for k, v in levels.items() if v])
    gr['reasons'] = [f'{k}: {x}' for k in LEVELS for x in levels.get(k, [])]
    say(f'  {g.id}: {gr["status"]}' + (' — ' + '; '.join(gr['reasons']) if gr['reasons'] else ''))



def baseline_dir(tree, g):
    return game_root(g) / 'baselines' / tree.id


def artifacts(tree, g, a, rewrite):
    m, out = chain_build(tree, g, a)
    host, hkey, _ = host_for(tree, g, a.jobs)
    mods, mkey = modules_for(tree, g, rewrite, a.jobs)
    return {'manifest': m, 'lib': out, 'profile': profile_tables(tree, g, m, out), 'host': host, 'host_key': hkey, 'modules': mods, 'modules_key': mkey}


def profile_tables(tree, g, m, out):
    prof = game_root(g) / 'profile' / f'{tree.id}-{m["key"]}'
    if not (prof / '.done').is_file():
        prof.mkdir(parents=True, exist_ok=True)
        for f in g.profile_dir(tree).glob('*.tsv'): shutil.copyfile(f, prof / f.name)
        for f in (out / 'profile').glob('*.tsv'):
            if f.name in ('c1_full.tsv', 'cb_extent.tsv'): shutil.copyfile(f, prof / f.name)
        (prof / '.done').write_text('')
    return prof


def depth_zero(g, tree):
    return sh([sys.executable, str(tree.path / 'dm/games/game.py'), g.id, 'depth_mode', 'gl'], env=g.env(tree)).stdout.strip() == 'zero'


def smoke_series(g, tree, art, route, quick, label, a, runs):
    g.get_depth_zero = depth_zero(g, tree)
    out = []
    for i in range(runs):
        d = game_root(g) / 'runs' / f'{datetime.datetime.now():%Y%m%d-%H%M%S}-{label}-{"quick" if quick else "full"}-{i + 1}'
        say(f'  {g.id}: {label} run {i + 1}/{runs} ({"quick" if quick else "full"}, {route["quick"] if quick else route["secs"]:g} s) → {d}')
        r = smoke_run(g, tree, art, route, quick, d, a); r['dir'] = str(d)
        if r.get('covered'):   # a covered window's display link fires about once a second: its frame times measure nothing
            say(f'    the window was covered during the run ({d / "log.txt"}): once more')
            d = d.with_name(d.name + '-again'); r = smoke_run(g, tree, art, route, quick, d, a); r['dir'] = str(d)
        out.append(r)
        say(f'    exit {r["exit"]}, max frame {r["max_frame"]}, first frame {r["first_frame_s"]} s, prepare {r["prepare_s"]} s, fps {r.get("fps")}, p99 {r.get("frame_p99")} ms, '
            f'peak {r["peak_footprint_mb"]} MB, RED kinds {len(r["red"])}' + (', window covered' if r.get('covered') else '') + (f', prebuild {r["prebuild"].get("wall_s")} s' if r.get('prebuild') else '')
            + (f', FAIL: {"; ".join(run_failures(r, route))}' if run_failures(r, route) else '')
            + ''.join(f', thread stacks {d / x}' for x in (r.get('hang_sample'), (r.get('prebuild') or {}).get('hang_sample')) if x))
    return out


def public_run(r):
    x = {k: v for k, v in r.items() if k not in ('shots', 'dir')}
    x['shots'] = {t: {'dhash': h['dhash']} for t, h in r.get('shots', {}).items()}
    return x


def cmd_baseline(a):
    tree = Tree(a.rev); games = select(a, smoke=not a.no_smoke)
    rep = new_report(a, 'baseline', baseline=tree, candidate=None)
    for g in games:
        t0 = time.time(); gr = rep['games'][g.id] = {'name': g.name, 'status': 'PASS', 'reasons': [], 'known': [], 'secs': {}}
        try:
            route = g.route() if not a.no_smoke else None
            art = artifacts(tree, g, a, rewrite=a.rewrite) if route else None
            m = art['manifest'] if art else chain_build(tree, g, a)[0]
            gr['secs']['chain'] = round(time.time() - t0, 1)
            bd = baseline_dir(tree, g); bd.mkdir(parents=True, exist_ok=True)
            (bd / 'chain.json').write_text(json.dumps({'key': m['key']}))
            gr['chain'] = {'kind': m['kind'], 'baseline': build_summary(m)}
            if m['failed']: gr['known'].append(f"{m['failed']} of {m['total']} shaders do not build")
            if m.get('interface', {}).get('bad'):
                bad = m['interface']['bad']; gr['chain']['interface'] = {'baseline': len(bad), 'checked': m['interface']['checked'], 'known': bad[:50]}
                gr['status'] = 'NEW-FAIL'; gr['reasons'].append(f'{len(bad)} pipeline bases whose pixel shader reads an output the vertex shader does not write (metal-tt refuses the archive)')
            if route:
                t1 = time.time()
                runs = smoke_series(g, tree, art, route, a.quick, 'baseline', a, a.runs)
                (bd / f'smoke-{"quick" if a.quick else "full"}.json').write_text(json.dumps({'route': route, 'runs': runs, 'tree': tree.id,
                                                                                        'context': smoke_context(g, art, route, a, rep['machine'])}, indent=1))
                gr['smoke'] = {'route': route, 'baseline': [public_run(r) for r in runs]}
                fails = [x for r in runs for x in run_failures(r, route)]
                if fails: gr['status'] = 'NEW-FAIL'; gr['reasons'] += list(dict.fromkeys(fails))
                if len(runs) > 1:
                    _, _, d = smoke_diff(runs[:1], runs[1:], route); gr['smoke']['noise'] = d
                gr['secs']['smoke'] = round(time.time() - t1, 1)
        except HarnessError as e:
            gr['status'] = 'ERROR'; gr['reasons'].append(str(e)); say(f'  {g.id}: [RED] {e}')
        say(f'  {g.id}: {gr["status"]} ' + '; '.join(gr['reasons']))
    result = finish(rep, a)
    record_validated(a, rep, tree, games)
    return result


def cmd_check(a, smoke=True):
    smoke = smoke and not a.no_smoke
    base = Tree(a.baseline or git('merge-base', 'HEAD', 'main')); cand = Tree(a.candidate)
    games = select(a, smoke=smoke)
    rep = new_report(a, 'check' if smoke else 'chain', baseline=base, candidate=cand)
    rewrite = a.rewrite or rewriter_key(base) != rewriter_key(cand)
    if rewrite and smoke: say('the rewriter differs between the revisions: both rewrite the modules')
    for g in games:
        t0 = time.time(); gr = rep['games'][g.id] = {'name': g.name, 'status': 'PASS', 'reasons': [], 'known': [], 'secs': {}}
        levels = collections.defaultdict(list)
        try:
            route = g.route() if smoke else None
            bart = artifacts(base, g, a, rewrite) if route else None
            bm = bart['manifest'] if bart else chain_build(base, g, a)[0]
            cart = artifacts(cand, g, a, rewrite) if route else None
            cm = cart['manifest'] if cart else chain_build(cand, g, a)[0]
            gr['secs']['chain'] = round(time.time() - t0, 1)
            cd = chain_diff(bm, cm)
            gr['chain'] = {'kind': cm['kind'], 'baseline': build_summary(bm), 'candidate': build_summary(cm), **cd}
            if cd['newly_failing']: levels['NEW-FAIL'].append(f"{len(cd['newly_failing'])} shaders newly fail to build (shader_regressions.py's rule)")
            if cd['added_failing']: levels['NEW-FAIL'].append(f"{len(cd['added_failing'])} shaders new in the candidate fail to build")
            both = cm['failed'] - len(cd['newly_failing']) - len(cd['added_failing'])
            if both: gr['known'].append(f"{both} shaders fail in both")
            if cd['newly_passing']: levels['CHANGED'].append(f"{len(cd['newly_passing'])} shaders newly build")
            if cd['changed']['shaders']: levels['CHANGED'].append(f"{cd['changed']['shaders']} shaders changed (MSL {cd['changed']['msl']}, reflection {cd['changed']['reflection']}, variants {cd['changed']['variants']})")
            if cd['added'] or cd['removed']: levels['CHANGED'].append(f"shaders added {cd['added']}, removed {cd['removed']}")
            loss_levels(cd['losses'], levels, gr['known'])
            itf = cd.get('interface')
            if itf and itf['new']: levels['NEW-FAIL'].append(f"{len(itf['new'])} new pipeline bases with a pixel input the vertex shader does not write (metal-tt refuses the archive)")
            if itf and itf['known']: gr['known'].append(f"{itf['candidate'] - len(itf['new'])} pipeline bases with a pixel input the vertex shader does not write (as in the baseline: GitHub issue #283)")
            if route:
                t1 = time.time(); mode = 'quick' if a.quick else 'full'
                bf = baseline_dir(base, g) / f'smoke-{mode}.json'
                context = smoke_context(g, bart, route, a, rep['machine'])
                if bf.is_file() and json.loads(bf.read_text()).get('context') != context:
                    say(f'  {g.id}: the stored {mode} baseline of {base.id} has different inputs or run settings: recording it again'); bf.unlink()
                if not bf.is_file():
                    say(f'  {g.id}: no stored {mode} baseline for {base.id}: recording it')
                    runs = smoke_series(g, base, bart, route, a.quick, 'baseline', a, a.runs)
                    bf.parent.mkdir(parents=True, exist_ok=True); bf.write_text(json.dumps({'route': route, 'runs': runs, 'tree': base.id, 'context': context}, indent=1))
                bruns = json.loads(bf.read_text())['runs']
                cruns = smoke_series(g, cand, cart, route, a.quick, 'candidate', a, a.runs)
                lv, known, d = smoke_diff(bruns, cruns, route)
                for k, v in lv.items(): levels[k] += v
                gr['known'] += known
                gr['smoke'] = {'route': route, 'baseline': [public_run(r) for r in bruns], 'candidate': [public_run(r) for r in cruns], 'diff': d}
                gr['secs']['smoke'] = round(time.time() - t1, 1)
        except HarnessError as e:
            levels['ERROR'].append(str(e)); say(f'  {g.id}: [RED] {e}')
        except Exception as e:   # a harness bug: an error of this game, the others go on
            levels['ERROR'].append(f'{type(e).__name__}: {e}'); traceback.print_exc()
        settle(g, gr, levels)
    result = finish(rep, a)
    record_validated(a, rep, cand, games)
    return result



def capture_dir(g):
    return game_root(g) / 'captures'


def replayer_for(tree, g, a):
    dst = game_root(g) / 'replayer' / tree.id / 'nvn_replay'
    if dst.is_file(): return dst
    say(f'  {g.id}: building the replayer of {tree.id}')
    logs = game_root(g) / 'tmp'; logs.mkdir(parents=True, exist_ok=True); env = g.env(tree)
    (tree.path / 'dm/gfx/tests/nvn_replay').unlink(missing_ok=True)   # one binary per tree but one header per game: make would keep another game's binary
    for d, target in (('dm/host', 'game_profile'), ('dm/gfx/tests', 'nvn_replay')):   # the tests' rule keeps a stale profile header
        log = logs / f'replayer-{tree.id}-{g.id}-{target}.log'
        rc, _ = run_heavy(['make', '-C', tree.path / d, f'GAME={g.id}', target], log, tree.path, env, a, f'{g.id} {target}')
        if rc: raise HarnessError(f'{g.id}: the replayer of {tree.id} does not build (see {log})')
    dst.parent.mkdir(parents=True, exist_ok=True); shutil.copy2(tree.path / 'dm/gfx/tests/nvn_replay', dst)
    return dst


REPLAY_DIGEST = re.compile(r'^replay (\d+): digest ([0-9a-f]{64}) (==|!=) live ([0-9a-f]{64})', re.M)
REPLAY_PIXELS = re.compile(r'^replay (\d+): (\d+) pixels differ from the live frame \(largest byte difference (\d+), x (\d+)-(\d+) y (\d+)-(\d+)\)', re.M)


def parse_replays(text):
    """pixels None: a replay that equals the live frame, or a capture without the live pixels"""
    px = {int(m[1]): (int(m[2]), int(m[3]), [int(m[4]), int(m[5]), int(m[6]), int(m[7])]) for m in REPLAY_PIXELS.finditer(text)}
    out = []
    for m in REPLAY_DIGEST.finditer(text):
        k = int(m[1]); p = px.get(k)
        out.append({'index': k, 'digest': m[2], 'same': m[3] == '==', 'live': m[4], 'pixels': 0 if m[3] == '==' else p[0] if p else None,
                    'largest': p[1] if p else 0, 'box': p[2] if p else None})
    return out


def replay_runs(binary, cap, lib, prof, n, maxpx, g, a, what):
    """The libraries on the command line win over the capture's own settings"""
    env = dict(os.environ, DM_MSL_DIR=str(lib), DM_NVN_SHMAP=str(prof / 'shader_map.tsv'), TMPDIR=str(game_root(g) / 'tmp') + '/')
    check_disk(a.min_free_gb)
    busy = not wait_idle(a.wait_idle)
    take_lock(a.lock, what)
    log = game_root(g) / 'tmp' / f'replay-{Path(binary).parent.name}-{g.id}.log'
    try:
        t0 = time.monotonic()
        r = subprocess.run([str(binary), str(cap), '--repeat', str(n), '--max-pixels', str(maxpx)], cwd=cap.parent, env=env, capture_output=True, text=True, errors='replace')
        secs = round(time.monotonic() - t0, 1)
    finally:
        if a.lock and bench.lock_holder(a.lock) == os.getpid(): a.lock.unlink(missing_ok=True)
    text = r.stdout + r.stderr; log.write_text(text)
    red = list(dict.fromkeys(normalize_red(ln[ln.index('[RED]'):]) for ln in text.splitlines() if '[RED] nvn_replay' in ln))
    return {'exit': r.returncode, 'replays': parse_replays(text), 'red': red, 'secs': secs, 'busy': busy, 'log': str(log)}


def replay_ok(res, noise):
    return res['exit'] in (0, 1) and len(res['replays']) > 0 and all(x['same'] or (x['pixels'] is not None and x['pixels'] <= noise) for x in res['replays'])


def public_replay(res):
    return {'exit': res['exit'], 'secs': res['secs'], 'busy': res['busy'], 'red': res['red'],
            'replays': [{'digest': x['digest'][:16], 'same': x['same'], 'pixels': x['pixels'], 'largest': x['largest'], 'box': x['box']} for x in res['replays']]}


def replay_tolerance(noise):
    return int(noise * TOL['replay_noise_x'])


def replay_grade(base, cand, noise):
    """Which frame within the noise a noisy capture gives is chance, so they are not compared with the baseline's"""
    tol = replay_tolerance(noise)
    lv, known = collections.defaultdict(list), []
    worst_px = lambda r: max((x['pixels'] or 0 for x in r['replays']), default=0)
    if cand['exit'] == 2 or base['exit'] == 2:
        who = 'candidate' if cand['exit'] == 2 else 'baseline'
        why = ((cand if who == 'candidate' else base)['red'] or ['exit status 2'])[0]
        lv['ERROR'].append(f'the {who} cannot replay the capture ({why}): record a new one with regress.py capture')
        return lv, known
    if cand['exit'] not in (0, 1) or not cand['replays']:
        (known if base['exit'] not in (0, 1) else lv['NEW-FAIL']).append(f"the candidate's replay stopped (exit {cand['exit']}, {len(cand['replays'])} replays)")
        return lv, known
    cok, bok = replay_ok(cand, tol), replay_ok(base, tol)
    if not cok:
        x = max(cand['replays'], key=lambda x: x['pixels'] or 0)
        text = f"{x['pixels']} pixels differ from the live frame (largest byte difference {x['largest']}, box {x['box']}); the capture's noise is {noise}, the tolerance {tol}"
        if bok: lv['REGRESSION'].append(text)
        else: known.append(f'the baseline differs beyond the tolerance too ({worst_px(base)} pixels)'); lv['CHANGED'].append(text)
    return lv, known


def capture_meta(g):
    cur = capture_dir(g) / 'current.json'
    if not cur.is_file(): return None
    name = json.loads(cur.read_text())['name']
    meta = json.loads((capture_dir(g) / f'{name}.json').read_text())
    return meta | {'path': capture_dir(g) / f'{name}.nvncap'}


def cmd_capture(a):
    tree = Tree(a.rev); games = select(a, smoke=True)
    rep = new_report(a, 'capture', baseline=tree, candidate=None)
    for g in games:
        t0 = time.time(); gr = rep['games'][g.id] = {'name': g.name, 'status': 'PASS', 'reasons': [], 'known': [], 'secs': {}}
        try:
            route = g.route()
            if not route or not route.get('capture'):
                gr['known'].append('nothing to capture: a game whose route (dm/games/<id>/smoke.tsv) has a capture frame'); continue
            art = artifacts(tree, g, a, rewrite=a.rewrite)
            frame = route['capture']; cd = capture_dir(g); cd.mkdir(parents=True, exist_ok=True)
            name = f'{tree.id}-f{frame}'; cap = cd / f'{name}.nvncap'; cap.unlink(missing_ok=True)
            outdir = game_root(g) / 'runs' / f'{datetime.datetime.now():%Y%m%d-%H%M%S}-capture'
            env, _ = run_env(g, art, route, outdir, a)
            # DM_DETCLOCK can stall a game waiting for guest time; stand-in pipelines would draw differently from the replay
            env.update(DM_KEYS=route['keys'], DM_PSO_PREBUILD='0', DM_PSO_HYBRID='0', DM_NVN_CAPTURE=f'{frame}:1:{cap}')
            say(f'  {g.id}: capturing frame {frame} with {tree.id} → {cap}')
            # the capture step shows no frame until it ends (minutes): only the capture limit bounds it
            r = run_watched([art['host'], art['modules']], env, outdir, outdir / 'log.txt', a, limit=a.capture_limit, hang=max(route['hang'], a.capture_limit), kind='game',
                            what=f'{g.id} capture', frames=outdir / 'frames.tsv', until=r'DM_NVN_CAPTURE: frame \d+: [^\n]*')
            if not r['until'] or not cap.is_file():
                raise HarnessError(f'frame {frame} was not captured within {a.capture_limit:g} s (the game reached frame {r["max_frame"]}; see {outdir / "log.txt"})')
            gr['secs']['capture'] = round(time.time() - t0, 1); t1 = time.time()
            res = replay_runs(replayer_for(tree, g, a), cap, art['lib'], art['profile'], a.repeat, 1 << 40, g, a, f'{g.id} replay')
            if res['exit'] != 0 or len(res['replays']) != a.repeat or any(x['pixels'] is None for x in res['replays']):
                raise HarnessError(f"the new capture does not replay ({(res['red'] or ['exit ' + str(res['exit'])])[0]}; see {res['log']})")
            noise = max(x['pixels'] for x in res['replays'])
            meta = {'frame': frame, 'tree': tree.id, 'commit': tree.commit, 'chain': chain_version(tree.path), 'repeat': a.repeat, 'noise_px': noise,
                    'matches': sum(x['same'] for x in res['replays']), 'live': res['replays'][0]['live'][:16], 'date': datetime.date.today().isoformat()}
            (cd / f'{name}.json').write_text(json.dumps(meta, indent=1)); (cd / 'current.json').write_text(json.dumps({'name': name}))
            gr['capture'] = meta | {'replays': public_replay(res)['replays']}; gr['secs']['replay'] = round(time.time() - t1, 1)
            say(f"  {g.id}: frame {frame} captured; {meta['matches']} of {a.repeat} fresh replays equal the live frame, noise {noise} pixels")
        except HarnessError as e:
            gr['status'] = 'ERROR'; gr['reasons'].append(str(e)); say(f'  {g.id}: [RED] {e}')
        except Exception as e:   # a harness bug: an error of this game, the others go on
            gr['status'] = 'ERROR'; gr['reasons'].append(f'{type(e).__name__}: {e}'); traceback.print_exc()
    return finish(rep, a)


def cmd_replay(a):
    base = Tree(a.baseline or git('merge-base', 'HEAD', 'main')); cand = Tree(a.candidate)
    games = select(a, smoke=False)
    if not a.games: games = [g for g in games if capture_meta(g)]
    rep = new_report(a, 'replay', baseline=base, candidate=cand)
    for g in games:
        t0 = time.time(); gr = rep['games'][g.id] = {'name': g.name, 'status': 'PASS', 'reasons': [], 'known': [], 'secs': {}}
        levels = collections.defaultdict(list)
        try:
            meta = capture_meta(g)
            if not meta: raise HarnessError('no capture: regress.py capture records one (its route needs a capture frame)')
            out = {}
            for label, tree in (('baseline', base), ('candidate', cand)):
                m, lib = chain_build(tree, g, a)
                out[label] = replay_runs(replayer_for(tree, g, a), meta['path'], lib, profile_tables(tree, g, m, lib), a.repeat, replay_tolerance(meta['noise_px']), g, a, f'{g.id} replay {label}')
            lv, known = replay_grade(out['baseline'], out['candidate'], meta['noise_px'])
            for k, v in lv.items(): levels[k] += v
            gr['known'] += known
            gr['replay'] = {'capture': {k: meta[k] for k in ('frame', 'tree', 'chain', 'noise_px', 'date')}, 'baseline': public_replay(out['baseline']), 'candidate': public_replay(out['candidate'])}
            gr['secs']['replay'] = round(time.time() - t0, 1)
        except HarnessError as e:
            levels['ERROR'].append(str(e)); say(f'  {g.id}: [RED] {e}')
        except Exception as e:
            levels['ERROR'].append(f'{type(e).__name__}: {e}'); traceback.print_exc()
        settle(g, gr, levels)
    return finish(rep, a)


def local_games(want=None):   # a mistyped --games-dir is an error, not an empty list
    games = find_games(want)
    if not games: raise HarnessError(f'no game with a Mac build under {where()}')
    return games


def select(a, smoke):
    games = local_games(a.games.split(',') if a.games else None)
    say('games: ' + ', '.join(f"{g.id} ({g.name}{', route' if g.route() else ''}{', the build profile' if g.derived else ''})" for g in games))
    return games


def machine():
    hw = sh(['sysctl', '-n', 'hw.model']).stdout.strip(); cpu = sh(['sysctl', '-n', 'machdep.cpu.brand_string']).stdout.strip()
    return {'model': hw, 'chip': cpu, 'macos': sh(['sw_vers', '-productVersion']).stdout.strip(), 'xcode': sh(['xcodebuild', '-version']).stdout.split('\n')[0].strip()}


def new_report(a, command, baseline, candidate):
    return {'schema': 'nativenavi-regress/1', 'command': command, 'mode': 'static' if command == 'chain' else 'quick' if a.quick else 'full', 'started': datetime.datetime.now().isoformat(timespec='seconds'),
            't0': time.time(), 'machine': machine(), 'baseline': baseline.describe() if baseline else None, 'candidate': candidate.describe() if candidate else None,
            'tolerances': TOL, 'games': {}}


def finish(rep, a):
    rep['secs'] = round(time.time() - rep.pop('t0'), 1)
    st = [g['status'] for g in rep['games'].values()]
    rep['status'] = worst(*st) if st else 'ERROR'
    regress = any(s in ('NEW-FAIL', 'REGRESSION') for s in st) and rep['command'] != 'baseline'
    rep['exit'] = 1 if regress else 2 if 'ERROR' in st or not st else 0
    out = Path(a.out) if a.out else ROOT / 'reports' / f'{datetime.datetime.now():%Y%m%d-%H%M%S}-{rep["command"]}'
    out.mkdir(parents=True, exist_ok=True)
    (out / 'report.json').write_text(json.dumps(rep, indent=1))
    md = report_md(rep); (out / 'report.md').write_text(md)
    say('\n' + md + f'\nreport: {out / "report.json"}, {out / "report.md"}')
    return rep['exit']


def report_md(rep):
    b, c = rep.get('baseline'), rep.get('candidate')
    rev = lambda t: f"`{t['rev']}` {t['sha'][:12]}" + (' (+ uncommitted changes)' if t.get('dirty') else '') if t else '–'
    L = [f"## regress.py {rep['command']} ({rep['mode']}): {rep['status']}", '',
         f"Baseline {rev(b)}" + (f", candidate {rev(c)}" if c else '') + f"; {rep['machine']['chip']}, macOS {rep['machine']['macos']}, {rep['machine']['xcode']}; {rep['secs']:g} s", '',
         '| game | status | shaders (base → cand) | newly failing | newly building | changed MSL | interface (new / known) | boot | fps p50 | frame p99 ms | peak MB | prepare s | new RED |',
         '|---|---|---|---|---|---|---|---|---|---|---|---|---|']
    for gid, g in rep['games'].items():
        ch = g.get('chain', {}); sm = g.get('smoke', {})
        bb, cb = ch.get('baseline') or {}, ch.get('candidate') or {}
        shaders = f"{bb.get('ok', '–')}/{bb.get('total', '–')}" + (f" → {cb.get('ok')}/{cb.get('total')}" if cb else '')
        itf = ch.get('interface') or {}
        itf_s = f"{len(itf.get('new', []))} / {len(itf.get('known', []))}" if 'new' in itf else (f"{itf.get('baseline')} bad" if itf else '–')
        runs = sm.get('candidate') or sm.get('baseline') or []
        boot = ('ok' if runs and not any(run_failures(r, sm['route']) for r in runs) else 'FAIL') if runs else '–'
        def mv(k, sm=sm):
            bv = med((r.get(k) for r in sm.get('baseline', []))); cv = med((r.get(k) for r in sm.get('candidate', [])))
            if 'candidate' in sm: return f'{bv} → {cv}'
            return str(bv) if bv is not None else '–'
        nr = len((sm.get('diff') or {}).get('new_red', [])) if 'diff' in sm else '–'
        L.append(f"| {g['name']} `{gid}` | **{g['status']}** | {shaders} | {len(ch.get('newly_failing', [])) if cb else '–'} | {len(ch.get('newly_passing', [])) if cb else '–'} | "
                 f"{(ch.get('changed') or {}).get('msl', '–') if cb else '–'} | {itf_s} | {boot} | {mv('fps')} | {mv('frame_p99')} | {mv('peak_footprint_mb')} | {mv('prepare_s')} | {nr} |")
    for gid, g in rep['games'].items():
        L += ['', f"### {g['name']} `{gid}`: {g['status']}"]
        L += [f'- {x}' for x in g['reasons']] + [f'- known (baseline too): {x}' for x in g['known']]
        ch = g.get('chain', {})
        for x in ch.get('newly_failing', [])[:30]: L.append(f"  - newly failing `{x['key']}` {x['status']}: {x['error'][:120]}")
        for x in ch.get('added_failing', [])[:30]: L.append(f"  - new shader failing `{x['key']}` {x['status']}: {x['error'][:120]}")
        for kind, text in LOSS_TEXT.items():
            for x in (ch.get('losses') or {}).get(kind, {}).get('keys', [])[:30]: L.append(f"  - more {text} `{x['key']}`: {x['baseline'] or 'none'} → {x['candidate']}")
        if ch.get('changed', {}).get('keys'): L.append('  - changed shaders: ' + ', '.join(f'`{k}`' for k in ch['changed']['keys'][:40]) + (' …' if ch['changed']['shaders'] > 40 else ''))
        itf = ch.get('interface') or {}
        for x in (itf.get('new', []) + itf.get('known', []))[:20]:
            L.append(f"  - {'new' if x in itf.get('new', []) else 'known'} interface: vs `{x['vs']}` {x['entry']} → ps `{x['ps']}`: " + ', '.join(f'{l} not written' for l in x['missing']) + ', '.join(x['type']))
        d = (g.get('smoke') or {}).get('diff') or {}
        for x in d.get('new_red', [])[:15]: L.append(f"  - new RED ×{x['count']}: `{x['text']}`")
        if d.get('shots'): L.append('  - screenshots (s: dHash bits / RGB diff / baseline noise): ' + ', '.join(f"{t}: {v['dhash_bits']}/{v['rgb_diff']}/{v['baseline_noise']}" for t, v in d['shots'].items()))
        sm = g.get('smoke') or {}
        for label in ('baseline', 'candidate'):
            for r in sm.get(label, []):
                pb = r.get('prebuild') or {}
                L.append(f"  - {label}: exit {r.get('exit')}, first frame {r.get('first_frame_s')} s, max frame {r.get('max_frame')}, reached {r.get('reached')}, prepare {r.get('prepare_s')} s"
                         + (f", prebuild {pb.get('wall_s')} s ({pb.get('built', 0):g} built, {pb.get('failed', 0):g} failed)" if pb else '')
                         + f", fps {r.get('fps')}, p50/p99 {r.get('frame_p50')}/{r.get('frame_p99')} ms, peak {r.get('peak_footprint_mb')} MB" + (', busy Mac' if r.get('busy') else '') + (', window covered' if r.get('covered') else '')
                         + (f", missing shader libraries {red_counts(r)[MISSING_LIB]}" if red_counts(r)[MISSING_LIB] else '')
                         + (', hang: state dump in log.txt' if r.get('hang_dump') else '') + (f", thread stacks {r['hang_sample']}" if r.get('hang_sample') else ''))
        rp = g.get('replay')
        if rp:
            c = rp['capture']; L.append(f"  - replay of frame {c['frame']} (captured with {c['tree']}, chain {c['chain']}, {c['date']}; noise {c['noise_px']} pixels, tolerance {replay_tolerance(c['noise_px'])})")
            for label in ('baseline', 'candidate'):
                r = rp[label]; xs = r['replays']
                L.append(f"  - {label}: exit {r['exit']}, {sum(x['same'] for x in xs)} of {len(xs)} equal the live frame, at most {max((x['pixels'] or 0 for x in xs), default=0)} pixels differ, {r['secs']} s"
                         + (', busy Mac' if r.get('busy') else '') + ''.join(f"; `{t}`" for t in r['red'][:3]))
        cp = g.get('capture')
        if cp: L.append(f"  - capture: frame {cp['frame']}, chain {cp['chain']}; {cp['matches']} of {cp['repeat']} fresh replays equal the live frame, noise {cp['noise_px']} pixels")
        if g.get('secs'): L.append("  - time: " + ', '.join(f'{k} {v:g} s' for k, v in g['secs'].items()))
    return '\n'.join(L) + '\n'


def validated_text(gid):
    rows, cur = read_validated(REPO / 'dm/games' / gid / VALIDATED), chain_version()
    return '; '.join(f"{m} chain {r.get('chain', '?')} ({'current' if r.get('chain') == cur else 'old, now ' + str(cur)}) {r.get('date', '?')} {r.get('commit', '?')}" for m, r in rows.items()) or 'never recorded'


def cmd_list(a):
    for g in local_games():
        r = g.route()
        bl = sorted(p.parent.name + '/' + p.stem for p in (game_root(g) / 'baselines').glob('*/smoke-*.json'))
        say(f'{g.id}  {g.name}  build {g.ver}  route: {"yes" if r else "no (dm/games/" + g.id + "/smoke.tsv)"}  baselines: {", ".join(bl) or "none"}  green: {validated_text(g.id)}')
    return 0


def main():
    global ROOT, GAMES, BUILD
    ap = argparse.ArgumentParser(description='Regression harness: chain diff, interface check and boot smoke on this Mac\'s build of the game (see the comment at the top of this file).')
    ap.add_argument('--root', default=os.environ.get('REGRESS_ROOT', ''), help='source trees and reports (REGRESS_ROOT); before the command')
    ap.add_argument('--games-dir', default=os.environ.get('REGRESS_GAMES', ''), help='the folder of the game folders, each with its Mac build <id>_build (REGRESS_GAMES); before the command')
    ap.add_argument('--build', default=os.environ.get('REGRESS_BUILD', ''), help='in place of --games-dir: the game\'s build folder under any name (REGRESS_BUILD); before the command')
    sub = ap.add_subparsers(dest='cmd', required=True)
    def common(p, smoke=True):
        p.add_argument('--games', help='title IDs, comma-separated (default: every title of dm/games with a Mac build, and for the runs a smoke route)')
        p.add_argument('--jobs', type=int, help='workers for the shader builds (default: the cores; a build pauses while another process holds the measuring lock)')
        p.add_argument('--shader-cache-gb', type=shader_cache_gb, help='per-game regression compile cache limit in GiB (default: at least 8 GiB, or four times the largest shader-library image); enforced between builds')
        p.add_argument('--out', help='the report folder (default <root>/reports/<date-time>-<command>)')
        p.add_argument('--min-free-gb', type=float, default=3.0, help='stop when the internal disk has less free once Metal\'s idle build folders are removed (scripts/clean_metal_cache.py; default 3)')
        p.add_argument('--lock', default=os.environ.get('DM_MEASURE_LOCK', ''), help='the measuring lock shared with bench.py --lock (DM_MEASURE_LOCK): held while a game runs; shader builds pause while another process holds it')
        if smoke:
            p.add_argument('--quick', action='store_true', help='the chain checks and a short boot (the route\'s quick seconds, no prebuild)')
            p.add_argument('--no-smoke', action='store_true', help='no game runs')
            p.add_argument('--record', action='store_true', help='write dm/games/<id>/validated.tsv for each game that is green after a boot run (chain, commit, mode, date, machine)')
            p.add_argument('--runs', type=int, default=1, help='runs per revision (default 1)')
            p.add_argument('--wait-idle', type=float, default=900, help='seconds to wait for other builds to end before a run (default 900)')
            p.add_argument('--rewrite', action='store_true', help='rewrite the modules with each revision\'s rewriter (default only when the rewriters differ)')
            p.add_argument('--no-hud', action='store_true', help='no Metal performance HUD')
            p.add_argument('--env', action='append', default=[], help='KEY=VALUE for every run (repeatable)')
            p.add_argument('--prebuild-limit', type=float, default=1200, help='the longest pipeline prebuild (default 1200 s)')
            p.add_argument('--prebuild-hang', type=float, default=120, help='seconds without prebuild progress that count as a hang (default 120)')
    p = sub.add_parser('baseline', help='record the runs of a revision'); p.add_argument('--rev', default='main'); common(p)
    p = sub.add_parser('check', help='compare a candidate with the stored baseline'); p.add_argument('--baseline'); p.add_argument('--candidate', default='worktree'); common(p)
    p = sub.add_parser('chain', help='the static checks only'); p.add_argument('--baseline'); p.add_argument('--candidate', default='worktree'); common(p, smoke=False)
    p = sub.add_parser('capture', help='capture one frame per game (the route\'s capture frame) and measure its replay noise'); p.add_argument('--rev', default='main')
    p.add_argument('--repeat', type=int, default=8, help='fresh replays that measure the capture\'s noise (default 8)')
    p.add_argument('--capture-limit', type=float, default=600, help='seconds of play from the first frame the game may take to reach the frame and write it, and the most the start before it may take (default 600: a covered window runs at a third of the rate)'); common(p)
    p = sub.add_parser('replay', help='replay each game\'s capture against a baseline and a candidate'); p.add_argument('--baseline'); p.add_argument('--candidate', default='worktree')
    p.add_argument('--repeat', type=int, default=3, help='fresh replays per revision (default 3)')
    p.add_argument('--wait-idle', type=float, default=900, help='seconds to wait for other builds to end before replaying (default 900)'); common(p, smoke=False)
    sub.add_parser('list', help='the games, routes and baselines')
    a = ap.parse_args()
    missing = [o for o, v in (('--root (REGRESS_ROOT)', a.root), ('--games-dir (REGRESS_GAMES) or --build (REGRESS_BUILD)', a.games_dir or a.build)) if not v]
    if missing: ap.error(f'set {" and ".join(missing)}: where the harness keeps its trees and reports, and the folder that holds the game folder with its <id>_build '
                         f'or the build folder itself, for example regress.py --root <drive>/harness --build ~/Library/Developer/NativeNavi/Build {a.cmd} ... '
                         f'(the options go before the command)')
    if a.games_dir and a.build: ap.error('--games-dir and --build both name where the game is: give one')
    ROOT, GAMES, BUILD = Path(a.root).expanduser(), Path(a.games_dir).expanduser(), Path(a.build).expanduser().resolve() if a.build else None
    # the finally blocks stop games and builds in their own sessions, which a closed terminal's SIGHUP does not reach
    for sig in (signal.SIGTERM, signal.SIGHUP): signal.signal(sig, lambda s, _: sys.exit(128 + s))
    try:
        if a.cmd == 'list': return cmd_list(a)
        ROOT.mkdir(parents=True, exist_ok=True); (ROOT / 'tmp').mkdir(exist_ok=True)
        if a.cmd == 'chain': a.quick = False; a.no_smoke = True; a.rewrite = False
        if a.cmd == 'replay': a.quick = False
        a.lock = a.pause_lock = Path(a.lock) if a.lock else None
        a.jobs = a.jobs or os.cpu_count() or 8
        a.tools_fp = toolchain_fp()
        free = check_disk(a.min_free_gb, clean=True); say(f'internal disk: {free:.1f} GB free; root {ROOT}; {a.jobs} workers')
        rc = {'baseline': cmd_baseline, 'check': cmd_check, 'chain': lambda a: cmd_check(a, smoke=False), 'capture': cmd_capture, 'replay': cmd_replay}[a.cmd](a)
        for w in sorted(WORK_FOLDERS): tree_tar.pack_quiet(w, say)
        return rc
    except HarnessError as e:
        print(f'[RED] regress.py: {e}', file=sys.stderr); return 2


if __name__ == '__main__':
    sys.exit(main())
