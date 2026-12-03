#!/usr/bin/env python3
# Game profiles: dm/games/<title ID>/game.tsv (key <TAB> values; keys: dm/games/README.md).
# Usage: game.py list | <id> <key> [<default>] | header <id> <out.h> | modules <id> <rewritten modules folder> | dir <id> | link <id> <link> (make cannot take paths with spaces)
# DM_GAMES_DIR (':'-separated) adds profile folders searched after dm/games (the packing script's derived profiles); DM_GAMES_FIRST=1 searches them first.
import os, re, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


class Game:
    def __init__(self, d):
        self.dir = Path(d).resolve()
        self.id = self.dir.name
        self.rows = []
        for line in (self.dir / 'game.tsv').read_text(encoding='utf-8').splitlines():
            if not line.strip() or line.lstrip().startswith('#'): continue
            c = line.split('\t')
            self.rows.append((c[0].strip(), [v.strip() for v in c[1:]]))

    def values(self, key):   # keys such as build repeat
        return [v for k, v in self.rows if k == key]

    def get(self, key, default=None):
        r = self.values(key)
        if r: return '\t'.join(r[0])
        if default is None: raise KeyError(f'{self.dir / "game.tsv"} has no key {key}')
        return default

    def words(self, key, default=None): return self.get(key, default).split()
    def int(self, key): return int(self.get(key), 0)
    def table(self, name): return self.dir / name

    @property
    def title_id(self): return int(self.get('title_id'), 16)

    def builds(self):
        """{version: {'display': display version, module name: build ID, ...}}"""
        out = {}
        for ver, disp, *mods in self.values('build'):
            out[ver] = dict([('display', disp)] + [tuple(m.split('=', 1)) for m in mods])
        return out

    def build_modules(self):
        """{main build ID: [modules]}, in the load order of modules; a row's modules that modules does not list stay unloaded"""
        order, out = self.words('modules'), {}
        for b in self.builds().values():
            if 'main' in b: out[b['main']] = [m for m in order if m in b]
        return out

    def modules_in(self, folder):   # versions may differ in modules
        folder = Path(folder)
        return [m for m in self.words('modules', 'main') if (folder / m).is_file() or (folder / f'{m}.patched.bin').is_file()]

    def pairs(self, key):
        return [tuple(w.split('=', 1)) for w in self.words(key)]


def extra_dirs():
    return [Path(p) for p in os.environ.get('DM_GAMES_DIR', '').split(':') if p]


def search_dirs():
    return extra_dirs() + [HERE] if os.environ.get('DM_GAMES_FIRST') else [HERE] + extra_dirs()


def find_dir(name):
    if os.sep in str(name): return Path(name)
    return next((d / name for d in search_dirs() if (d / name / 'game.tsv').exists()), HERE / name)


DEFAULT = '0400486024DEC000'


def load(name=None):
    name = name or os.environ.get('DM_GAME') or DEFAULT
    d = find_dir(name)
    if not (d / 'game.tsv').exists():
        have = ', '.join(f'{g.id} ({g.get("name", "")})' for g in all_games())
        raise SystemExit(f'[RED] no game profile {d / "game.tsv"} (DM_GAME / GAME take the base game title ID: {have})')
    return Game(d)


def all_games(skip=()):   # skip: the packing script's own derived profiles, never taken as registered ones
    out, seen, skip = [], set(), {Path(d).resolve() for d in skip}
    for root in search_dirs():
        if not root.is_dir() or root.resolve() in skip: continue
        for d in sorted(root.iterdir()):
            if (d / 'game.tsv').exists() and d.name not in seen:
                seen.add(d.name)
                out.append(Game(d))
    return out


def by_title(tid, skip=()):
    return next((g for g in all_games(skip) if g.title_id == tid), None)


def by_build(main_id, skip=()):   # a release of the same build under another title ID
    return next((g for g in all_games(skip) if any(b.get('main') == main_id for b in g.builds().values())), None)


# NDSR pack sources (shader_split.py ndsr_shaders), under whatever name ships them; a shader whose colour the host does not know runs as the game's
UPSCALER_SOURCE = re.compile(r'#NDSR@0x[0-9a-f]+$')
# agl's variable-ratio NDSR: a chain of compute dispatches a frame, told apart by what they bind (up_chain_dispatch)
UPSCALER_CHAIN_SOURCE = re.compile(r'/agl_ndsr_vr(_light)?\.pck#')


