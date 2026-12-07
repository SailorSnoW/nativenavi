"""build_app.py and the game's NUP container (scripts/pack_nup.py): the container is read and checked, its versions and DLC packed into what the script's later steps read, and
its control data saved. The NUPs are written here (SPEC v1, https://github.com/a55uka/nup). The run stops at the prerequisite check; no game files or Xcode needed."""
import contextlib
import errno
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import lz4.block

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / 'dm/tools'))
import nacp
import romfs
import romfs_image
spec = importlib.util.spec_from_file_location('build_app', REPO / 'scripts/build_app.py')
if spec is None or spec.loader is None: raise ImportError('scripts/build_app.py')
nsp = importlib.util.module_from_spec(spec); spec.loader.exec_module(nsp)
pack_nup = nsp.pack_nup
zstd = pack_nup.zstd

TID = 0x0400486024DEC000   # Ocarina of Time, whose registered version is an update
VER = 131072


def npdm(tid):
    d = bytearray(0x100)
    d[:4] = b'META'
    struct.pack_into('<II', d, 0x70, 0x80, 0x20)
    d[0x80:0x84] = b'ACI0'
    struct.pack_into('<Q', d, 0x90, tid)
    return bytes(d)


def tlv(recs):
    return b''.join(struct.pack('<HHI', t, 0, len(v)) + v for t, v in recs)


def write_nup(path, packages, *, update_flags=0, raw_romfs=False):
    """packages: [(kind, title ID, version, {'exefs': {name: bytes}, 'romfs': {path: bytes}}, meta bytes)] → a NUP file, every file of 200 bytes or more zstd-compressed"""
    dirs, files, slots, pool = [], [], [], bytearray()
    def walk(name, tree):   # tree: {name: bytes or dict}; dirs pre-order, children contiguous and sorted
        d = len(dirs); dirs.append([name, 0, 0])
        kids = sorted(tree.items(), key=lambda kv: kv[0].encode())
        first = len(slots); slots.extend([None] * len(kids)); dirs[d][1:] = [first, len(kids)]
        for j, (n, v) in enumerate(kids):
            if not isinstance(v, dict): slots[first + j] = ('f', len(files)); files.append((n, v))
        for j, (n, v) in enumerate(kids):
            if isinstance(v, dict): slots[first + j] = ('d', walk(n, v))
        return d
    def nest(flat):
        t = {}
        for p, v in flat.items():
            *ds, f = p.split('/'); c = t
            for x in ds: c = c.setdefault(x, {})
            c[f] = v
        return t
    recs = []
    for kind, tid, ver, tree, meta in packages:
        t = {k: v if k == 'exefs' or raw_romfs else nest(v) for k, v in tree.items()}
        root = walk('', t)
        sub = {n: s[1] for n, s in zip(sorted(t), slots[dirs[root][1]:dirs[root][1] + dirs[root][2]])}
        recs.append([tid, root, sub.get('exefs', 0xFFFFFFFF), sub.get('romfs', 0xFFFFFFFF), ver, kind, meta])
    def name(s):
        b = s.encode(); off = len(pool); pool.extend(b); return off, len(b)
    toc_len = 0x30 + len(recs) * 0x40 + len(dirs) * 0x18 + len(files) * 0x50 + len(slots) * 4
    pool_off = toc_len
    names_d = [name(d[0]) for d in dirs]; names_f = [name(f[0]) for f in files]
    toc_size = (pool_off + len(pool) + 15) // 16 * 16
    pos = 0x80 + toc_size
    metas = []
    for r in recs:
        metas.append((pos, r[6])); pos = (pos + len(r[6]) + 15) // 16 * 16
    blob, blobs = pos, []
    ext, meta_f = [], []
    for n, data in files:   # data: bytes, or (size, SHA-256, stored bytes, codec) for a file stored as given
        if isinstance(data, tuple): decl_size, sha_bytes, stored, codec = data
        else:
            decl_size, sha_bytes = len(data), hashlib.sha256(data).digest()
            stored, codec = (zstd.compress(data), 1) if len(data) >= 200 else (data, 0)
        meta_f.append((decl_size, sha_bytes))
        if not decl_size and not stored: ext.append((0, 0, 0)); continue
        ext.append((pos, len(stored), codec)); blobs.append((pos, stored)); pos = (pos + len(stored) + 15) // 16 * 16
    toc = bytearray(struct.pack('<4sIQQQQQ', b'TOC\x01', len(recs), len(dirs), len(files), pool_off, len(pool), 0))
    for r, (moff, m) in zip(recs, metas):
        toc += struct.pack('<QIIIIBBHIQI20x', r[0], r[1], r[2], r[3], r[4], r[5], update_flags if r[5] == 1 else 0, 0, 0, moff if m else 0, len(m))
    for (o, ln), d in zip(names_d, dirs): toc += struct.pack('<IIIIQ', o, ln, d[1], d[2], 0)
    for (o, ln), (decl_size, sha_bytes), (eo, es, c) in zip(names_f, meta_f, ext): toc += struct.pack('<IIQQQ32sBBH12x', o, ln, decl_size, eo, es, sha_bytes, c, 0, 0)
    for k, i in slots: toc += struct.pack('<I', i if k == 'd' else len(dirs) + i)
    toc += pool; toc += b'\0' * (toc_size - len(toc))
    body = bytearray(pos)
    body[0x80:0x80 + toc_size] = toc
    for moff, m in metas: body[moff:moff + len(m)] = m
    for o, b in blobs: body[o:o + len(b)] = b
    uuid = hashlib.sha256(b''.join(struct.pack('<QIB', r[0], r[4], r[5]) for r in recs)).digest()[:16]
    body[:0x80] = struct.pack('<4sHHQQ32sQQII16s32s', b'NUP\x01', 0x80, 1, 0x80, toc_size, hashlib.sha256(toc).digest(), blob, pos, len(recs), 0, uuid, b'\0' * 32)
    Path(path).write_bytes(body)


def version(main=b'code', marker='marker', tid=TID):
    return {'exefs': {'main': main, 'main.npdm': npdm(tid), '.listing': b'not a module'}, 'romfs': {f'dir/{marker}': b'data' * 100, 'empty': b''}}


def control_nacp(name, jp, display):   # a console NACP's title entries (0x300 per language, Japanese the third) and display version
    b = bytearray(0x4000)
    b[:len(name)] = name.encode(); b[2 * 0x300:2 * 0x300 + len(jp.encode())] = jp.encode(); b[0x3060:0x3060 + len(display)] = display.encode()
    return bytes(b)


T_NAME = 5   # the packer's name label (SPEC 0x0005), which is not the game's name
META = tlv([(T_NAME, b'TG'), (pack_nup.T_NACP, control_nacp('Test Game', 'テス', '1.2.3')), (pack_nup.T_ICON, b'\xff\xd8 icon')])


