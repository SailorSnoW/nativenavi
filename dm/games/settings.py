#!/usr/bin/env python3
# The launcher's settings for one game: Resources/dm/launcher.json (docs/frontends.md).
# Usage: settings.py <game id> <rewritten modules dir> <control.nacp> <out.json>   (build:<VAR> defaults come from the environment)
import json, os, re, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / 'tools'))
import game, nacp, nso_syms

SECTIONS = ('Graphics', 'Controls', 'Speedrun', 'General', 'Performance')
SCHEMA = 1   # docs/launcher.schema.json; it grows only by optional fields
PRACTICE_DIR = 'practice'
VI_HDR_QUERY = '_ZN2nn2vi21QueryDisplayHdrStatus'   # the prefix nvn_present.inc mtl_hdr_game_native asks dm_game_imports for
# A key is added here, in docs/frontends.md and in docs/launcher.schema.json together; a reader ignores keys it does not know
META = {
    'level': r'basic',
    'needs': r'DM_[A-Z0-9_]+=[^;=]+',        # a sub-setting, drawn only while the row that sets <VAR> has that value
    'test': r'sticks',                        # the Mac settings window draws the controller's sticks with this row's dead zone under it
    'group': r'[A-Z][A-Za-z0-9 &/-]{0,31}',   # the card the row goes in within its section, under this heading
}


def meta(text, n):
    """key=value pairs separated by ;"""
    out = {}
    for pair in filter(None, (p.strip() for p in text.split(';'))):
        key, eq, value = pair.partition('=')
        if not eq or key not in META: sys.exit(f'settings.tsv:{n}: unknown meta key {pair!r} (keys: {", ".join(META)})')
        if key in out: sys.exit(f'settings.tsv:{n}: meta key {key} given twice')
        if not re.fullmatch(META[key], value): sys.exit(f'settings.tsv:{n}: meta {key}={value!r} does not match {META[key]}')
        out[key] = value
    return out


def rows():
    for n, line in enumerate((HERE / 'settings.tsv').read_text(encoding='utf-8').splitlines(), 1):
        if not line.strip() or line.startswith('#'): continue
        c = line.split('\t')
        if len(c) not in (7, 8, 9): sys.exit(f'settings.tsv:{n}: 7 to 9 columns expected, {len(c)} found')
        if c[5] not in SECTIONS: sys.exit(f'settings.tsv:{n}: unknown section: {c[5]}')
        yield n, c + [''] * (9 - len(c))


def fixups_keys(path):
    if not path.is_file(): return {}
    return {m[1]: m[2].strip() for m in re.finditer(r'^# (\w+)\t(.*)$', path.read_text(encoding='utf-8'), re.M)}


UNKNOWN_LANGUAGES = 'This game\'s files do not list its languages, so some of these may not be in the game. It may then show another one.'