def upscaler_keys(g, source=UPSCALER_SOURCE):
    """Sorted 16-digit keys from the shader map's source column; none without a map"""
    p = g.table('shader_map.tsv')
    if not p.exists(): return []
    keys = set()
    for line in p.read_text(encoding='utf-8').splitlines():
        c = line.split('\t')
        if len(c) >= 5 and c[2] == 'compute' and source.search(c[4]) and re.fullmatch(r'[0-9a-f]{16}', c[3]): keys.add(c[3])
    return sorted(keys)


def murmur3(s):
    """MurmurHash3 x86 32-bit, seed 0: how the game's GameDataMgr names its fields and enum values"""
    b, h, m = s.encode(), 0, 0xffffffff
    rotl = lambda x, r: (x << r | x >> (32 - r)) & m
    mix = lambda k: rotl(k * 0xcc9e2d51 & m, 15) * 0x1b873593 & m
    for i in range(0, len(b) - len(b) % 4, 4):
        h = (rotl(h ^ mix(int.from_bytes(b[i:i + 4], 'little')), 13) * 5 + 0xe6546b64) & m
    if len(b) % 4: h ^= mix(int.from_bytes(b[len(b) - len(b) % 4:], 'little'))
    h ^= len(b)
    for sh, k in ((16, 0x85ebca6b), (13, 0xc2b2ae35)): h = (h ^ h >> sh) * k & m
    return h ^ h >> 16


GD_KINDS = ('Bool', 'Int', 'UInt', 'Enum', 'String64', 'String64Array')   # the value kinds gamedata.c reads


def gamedata(g):
    """gamedata.tsv (its header describes the rows) → {'builds', 'entries', 'types', 'fields', 'menus'}; empty lists without the table"""
    out = {'builds': [], 'entries': None, 'types': {}, 'fields': [], 'menus': []}
    p = g.table('gamedata.tsv')
    if not p.is_file(): return out
    def num(s, what):
        try: return int(s, 0)
        except ValueError: sys.exit(f'{p}: {what} must be a number: {s}')
    for n, line in enumerate(p.read_text(encoding='utf-8').splitlines(), 1):
        if not line.strip() or line.lstrip().startswith('#'): continue
        c = [v.strip() for v in line.split('\t')]
        want = {'build': 4, 'entries': 4, 'type': 5, 'field': 4, 'menu': 3}.get(c[0])
        if want is None or len(c) != want: sys.exit(f'{p}:{n}: a row is build, entries, type, field or menu with its columns: {line}')
        if c[0] == 'build':
            if not re.fullmatch(r'[0-9a-f]{32}', c[1]): sys.exit(f'{p}:{n}: a build is main\'s build ID, 32 lowercase hex digits: {c[1]}')
            out['builds'].append((c[1], num(c[2], 'a slot'), num(c[3], 'a vtable')))
        elif c[0] == 'entries': out['entries'] = tuple(num(v, 'an entry offset') for v in c[1:])
        elif c[0] == 'type':
            if c[1] not in GD_KINDS: sys.exit(f'{p}:{n}: gamedata.c reads only {", ".join(GD_KINDS)}: {c[1]}')
            t = tuple(num(v, 'a type number, stride or value offset') for v in c[2:])
            if not (t[0] < 64 and t[2] < t[1]): sys.exit(f'{p}:{n}: a type number is below 64 and its value lies inside its stride: {line}')
            out['types'][c[1]] = t
        elif c[0] == 'field':
            if c[2] not in out['types']: sys.exit(f'{p}:{n}: field {c[1]}: no type row for {c[2]} above it')
            out['fields'].append((c[1], c[2], num(c[3], 'a hash') if c[3].startswith('0x') else murmur3(c[3])))
        else: out['menus'].append((c[1], murmur3(c[2])))
    roles = [f[0] for f in out['fields']] + [m[0] for m in out['menus']]
    if len(set(roles)) != len(roles): sys.exit(f'{p}: a role named twice')
    if out['builds'] and out['entries'] is None: sys.exit(f'{p}: no entries row')
    return out


SR_KEYS = ('A', 'B', 'X', 'Y', 'LS', 'RS', 'L', 'R', 'ZL', 'ZR', 'Plus', 'Minus', 'Left', 'Up', 'Right', 'Down')   # NpadButton order, as DM_KEYS names them (hle_hid.c)