@unittest.skipIf(zstd is None, 'no zstd module')
class Base(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory(); self.addCleanup(td.cleanup)
        self.dir = Path(td.name).resolve() / 'game'; self.dir.mkdir()
        self.path = self.dir / 'game.nup'
        write_nup(self.path, [(0, TID, 0, version(marker='old'), META), (1, TID, VER, version(main=b'new code', marker='new'), b''),
                              (2, TID + 0x1001, 0, {'romfs': {'dlcfile': b'dlc'}}, b'')])

    def open(self):
        n = pack_nup.Nup(self.path); self.addCleanup(n.close); return n


class ChildNames(unittest.TestCase):
    def test_rejects_exefs_names_that_are_not_path_components(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            target = root / 'sentinel'
            target.write_bytes(b'original')
            archive = root / 'game.nup'
            dst = root / 'build' / 'ExeFS'
            for name in (str(target), '../sentinel', 'nested/file', '', '.', '..', 'bad\0name'):
                with self.subTest(name=name):
                    tree = {'exefs': {name: b'overwritten'}}
                    write_nup(archive, [(0, TID, 0, tree, b'')])
                    with self.assertRaisesRegex(pack_nup.Error, 'invalid file name'):
                        pack_nup.Nup(archive)
                    self.assertEqual(target.read_bytes(), b'original')
                    self.assertFalse(dst.exists())
                    self.assertFalse(dst.with_name('ExeFS.partial').exists())

    def test_rejects_romfs_file_and_directory_names_before_extraction(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            target = root / 'sentinel.nro'
            target.write_bytes(b'original')
            archive = root / 'game.nup'
            exefs = {'main': b'code', 'main.npdm': npdm(TID)}
            for name in (str(target), '../sentinel.nro', 'nested/file.nro', '', '.', '..', 'bad\0name.nro'):
                with self.subTest(kind='file', name=name):
                    tree = {'exefs': exefs, 'romfs': {name: b'overwritten'}}
                    write_nup(archive, [(0, TID, 0, tree, b'')], raw_romfs=True)
                    with self.assertRaisesRegex(pack_nup.Error, 'invalid file name'):
                        pack_nup.Nup(archive)
                    with self.assertRaisesRegex(nsp.BuildError, 'invalid file name'):
                        nsp.scan_nup(archive)
                    self.assertEqual(target.read_bytes(), b'original')
            for name in (str(target.parent), '../sentinel', 'nested/dir', '', '.', '..', 'bad\0dir'):
                with self.subTest(kind='folder', name=name):
                    tree = {'exefs': exefs, 'romfs': {name: {'sentinel.nro': b'overwritten'}}}
                    write_nup(archive, [(0, TID, 0, tree, b'')], raw_romfs=True)
                    with self.assertRaisesRegex(pack_nup.Error, 'invalid folder name'):
                        pack_nup.Nup(archive)
                    with self.assertRaisesRegex(nsp.BuildError, 'invalid folder name'):
                        nsp.scan_nup(archive)
                    self.assertEqual(target.read_bytes(), b'original')

    def test_preserves_unnamed_package_root_with_padded_slot_table(self):
        with tempfile.TemporaryDirectory() as td:
            archive = Path(td) / 'padded.nup'
            tree = {'exefs': {'main': b'code', 'main.npdm': npdm(TID)}, 'romfs': {'dir/file': b'ok'}}
            write_nup(archive, [(0, TID, 0, tree, b'')])
            raw = bytearray(archive.read_bytes())
            # Insert 4 zero bytes of padding between the slot table and the string pool so slot table ends with 0 (dir 0, unnamed root).
            toc_off, toc_size = struct.unpack_from('<QQ', raw, 0x08)
            blob, fsize = struct.unpack_from('<QQ', raw, 0x38)
            _, _, _, _, pool_off, pool_size, _ = pack_nup.TOC.unpack_from(raw, toc_off)
            toc = bytearray(raw[toc_off:toc_off + toc_size])
            new_pool_off = pool_off + 4
            new_toc = toc[:pool_off] + b'\0' * 4 + toc[pool_off:pool_off + pool_size]
            new_toc_size = (len(new_toc) + 15) // 16 * 16
            new_toc += b'\0' * (new_toc_size - len(new_toc))
            struct.pack_into('<Q', new_toc, 0x18, new_pool_off)
            delta = new_toc_size - toc_size
            out = bytearray(raw[:toc_off]) + new_toc + raw[toc_off + toc_size:]
            # Adjust metadata and file extent offsets if toc_size grew.
            if delta:
                npkg = struct.unpack_from('<I', out, 0x48)[0]
                tpkg, ndirs, nfiles = struct.unpack_from('<IQQ', new_toc, 4)
                assert tpkg == npkg
                p = pack_nup.TOC.size
                for i in range(npkg):
                    moff, msz = struct.unpack_from('<QI', new_toc, p + i * pack_nup.PKG.size + 28)
                    if msz: struct.pack_into('<Q', new_toc, p + i * pack_nup.PKG.size + 28, moff + delta)
                p += npkg * pack_nup.PKG.size + ndirs * pack_nup.DIR.size
                for i in range(nfiles):
                    sz, eoff = struct.unpack_from('<QQ', new_toc, p + i * pack_nup.FILE.size + 8)
                    if sz or eoff: struct.pack_into('<Q', new_toc, p + i * pack_nup.FILE.size + 16, eoff + delta)
                out[toc_off:toc_off + new_toc_size] = new_toc
                struct.pack_into('<Q', out, 0x10, new_toc_size)
                struct.pack_into('<QQ', out, 0x38, blob + delta, fsize + delta)
            out[0x18:0x38] = hashlib.sha256(bytes(out[toc_off:toc_off + new_toc_size])).digest()
            archive.write_bytes(out)
            with pack_nup.Nup(archive) as n:
                self.assertEqual(n.dirs[n.packages[0].root][0], b'')
                self.assertEqual(n.read(n.child(n.packages[0].exefs, b'main')), b'code')


class Read(Base):
    def test_scan(self):
        n = self.open()
        app, base, vers, dlc = pack_nup.scan(n)
        self.assertEqual((app, base.kind, sorted(vers), sorted(dlc)), (TID, 0, [VER], [TID + 0x1001]))

    def test_damaged_file_refused(self):
        b = bytearray(self.path.read_bytes())
        b[0x90] ^= 1   # a TOC byte
        self.path.write_bytes(b)
        with self.assertRaisesRegex(pack_nup.Error, 'SHA-256'): pack_nup.Nup(self.path)
        self.path.write_bytes(b[:-16])
        with self.assertRaisesRegex(pack_nup.Error, 'header says'): pack_nup.Nup(self.path)

    def test_folder_cycle_refused(self):   # a TOC whose hash matches but whose folder names an ancestor as a child: the tree walks would recurse for ever
        n = self.open(); ndirs, slots, dirs = n.ndirs, list(n.slots), list(n.dirs)
        slots_at = 0x80 + 0x30 + len(n.packages) * 0x40 + ndirs * 0x18 + len(n.files) * 0x50; n.close()
        orig = self.path.read_bytes(); toc_size = struct.unpack_from('<Q', orig, 0x10)[0]
        def folders(d):   # the slots of d's folder children
            _, first, count = dirs[d]
            return [first + j for j in range(count) if slots[first + j] < ndirs]
        j = next(j for j in folders(0) if folders(slots[j]))   # the base's romfs/, which has a folder
        sub = slots[j]
        for at, to in ((j, 0), (folders(sub)[0], sub)):   # romfs/ made the root itself; then romfs/dir made romfs/ (a cycle of two)
            b = bytearray(orig); struct.pack_into('<I', b, slots_at + 4 * at, to)
            b[0x18:0x38] = hashlib.sha256(bytes(b[0x80:0x80 + toc_size])).digest(); self.path.write_bytes(b)
            with self.assertRaisesRegex(pack_nup.Error, 'contains itself'): pack_nup.Nup(self.path)
        r = subprocess.run([sys.executable, str(REPO / 'scripts/pack_nup.py'), str(self.path)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 1); self.assertIn('contains itself', r.stderr); self.assertNotIn('Traceback', r.stderr)

    def test_damaged_content_refused(self):
        n = self.open(); app, base, vers, _ = pack_nup.scan(n)
        i = next(i for i, f in enumerate(n.files) if f[5] == 1)
        b = bytearray(self.path.read_bytes()); b[n.files[i][3] + n.files[i][4] - 1] ^= 0xFF; n.close(); self.path.write_bytes(b)
        n = self.open()
        with self.assertRaises(pack_nup.Error): n.read(i)

    def test_read_returns_bytes_for_empty_raw_and_compressed(self):
        n = self.open(); _, base, _, _ = pack_nup.scan(n)
        romfs_kids = {name: i for name, _, i in n.children(base.romfs)}
        for idx, codec, expected in ((romfs_kids[b'empty'], 0, b''), (n.child(base.exefs, b'main'), 0, b'code'),
                                     (n.child(romfs_kids[b'dir'], b'old'), 1, b'data' * 100)):
            self.assertEqual(n.files[idx][5], codec)
            got = n.read(idx)
            self.assertIs(type(got), bytes)
            self.assertEqual(got, expected)

    def test_bounded_zstd_streaming_and_frame_validation(self):
        class CountingSink:
            def __init__(self): self.writes = []; self.hash = hashlib.sha256(); self.total = 0
            def write(self, b):
                self.writes.append(len(b)); self.hash.update(b); self.total += len(b); return len(b)

        def compress_csum(data):
            return zstd.compress(data, options={zstd.CompressionParameter.checksum_flag: 1})

        def entry(data, comp=None, size=None, sha=None):
            return (len(data) if size is None else size, sha or hashlib.sha256(data).digest(), comp or compress_csum(data), 1)

        one_mib = b'A' * (1 << 20)
        two_mib = b'B' * (1 << 20) + b'C' * (1 << 20)
        multi_mib = (b'0123456789abcdef' * 4096) * 56   # 3.5 MiB, several blocks
        short_raw = b'raw short'
        c_one, c_two = compress_csum(one_mib), compress_csum(two_mib)
        tree = {'exefs': {'main': b'code', 'main.npdm': npdm(TID)},
                'romfs': {'empty': b'', 'raw': short_raw, 'one': entry(one_mib, c_one), 'two': entry(two_mib, c_two), 'multi': entry(multi_mib)}}
        write_nup(self.path, [(0, TID, 0, tree, b'')])
        with pack_nup.Nup(self.path) as n:
            app, base, _, _ = pack_nup.scan(n)
            by_name = {f[0]: idx for idx, f in enumerate(n.files)}
            for fname, expected in ((b'empty', b''), (b'raw', short_raw), (b'one', one_mib), (b'two', two_mib), (b'multi', multi_mib)):
                sink = CountingSink()
                got = n.copy(by_name[fname], sink)
                self.assertEqual((got, sink.total, sink.hash.digest()), (len(expected), len(expected), hashlib.sha256(expected).digest()))
                if sink.writes: self.assertLessEqual(max(sink.writes), 1 << 20)
            for fname, expected, comp in ((b'one', one_mib, c_one), (b'two', two_mib, c_two)):   # the frame's checksum in the next input chunk
                sink = CountingSink()
                with mock.patch.object(pack_nup.Nup, 'READ_CHUNK', len(comp) - 4):
                    got = n.copy(by_name[fname], sink)
                self.assertEqual((got, sink.total, sink.hash.digest()), (len(expected), len(expected), hashlib.sha256(expected).digest()))
                self.assertLessEqual(max(sink.writes), 1 << 20)
            self.assertEqual(pack_nup.verify(n, say=lambda s: None), 0)
            out = self.dir / 'bounded_out'
            pack_nup.pack_version(n, base, base, app, out, say=lambda s: None)
            _, off, size = romfs_image.read_index(out / 'RomFS.img')['multi']
            with open(out / 'RomFS.img', 'rb') as f:
                f.seek(off); self.assertEqual(f.read(size), multi_mib)

        over_payload = b'Z' * ((1 << 20) + 17)
        c_over = compress_csum(over_payload)
        second_frame = c_one + compress_csum(b'extra')
        stray_bytes = c_one + b'junk'
        for label, bad, read_chunk in (('truncated', entry(one_mib, c_one[:-5]), None),
                                       ('overlength_small_decl', entry(over_payload[:100], c_over), None),
                                       ('overlength_at_1mib', entry(one_mib, c_over), None),
                                       ('wrong_digest', entry(one_mib, c_one, sha=b'\x00' * 32), None),
                                       ('stray_same_chunk', entry(one_mib, stray_bytes), None),
                                       ('stray_next_chunk', entry(one_mib, stray_bytes), len(c_one)),
                                       ('second_frame_same_chunk', entry(one_mib, second_frame), None),
                                       ('second_frame_next_chunk', entry(one_mib, second_frame), len(c_one))):
            with self.subTest(case=label):
                bad_nup = self.dir / f'bad_{label}.nup'
                write_nup(bad_nup, [(0, TID, 0, {'exefs': {'main': b'code', 'main.npdm': npdm(TID)}, 'romfs': {'bad': bad}}, b'')])
                with pack_nup.Nup(bad_nup) as n:
                    app, base, _, _ = pack_nup.scan(n)
                    idx = next(i for i, f in enumerate(n.files) if f[0] == b'bad')
                    sink = CountingSink()
                    with mock.patch.object(pack_nup.Nup, 'READ_CHUNK', read_chunk) if read_chunk else contextlib.nullcontext():
                        with self.assertRaises(pack_nup.Error): n.copy(idx, sink)
                        self.assertLessEqual(sink.total, bad[0])   # a block past the size never reaches out
                        self.assertEqual(pack_nup.verify(n, say=lambda s: None), 1)
                        fail_out = self.dir / f'out_{label}'
                        with self.assertRaises(pack_nup.Error): pack_nup.pack_version(n, base, base, app, fail_out, say=lambda s: None)
                        self.assertFalse((fail_out / 'RomFS.img').exists())
                        self.assertFalse((fail_out / 'RomFS.img.part').exists())

    def test_no_base_refused(self):
        write_nup(self.path, [(1, TID, VER, version(), b'')])
        with self.assertRaisesRegex(pack_nup.Error, 'no base game'): pack_nup.scan(self.open())

    def test_addon_alone_is_not_a_standalone_program(self):
        write_nup(self.path, [(2, TID + 0x1001, 0, {'romfs': {'dlc': b'dlc'}}, b'')])
        with self.assertRaisesRegex(pack_nup.Error, 'no base game'): pack_nup.scan(self.open())

    def test_standalone_updates_keep_identity_and_version_checks(self):
        for packages, error in (([(1, TID, 0, version(), b'')], 'update of version 0'),
                                ([(1, TID, VER, version(), b'')] * 2, 'two updates of version'),
                                ([(1, TID, VER, version(), b''), (1, TID + 0x2000, VER + 1, version(tid=TID + 0x2000), b'')], 'several programs')):
            with self.subTest(error=error):
                write_nup(self.path, packages, update_flags=pack_nup.STANDALONE)
                with pack_nup.Nup(self.path) as n, self.assertRaisesRegex(pack_nup.Error, error): pack_nup.scan(n)

    def test_folder_or_file(self):
        self.assertEqual(nsp.nup_file(self.dir), self.path)
        self.assertEqual(nsp.nup_file(self.path), self.path)
        (self.dir / 'game.nsp').write_bytes(b'x')
        self.assertEqual(nsp.nup_file(self.dir), self.path)   # other files beside it do not matter


class Lz4b(Base):
    def setUp(self):
        super().setUp()
        self.first = b'A' * 4096
        self.second = b'raw tail'
        compressed = lz4.block.compress(self.first, store_size=False)
        self.raw = self.first + self.second
        self.payload = (
            struct.pack('<4sIII3Q', b'LZ4B', 12, 2, 0, 40, 40 + len(compressed), 40 + len(compressed) + len(self.second))
            + compressed + self.second
        )

    def archive(self, payload, digest):
        control = npdm(TID)
        exefs = {'main': b'code', 'main.npdm': (len(control), hashlib.sha256(control).digest(), control, 0)}
        tree = {'exefs': exefs, 'romfs': {'lz4b.bin': (len(self.raw), digest, payload, 2)}}
        write_nup(self.path, [(0, TID, 0, tree, b'')])
        return pack_nup.Nup(self.path)

    def test_verify_and_extract_mixed_blocks(self):
        with self.archive(self.payload, hashlib.sha256(self.raw).digest()) as n:
            app, base, _, _ = pack_nup.scan(n)
            idx = n.child(base.romfs, b'lz4b.bin')
            self.assertEqual(n.read(idx), self.raw)
            with mock.patch.object(pack_nup, 'zstd', None):
                self.assertEqual(pack_nup.verify(n, say=lambda _: None), 0)
            out = self.dir / 'packed'
            pack_nup.pack_version(n, base, base, app, out, say=lambda _: None)
            self.assertEqual((romfs.Path(out / 'RomFS.img') / 'lz4b.bin').read_bytes(), self.raw)

    def test_refuses_invalid_lz4b_members(self):
        digest = hashlib.sha256(self.raw).digest()
        invalid = [
            (self.payload[:12], digest, 'truncated LZ4B header'),
            (self.payload[:32], digest, 'truncated LZ4B offset table'),
            (self.payload[:-1], digest, 'invalid LZ4B extent bounds'),
            (self.payload, b'\0' * 32, 'SHA-256'),
        ]
        for fmt, offset, value, error in (
            ('<I', 4, 17, 'invalid LZ4B header'),
            ('<I', 8, 1, 'invalid LZ4B block count'),
            ('<Q', 24, 40, 'invalid LZ4B block 0 bounds'),
            ('<Q', 24, 41, 'LZ4 block'),
        ):
            payload = bytearray(self.payload)
            struct.pack_into(fmt, payload, offset, value)
            invalid.append((payload, digest, error))
        for payload, sha, error in invalid:
            with self.subTest(error=error), self.archive(payload, sha) as n:
                idx = n.child(n.packages[0].romfs, b'lz4b.bin')
                with self.assertRaisesRegex(pack_nup.Error, error):
                    n.read(idx)


NEW = 0x0400000000123000   # a title no profile has


class NoProfile(Base):
    def test_a_nup_of_another_game_stops(self):   # the repository has the one profile: no survey, no provisional profile
        write_nup(self.path, [(1, NEW, VER, version(tid=NEW), META)], update_flags=pack_nup.STANDALONE)
        with mock.patch.object(nsp, 'find_repo', return_value=REPO), mock.patch.object(nsp, 'WORK_DIR', ''), mock.patch.object(nsp, 'say'), \
             mock.patch.object(nsp, 'apple_silicon', return_value=True), mock.patch.object(nsp, 'check_native_python'), \
             mock.patch.object(nsp, 'ask', side_effect=AssertionError('asked for something')):
            with self.assertRaisesRegex(nsp.BuildError, f'no game profile for {NEW:016X}'): nsp.main(nsp.parse_args([str(self.path)]))
        self.assertFalse((self.dir / f'{NEW:016X}_build').exists()); self.assertFalse((self.dir / f'{NEW:016X}_survey').exists())


class ImageReuse(Base):
    def cached(self):
        n = self.open()
        _, base, versions, _ = pack_nup.scan(n)
        directory = pack_nup.romfs_of(versions[VER], base)
        img = self.dir / 'cached.img'
        pack_nup.pack(n, directory, img, say=lambda s: None)
        return n, directory, img

    def invalidate(self, img):
        stamp = Path(str(img) + '.inputs.json')
        row = json.loads(stamp.read_text())
        row['source'] = 'previous-packer'
        row['image'] = [999] + row['image']
        stamp.write_text(json.dumps(row))

    def test_old_five_field_stamp_is_verified_and_migrated_without_unpacking(self):
        n, d, img = self.cached()
        self.invalidate(img)
        before = romfs_image.file_identity(img)
        with mock.patch.object(n, 'copy', side_effect=AssertionError('unpacked')), \
             mock.patch.object(romfs_image, 'write', side_effect=AssertionError('rewrote image')):
            self.assertEqual(pack_nup.pack(n, d, img, say=lambda s: None), 'verified')
        self.assertEqual(romfs_image.file_identity(img), before)
        row = json.loads(Path(str(img) + '.inputs.json').read_text())
        self.assertEqual(row['image'], before)
        with mock.patch.object(pack_nup, 'verified', side_effect=AssertionError('verified twice')):
            self.assertEqual(pack_nup.pack(n, d, img, say=lambda s: None), 'kept')

    def test_image_of_an_older_layout_is_packed_again(self):   # the check compares romfs_image.layout's bytes, so a format change still repacks
        n, d, img = self.cached()
        self.invalidate(img)
        layout = romfs_image.layout
        def newer(ents, end):
            head, idx = layout(ents, end)
            return head, idx + b'\0'
        with mock.patch.object(romfs_image, 'layout', newer):
            self.assertIsNone(pack_nup.verified(n, pack_nup.entries(n, d), str(img)))
            self.assertEqual(pack_nup.pack(n, d, img, say=lambda s: None), 'packed')

    def test_ctime_only_change_reuses_after_payload_verification(self):
        n, d, img = self.cached()
        before = img.read_bytes()
        os.chmod(img, 0o600)
        with mock.patch.object(n, 'copy', side_effect=AssertionError('unpacked')):
            pack_nup.pack(n, d, img, say=lambda s: None)
        self.assertEqual(img.read_bytes(), before)

    def test_bad_payload_rejected_even_if_size_and_mtime_match(self):
        n, d, img = self.cached()
        good = img.read_bytes()
        st = img.stat()
        with img.open('r+b') as f:
            f.seek(romfs_image.HEAD.size)
            b = f.read(1)
            f.seek(romfs_image.HEAD.size)
            f.write(bytes([b[0] ^ 1]))
        os.utime(img, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.invalidate(img)
        self.assertIsNone(pack_nup.verified(n, pack_nup.entries(n, d), str(img)))
        with mock.patch.object(n, 'copy', wraps=n.copy) as copy:
            self.assertEqual(pack_nup.pack(n, d, img, say=lambda s: None), 'packed')
        self.assertGreater(copy.call_count, 0)
        self.assertEqual(img.read_bytes(), good)

    def test_wrong_index_or_truncated_image_is_not_reused(self):
        n, d, img = self.cached()
        good = img.read_bytes()
        for data in [good[:-1], good[:-1] + bytes([good[-1] ^ 1])]:
            with self.subTest(size=len(data)):
                img.write_bytes(data)
                self.assertIsNone(pack_nup.verified(n, pack_nup.entries(n, d), str(img)))

    def test_image_changed_during_verification_is_rejected(self):
        n, d, img = self.cached()
        before = romfs_image.file_identity(img)
        after = before.copy()
        after[-1] += 1
        with mock.patch.object(romfs_image, 'file_identity', side_effect=[before, after]):
            self.assertIsNone(pack_nup.verified(n, pack_nup.entries(n, d), str(img)))

    def test_extract_stage_reports_verified_reuse(self):
        n = self.open()
        app, base, versions, _ = pack_nup.scan(n)
        ex = self.dir / 'extract'
        version = 'v' + str(VER)
        dst = ex / version
        pack_nup.pack_version(n, versions[VER], base, app, dst, say=lambda s: None)
        self.invalidate(dst / 'RomFS.img')
        with mock.patch.object(nsp, 'PROG') as progress, \
             mock.patch.object(romfs_image, 'write', side_effect=AssertionError('rewrote image')):
            self.assertEqual(nsp.extract_nup(ex, version, versions[VER], base, app, n), dst)
        self.assertIn('reused (image checked)', progress.end.call_args.args[0])


class Pack(Base):
    def out(self): return self.dir / 'out'

    def test_standalone_updates_keep_their_versions_and_dlc(self):
        write_nup(self.path, [(1, TID, VER, version(marker='older'), META),
                              (1, TID, VER + 1, version(main=b'newest', marker='newest'), tlv([(pack_nup.T_ICON, b'new icon')])),
                              (2, TID + 0x1001, 0, {'romfs': {'dlc': b'dlc'}}, b'')], update_flags=pack_nup.STANDALONE)
        n = self.open(); app, base, vers, dlc = pack_nup.scan(n)
        self.assertIsNone(base)
        self.assertEqual((app, sorted(vers), sorted(dlc)), (TID, [VER, VER + 1], [TID + 0x1001]))
        app, fam = nsp.scan_nup(self.path); self.addCleanup(fam['nup'].close)
        have = nsp.nup_versions(fam)
        self.assertEqual(set(have), {f'v{VER}', f'v{VER + 1}'})
        with mock.patch.object(nsp, 'say'):
            picks = nsp.pick_packages(fam, have, sorted(have))
        self.assertTrue(all(b is None and u.version == int(v[1:]) for v, (b, u) in picks.items()))
        for ver in (VER, VER + 1):
            out = self.out() / f'v{ver}'
            pack_nup.pack_version(n, vers[ver], base, app, out, say=lambda s: None)
            self.assertEqual((out / 'ExeFS/main').read_bytes(), b'code' if ver == VER else b'newest')
            self.assertIn('dir/older' if ver == VER else 'dir/newest', romfs_image.read_index(out / 'RomFS.img'))
        self.assertEqual(nacp.name(self.out() / f'v{VER}/control.nacp'), 'Test Game')
        self.assertEqual(nacp.name(self.out() / f'v{VER + 1}/control.nacp'), 'Test Game')
        self.assertEqual((self.out() / f'v{VER + 1}/icon.jpg').read_bytes(), b'new icon')
        pack_nup.pack_dlc(n, app, dlc, self.out() / 'aoc', say=lambda s: None)
        self.assertIn('dlc', romfs_image.read_index(self.out() / 'aoc/1.img'))

    def test_standalone_update_needs_its_own_romfs(self):
        write_nup(self.path, [(1, TID, VER, version(), b''),
                              (1, TID, VER + 1, {'exefs': version()['exefs']}, b'')], update_flags=pack_nup.STANDALONE)
        n = self.open(); app, base, vers, _ = pack_nup.scan(n)
        with self.assertRaisesRegex(pack_nup.Error, 'no romfs/'):
            pack_nup.pack_version(n, vers[VER + 1], base, app, self.out())
        with self.assertRaisesRegex(nsp.BuildError, 'no romfs/'):
            nsp.extract_nup(self.out(), f'v{VER + 1}', vers[VER + 1], base, app, n)
        self.assertFalse(self.out().exists())

    def test_standalone_update_needs_main(self):
        tree = version(); del tree['exefs']['main']
        write_nup(self.path, [(1, TID, VER, tree, b'')], update_flags=pack_nup.STANDALONE)
        n = self.open(); app, base, vers, _ = pack_nup.scan(n)
        with self.assertRaisesRegex(pack_nup.Error, 'no exefs/main'):
            pack_nup.pack_version(n, vers[VER], base, app, self.out())
        self.assertFalse(self.out().exists())

    def test_empty_base_is_no_base(self):
        for tree in ({'exefs': {}}, {}, {'exefs': {}, 'romfs': {}}, {'exefs': {'.listing': b'not a file of the game'}}):
            with self.subTest(tree=tree):
                write_nup(self.path, [(0, 0, 0, tree, META), (1, TID, VER, version(), b'')])   # the update's flag is clear, as the older packer left it
                with pack_nup.Nup(self.path) as n:
                    app, base, vers, _ = pack_nup.scan(n)
                    self.assertIsNone(base)
                    self.assertEqual(app, TID)
                    self.assertEqual(set(nsp.nup_versions({'base': base, 'updates': sorted(vers.items())})), {f'v{VER}'})
                    pack_nup.pack_version(n, vers[VER], base, app, self.out(), say=lambda s: None)
                    self.assertIn('dir/marker', romfs_image.read_index(self.out() / 'RomFS.img'))
                    self.assertEqual((self.out() / 'ExeFS/main').read_bytes(), b'code')
                    self.assertEqual(nacp.name(self.out() / 'control.nacp'), 'Test Game')   # application metadata stays on the base record (SPEC §5.1)

    def test_update_metadata_wins_over_the_empty_bases(self):
        write_nup(self.path, [(0, 0, 0, {}, tlv([(pack_nup.T_ICON, b'old icon')])), (1, TID, VER, version(), tlv([(pack_nup.T_ICON, b'new icon')]))])
        n = self.open(); app, base, vers, _ = pack_nup.scan(n)
        pack_nup.pack_version(n, vers[VER], base, app, self.out(), say=lambda s: None)
        self.assertEqual((self.out() / 'icon.jpg').read_bytes(), b'new icon')

    def test_base_with_files_stays_a_base(self):
        for tree in ({'romfs': {'shared': b'data'}}, {'exefs': version()['exefs']}):
            with self.subTest(tree=tree):
                write_nup(self.path, [(0, TID, 0, tree, b''), (1, TID, VER, version(), b'')])
                with pack_nup.Nup(self.path) as n: self.assertIsNotNone(pack_nup.scan(n)[1])

    def test_selected_version_needs_romfs(self):
        tree = {'exefs': version()['exefs']}
        write_nup(self.path, [(0, TID, 0, tree, b''), (1, TID, VER, tree, b'')])
        n = self.open(); app, base, vers, _ = pack_nup.scan(n)
        with self.assertRaisesRegex(pack_nup.Error, 'no romfs/'):
            pack_nup.pack_version(n, vers[VER], base, app, self.out())
        self.assertFalse(self.out().exists())

    def test_update_without_romfs_uses_base(self):
        write_nup(self.path, [(0, TID, 0, version(marker='base'), b''),
                              (1, TID, VER, {'exefs': version(main=b'updated')['exefs']}, b'')])
        n = self.open(); app, base, vers, _ = pack_nup.scan(n)
        pack_nup.pack_version(n, vers[VER], base, app, self.out(), say=lambda s: None)
        self.assertIn('dir/base', romfs_image.read_index(self.out() / 'RomFS.img'))
        self.assertEqual((self.out() / 'ExeFS/main').read_bytes(), b'updated')

    def test_mismatched_program_ids_refused(self):
        write_nup(self.path, [(0, TID, 0, version(), b''), (1, TID, VER, version(tid=TID + 0x2000), b'')])
        with self.assertRaisesRegex(pack_nup.Error, 'several programs'): pack_nup.scan(self.open())

    def test_npdm_bounds_and_header_aci0_text(self):   # an 'ACI0' in the header's text is not the section the header names
        d = bytearray(npdm(TID)); d[0x20:0x24] = b'ACI0'; d[0x30:0x38] = b'1.0.0\0\0\0'
        self.assertEqual(pack_nup.program_id(bytes(d), 'test'), TID)
        for raw, msg in ((b'META', 'not an NPDM'), (b'META' + bytes(0x70), 'not an NPDM'), (d[:0x90], 'no ACI0 section')):
            with self.assertRaisesRegex(pack_nup.Error, msg): pack_nup.program_id(bytes(raw), 'test')
        for off, size in ((0x20, 0x20), (0x80, 0x17), (0x80, 0x200)):
            bad = bytearray(d); struct.pack_into('<II', bad, 0x70, off, size)
            with self.assertRaisesRegex(pack_nup.Error, 'no ACI0 section'): pack_nup.program_id(bytes(bad), 'test')

    def test_update_packed_on_its_own_with_control_data(self):
        n = self.open(); app, base, vers, _ = pack_nup.scan(n)
        pack_nup.pack_version(n, vers[VER], base, app, self.out() / 'u', say=lambda s: None)
        u = self.out() / 'u'
        self.assertEqual((u / 'ExeFS/main').read_bytes(), b'new code')
        self.assertFalse((u / 'ExeFS/.listing').exists())
        names = romfs_image.read_index(u / 'RomFS.img')
        self.assertIn('dir/new', names); self.assertNotIn('dir/old', names); self.assertEqual(names['empty'], (False, names['empty'][1], 0))
        self.assertFalse((u / 'control.nacp').exists())   # the update carries no control data: the script takes the base's
        pack_nup.pack_version(n, base, base, app, self.out() / 'b', say=lambda s: None)
        b = self.out() / 'b'
        self.assertEqual((nacp.name(b / 'control.nacp'), nacp.version(b / 'control.nacp')), ('Test Game', '1.2.3'))
        self.assertEqual((b / 'icon.jpg').read_bytes(), b'\xff\xd8 icon')
        jp = (b / 'control.nacp').read_bytes()[2 * 0x300:2 * 0x300 + 0x200].split(b'\0')[0]
        self.assertEqual(jp.decode(), 'テス')

    def test_settings_read_the_base_games_languages_when_the_update_has_no_control_data(self):
        sys.path.insert(0, str(REPO / 'dm/games')); import settings
        vars(nsp)['nacp'] = nacp   # main sets it
        n = self.open(); app, base, vers, _ = pack_nup.scan(n)
        pack_nup.pack_version(n, vers[VER], base, app, self.out() / 'u', say=lambda s: None)
        pack_nup.pack_version(n, base, base, app, self.out() / 'b', say=lambda s: None)
        u, b = self.out() / 'u', self.out() / 'b'
        nac = bytearray((b / 'control.nacp').read_bytes()); struct.pack_into('<I', nac, 0x302C, 0b101)   # American English and Japanese
        (b / 'control.nacp').write_bytes(nac)
        self.assertFalse((u / 'control.nacp').exists())
        control = nsp.languages_control(u, b)
        self.assertEqual(nacp.languages(control), ['en-US', 'ja'])
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'main.fixups.tsv').write_text('')
            row = lambda path: [s for s in settings.build(f'{TID:016X}', tmp, str(path))['settings'] if s['env'] == 'DM_LANG']
            self.assertEqual(row(control)[0]['options'], [['en-US', 'American English'], ['ja', 'Japanese']])
            self.assertEqual(row(control)[0]['note'], '')   # the list is the game's own
        self.assertEqual(nsp.languages_control(b, u), b / 'control.nacp')   # the packed version's own list wins when it has one
        nac = bytearray(nac); struct.pack_into('<I', nac, 0x302C, 0b11); (u / 'control.nacp').write_bytes(nac)
        self.assertEqual(nsp.languages_control(u, b), u / 'control.nacp')

    def test_name_label_without_nacp_writes_none(self):   # the script then takes the profile's name
        write_nup(self.path, [(0, TID, 0, version(), tlv([(T_NAME, b'TG'), (pack_nup.T_ICON, b'\xff\xd8 icon')]))])
        n = self.open(); app, base, _, _ = pack_nup.scan(n)
        pack_nup.pack_version(n, base, base, app, self.out(), say=lambda s: None)
        self.assertFalse((self.out() / 'control.nacp').exists())
        self.assertEqual((self.out() / 'icon.jpg').read_bytes(), b'\xff\xd8 icon')

    def test_repeat_keeps_what_is_unchanged(self):
        n = self.open(); app, base, vers, _ = pack_nup.scan(n)
        pack_nup.pack_version(n, vers[VER], base, app, self.out(), say=lambda s: None)
        main, img = self.out() / 'ExeFS/main', self.out() / 'RomFS.img'
        before = main.stat().st_ino, img.stat().st_mtime_ns
        pack_nup.pack_version(n, vers[VER], base, app, self.out(), say=lambda s: None)
        self.assertEqual((main.stat().st_ino, img.stat().st_mtime_ns), before)

    def test_dlc(self):
        n = self.open(); app, _, _, dlc = pack_nup.scan(n)
        aoc = self.out() / 'aoc'; aoc.mkdir(parents=True); (aoc / '7.img').write_bytes(b'gone')
        pack_nup.pack_dlc(n, app, dlc, aoc, say=lambda s: None)
        self.assertEqual(sorted(p.name for p in aoc.iterdir()), ['1.img', '1.img.inputs.json'])
        self.assertIn('dlcfile', romfs_image.read_index(aoc / '1.img'))

    def test_the_script_packs_the_dlc_and_drops_what_the_nup_no_longer_holds(self):
        app, fam = nsp.scan_nup(self.path); self.addCleanup(fam['nup'].close)
        work = self.out(); (work / 'aoc').mkdir(parents=True); (work / 'aoc/7.img').write_bytes(b'gone')
        with mock.patch.object(nsp, 'PROG', mock.Mock()):
            aoc = nsp.extract_aoc(work, app, fam)
            self.assertEqual(aoc, work / 'aoc')
            self.assertEqual(sorted(f.name for f in aoc.iterdir()), ['1.img', '1.img.inputs.json'])
            self.assertIn('dlcfile', romfs_image.read_index(aoc / '1.img'))
            before = (aoc / '1.img').stat().st_mtime_ns
            nsp.extract_aoc(work, app, fam)
            self.assertEqual((aoc / '1.img').stat().st_mtime_ns, before)   # kept while the NUP is unchanged
            self.assertIsNone(nsp.extract_aoc(work, app, dict(fam, dlc=[])))   # no DLC: nothing to mount


class Stop(Exception): pass


S1, S2 = 0x0100F00000010000, 0x0400F00000010001   # a Switch 2 Edition of a Switch 1 game: the Switch 1 program (index 0) and the Switch 2 program (index 1) of application S1


def program_nacp(owner=S1, aoc=S1 + 0x1000):   # a Switch 2 program's NACP: its application (SaveDataOwnerId) and add-on content base
    b = bytearray(control_nacp('Test Game S2', '\u30c6\u30b9', '1.2.1')); struct.pack_into('<QQ', b, pack_nup.NACP_AOC_BASE, aoc, owner)
    return tlv([(pack_nup.T_NACP, bytes(b))])


def switch_2_program(nacp=None):   # one base package, program index 1, and the application's add-on
    tree = {'exefs': {'main': b'switch 2 code', 'main.npdm': npdm(S2)}, 'romfs': {'data/merged': b'm'}}
    return [(0, S2, 0, tree, program_nacp() if nacp is None else nacp), (2, S1 + 0x1001, 0, {'romfs': {'data/upgrade': b'u'}}, b'')]


class Programs(Base):
    """The program packed is the one whose code the NUP holds; its application and its add-on content base come from its NACP. A NUP of several programs of one application
    (a Switch 2 Edition beside its Switch 1 game, whose RomFS the Switch 2 program mounts by program index) is refused: the host runs one program"""
    def out(self): return self.dir / 'out'

    def test_one_switch_2_program(self):
        write_nup(self.path, switch_2_program())
        n = self.open(); app, base, vers, dlc = pack_nup.scan(n)
        self.assertEqual((app, n.application, n.aoc_base, vers, sorted(dlc)), (S2, S1, S1 + 0x1000, {}, [S1 + 0x1001]))
        pack_nup.pack_version(n, base, base, app, self.out(), say=lambda s: None)
        self.assertEqual((self.out() / 'ExeFS/main').read_bytes(), b'switch 2 code')
        self.assertEqual(nacp.name(self.out() / 'control.nacp'), 'Test Game S2')
        pack_nup.pack_dlc(n, app, dlc, self.out() / 'aoc', say=lambda s: None)
        self.assertIn('data/upgrade', set(romfs_image.read_index(self.out() / 'aoc/1.img')))   # index 1 from S1 + 0x1000, not from the Switch 2 program's ID

    def test_refusals(self):
        s1 = (0, S1, 0, {'exefs': {'main': b'switch 1 code', 'main.npdm': npdm(S1)}, 'romfs': {'data/s1': b's'}}, META)
        again = (0, S2, 0, {'exefs': {'main': b'x', 'main.npdm': npdm(S2)}, 'romfs': {'a': b'a'}}, b'')
        for packages, error in (([s1] + switch_2_program(), r'packages of several programs \(0100F00000010000, 0400F00000010001\)'),
                                (switch_2_program() + [again], '2 base packages of program 0400F00000010001'),
                                (switch_2_program(program_nacp(aoc=S1 + 0x5000)), 'is not a DLC of 0100F00000010000')):
            with self.subTest(error=error):
                write_nup(self.path, packages)
                with pack_nup.Nup(self.path) as n, self.assertRaisesRegex(pack_nup.Error, error): pack_nup.scan(n)


class StandaloneCLI(Base):
    def test_default_and_explicit_versions_and_missing_base(self):
        write_nup(self.path, [(1, TID, VER, version(), META),
                              (1, TID, VER + 1, version(main=b'newest'), b'')], update_flags=pack_nup.STANDALONE)
        work = self.dir / 'cli'
        cmd = [sys.executable, str(REPO / 'scripts/pack_nup.py'), str(self.path), '--work-dir', str(work)]
        for args, ver, main in (([], VER + 1, b'newest'), (['--version', str(VER)], VER, b'code')):
            r = subprocess.run(cmd + args, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual((work / f'extract/v{ver}/ExeFS/main').read_bytes(), main)
            self.assertIn(pack_nup.NO_BASE, r.stdout)
        r = subprocess.run(cmd + ['--version', '0'], capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        self.assertIn('no base game (version 0)', r.stderr)
        self.assertNotIn('Traceback', r.stderr)
        self.assertFalse((work / 'extract/v0').exists())


class Main(Base):
    def run_main(self, target, *, extract=False, package=None):
        seen, said = {}, []
        def stop(env, *a):
            seen.update(env)
            if not extract: raise Stop()
        with mock.patch.object(nsp, 'find_repo', return_value=REPO), mock.patch.object(nsp, 'WORK_DIR', ''), \
             mock.patch.object(nsp, 'apple_silicon', return_value=True), mock.patch.object(nsp, 'check_native_python'), \
             mock.patch.object(nsp, 'check_prereqs', side_effect=stop), mock.patch.object(nsp, 'say', side_effect=said.append), \
             mock.patch.object(nsp, 'check_formats', side_effect=Stop), mock.patch.object(nsp, 'PROG', mock.Mock(mode='lines')), \
             mock.patch.object(nsp, 'ask', side_effect=AssertionError('asked for something')):
            with self.assertRaises(Stop): nsp.main(nsp.parse_args([str(target)] + (['--package', package] if package else [])))
        return Path(seen['DM_ROOT']), said

    def test_builds_beside_the_nup(self):
        for target in (self.dir, self.path):
            work, said = self.run_main(target)
            self.assertEqual(work, self.dir / f'{TID:016X}_build')
            self.assertTrue(any(s.startswith('a NUP: game.nup') for s in said), said)

    def test_standalone_update_reaches_extraction_without_a_base(self):
        write_nup(self.path, [(1, TID, VER, version(), META)], update_flags=pack_nup.STANDALONE)
        for target in (self.dir, self.path):
            work, said = self.run_main(target, extract=True)
            self.assertFalse((work / 'extract/v0').exists())
            self.assertEqual((work / f'extract/v{VER}/ExeFS/main').read_bytes(), b'code')
            self.assertEqual(nacp.name(work / f'extract/v{VER}/control.nacp'), 'Test Game')
            self.assertFalse(any(s.startswith('base:') for s in said))
            self.assertIn(pack_nup.NO_BASE, said)
            with self.assertRaisesRegex(nsp.BuildError, 'version to build .* is not in the NUP'):
                self.run_main(target, package='v0')

    def test_a_version_it_cannot_pack_is_a_red_line(self):   # through cli(): the disk check reads the RomFS folder before any extraction
        exefs_only = {'exefs': version()['exefs']}
        for packages, flags, package in (([(1, TID, VER, exefs_only, b'')], pack_nup.STANDALONE, None),   # the only update
                                         ([(1, TID, VER - 1, version(), b''), (1, TID, VER, exefs_only, b'')], pack_nup.STANDALONE, None),   # the newest, picked by default
                                         ([(0, TID, 0, exefs_only, b''), (1, TID, VER, version(), b'')], 0, 'v0')):   # a base with code and no RomFS
            with self.subTest(flags=flags, package=package):
                write_nup(self.path, packages, update_flags=flags)
                argv = [str(self.path)] + (['--package', package] if package else [])
                with mock.patch.object(nsp, 'find_repo', return_value=REPO), mock.patch.object(nsp, 'WORK_DIR', ''), \
                     mock.patch.object(nsp, 'apple_silicon', return_value=True), mock.patch.object(nsp, 'check_native_python'), \
                     mock.patch.object(nsp, 'check_prereqs'), mock.patch.object(nsp, 'say'), mock.patch.object(nsp.PROG, 'say') as red:
                    self.assertEqual(nsp.cli(argv), 1)
                self.assertRegex(red.call_args.args[0], r'^\[RED\] .*no romfs/')


class WriterErrors(Base):
    def test_copy_failure_closes_mmap_and_preserves_original_error(self):
        tree = {
            'exefs': {'main': b'code', 'main.npdm': npdm(TID)},
            'romfs': {'stored.bin': b'short-stored-entry', 'compressed.bin': b'zstd-entry-' * 40},
        }
        write_nup(self.path, [(0, TID, 0, tree, META)])

        class EnospcSink:
            def write(self, data):
                raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

        for member, expected_codec in ((b'stored.bin', 0), (b'compressed.bin', 1)):
            with self.subTest(member=member):
                holder = {}
                with self.assertRaises(OSError) as ctx:
                    with pack_nup.Nup(self.path) as n:
                        holder['n'] = n
                        idx = n.child(n.packages[0].romfs, member)
                        self.assertIsNotNone(idx)
                        self.assertEqual(n.files[idx][5], expected_codec)
                        n.copy(idx, EnospcSink())
                self.assertEqual(ctx.exception.errno, errno.ENOSPC)
                self.assertTrue(holder['n'].mm.closed)

        # Corrupted zstd payload also closes the mapping and propagates pack_nup.Error (not BufferError)
        raw = bytearray(self.path.read_bytes())
        with pack_nup.Nup(self.path) as n:
            idx = n.child(n.packages[0].romfs, b'compressed.bin')
            eoff = n.files[idx][3]
        raw[eoff:eoff + 4] = b'\xff\xff\xff\xff'
        bad_nup = self.dir / 'bad_zstd.nup'
        bad_nup.write_bytes(raw)
        holder = {}
        with self.assertRaises(pack_nup.Error):
            with pack_nup.Nup(bad_nup) as n:
                holder['n'] = n
                n.copy(idx, EnospcSink())
        self.assertTrue(holder['n'].mm.closed)

    def test_top_level_pack_enospc_preserves_previous_image_and_reports_oserror(self):
        # First pack a finished image
        v1 = {'exefs': {'main': b'code', 'main.npdm': npdm(TID)}, 'romfs': {'stored.bin': b'first-image', 'z.bin': b'a' * 300}}
        v2 = {'exefs': {'main': b'code', 'main.npdm': npdm(TID)}, 'romfs': {'stored.bin': b'second-image', 'z.bin': b'b' * 300}}
        write_nup(self.path, [(0, TID, 0, v1, META)])
        work = self.dir / 'work'
        with mock.patch.object(sys, 'argv', ['pack_nup.py', str(self.path), '--work-dir', str(work)]):
            pack_nup.main()
        img = work / 'extract/v0/RomFS.img'
        previous = img.read_bytes()

        # Replace NUP with updated RomFS and fail writing RomFS.img.part with ENOSPC
        write_nup(self.path, [(0, TID, 0, v2, META)])
        real_open = open

        class FailingWriter:
            def __init__(self, f):
                self._f = f
                self._writes = 0
            def write(self, data):
                self._writes += 1
                if self._writes >= 2:
                    raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
                return self._f.write(data)
            def __enter__(self): return self
            def __exit__(self, *a): return self._f.__exit__(*a)
            def __getattr__(self, name): return getattr(self._f, name)

        def patched_open(file, mode='r', *a, **kw):
            f = real_open(file, mode, *a, **kw)
            if 'w' in mode and os.fspath(file).endswith('RomFS.img.part'):
                return FailingWriter(f)
            return f

        with mock.patch.object(romfs_image, 'open', side_effect=patched_open, create=True), \
             mock.patch.object(sys, 'argv', ['pack_nup.py', str(self.path), '--work-dir', str(work)]):
            with self.assertRaises(SystemExit) as ctx:
                pack_nup.main()
        self.assertIn('[RED]', str(ctx.exception))
        self.assertIn(os.strerror(errno.ENOSPC), str(ctx.exception))
        self.assertEqual(img.read_bytes(), previous)
        self.assertFalse(Path(str(img) + '.part').exists())


class Verify(Base):
    def test_clean_container_succeeds_and_writes_nothing(self):
        with pack_nup.Nup(self.path) as n:
            nfiles = len(n.files)
        before = sorted(p.name for p in self.dir.iterdir())
        work = self.dir / 'should_not_exist'
        r = subprocess.run([sys.executable, str(REPO / 'scripts/pack_nup.py'), str(self.path), '--verify', '--work-dir', str(work)],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stderr, '')
        self.assertIn(f'all {nfiles} files match their size and SHA-256', r.stdout)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), before)
        self.assertFalse(work.exists())

    def test_damaged_entries_are_all_reported_and_exit_one(self):
        tree = {
            'exefs': {'main': b'code', 'main.npdm': npdm(TID)},
            'romfs': {'stored.bin': b'short-stored-entry', 'compressed.bin': b'zstd-entry-' * 40, 'healthy.bin': b'intact', 'empty.bin': b''},
        }
        write_nup(self.path, [(0, TID, 0, tree, META)])
        with pack_nup.Nup(self.path) as n:
            total = len(n.files)
            stored = n.child(n.packages[0].romfs, b'stored.bin')
            comp = n.child(n.packages[0].romfs, b'compressed.bin')
            assert stored is not None and comp is not None
            self.assertEqual((n.files[stored][5], n.files[comp][5]), (0, 1))
            stored_off, comp_off = n.files[stored][3], n.files[comp][3]
        raw = bytearray(self.path.read_bytes())
        raw[stored_off] ^= 0xFF
        raw[comp_off:comp_off + 4] = b'\xff\xff\xff\xff'
        self.path.write_bytes(raw)

        said = []
        with pack_nup.Nup(self.path) as n:
            self.assertEqual(pack_nup.verify(n, say=said.append), 2)
        self.assertEqual(len(said), 2, said)
        self.assertTrue(any('[RED]' in s and 'stored.bin' in s for s in said), said)
        self.assertTrue(any('[RED]' in s and 'compressed.bin' in s for s in said), said)
        self.assertFalse(any('healthy.bin' in s for s in said), said)

        work = self.dir / 'should_not_exist'
        r = subprocess.run([sys.executable, str(REPO / 'scripts/pack_nup.py'), str(self.path), '--verify', '--work-dir', str(work)],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        self.assertIn('stored.bin', r.stdout)
        self.assertIn('compressed.bin', r.stdout)
        self.assertNotIn('healthy.bin', r.stdout)
        self.assertIn(f'[RED] 2 of {total} files are damaged', r.stderr)
        self.assertNotIn('Traceback', r.stderr)
        self.assertFalse(work.exists())

    def test_missing_zstd_guard(self):
        said = []
        with pack_nup.Nup(self.path) as n, mock.patch.object(pack_nup, 'zstd', None):
            with self.assertRaisesRegex(pack_nup.Error, 'zstd module'):
                pack_nup.verify(n, say=said.append)
        self.assertEqual(said, [])

        raw_only = self.dir / 'raw.nup'
        write_nup(raw_only, [(0, TID, 0, {'exefs': {'main': b'code'}, 'romfs': {'a': b'raw'}}, b'')])
        with pack_nup.Nup(raw_only) as n, mock.patch.object(pack_nup, 'zstd', None):
            self.assertEqual(pack_nup.verify(n, say=said.append), 0)
        self.assertEqual(said, [])

    def test_pack_reusable_skips_entries_enumeration(self):
        img = self.dir / 'out/RomFS.img'
        with pack_nup.Nup(self.path) as n:
            d = n.packages[0].romfs
            with mock.patch.object(pack_nup, 'entries', wraps=pack_nup.entries) as spy:
                self.assertEqual(pack_nup.pack(n, d, img, say=lambda _: None), 'packed')
                self.assertEqual(spy.call_count, 1)

                # the stamp: no walk of the container's tree
                spy.reset_mock()
                self.assertEqual(pack_nup.pack(n, d, img, say=lambda _: None), 'kept')
                self.assertEqual(spy.call_count, 0)

                # another packer's stamp over an intact image: one walk, to check it
                Path(str(img) + '.inputs.json').write_text('{"source": "stale", "image": []}\n')
                spy.reset_mock()
                self.assertEqual(pack_nup.pack(n, d, img, say=lambda _: None), 'verified')
                self.assertEqual(spy.call_count, 1)


if __name__ == '__main__':
    unittest.main()
