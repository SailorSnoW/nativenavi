#!/usr/bin/env python3
"""Audit a new sloperinaGZ release zip against the currently pinned release and the game's rewritten modules."""
import argparse
import hashlib
import json
import pathlib
import re
import struct
import subprocess
import sys
import tempfile
import zipfile

REPO = pathlib.Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO / 'dm/tools'))
import capstone  # noqa: E402
import nso  # noqa: E402
import nso_syms  # noqa: E402

IPS_BUILDS = (
    ('1.0.0', '33FA6C2C23848282A77E8B88A0A93F4887C55920.ips', 'patched_v0'),
    ('1.1.1', 'E0F3CCFAF50065AE4EA01EB5AEB13B1A45DA3348.ips', 'patched_v131072'),
)
X18_RE = re.compile(r'\b[xw]18\b')
SPECIAL_MNEMONICS = ('svc', 'mrs', 'msr', 'ldxr', 'stxr', 'ldaxr', 'stlxr', 'ldxp', 'stxp', 'ldaxp', 'stlxp')


def file_sha256(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def parse_ips32(data: bytes) -> list[tuple[int, int, bytes]]:
    if data[:5] != b'IPS32':
        raise ValueError(f'not an IPS32 file (magic {data[:5]!r})')
    i, recs = 5, []
    while i < len(data):
        if data[i : i + 4] == b'EEOF':
            break
        off = struct.unpack('>I', data[i : i + 4])[0]
        i += 4
        ln = struct.unpack('>H', data[i : i + 2])[0]
        i += 2
        if ln == 0:
            rle_len = struct.unpack('>H', data[i : i + 2])[0]
            i += 2
            val = data[i : i + 1]
            i += 1
            recs.append((off, rle_len, val * rle_len))
        else:
            recs.append((off, ln, data[i : i + ln]))
            i += ln
    return recs


def extract_exefs(zp: pathlib.Path, dst: pathlib.Path) -> tuple[str, list[str]]:
    dst.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zp) as z:
        names = z.namelist()
        top = names[0].split('/', 1)[0] if names else ''
        for name in names:
            if '/exefs/' in name and '/console/' not in name and name.endswith(('/subsdk9', '.ips')):
                (dst / pathlib.Path(name).name).write_bytes(z.read(name))
        return top, names


def audit_subsdk9(path: pathlib.Path) -> dict:
    m = nso.read(str(path))
    img = bytes(m.image)
    t0, t_sz = m.segments[0]
    _, r_sz = m.segments[1]
    _, d_sz = m.segments[2]
    imps = sorted({name for name, defined, _ in nso_syms.dynsyms(img) if not defined})
    nvn = sorted({x.decode() for x in re.findall(rb'nvn[A-Z][A-Za-z0-9_]{2,}', img)})
    md = capstone.Cs(capstone.CS_ARCH_ARM64, capstone.CS_MODE_ARM)
    svcs: set[int] = set()
    sysregs: set[str] = set()
    x18_count = 0
    text = img[t0 : t0 + t_sz]
    for off in range(0, len(text), 4):
        w = struct.unpack_from('<I', text, off)[0]
        if (w & 0xFFE0001F) == 0xD4000001:
            svcs.add((w >> 5) & 0xFFFF)
        elif (w & 0xFFD00000) == 0xD5100000:
            insns = list(md.disasm(text[off : off + 4], t0 + off))
            if insns and insns[0].mnemonic in ('mrs', 'msr'):
                sysregs.add(f'{insns[0].mnemonic} {insns[0].op_str}')
        if (w & 31) == 18 or ((w >> 5) & 31) == 18 or ((w >> 10) & 31) == 18 or ((w >> 16) & 31) == 18:
            insns = list(md.disasm(text[off : off + 4], t0 + off))
            if insns and X18_RE.search(insns[0].op_str):
                x18_count += 1
    return {
        'text': t_sz,
        'ro': r_sz,
        'data': d_sz,
        'bss': m.bss,
        'imports': imps,
        'nvn': nvn,
        'svcs': sorted(svcs),
        'sysregs': sorted(sysregs),
        'x18': x18_count,
    }


def load_main_tables(pdir: pathlib.Path) -> dict[str, set[int]]:
    tables: dict[str, set[int]] = {}
    for kind in ('changed', 'cuts', 'gates', 'obs'):
        tf = pdir / f'main.{kind}.tsv'
        addrs: set[int] = set()
        if tf.is_file():
            for ln in tf.read_text(encoding='utf-8', errors='replace').splitlines():
                if not ln.strip() or ln.startswith('#'):
                    continue
                for tok in ln.split('\t'):
                    tok = tok.strip()
                    if re.fullmatch(r'0x[0-9a-fA-F]+', tok):
                        addrs.add(int(tok, 16))
        tables[kind] = addrs
    return tables