def speedrun(g):
    """speedrun.tsv (its header describes the rows) → {'node': 6 offsets or None, 'starts': [(file, node, button, key)], 'ends': [(file, node, mask, key, armed hash)],
    'load': (file, node, value, end file, end node) or None, 'events': [(main build, manager)], 'event': 6 offsets or None, 'cutscenes': [event types]}"""
    out = {'node': None, 'starts': [], 'ends': [], 'load': None, 'events': [], 'event': None, 'cutscenes': []}
    p = g.table('speedrun.tsv')
    if not p.is_file(): return out
    def num(s, what):
        try: return int(s, 0)
        except ValueError: sys.exit(f'{p}: {what} must be a number: {s}')
    def key(s, n):
        if s not in SR_KEYS: sys.exit(f'{p}:{n}: a key is one of {", ".join(SR_KEYS)}: {s}')
        return SR_KEYS.index(s)
    def node_idx(s, n):
        if not s.isdigit() or int(s) >= 1 << 16: sys.exit(f'{p}:{n}: an AINB file name and a node index (0 to 65535): {s}')
        return int(s)
    for n, line in enumerate(p.read_text(encoding='utf-8').splitlines(), 1):
        if not line.strip() or line.lstrip().startswith('#'): continue
        c = [v.strip() for v in line.split('\t')]
        want = {'node': 7, 'start': 5, 'end': 6, 'load': 6, 'event': 3, 'events': 7}.get(c[0])
        if c[0] == 'cutscene' and len(c) >= 2: want = len(c)
        if want is None or len(c) != want: sys.exit(f'{p}:{n}: a row is node, start, end, load, event, events or cutscene with its columns: {line}')
        if c[0] == 'event':
            if not re.fullmatch(r'[0-9a-f]{32}', c[1]): sys.exit(f'{p}:{n}: an event row names main\'s build ID, 32 lowercase hex digits: {c[1]}')
            if c[1] in (b for b, _ in out['events']): sys.exit(f'{p}:{n}: build {c[1]} has an event row already')
            slot = num(c[2], 'a manager slot')
            if not 0 < slot < 1 << 32: sys.exit(f'{p}:{n}: a manager slot is a nonzero 32-bit offset: {c[2]}')
            out['events'].append((c[1], slot))
        elif c[0] in ('events', 'cutscene'):
            if out[{'events': 'event', 'cutscene': 'cutscenes'}[c[0]]]: sys.exit(f'{p}:{n}: more than one {c[0]} row')
            v = tuple(num(x, 'an event offset' if c[0] == 'events' else 'an event type') for x in c[1:])
            if any(x < 0 or x >= 1 << 16 for x in v): sys.exit(f'{p}:{n}: an event offset or type is 0 to 65535: {line}')
            if c[0] == 'events': out['event'] = v
            else: out['cutscenes'] = list(v)
        elif c[0] == 'node':
            if out['node'] is not None: sys.exit(f'{p}:{n}: more than one node row')
            offs = tuple(num(v, 'a node offset') for v in c[1:])
            if any(v < 0 for v in offs): sys.exit(f'{p}:{n}: a node offset must not be negative: {line}')
            out['node'] = offs
        elif not re.fullmatch(r'[A-Za-z0-9_.]{1,63}', c[1]) or (c[0] == 'load' and not re.fullmatch(r'[A-Za-z0-9_.]{1,63}', c[4])):
            sys.exit(f'{p}:{n}: an AINB file name and a node index: {line}')
        elif c[0] == 'load':
            if out['load'] is not None: sys.exit(f'{p}:{n}: more than one load row')
            idx, end_idx = node_idx(c[2], n), node_idx(c[5], n)
            v = num(c[3], 'a UI type')
            if not 0 <= v < 256: sys.exit(f'{p}:{n}: a UI type is 0 to 255: {c[3]}')
            out['load'] = (c[1], idx, v, c[4], end_idx)
        elif c[0] == 'start':
            idx = node_idx(c[2], n)
            if not re.fullmatch(r'[A-Za-z0-9_]{1,63}', c[3]): sys.exit(f'{p}:{n}: a button is a screen button\'s name: {c[3]}')
            out['starts'].append((c[1], idx, c[3], key(c[4], n)))
        else:
            idx = node_idx(c[2], n)
            mask = num(c[3], 'a trigger mask')
            if not 0 < mask < 1 << 32: sys.exit(f'{p}:{n}: a trigger mask is a nonzero 32-bit value: {c[3]}')
            if not c[5]: sys.exit(f'{p}:{n}: an end row needs an armed GameData flag: {line}')
            armed = num(c[5], 'a hash') if c[5].startswith(('0x', '0X')) else murmur3(c[5])
            if not 0 < armed < 1 << 32: sys.exit(f'{p}:{n}: an armed hash is a nonzero 32-bit value: {c[5]}')
            out['ends'].append((c[1], idx, mask, key(c[4], n), armed))
    if (out['starts'] or out['ends'] or out['load']) and out['node'] is None: sys.exit(f'{p}: no node row')
    if bool(out['starts']) != bool(out['ends']) or (out['load'] is not None and not out['starts']): sys.exit(f'{p}: a timer needs both start and end rows')
    if any((out['events'], out['event'], out['cutscenes'])):
        if out['event'] is None: sys.exit(f'{p}: event and cutscene rows need an events row')
        if not (out['events'] and out['cutscenes'] and out['starts']): sys.exit(f'{p}: cutscenes need a timer, event rows and a cutscene row')
    return out