def build(gid, patched, control):
    g = game.load(gid)
    macros = dict(re.findall(r'^#define (DM_GAME_\w+) (.*)$', game.header_one(g), re.M))
    keys = fixups_keys(Path(patched) / 'main.fixups.tsv')
    mac_mic = nso_syms.audio_input_capable(Path(patched).glob('*.patched.bin'))
    vi_hdr = []   # read once, when a row asks: main is large
    tools = Path(patched) / PRACTICE_DIR
    practice = any(tools.glob('*.patched.bin')) and any(tools.glob('*.ips'))
    have = nacp.languages(control)
    langs = [(c, n) for c, n in nacp.LANGUAGES if not have or c in have]   # no list: any language may be the game's

    def macro(name, n):
        if name not in macros: sys.exit(f'settings.tsv:{n}: no {name} in the game profile header (game.py header)')
        return macros[name].strip('"')

    def shown(cond, n):
        if '&' in cond: return all(shown(c, n) for c in cond.split('&'))
        if cond == 'always': return True
        if cond == 'mac-mic': return mac_mic
        if cond == 'vi-hdr':
            if not vi_hdr: vi_hdr.append(nso_syms.imports_prefix([Path(patched) / 'main.patched.bin'], VI_HDR_QUERY))
            return vi_hdr[0]
        if cond == 'practice': return practice
        if cond == 'languages>1': return len(langs) > 1
        if cond.startswith('fixups:'): return cond[7:] in keys
        m = re.fullmatch(r'(DM_GAME_\w+)(!=|==)(.*)', cond)
        if m: return (macro(m[1], n) == m[3]) == (m[2] == '==')
        sys.exit(f'settings.tsv:{n}: unknown condition {cond}')

    def value(d, n):
        if d.startswith('DM_GAME_'): return macro(d, n)
        if d.startswith('build:'):
            v = os.environ.get(d[6:], '')
            return {'YES': '1', 'NO': '0', '': '0'}.get(v, v)
        return d

    def takes(kind, values):
        if kind == 'toggle': return {'1', '0'} if values == '-' else set(values.split('/'))
        if kind == 'choice' and values != 'languages': return {v.split('?', 1)[0].split('=', 1)[0] for v in values.split(',')}
        return None

    def offered(v, n):   # value=label?cond&cond: an option only some builds have
        parts = v.split('?', 1)
        return len(parts) == 1 or all(shown(c, n) for c in parts[1].split('&'))

    out, table = [], {r[1][0]: takes(r[1][1], r[1][2]) for r in rows()}
    place = {c[0]: (c[5], meta(c[8], n).get('group')) for n, c in rows()}
    for n, (var, kind, values, default, cond, section, label, note, extra) in rows():
        m = meta(extra, n)
        if 'needs' in m:
            need, want = m['needs'].split('=', 1)
            if need not in table: sys.exit(f'settings.tsv:{n}: needs names a variable no row sets: {m["needs"]}')
            can = table[need]
            if can is not None and want not in can: sys.exit(f'settings.tsv:{n}: needs a value {need} never takes: {want} (it takes {", ".join(sorted(can))})')
            if place[need] != (section, m.get('group')): sys.exit(f'settings.tsv:{n}: a sub-setting goes in the section and group of {need}')
        if not shown(cond, n): continue
        s = {'env': var, 'kind': kind, 'section': section, 'label': label, 'note': note, 'default': value(default, n), **m}
        if kind == 'choice':
            opts = [list(l) for l in langs] if values == 'languages' else [v.split('?', 1)[0].split('=', 1) for v in values.split(',') if offered(v, n)]
            if any(len(o) != 2 for o in opts): sys.exit(f'settings.tsv:{n}: choice values are value=label,...')
            if s['default'] not in [o[0] for o in opts]: s['default'] = opts[0][0]   # a default the game does not offer (a language it lacks): its first
            s['options'] = opts
            if values == 'languages' and not have: s['note'] = UNKNOWN_LANGUAGES
        elif kind == 'range':
            lo, hi, st = (float(x) for x in values.split(':'))
            s.update(min=lo, max=hi, step=st)
        elif kind == 'toggle':
            if s['default'] not in ('0', '1'): sys.exit(f'settings.tsv:{n}: a toggle defaults to 0 or 1: {s["default"]}')
            on_off = ['1', '0'] if values == '-' else values.split('/')
            if len(on_off) != 2 or not all(on_off) or on_off[0] == on_off[1]: sys.exit(f'settings.tsv:{n}: toggle values are - or <on>/<off>: {values}')
            s.update(on=on_off[0], off=on_off[1], default=on_off[0] if s['default'] == '1' else on_off[1])
        else: sys.exit(f'settings.tsv:{n}: unknown kind {kind}')
        out.append(s)
    return {'schema': SCHEMA, 'game': g.id, 'settings': out}


if __name__ == '__main__':
    if len(sys.argv) != 5: sys.exit('usage: settings.py <game id> <rewritten modules dir> <control.nacp> <out.json>')
    d = build(*sys.argv[1:4])
    Path(sys.argv[4]).write_text(json.dumps(d, indent=1, ensure_ascii=False) + '\n', encoding='utf-8')
    print(' '.join(s['env'] for s in d['settings']))