def audit_z64hd_builds(compare_json: pathlib.Path, build_dir: pathlib.Path) -> None:
    d = json.loads(compare_json.read_text(encoding='utf-8'))
    patch_text = next((f.get('patch', '') for f in d.get('files', []) if f['filename'].endswith('z64hd_builds.h')), '')
    if not patch_text:
        print('\n=== z64hd_builds.h ===\n  unchanged')
        return
    added: dict[str, list[tuple[str, int]]] = {'1.0.0': [], '1.1.1': []}
    cur_line = 0
    for ln in patch_text.splitlines():
        m = re.match(r'@@ -\d+(?:,\d+)? \+(\d+)', ln)
        if m:
            cur_line = int(m.group(1))
            continue
        if ln.startswith('+') and not ln.startswith('+++'):
            for hm in re.finditer(r'\.(\w+)\s*=\s*(0x[0-9a-fA-F]+)', ln):
                val = int(hm.group(2), 16)
                if val >= 0x10000:
                    added['1.0.0' if cur_line < 245 else '1.1.1'].append((hm.group(1), val))
            cur_line += 1
        elif not ln.startswith('-'):
            cur_line += 1
    print(f"\n=== z64hd_builds.h NEW MAIN ADDRESSES (1.0.0={len(added['1.0.0'])}, 1.1.1={len(added['1.1.1'])}) ===")
    for label, _, patched_name in IPS_BUILDS:
        pdir = build_dir / patched_name
        if not pdir.is_dir():
            print(f'  {label}: {pdir} not present (skipped)')
            continue
        cuts = []
        if (pdir / 'main.cuts.tsv').is_file():
            for ln in (pdir / 'main.cuts.tsv').read_text(encoding='utf-8').splitlines():
                if ln.strip() and not ln.startswith('#'):
                    c = ln.split('\t')
                    cuts.append((int(c[0], 16), c[3] if len(c) > 3 else ''))
        gates = []
        if (pdir / 'main.gates.tsv').is_file():
            for ln in (pdir / 'main.gates.tsv').read_text(encoding='utf-8').splitlines():
                if ln.strip() and not ln.startswith('#'):
                    tok = ln.split('\t')[0].strip()
                    if re.fullmatch(r'(?:0x)?[0-9a-fA-F]+', tok):
                        gates.append(int(tok, 16))
        hits = 0
        for name, val in added[label]:
            c_hit = [why for off, why in cuts if abs(off - val) < 0x400]
            g_hit = [hex(g) for g in gates if abs(g - val) < 0x100]
            if c_hit or g_hit:
                hits += 1
                print(f'  [WARN] {label} {name} 0x{val:08x}: near cuts={c_hit} gates={g_hit}')
        if not hits:
            print(f'  {label}: all {len(added[label])} new addresses clear of cuts and gates')


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--old-zip', type=pathlib.Path, help='previous release zip for diffing')
    ap.add_argument('--new-zip', type=pathlib.Path, required=True, help='new release zip to audit')
    ap.add_argument('--build-dir', type=pathlib.Path, required=True, help='game build folder containing patched_v0 / patched_v131072')
    ap.add_argument('--compare-json', type=pathlib.Path, help='optional GitHub compare JSON (v<old>...v<new>)')
    ap.add_argument('--rewrite-out', type=pathlib.Path, help='if set, test patch_nso.py on the new subsdk9 into this directory')
    args = ap.parse_args()

    print(f'=== NEW ZIP: {args.new_zip.name} ===')
    print(f'  size:   {args.new_zip.stat().st_size} bytes')
    print(f'  sha256: {file_sha256(args.new_zip)}')

    with tempfile.TemporaryDirectory(prefix='sloperina-audit-') as td:
        tmp = pathlib.Path(td)
        new_dir = tmp / 'new'
        top, names = extract_exefs(args.new_zip, new_dir)
        want = [f'{top}/files/exefs/subsdk9', f'{top}/LICENSE', *(f'{top}/files/exefs/{ips}' for _, ips, _ in IPS_BUILDS)]
        missing = [w for w in want if w not in names]
        print(f'  layout: top={top!r}, missing={missing or "none"}')

        new_info = audit_subsdk9(new_dir / 'subsdk9')
        print('\n=== subsdk9 ===')
        print(f"  new: text={new_info['text']/1e6:.3f}MB ro={new_info['ro']/1e6:.3f}MB data={new_info['data']/1e6:.3f}MB bss={new_info['bss']/1e6:.3f}MB x18={new_info['x18']}")
        print(f"  imports={len(new_info['imports'])} nvn={len(new_info['nvn'])} svcs={[hex(x) for x in new_info['svcs']]} sysregs={len(new_info['sysregs'])}")

        old_dir = None
        if args.old_zip and args.old_zip.is_file():
            old_dir = tmp / 'old'
            extract_exefs(args.old_zip, old_dir)
            old_info = audit_subsdk9(old_dir / 'subsdk9')
            print(f"  old: text={old_info['text']/1e6:.3f}MB bss={old_info['bss']/1e6:.3f}MB x18={old_info['x18']}")
            for key in ('imports', 'nvn', 'sysregs'):
                add = sorted(set(new_info[key]) - set(old_info[key]))
                rem = sorted(set(old_info[key]) - set(new_info[key]))
                if add or rem:
                    print(f'  {key} added={add} removed={rem}')
            svc_add = [hex(x) for x in sorted(set(new_info['svcs']) - set(old_info['svcs']))]
            svc_rem = [hex(x) for x in sorted(set(old_info['svcs']) - set(new_info['svcs']))]
            if svc_add or svc_rem:
                print(f'  svcs added={svc_add} removed={svc_rem}')

        md = capstone.Cs(capstone.CS_ARCH_ARM64, capstone.CS_MODE_ARM)
        print('\n=== IPS32 PATCHES ===')
        for label, ips_name, patched_name in IPS_BUILDS:
            p_new = new_dir / ips_name
            if not p_new.is_file():
                print(f'  [MISSING] {label}: {ips_name}')
                continue
            r_new = parse_ips32(p_new.read_bytes())
            old_set: set[tuple[int, int, bytes]] = set()
            if old_dir and (old_dir / ips_name).is_file():
                old_bytes = (old_dir / ips_name).read_bytes()
                r_old = parse_ips32(old_bytes)
                old_set = set(r_old)
                same = old_bytes == p_new.read_bytes()
                print(f'  {label} ({ips_name}): {len(r_old)} ({len(old_bytes)}B) -> {len(r_new)} ({p_new.stat().st_size}B) {"[IDENTICAL]" if same else "[CHANGED]"}')
            else:
                print(f'  {label} ({ips_name}): {len(r_new)} records ({p_new.stat().st_size}B)')

            pdir = args.build_dir / patched_name
            tables = load_main_tables(pdir) if pdir.is_dir() else {}
            for idx, (off, ln, pay) in enumerate(r_new):
                va = off - 0x100
                if tables:
                    for kind, addrs in tables.items():
                        hits = [hex(a) for a in range(va, va + ln, 4) if a in addrs]
                        if hits:
                            print(f'    [COLLISION] rec {idx} va=0x{va:x} hits main.{kind}: {hits}')
                is_new = bool(old_set) and (off, ln, pay) not in old_set
                if is_new:
                    print(f'    [NEW/MOD] rec {idx} va=0x{va:08x} len={ln} hex={pay[:16].hex()}')
                if idx > 0:
                    for ins in md.disasm(pay, va):
                        if ins.mnemonic in SPECIAL_MNEMONICS or X18_RE.search(ins.op_str) or (ins.mnemonic == 'sub' and ins.op_str.startswith('sp, sp, x')):
                            print(f'    [SPECIAL] rec {idx} @ 0x{ins.address:08x}: {ins.mnemonic} {ins.op_str}')

        if args.compare_json and args.compare_json.is_file():
            audit_z64hd_builds(args.compare_json, args.build_dir)

        if args.rewrite_out:
            args.rewrite_out.mkdir(parents=True, exist_ok=True)
            print(f'\n=== patch_nso.py on subsdk9 -> {args.rewrite_out} ===')
            r = subprocess.run([sys.executable, str(REPO / 'dm/tools/patch_nso.py'), str(new_dir / 'subsdk9'), str(args.rewrite_out), 'subsdk9'], capture_output=True, text=True)
            print((r.stdout + r.stderr).strip())
            if r.returncode != 0:
                print(f'  [FAIL] patch_nso.py exited {r.returncode}')
                return r.returncode
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