def saves(g):
    """saves.tsv (its header describes the rows) → {'slot', 'caption', 'magic', 'entries', 'autosave', 'time': 5 hashes}, or None without the table"""
    p = g.table('saves.tsv')
    if not p.is_file(): return None
    def num(s, n, what, lo=1):
        try: v = int(s, 0)
        except ValueError: sys.exit(f'{p}:{n}: {what} must be a number: {s}')
        if not lo <= v < 1 << 32: sys.exit(f'{p}:{n}: {what} is a nonzero 32-bit value: {s}')
        return v
    out, cols = {}, {'slot': 2, 'caption': 2, 'format': 3, 'autosave': 2, 'time': 6}
    for n, line in enumerate(p.read_text(encoding='utf-8').splitlines(), 1):
        if not line.strip() or line.lstrip().startswith('#'): continue
        c = [v.strip() for v in line.split('\t')]
        if cols.get(c[0]) != len(c): sys.exit(f'{p}:{n}: a row is {", ".join(cols)} with its columns: {line}')
        if c[0] in out or (c[0] == 'format' and 'magic' in out): sys.exit(f'{p}:{n}: more than one {c[0]} row')
        if c[0] in ('slot', 'caption'):
            if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,31}', c[1]): sys.exit(f'{p}:{n}: a {c[0]} is a file name: {c[1]}')
            out[c[0]] = c[1]
        elif c[0] == 'format':
            out['magic'], out['entries'] = num(c[1], n, 'a magic'), num(c[2], n, 'an entries offset')
            if out['entries'] % 8 or out['entries'] < 12: sys.exit(f'{p}:{n}: the entries start past the header\'s data offset (+8), 8-aligned: {c[2]}')
        elif c[0] == 'autosave': out['autosave'] = num(c[1], n, 'a hash')
        else: out['time'] = tuple(num(v, n, 'a hash') for v in c[1:])
    missing = [k for k in ('slot', 'caption', 'magic', 'autosave', 'time') if k not in out]
    if missing: sys.exit(f'{p}: no {", ".join("format" if k == "magic" else k for k in missing)} row')
    return out


def header(g):
    return header_one(g)


def header_one(g):
    q = lambda s: '"' + s.replace('\\', '\\\\').replace('"', '\\"') + '"'
    mods = g.words('modules')
    vers = ', '.join('{' + q(b['main']) + ', ' + q(b['display']) + '}' for b in g.builds().values() if 'main' in b)
    pi = g.get('present_interval', 'game')
    if pi not in ('game', 'display'): sys.exit(f'{g.id}: present_interval must be game or display: {pi}')
    ft = g.get('fps_target', '0')
    if ft not in ('0', '30', '60'): sys.exit(f'{g.id}: fps_target must be 0, 30 or 60: {ft}')
    fm = g.get('fps_max', '60')
    if fm not in ('60', '120'): sys.exit(f'{g.id}: fps_max must be 60 or 120: {fm}')
    fh = g.get('fps_hold', 'on')
    if fh not in ('on', 'off'): sys.exit(f'{g.id}: fps_hold must be on or off: {fh}')
    ps = g.get('present_snap', 'off')
    if ps not in ('on', 'off'): sys.exit(f'{g.id}: present_snap must be on or off: {ps}')
    if g.get('enc_thread', ''): print(f'{g.id}: enc_thread is ignored: Metal encoding runs on its own thread for every game (DM_NVN_ENC_THREAD=0 turns it off)', file=sys.stderr)
    cp = g.get('core_preempt', 'off')
    if cp not in ('on', 'off'): sys.exit(f'{g.id}: core_preempt must be on or off: {cp}')
    # keys a derived profile in a build folder may still carry
    if g.get('shader_key_skip', ''): print(f'{g.id}: shader_key_skip is ignored: an NVN2 shader key never left control bytes out, and the host and the shader chain read no other', file=sys.stderr)
    if g.get('render_cond', ''): print(f'{g.id}: render_cond is ignored: the host evaluates NVN conditional rendering for every game', file=sys.stderr)
    rah = g.get('replay_ahead', 'off')
    if rah not in ('on', 'off'): sys.exit(f'{g.id}: replay_ahead must be on or off: {rah}')
    tfu = g.get('tex_flush_upload', 'off')
    if tfu not in ('on', 'off'): sys.exit(f'{g.id}: tex_flush_upload must be on or off: {tfu}')
    tdu = g.get('tex_dirty_upload', 'off')
    if tdu not in ('on', 'off') or (tdu == 'on' and tfu != 'on'): sys.exit(f'{g.id}: tex_dirty_upload must be on or off, and needs tex_flush_upload on: {tdu}')
    tds = g.get('tex_dyn_slots', 'off')
    if tds not in ('on', 'off'): sys.exit(f'{g.id}: tex_dyn_slots must be on or off: {tds}')
    vcr = g.get('vconv_range', 'off')
    if vcr not in ('on', 'off'): sys.exit(f'{g.id}: vconv_range must be on or off: {vcr}')
    mml = g.get('mem_map_limit', 'off')
    if mml not in ('on', 'off'): sys.exit(f'{g.id}: mem_map_limit must be on or off: {mml}')
    ush = g.get('upscaler_sharpness', '1.0')
    if not re.fullmatch(r'[01]\.\d{1,2}', ush) or float(ush) > 1: sys.exit(f'{g.id}: upscaler_sharpness must be 0.0 to 1.0: {ush}')
    ups = upscaler_keys(g)
    upc = upscaler_keys(g, UPSCALER_CHAIN_SOURCE)
    dbr = g.get('draw_barriers', 'full')
    if dbr not in ('full', 'game'): sys.exit(f'{g.id}: draw_barriers must be full or game: {dbr}')
    tsh = g.get('gpu_ts_hz', '0')
    if not tsh.isdigit(): sys.exit(f'{g.id}: gpu_ts_hz must be a rate in Hz, or 0 for the game\'s NVN: {tsh}')
    om = g.get('op_mode', 'console')
    if om not in ('console', 'handheld'): sys.exit(f'{g.id}: op_mode must be console or handheld: {om}')
    pm = g.get('perf_mode', 'follow')
    if pm not in ('follow', 'boost'): sys.exit(f'{g.id}: perf_mode must be follow or boost: {pm}')
    dmo = g.get('depth_mode', 'gl')
    if dmo not in ('gl', 'zero'): sys.exit(f'{g.id}: depth_mode must be gl or zero: {dmo}')
    dca = g.get('discord_app', '')
    if dca and not re.fullmatch(r'\d{15,21}', dca): sys.exit(f'{g.id}: discord_app must be a Discord application ID (digits): {dca}')
    dci = g.get('discord_image', '')
    if dci and not re.fullmatch(r'[a-z0-9_-]{1,32}', dci): sys.exit(f'{g.id}: discord_image must be an art asset key (lowercase, at most 32 characters): {dci}')
    gd = gamedata(g)
    gde = gd['entries'] or (0, 0, 0)
    sr = speedrun(g)
    srn, ld = sr['node'] or (0,) * 6, sr['load']
    sv = saves(g) or {'slot': '', 'caption': '', 'magic': 0, 'entries': 0, 'autosave': 0, 'time': (0,) * 5}
    src = f'dm/games/{g.id}' if g.dir.parent == HERE else str(g.dir)
    L = [f'// Generated by dm/games/game.py from {src}/game.tsv; do not edit',
         '#pragma once',
         f'#define DM_GAME_ID {q(g.id)}',
         f'#define DM_GAME_NAME {q(g.get("name"))}',
         f'#define DM_GAME_PROGRAM_ID 0x{int(g.get("program_id"), 16):016X}ull',
         f'#define DM_GAME_MODULES {{{", ".join(map(q, mods))}}}',
         f'#define DM_GAME_NMOD {len(mods)}',
         # a version may lack a module another has
         f'#define DM_GAME_BUILD_MODULES {", ".join("{" + q(bid) + ", " + q(" ".join(ms)) + "}" for bid, ms in g.build_modules().items()) or "{0}"}',
         f'#define DM_GAME_ROMFS_MARKER {q(g.get("romfs_marker"))}',
         f'#define DM_GAME_MEM_RESERVE {g.int("mem_reserve"):#x}ull',
         f'#define DM_GAME_MEM_ALIAS {g.int("mem_alias"):#x}ull',
         f'#define DM_GAME_MEM_STACK {g.int("mem_stack"):#x}ull',
         f'#define DM_GAME_APP_POOL {g.int("app_pool"):#x}ull',
         f'#define DM_GAME_MEM_USED {int(g.get("mem_used", "0x4000000"), 0):#x}ull',
         f'#define DM_GAME_SYS_RESOURCE {int(g.get("sys_resource", "0x2000000"), 0):#x}ull',   # 0 = no virtual address memory
         f'#define DM_GAME_ARGS {q(g.get("game_args", ""))}',
         f'#define DM_GAME_ENV {q(g.get("game_env", ""))}',
         f'#define DM_GAME_MEM_MAP_LIMIT {int(mml == "on")}',
         f'#define DM_GAME_DISPLAY_VERSIONS {vers}',
         f'#define DM_GAME_PRESENT_DISPLAY {int(pi == "display")}',
         f'#define DM_GAME_CORE_PREEMPT {int(cp == "on")}',
         f'#define DM_GAME_FPS_TARGET {int(ft)}',
         f'#define DM_GAME_FPS_MAX {int(fm)}',
         f'#define DM_GAME_FPS_HOLD {int(fh == "on")}',
         f'#define DM_GAME_PRESENT_SNAP {int(ps == "on")}',
         f'#define DM_GAME_OPMODE {int(om == "console")}',
         f'#define DM_GAME_PERF_BOOST {int(pm == "boost")}',
         f'#define DM_GAME_TEX_FLUSH_UPLOAD {int(tfu == "on")}',
         f'#define DM_GAME_REPLAY_AHEAD {int(rah == "on")}',
         f'#define DM_GAME_TEX_DIRTY_UPLOAD {int(tdu == "on")}',
         f'#define DM_GAME_TEX_DYN_SLOTS {int(tds == "on")}',
         f'#define DM_GAME_DRAW_BARRIERS_GAME {int(dbr == "game")}',
         f'#define DM_GAME_GPU_TS_HZ {int(tsh)}ull',
         f'#define DM_GAME_UPSCALER_KEYS {q(",".join(ups))}', f'#define DM_GAME_UPSCALER_N {len(ups)}',
         f'#define DM_GAME_UPSCALER_SHARPNESS {ush}',
         f'#define DM_GAME_UPSCALER_CHAIN_KEYS {q(",".join(upc))}', f'#define DM_GAME_UPSCALER_CHAIN_N {len(upc)}',
         f'#define DM_GAME_VCONV_RANGE {int(vcr == "on")}',
         f'#define DM_GAME_DISCORD_APP {q(dca)}',
         f'#define DM_GAME_DISCORD_IMAGE {q(dci)}',
         # gamedata.tsv; {0} keeps an empty list a valid initializer, the counts say how many rows there are
         f'#define DM_GAME_GD_BUILDS {", ".join("{" + q(b) + f", {s:#x}, {v:#x}" + "}" for b, s, v in gd["builds"]) or "{0}"}',
         f'#define DM_GAME_GD_NBUILDS {len(gd["builds"])}',
         f'#define DM_GAME_GD_ENTRY_FIRST {gde[0]:#x}', f'#define DM_GAME_GD_ENTRY_STEP {gde[1]:#x}', f'#define DM_GAME_GD_VTABLE_STEP {gde[2]:#x}',
         f'#define DM_GAME_GD_TYPES {", ".join("{" + q(k) + f", {t[0]}, {t[1]:#x}, {t[2]:#x}" + "}" for k, t in gd["types"].items()) or "{0}"}',
         f'#define DM_GAME_GD_NTYPES {len(gd["types"])}',
         f'#define DM_GAME_GD_FIELDS {", ".join("{" + q(r) + ", " + q(k) + f", {h:#010x}u" + "}" for r, k, h in gd["fields"]) or "{0}"}',
         f'#define DM_GAME_GD_NFIELDS {len(gd["fields"])}',
         f'#define DM_GAME_GD_MENUS {", ".join("{" + q(r) + f", {h:#010x}u" + "}" for r, h in gd["menus"]) or "{0}"}',
         f'#define DM_GAME_GD_NMENUS {len(gd["menus"])}',
         # speedrun.tsv
         '#define DM_GAME_SR_NODE ' + ', '.join(f'{v:#x}' for v in srn),
         f'#define DM_GAME_SR_STARTS {", ".join("{" + q(f) + f", {i}, " + q(b) + f", {k}" + "}" for f, i, b, k in sr["starts"]) or "{0}"}',
         f'#define DM_GAME_SR_NSTARTS {len(sr["starts"])}',
         f'#define DM_GAME_SR_ENDS {", ".join("{" + q(f) + f", {i}, {m:#x}u, {k}, {h:#010x}u" + "}" for f, i, m, k, h in sr["ends"]) or "{0}"}',
         f'#define DM_GAME_SR_NENDS {len(sr["ends"])}',
         '#define DM_GAME_SR_LOAD ' + ('{' + q(ld[0]) + f', {ld[1]}, {ld[2]}, ' + q(ld[3]) + f', {ld[4]}' + '}' if ld else '{0, 0, -1, 0, 0}'),   # start file, node, UI type (-1: none), end file, node
         f'#define DM_GAME_SR_EVENT_BUILDS {", ".join("{" + q(b) + f", {m:#x}" + "}" for b, m in sr["events"]) or "{0}"}',
         f'#define DM_GAME_SR_NEVENT_BUILDS {len(sr["events"])}',
         '#define DM_GAME_SR_EVENT ' + ', '.join(f'{v:#x}' for v in sr['event'] or (0,) * 6),
         f'#define DM_GAME_SR_CUTSCENES {", ".join(map(str, sr["cutscenes"])) or "-1"}',   # -1: none
         # saves.tsv; an empty slot prefix: no practice saves
         f'#define DM_GAME_SAVE_SLOT {q(sv["slot"])}',
         f'#define DM_GAME_SAVE_CAPTION {q(sv["caption"])}',
         f'#define DM_GAME_SAVE_MAGIC {sv["magic"]:#010x}u',
         f'#define DM_GAME_SAVE_ENTRIES {sv["entries"]:#x}',
         f'#define DM_GAME_SAVE_AUTOSAVE {sv["autosave"]:#010x}u',
         '#define DM_GAME_SAVE_TIME ' + ', '.join(f'{h:#010x}u' for h in sv['time']),
         '']
    return '\n'.join(L)


if __name__ == '__main__':
    a = sys.argv[1:]
    if a == ['list']:
        for g in all_games(): print(f'{g.id}\t{g.title_id:016X}\t{g.get("name", "")}')
    elif len(a) == 3 and a[0] == 'header':
        out, text = Path(a[2]), header(load(a[1]))
        out.parent.mkdir(parents=True, exist_ok=True)
        if not (out.exists() and out.read_text() == text):   # make runs this every time, and an unchanged header must not rebuild the host
            tmp = out.with_name(out.name + '.tmp')
            tmp.write_text(text)
            tmp.replace(out)
    elif len(a) == 3 and a[0] == 'modules':
        g, bid = load(a[1]), re.search(r'^# BUILD_ID\s+(\w+)', (Path(a[2]) / 'main.fixups.tsv').read_text(errors='replace'), re.M)
        print(' '.join(g.build_modules().get(bid.group(1) if bid else '', g.words('modules'))))
    elif len(a) == 2 and a[0] == 'dir':
        print(load(a[1]).dir)
    elif len(a) == 3 and a[0] == 'link':
        d, ln = load(a[1]).dir, Path(a[2])
        ln.parent.mkdir(parents=True, exist_ok=True)
        if not (ln.is_symlink() and Path(os.readlink(ln)) == d):
            if ln.is_symlink() or ln.exists(): ln.unlink()
            ln.symlink_to(d)
    elif len(a) in (2, 3):
        print(load(a[0]).get(*a[1:]))
    else:
        sys.exit(__doc__ or 'usage: game.py list | game.py <id> <key> [<default>] | game.py header <id> <out.h> | game.py modules <id> <rewritten modules> | game.py dir <id> | game.py link <id> <link>')
