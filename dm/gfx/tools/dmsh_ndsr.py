#!/usr/bin/env python3
# A compute kernel's HMMA.16816 calls (agl's NDSR upscaler networks) read from its translated MSL as a graph of 8x8 tiles and written again on simdgroup matrices
# (docs/reference/shaders.md#agls-ndsr-networks-on-simdgroup-matrices)
import re
from typing import Any
import dmsh_rewrite

# A word is a lane's two halves; over a SIMD-group's 32 lanes (g = lane >> 2, t = lane & 3) it is the 8x8 tile M[g][2t], M[g][2t + 1]. A call's A is the tiles a0 a2 / a1 a3,
# its B the transposes of b0 (k 0-7) and b1 (k 8-15), C and D the tiles c0 / c1 and d0 / d1. Weights: 16x16-half matrices in PTX A-fragment order (lane L's four
# words of matrix j at 512 j + 16 L)
THREADS = 128
GROUPS = THREADS // 32
MATRIX = 512
TG_MAX = 32768   # Metal's threadgroup memory
ARGS = ['lane', 'blk', 'a0', 'a1', 'a2', 'a3', 'b0', 'b1', 'acc0', 'acc1', 'fl', 'aaddr', 'ao0', 'ao1', 'ao2', 'ao3', 'astr', 'd1']   # as dmsh_rewrite.HMMA_ARGS


class Refused(Exception):
    pass


# spirv-cross's straight-line statements, one a line
_TOKEN = re.compile(r'\s*(?:(?P<num>0x[0-9a-fA-F]+u?|\d+\.\d*(?:[eE][-+]?\d+)?[fh]?|\d+[eE][-+]?\d+[fh]?|\d+u?)|(?P<id>[A-Za-z_]\w*)|(?P<op><<|>>|<=|>=|==|!=|&&|\|\||::|[-+*/%&|^!~<>?:()\[\].,]))')


def tokens(text):
    out, at = [], 0
    while at < len(text):
        m = _TOKEN.match(text, at)
        if not m or m.end() == at:
            if text[at:].strip() == '': break
            raise Refused('unreadable expression: ' + text[at:at + 40])
        at = m.end()
        kind = m.lastgroup or 'op'
        out.append((kind, m.group(kind)))
    return out


class Expr:
    PREC = [('||',), ('&&',), ('|',), ('^',), ('&',), ('==', '!='), ('<', '>', '<=', '>='), ('<<', '>>'), ('+', '-'), ('*', '/', '%')]

    def __init__(self, text):
        self.t, self.i = tokens(text), 0

    def peek(self, k=0): return self.t[self.i + k][1] if self.i + k < len(self.t) else None

    def take(self, want=None):
        if self.i >= len(self.t): raise Refused('expression ends early')
        v = self.t[self.i][1]
        if want is not None and v != want: raise Refused(f'expected {want}, found {v}')
        self.i += 1
        return v

    def parse(self):
        e = self.cond()
        if self.i != len(self.t): raise Refused('trailing tokens: ' + ' '.join(v for _, v in self.t[self.i:self.i + 6]))
        return e

    def cond(self):
        c = self.binary(0)
        if self.peek() == '?':
            self.take()
            a = self.cond()
            self.take(':')
            b = self.cond()
            return ('sel', c, a, b)
        return c

    def binary(self, level):
        if level == len(self.PREC): return self.unary()
        e = self.binary(level + 1)
        while self.peek() in self.PREC[level]:
            op = self.take()
            e = ('bin', op, e, self.binary(level + 1))
        return e

    def unary(self):
        if self.peek() in ('-', '!', '~', '+'):
            op = self.take()
            return ('un', op, self.unary())
        return self.postfix(self.primary())

    def targs(self):
        depth, out = 0, []
        while True:
            v = self.take()
            depth += {'<': 1, '>': -1}.get(v, 0)
            if depth == 0: return ''.join(out)
            if not (depth == 1 and v == '<'): out.append(v)

    def primary(self):
        kind, v = self.t[self.i] if self.i < len(self.t) else (None, None)
        if v == '(':
            self.take()
            e = self.cond()
            self.take(')')
            return e
        if kind == 'num':
            self.take()
            return ('num', v)
        if kind == 'id':
            self.take()
            name = v
            while self.peek() == '::':
                self.take()
                name += '::' + self.take()
            ta = None
            if self.peek() == '<' and name in ('as_type', 'spvMulExtended'): ta = self.targs()
            if self.peek() == '(':
                self.take()
                args = []
                if self.peek() != ')':
                    args.append(self.cond())
                    while self.peek() == ',':
                        self.take()
                        args.append(self.cond())
                self.take(')')
                return ('call', name, ta, tuple(args))
            return ('name', name)
        raise Refused(f'unexpected token {v}')

    def postfix(self, e):
        while self.peek() in ('.', '['):
            if self.take() == '.': e = ('member', e, self.take())
            else:
                i = self.cond()
                self.take(']')
                e = ('index', e, i)
        return e


def parse(text) -> Any: return Expr(text).parse()


DECL = re.compile(r'^    (?:const )?([A-Za-z_][\w:]*(?:<[^;=]*>)?)\s+(_\w+)(?:\s*=\s*(.+))?;$')
U32 = 0xffffffff


def s32(v):
    v &= U32
    return v - (1 << 32) if v >> 31 else v


class Threads:
    """Per-thread values of one 128-thread threadgroup; one that depends on anything but the thread raises Refused"""
    INT = {'int', 'uint', 'bool', 'short', 'ushort'}

    def __init__(self, defs, types, writes=None):
        self.defs, self.types, self.writes, self.memo = defs, types, writes or {}, {}

    def var(self, n):
        if n in self.memo: return self.memo[n]
        if n not in self.defs: raise Refused(f'{n} has no definition the analysis reads')
        if self.writes.get(n, 0) > 1: raise Refused(f'{n} is written more than once')
        self.memo[n] = None   # a cycle
        v = self.conv(self.types[n], self.ev(parse(self.defs[n])))
        self.memo[n] = v
        return v

    @staticmethod
    def conv(ty, v):   # int <-> uint keep the bits; float holds bits only through as_type
        t, xs = v
        if ty in ('int', 'uint', 'short', 'ushort'):
            if t == 'float': raise Refused('a float converted to an integer')
            if t == 'bool': return (ty, tuple(int(x) for x in xs))
            return (ty, tuple(x & (0xffff if ty in ('short', 'ushort') else U32) for x in xs))
        if ty == 'bool': return ('bool', tuple(int(x != 0) for x in xs))
        if ty == 'float' and t == 'float': return v
        if ty == 'float': raise Refused('a float value conversion')
        raise Refused(f'a value of type {ty}')

    def ev(self, e):
        k = e[0]
        if k == 'num':
            s = e[1]
            if '.' in s or s[-1] in 'fh' or ('e' in s and not s.startswith('0x')): raise Refused('a float literal in an address')
            u = s.endswith('u')
            v = int(s.rstrip('u'), 0)
            return ('uint' if u else 'int', (v & U32,) * THREADS)
        if k == 'name':
            if e[1] in self.defs: return self.var(e[1])
            if e[1] == 'gl_SubgroupInvocationID': return ('uint', tuple(x % 32 for x in range(THREADS)))   # a 1D threadgroup's SIMD-groups are 32 consecutive threads
            raise Refused(f'{e[1]} is not a thread value')
        if k == 'member':
            base = e[1]
            if base == ('name', 'gl_LocalInvocationID'): return ('uint', tuple(range(THREADS)) if e[2] == 'x' else (0,) * THREADS)
            if base[0] == 'call' and base[1] == 'spvMulExtended' and e[2] in ('_m0', '_m1') and len(base[3]) == 2:   # OpUMulExtended / OpSMulExtended: the low or the high word
                signed = (base[2] or '').replace(' ', '').endswith(',int')
                (_, a), (_, b) = self.ev(base[3][0]), self.ev(base[3][1])
                full = tuple((s32(x) * s32(y) if signed else x * y) for x, y in zip(a, b))
                return ('int' if signed else 'uint', tuple((v >> (32 if e[2] == '_m1' else 0)) & U32 for v in full))
            raise Refused('a member read in an address: ' + e[2])
        if k == 'call':
            fn, ta, args = e[1], e[2], e[3]
            if fn == 'as_type':
                t, xs = self.ev(args[0])
                if ta not in ('int', 'uint', 'float'): raise Refused(f'as_type<{ta}>')
                return (ta, xs)
            if fn in ('int', 'uint', 'bool') and len(args) == 1: return self.conv(fn, self.ev(args[0]))
            raise Refused(f'a call of {fn} in an address')
        if k == 'un':
            t, xs = self.ev(e[2])
            if t == 'float': raise Refused('float arithmetic in an address')
            if e[1] == '-': return (t, tuple(-x & U32 for x in xs))
            if e[1] == '~': return (t, tuple(~x & U32 for x in xs))
            if e[1] == '!': return ('bool', tuple(int(not x) for x in xs))
            return (t, xs)
        if k == 'bin':
            (ta, a), (tb, b) = self.ev(e[2]), self.ev(e[3])
            if 'float' in (ta, tb): raise Refused('float arithmetic in an address')
            op = e[1]
            t = 'uint' if 'uint' in (ta, tb) else 'int'
            sg = t == 'int'
            if op in ('==', '!=', '<', '>', '<=', '>='):
                f = {'==': lambda x, y: x == y, '!=': lambda x, y: x != y, '<': lambda x, y: x < y, '>': lambda x, y: x > y, '<=': lambda x, y: x <= y, '>=': lambda x, y: x >= y}[op]
                return ('bool', tuple(int(f(s32(x) if sg else x, s32(y) if sg else y)) for x, y in zip(a, b)))
            if op in ('&&', '||'): return ('bool', tuple(int((x and y) if op == '&&' else (x or y)) for x, y in zip(a, b)))
            if op == '<<': return (ta, tuple((x << (y & 31)) & U32 for x, y in zip(a, b)))
            if op == '>>': return (ta, tuple(((s32(x) if ta == 'int' else x) >> (y & 31)) & U32 for x, y in zip(a, b)))
            if op in ('/', '%'):
                if any(y == 0 for y in b): raise Refused('a division by zero')
                def div(x, y, rem):
                    if sg:
                        x, y = s32(x), s32(y)
                        q = abs(x) // abs(y) * (1 if (x < 0) == (y < 0) else -1)
                    else:
                        q = x // y
                    return (x - q * y if rem else q) & U32
                return (t, tuple(div(x, y, op == '%') for x, y in zip(a, b)))
            f = {'+': lambda x, y: x + y, '-': lambda x, y: x - y, '*': lambda x, y: x * y, '&': lambda x, y: x & y, '|': lambda x, y: x | y, '^': lambda x, y: x ^ y}[op]
            return (t, tuple(f(x, y) & U32 for x, y in zip(a, b)))
        if k == 'sel':
            c, (ta, a), (tb, b) = self.ev(e[1])[1], self.ev(e[2]), self.ev(e[3])
            return (ta, tuple(x if s else y for s, x, y in zip(c, a, b)))
        raise Refused(f'an expression of kind {k} in an address')


KERNEL = re.compile(r'\nkernel void main0\(([^\n]*)\)\n\{\n')
CALL = re.compile(r'^    int (_\d+) = dmsh_hmma16816_f16\((.*)\);$')
BARRIER = '    threadgroup_barrier(mem_flags::mem_threadgroup);'
WLOAD = re.compile(r'^\*\(const device packed_uint([24])\*\)&(.+)\._m0\[int\((_\w+)\)\]$')
ASSIGN = re.compile(r'(?<![\w.])(_\w+)\s*(?:<<|>>|[-+*/%&|^])?=(?!=)')
NAME = re.compile(r'\b_\w+\b')
TG_DECL = re.compile(r'^    threadgroup spvUnsafeArray<uint, (\d+)> (\w+);$')


class Graph:
    """Interned terms. Words: ('Z',), ('W', j, w) weight matrix j's word w, ('S', row, b0..b3) the window tile whose row has `row` halves and whose first half is b[sg]
    in SIMD-group sg, ('R', x) ReLU of both halves, ('D', h, i) a call's D word i. ('H', a0..a3, b0, b1, c0, c1) one HMMA.16816"""

    def __init__(self):
        self.ids, self.terms = {}, []

    def __call__(self, t):
        i = self.ids.get(t)
        if i is None:
            i = self.ids[t] = len(self.terms)
            self.terms.append(t)
        return i


def relu_source(defs, e):
    """spirv-cross's ReLU of a D word's two halves (+-0 to +0) → x, else None"""
    d = lambda n: parse(defs[n]) if n in defs else None   # noqa: E731
    if not (e[0] == 'call' and e[1] == 'as_type' and e[2] == 'uint' and len(e[3]) == 1): return None
    h = e[3][0]
    if not (h[0] == 'call' and h[1] == 'half2' and len(h[3]) == 1 and h[3][0][0] == 'call' and h[3][0][1] == 'float2' and len(h[3][0][3]) == 2): return None
    src = None
    for half, arg in zip('xy', h[3][0][3]):
        if arg[0] != 'name': return None
        s = d(arg[1])
        if not (s and s[0] == 'sel' and s[1][0] == 'name' and s[2] == ('num', '0.0') and s[3][0] == 'name'): return None
        c, m = d(s[1][1]), d(s[3][1])
        if not (c and c[0] == 'bin' and c[1] == '==' and c[3] == ('num', '0') and c[2][0] == 'name'): return None
        sh = d(c[2][1])
        if not (sh and sh[0] == 'bin' and sh[1] == '<<' and sh[3] == ('num', '1') and sh[2][0] == 'call' and sh[2][1] == 'as_type' and sh[2][2] == 'int' and sh[2][3][0][0] == 'name'): return None
        v = sh[2][3][0][1]
        if not (m and m[0] == 'call' and m[1] == 'precise::max' and m[3] == (('name', v), ('num', '0.0'))): return None
        f = d(v)
        if not (f and f[0] == 'member' and f[2] == half and f[1][0] == 'call' and f[1][1] == 'float2' and len(f[1][3]) == 1): return None
        a = f[1][3][0]
        if not (a[0] == 'call' and a[1] == 'as_type' and a[2] == 'half2' and a[3][0][0] == 'call' and a[3][0][1] == 'uint' and a[3][0][3][0][0] == 'name'): return None
        x = a[3][0][3][0][1]
        if src not in (None, x): return None
        src = x
    return src


class Bytes:
    """A word as four bytes of one threadgroup array: per byte, per thread, its byte address there (None: zero). The translator reads a word whole, or at a half's
    address as two 16-bit loads (a word shifted by the address's low bits and masked) joined byte by byte"""

    def __init__(self, th, defs, types, once, arrays, line_of):
        self.th, self.defs, self.types, self.once, self.arrays, self.line_of = th, defs, types, once, arrays, line_of
        self.memo, self.reads = {}, {}   # reads: array → lines that read it

    def name(self, n):
        if n not in self.memo:
            if n not in self.defs or not self.once(n): raise Refused(f'{n}: an operand of unknown origin')
            self.memo[n] = self.ev(parse(self.defs[n]), n)
        return self.memo[n]

    @staticmethod
    def const(e):
        if e[0] != 'num' or not re.fullmatch(r'(?:0x[0-9a-fA-F]+|\d+)u?', e[1]): raise Refused('a shift or mask that is not a constant')
        return int(e[1].rstrip('u'), 0)

    def signed(self, e):
        if e[0] == 'call' and e[2] is None and e[1] in ('int', 'uint'): return e[1] == 'int'
        if e[0] == 'call' and e[1] == 'as_type': return e[2] != 'uint'
        return not (e[0] == 'name' and self.types.get(e[1]) == 'uint')

    def ev(self, e, n):
        zero = (None,) * THREADS
        k = e[0]
        if k == 'name': return self.name(e[1])
        if k == 'num' and self.const(e) == 0: return (None, (zero,) * 4)
        if k == 'call' and len(e[3]) >= 1:
            fn, ta, args = e[1], e[2], e[3]
            if fn == 'as_type' and ta in ('int', 'uint', 'float') and len(args) == 1:
                x = args[0]
                if x[0] == 'index' and x[1][0] == 'name' and x[1][1] in self.arrays:
                    ix = self.th.ev(x[2])[1]
                    self.reads.setdefault(x[1][1], set()).add(self.line_of[n])
                    return (x[1][1], tuple(tuple(4 * i + b for i in ix) for b in range(4)))
                return self.ev(x, n)
            if fn in ('int', 'uint') and ta is None and len(args) == 1: return self.ev(args[0], n)
            if fn == 'extract_bits' and len(args) == 3:
                arr, by = self.ev(args[0], n)
                off, cnt = self.const(args[1]), self.const(args[2])
                if off % 8 or cnt % 8 or not 0 < cnt <= 32 - off: raise Refused(f'{n}: bits that are not whole bytes')
                return (arr, tuple(by[off // 8 + b] if b < cnt // 8 else zero for b in range(4)))
        if k == 'bin' and e[1] in ('<<', '>>'):
            arr, by = self.ev(e[2], n)
            s = self.th.ev(e[3])[1]
            if any(x % 8 or x > 24 for x in s): raise Refused(f'{n}: a shift that is not whole bytes')
            if e[1] == '>>' and self.signed(e[2]) and by[3] != zero: raise Refused(f'{n}: an arithmetic shift of a word\'s top byte')
            d = [x // 8 if e[1] == '>>' else -(x // 8) for x in s]
            return (arr, tuple(tuple(by[b + d[i]][i] if 0 <= b + d[i] < 4 else None for i in range(THREADS)) for b in range(4)))
        if k == 'bin' and e[1] == '&' and 'num' in (e[2][0], e[3][0]):
            x, m = (e[2], e[3]) if e[3][0] == 'num' else (e[3], e[2])
            arr, by = self.ev(x, n)
            m = self.const(m)
            if any((m >> 8 * b) & 0xff not in (0, 0xff) for b in range(4)): raise Refused(f'{n}: a mask that is not whole bytes')
            return (arr, tuple(by[b] if (m >> 8 * b) & 0xff else zero for b in range(4)))
        if k == 'bin' and e[1] == '|':
            (a1, b1), (a2, b2) = self.ev(e[2], n), self.ev(e[3], n)
            if a1 and a2 and a1 != a2: raise Refused(f'{n}: bytes of two arrays')
            if any(x is not None and y is not None for p, q in zip(b1, b2) for x, y in zip(p, q)): raise Refused(f'{n}: bytes joined over each other')
            return (a1 or a2, tuple(tuple(y if x is None else x for x, y in zip(p, q)) for p, q in zip(b1, b2)))
        raise Refused(f'{n}: an operand of unknown origin ({self.defs.get(n, "")[:60]})')

    def tile(self, n):
        """→ (array, halves a row, the tile's first half in each SIMD-group): lane (g, t) of group sg reads the halves b[sg] + row g + 2 t and the next one"""
        arr, by = self.name(n)
        h = []
        for i in range(THREADS):
            b = [by[x][i] for x in range(4)]
            if b[0] is None or b[0] % 2 or b != [b[0], b[0] + 1, b[0] + 2, b[0] + 3]: raise Refused(f'{n}: an operand that is not two halves of memory in a row')
            h.append(b[0] // 2)
        row, base = h[4] - h[0], tuple(h[32 * s] for s in range(GROUPS))
        if row < 8 or any(h[i] != base[i // 32] + row * (i % 32 >> 2) + 2 * (i % 4) for i in range(THREADS)): raise Refused(f'{n}: memory words that are not an 8x8 tile of the lanes')
        return arr, row, base


def analyse(msl, local):
    """None when the kernel calls no HMMA; raises Refused with the reason"""
    k = KERNEL.search(msl)
    if not k or 'dmsh_hmma16816_f16(' not in msl[k.end():]: return None
    open_at = k.end() - 2
    body_end = dmsh_rewrite.block_end(msl, open_at)
    lines = msl[k.end():body_end].split('\n')
    calls = [i for i, ln in enumerate(lines) if CALL.match(ln)]
    if not calls: return None
    if list(local or ()) != [THREADS, 1, 1]: raise Refused(f'local size {local}, not {THREADS}x1x1')
    if sum('dmsh_hmma16816_f16(' in ln for ln in lines) != len(calls): raise Refused('an HMMA call that is not a statement of its own')
    core0 = next((i for i, ln in enumerate(lines) if ln == BARRIER), None)
    if core0 is None or core0 > calls[0]: raise Refused('no threadgroup barrier before the first HMMA call')
    core1 = calls[-1]
    defs, types, writes, line_of = {}, {}, {}, {}
    for i, ln in enumerate(lines):
        for m in ASSIGN.finditer(ln): writes[m.group(1)] = writes.get(m.group(1), 0) + 1
        if i > core1: continue
        m = DECL.match(ln)
        if m and m.group(3) is not None:
            defs[m.group(2)] = m.group(3)
            types[m.group(2)] = m.group(1)
            line_of[m.group(2)] = i
        elif m: types[m.group(2)] = m.group(1)
    once = lambda n: writes.get(n, 0) <= 1   # noqa: E731  (a declaration with its value counts once)
    th = Threads(defs, types, writes)
    arrays = {m.group(2): int(m.group(1)) for ln in lines if (m := TG_DECL.match(ln))}
    by = Bytes(th, defs, types, once, arrays, line_of)
    T = Graph()
    Z = T(('Z',))
    res, outs = {}, {}
    parsed = []
    matches = [m for c in calls if (m := CALL.match(lines[c]))]
    for m in matches:
        args = dmsh_rewrite.split_params(m.group(2))
        if len(args) < len(ARGS) + 5 or args[len(ARGS) + 1:len(ARGS) + 4] != ['dm_acc', 'dm_am', 'dm_bm']: raise Refused('an HMMA call without hmma_msl\'s arguments')
        a = dict(zip(ARGS, args))
        if not re.fullmatch(r'-?\d+', args[len(ARGS) + 4]): raise Refused('an HMMA call whose B mode is not a literal')
        res[m.group(1)] = len(parsed)
        outs[a['d1']] = len(parsed)
        parsed.append((m.group(1), a, int(args[len(ARGS) + 4])))
    weight_buf, window = set(), set()
    words = {}

    def term(e, n, depth):
        if e == ('num', '0'): return Z
        if e[0] == 'name': return word(e[1], depth + 1)
        if (x := relu_source(defs, e)) is not None: return T(('R', word(x, depth + 1)))
        if e[0] == 'call' and e[1] == 'as_type' and e[2] in ('int', 'uint', 'float') and len(e[3]) == 1:
            x = e[3][0]
            if x[0] == 'member' and x[1][0] == 'name' and x[2] in 'xyzw' and x[1][1] in defs and (wl := WLOAD.match(defs[x[1][1]])):
                weight_buf.add(wl.group(2))
                comp = 'xyzw'.index(x[2])
                if comp >= int(wl.group(1)): raise Refused(f'{n}: a component past its load')
                ix = th.var(wl.group(3))[1]
                jw = set()
                for i in range(THREADS):
                    b = 4 * (ix[i] + comp)
                    j = b // MATRIX
                    r = b - MATRIX * j - 16 * (i % 32)
                    jw.add((j, r // 4) if 0 <= r < 16 and r % 4 == 0 else None)
                if len(jw) != 1 or None in jw: raise Refused(f'{n}: a weight word not in the PTX fragment order')
                return T(('W',) + jw.pop())
            if x[0] != 'index': return term(x, n, depth + 1)
        if e[0] == 'call' and e[1] in ('int', 'uint') and e[2] is None and len(e[3]) == 1 and e[3][0][0] == 'name' and types.get(e[3][0][1]) in ('int', 'uint') and e[3][0][1] not in by.memo:
            try: return word(e[3][0][1], depth + 1)
            except Refused: pass   # a cast inside a word joined from bytes
        arr, row, base = by.tile(n)
        window.add(arr)
        return T(('S', row) + base)

    def word(n, depth=0):
        if n in words: return words[n]
        if depth > 64: raise Refused('a copy chain too long')
        if not once(n): raise Refused(f'{n} is written more than once')
        if n in res or n in outs:
            j = res.get(n, outs.get(n))
            h = D_of.get(j)
            if h is None: raise Refused(f'{n}: an HMMA result read before its call')
            words[n] = h[0 if n in res else 1]
            return words[n]
        if n not in defs: raise Refused(f'{n}: an operand with no definition')
        t = term(parse(defs[n]), n, depth)
        words[n] = t
        return t

    D_of, acc, bm, prev_a = {}, {}, {}, None
    for j, (r, a, mode) in enumerate(parsed):   # as dmsh_rewrite.HMMA_BODY computes it
        f = set(th.var(a['fl'])[1]) if a['fl'] in defs else None
        if not f or len(f) != 1: raise Refused(f'call {j}: flags that are not one constant')
        f = f.pop()
        if th.var(a['lane'])[1] != tuple(x % 32 for x in range(THREADS)): raise Refused(f'call {j}: a lane argument that is not the lane')
        if f & 16: raise Refused(f'call {j}: A read from shared memory (FlagADirect)')
        kk = (f >> 8) * 2
        A = prev_a if f & 1 else tuple(word(a[x]) for x in ('a0', 'a1', 'a2', 'a3'))
        if A is None: raise Refused(f'call {j}: A reused before any was loaded')
        btake, bfill = mode >= 0 and mode & 1, mode >= 0 and not mode & 1
        B = bm.get(mode >> 1) if btake else tuple(word(a[x]) for x in ('b0', 'b1'))
        if B is None: raise Refused(f'call {j}: a cached B taken before it was filled')
        if bfill: bm[mode >> 1] = B
        C = (Z, Z) if f & 8 else acc.get(kk) if f & 2 else (word(a['acc0']), word(a['acc1']))
        if C is None: raise Refused(f'call {j}: an accumulator slot read before it was written')
        h = T(('H',) + A + B + C)
        prev_a = A
        if f & 4:
            acc[kk] = (T(('D', h, 0)), T(('D', h, 1)))
            D_of[j] = (Z, Z)
        else: D_of[j] = (T(('D', h, 0)), T(('D', h, 1)))
    call_at = set(calls)
    scratch = {dmsh_rewrite.split_params(m.group(2))[len(ARGS)] for m in matches}
    if len(scratch) != 1 or (name := scratch.pop()) not in arrays: raise Refused('the calls\' scratch is not one array of the kernel')
    body = '\n'.join(lines)
    if len(re.findall(r'\b%s\b' % re.escape(name), body)) != len(calls) + 1: raise Refused('the calls\' scratch is used outside them')
    scratch = (arrays[name], name)
    mats = [ln.strip() for ln in lines[:core0] if re.fullmatch(r'    simdgroup_half8x8 dm_acc\[16\], dm_am\[4\], dm_bm\[\d+\];', ln)]
    if len(mats) != 1: raise Refused('no matrices of hmma_msl in the kernel')
    # What stays of the core after the network, in its order: every statement but the calls, and of the declarations that depend on a call's result those that
    # something kept reads. A call's result that is read is a tap
    results = set(res) | set(outs)
    uses, tainted, roots = {}, set(results), set()
    for i in range(core0 + 1, core1 + 1):
        ln = lines[i]
        if i in call_at: continue
        m = DECL.match(ln)
        if m and m.group(2) in results:
            if m.group(3) is not None: raise Refused(f'{m.group(2)}: a call\'s result with a value of its own')
            continue
        if m and m.group(3) is not None:
            used = set(NAME.findall(m.group(3)))
            if used & tainted:
                if re.search(r'\b(?:atomic_\w+|write|dmsh_\w+|simdgroup_\w+|threadgroup_barrier)\s*\(', m.group(3)): raise Refused('a call with effects on the network\'s values: ' + ln.strip()[:80])
                tainted.add(m.group(2))
            uses[m.group(2)] = (i, used)
            continue
        roots |= set(NAME.findall(ln))
    declared = {m.group(2) for i in range(core0 + 1, core1 + 1) if (m := DECL.match(lines[i]))}
    if results - declared: raise Refused(f'{sorted(results - declared)[0]}: a call\'s result declared outside the core')
    roots |= set(NAME.findall('\n'.join(lines[core1 + 1:])))
    live, stack = set(), sorted(roots)
    while stack:
        n = stack.pop()
        if n in live: continue
        live.add(n)
        if n in uses: stack += uses[n][1]
    taps = [(n, word(n)) for n in sorted(live & results, key=lambda n: (res.get(n, outs.get(n)), n in outs))]   # term Z: a call that keeps its D in an accumulator slot
    if not taps: raise Refused('nothing after the calls reads them')
    if len(weight_buf) > 1: raise Refused(f'weights from {len(weight_buf)} buffers')
    if len(window) > 1: raise Refused(f'the window in {len(window)} arrays')
    arr = window.pop() if window else None
    # The tiles are loaded where the network starts: no store into the window between the barrier there and the calls' last read of it
    reads = by.reads.get(arr, set())
    if arr and min(reads) < core0: raise Refused('the window is read before the barrier that follows its fill')
    for i in range(core0, max(reads, default=core0) + 1):
        if i not in call_at and arr and re.search(r'\b%s\b' % re.escape(arr), lines[i]) and i not in reads: raise Refused('the window is used between the calls\' reads of it: ' + lines[i].strip()[:80])
    dropped = {i for n, (i, _) in uses.items() if n in tainted and n not in live}
    return {'lines': lines, 'start': k.end(), 'end': body_end, 'core0': core0, 'core1': core1, 'calls': call_at, 'results': results, 'dropped': dropped, 'taps': taps, 'types': types, 'window': arr, 'weights': weight_buf.pop() if weight_buf else None, 'params': k.group(1),
            'sig': (k.start(), k.end(1)), 'graph': T, 'scratch': scratch, 'matrices': mats[0], 'arrays': arrays}


def plan(T, taps):
    """The network as tile operations in an order that keeps few tiles alive. A tile is a word term; (tile, 0) is it as the lanes hold it, (tile, 1) its transpose.
    → (ops, where): ops ('mma', (tile, o), C, L0, L1, R0, R1) for rnd(rnd(L0 . R0 + C) + L1 . R1) and ('relu', (tile, o), x); where[tile] the (tile, o) a tap reads.
    A D word i of a call is rnd(rnd(a_i . b0^T + c_i) + a_(2+i) . b1^T); its transpose rnd(rnd(b0 . a_i^T + c_i^T) + b1 . a_(2+i)^T), the same products added in the same order"""
    terms = T.terms

    def deps(node):
        t, o = node
        x = terms[t]
        if x[0] == 'R': return [(x[1], o)]
        if x[0] != 'D': return []
        h, i = terms[x[1]], x[2]
        c, l, r = h[7 + i], (h[1 + i], h[3 + i]), (h[5], h[6])
        return [(c, o), (l[0], 0), (l[1], 0), (r[0], 1), (r[1], 1)] if not o else [(c, 1), (r[0], 0), (r[1], 0), (l[0], 1), (l[1], 1)]

    tiles, stack = set(), [t for t in taps]
    while stack:
        t = stack.pop()
        if t in tiles: continue
        tiles.add(t)
        stack += [d for d, _ in deps((t, 0))]
    used = {d for t in tiles for d, _ in deps((t, 0))}
    want, stack = set(), [(t, 0) for t in taps if t not in used]
    while stack:
        n = stack.pop()
        if n in want: continue
        want.add(n)
        stack += deps(n)
    consumers = {}
    for n in want:
        for d in deps(n): consumers.setdefault(d, []).append(n)
    for v in consumers.values(): v.sort()
    leaf = lambda n: terms[n[0]][0] not in ('D', 'R')   # noqa: E731
    ops, done = [], set()
    where = {t: (t, 0) if (t, 0) in want else (t, 1) for t in set(taps)}
    stack = [where[t] for t in sorted(where)]
    # Depth first from the last word read. Once a tile is made, a tile its operands feed goes next if it can be made and is the last to read one of its own
    # operands, which ends there: few tiles live at once (8 for the game's networks, where each patch then runs block by block and group by group)
    while stack:
        n = stack[-1]
        if n in done or leaf(n):
            stack.pop()
            continue
        ds = deps(n)
        todo = [d for d in ds if d not in done and not leaf(d)]
        if todo:
            stack += reversed(todo)
            continue
        stack.pop()
        done.add(n)
        ops.append((('relu', n) + tuple(ds)) if terms[n[0]][0] == 'R' else (('mma', n) + tuple(ds)))
        ready = {c for d in ds if not leaf(d) for c in consumers[d] if c not in done and all(x in done or leaf(x) for x in deps(c))}
        stack += sorted((c for c in ready if any(not leaf(x) and all(o in done or o == c for o in consumers[x]) for x in deps(c))), reverse=True)
    return ops, where


HELPERS = """
// A kernel's HMMA.16816 network on simdgroup matrices (dm/gfx/tools/dmsh_ndsr.py). rnd(rnd(a0 . b0 + c) + a1 . b1) as dmsh_hmma16816_f16 computes a D tile: each 8 products
// added in f32 and rounded once to f16 (RNE)
static inline __attribute__((always_inline)) simdgroup_half8x8 dm_ndsr_round(simdgroup_float8x8 f) { simdgroup_half8x8 h; h.thread_elements()[0] = half(f.thread_elements()[0]); h.thread_elements()[1] = half(f.thread_elements()[1]); return h; }
static inline __attribute__((always_inline)) simdgroup_half8x8 dm_ndsr_mma(simdgroup_half8x8 c, simdgroup_half8x8 a0, simdgroup_half8x8 a1, simdgroup_half8x8 b0, simdgroup_half8x8 b1) {
    simdgroup_float8x8 f; simdgroup_multiply_accumulate(f, a0, b0, c); const simdgroup_half8x8 r = dm_ndsr_round(f); simdgroup_multiply_accumulate(f, a1, b1, r); return dm_ndsr_round(f); }
// the translated ReLU of a half: +-0 -> +0, else precise::max(v, 0)
static inline __attribute__((always_inline)) half dm_ndsr_relu1(half h) { const float v = float(h); return half((as_type<int>(v) << 1) == 0 ? 0.0 : precise::max(v, 0.0)); }
static inline __attribute__((always_inline)) simdgroup_half8x8 dm_ndsr_relu(simdgroup_half8x8 a) { simdgroup_half8x8 r; r.thread_elements()[0] = dm_ndsr_relu1(a.thread_elements()[0]); r.thread_elements()[1] = dm_ndsr_relu1(a.thread_elements()[1]); return r; }
static inline __attribute__((always_inline)) simdgroup_half8x8 dm_ndsr_ld(threadgroup half *p, ulong row, ulong2 at, bool transposed) { simdgroup_half8x8 m; simdgroup_load(m, p, row, at, transposed); return m; }
// A lane's word of a tile: the lane that holds row r, columns c and c + 1 (c even) is (r >> 2) << 4 | (c >> 2) << 3 | (r & 3) << 1 | (c >> 1 & 1). Lane (g, t)'s word is
// row g, columns 2t and 2t + 1; of a transposed tile, column g of rows 2t and 2t + 1
static inline __attribute__((always_inline)) uint dm_ndsr_pk(simdgroup_half8x8 m) { return as_type<uint>(half2(m.thread_elements()[0], m.thread_elements()[1])); }
static inline __attribute__((always_inline)) uint dm_ndsr_w0(simdgroup_half8x8 m, uint g, uint t) { return simd_shuffle(dm_ndsr_pk(m), ushort((g >> 2) << 4 | (t >> 1) << 3 | (g & 3u) << 1 | (t & 1u))); }
static inline __attribute__((always_inline)) uint dm_ndsr_w1(simdgroup_half8x8 m, uint g, uint t) {
    const uint lo = simd_shuffle(dm_ndsr_pk(m), ushort((t >> 1) << 4 | (g >> 2) << 3 | (t & 1u) << 2 | (g >> 1 & 1u)));
    const uint hi = simd_shuffle(dm_ndsr_pk(m), ushort((t >> 1) << 4 | (g >> 2) << 3 | (t & 1u) << 2 | 2u | (g >> 1 & 1u)));
    const uint s = 16u * (g & 1u);
    return (lo >> s & 0xffffu) | (hi >> s & 0xffffu) << 16; }
"""
PARAM = re.compile(r'\buint3 (\w+) \[\[thread_position_in_threadgroup\]\]|\buint (\w+) \[\[thread_index_in_simdgroup\]\]')


def core(a, lid, lane, ops, where):
    """The network's MSL: the weight matrices staged once a threadgroup as the lanes' tiles (word w of matrix j: rows 8 (w & 1), columns 8 (w >> 1)), then the plan's
    tiles in straight-line code (one body looped over the patches takes fewer registers, 1,024 threads a threadgroup for 384, and is no faster on an M2 Pro)"""
    terms, taps = a['graph'].terms, a['taps']
    mats = sorted({terms[n[0]][1] for op in ops for n in op[2:] if terms[n[0]][0] == 'W'})
    slot = {j: s for s, j in enumerate(mats)}
    tg = 4 * sum(n for name, n in a['arrays'].items() if name != a['scratch'][1]) + MATRIX * len(mats)
    if tg > TG_MAX: raise Refused(f'{tg} bytes of threadgroup memory with the weights staged')
    tap_of = {n: t for t, n in where.items() if terms[t][0] != 'Z'}
    index = {t: i for i, t in enumerate(sorted(tap_of.values()))}
    var = {op[1]: f'm{i}' for i, op in enumerate(ops)}

    def operand(n):
        if n in var: return var[n]
        x, tr = terms[n[0]], 'true' if n[1] else 'false'
        if x[0] == 'Z': return 'z'
        if x[0] == 'W': return f'dm_ndsr_ld(dm_ndsr_w[{slot[x[1]]}], 16, ulong2({8 * (x[2] >> 1)}, {8 * (x[2] & 1)}), {tr})'
        b, q = x[2], x[3] - x[2]
        at = f'{b}u + {q}u * sg' if q >= 0 and all(x[2 + i] == b + q * i for i in range(GROUPS)) else f'dm_ndsr_sb{n[0]}[sg]'
        return f'dm_ndsr_ld(win + {at}, {x[1]}, ulong2(0, 0), {tr})'

    head = f'        const uint L = {lane}, g = L >> 2, t = L & 3, sg = {lid}.x >> 5;'
    out = ['    // ---- the HMMA calls\' network on simdgroup matrices (dmsh_ndsr.py): the same products, added and rounded in the same order ----',
           f'    uint dm_ndsr_fin[{len(index)}];']
    if mats:
        dense = mats == list(range(len(mats)))
        out += [f'    threadgroup half dm_ndsr_w[{len(mats)}][256];', '    {', head]
        if not dense: out.append(f'        const uint mj[{len(mats)}] = {{{", ".join(str(j) + "u" for j in mats)}}};')
        out += [f'        for (uint s = sg; s < {len(mats)}u; s += {GROUPS}u)   // constant bounds: nothing to contain (compute_loops)',
                '        {',
                '            const packed_uint4 w = *(const device packed_uint4*)&%s._m0[(%s * %du + L * 16u) >> 2];' % (a['weights'], 's' if dense else 'mj[s]', MATRIX),
                '            const uint ws[4] = {w.x, w.y, w.z, w.w};',
                '            for (uint q = 0; q < 4; q++) for (uint e = 0; e < 2; e++)',
                '                dm_ndsr_w[s][(g + 8u * (q & 1u)) * 16u + 2u * t + 8u * (q >> 1) + e] = as_type<half>(ushort(ws[q] >> (16u * e)));',
                '        }',
                '    }',
                BARRIER]
    out += ['    {', head, '        const simdgroup_half8x8 z = make_filled_simdgroup_matrix<half, 8, 8>(0.0h);']
    if a['window']: out.append(f'        threadgroup half *win = (threadgroup half *)&{a["window"]}[0];')
    for t in sorted({n[0] for op in ops for n in op[2:] if terms[n[0]][0] == 'S'}):
        if 'dm_ndsr_sb' in operand((t, 0)): out.append(f'        const uint dm_ndsr_sb{t}[{GROUPS}] = {{{", ".join(str(v) + "u" for v in terms[t][2:])}}};')
    for op in ops:
        out.append(f'        const simdgroup_half8x8 {var[op[1]]} = dm_ndsr_{op[0]}({", ".join(operand(n) for n in op[2:])});')
        if op[1] in tap_of: out.append(f'        dm_ndsr_fin[{index[tap_of[op[1]]]}] = dm_ndsr_w{op[1][1]}({var[op[1]]}, g, t);')
    out.append('    }')
    for n, t in taps:
        ty = a['types'][n]
        out.append(f'    {ty} {n} = 0;' if terms[t][0] == 'Z' else f'    {ty} {n} = as_type<{ty}>(dm_ndsr_fin[{index[t]}]);')
    return out, len(index)


def rewrite(msl, a):
    """→ (msl, the words a thread takes from the network, its tiles)"""
    names = {'lid' if m.group(1) else 'lane': m.group(1) or m.group(2) for m in PARAM.finditer(a['params'])}
    if len(names) != 2: raise Refused('the kernel lacks its local id or lane parameter')
    if 'dm_ndsr' in msl: raise Refused('rewritten already')
    ops, where = plan(a['graph'], [t for _, t in a['taps']])
    net, words = core(a, names['lid'], names['lane'], ops, where)
    if not words: raise Refused('the calls\' results that are read are all zero')
    lines, core0, core1 = a['lines'], a['core0'], a['core1']
    gone = {'    ' + a['matrices'], '    threadgroup spvUnsafeArray<uint, %d> %s;' % a['scratch']}
    out = [ln for ln in lines[:core0 + 1] if ln not in gone] + net
    for i in range(core0 + 1, core1 + 1):
        m = DECL.match(lines[i])
        if not (i in a['calls'] or (m and m.group(2) in a['results']) or i in a['dropped']): out.append(lines[i])
    out += lines[core1 + 1:]
    k0 = a['sig'][0]
    return msl[:k0] + '\n' + HELPERS.strip('\n') + '\n' + msl[k0:a['start']] + '\n'.join(out) + msl[a['end']:], words, len(ops)


def network(msl, local, spill=0):
    """-> (msl, info): None without HMMA calls, {'refused': reason}, or {'network': {calls, tiles, words}} when the calls are rewritten"""
    try:
        a = analyse(msl, local)
        if a is None: return msl, None
        if spill: raise Refused('threadgroup memory in a device buffer (tg_spill)')
        out, words, tiles = rewrite(msl, a)
        return out, {'network': {'calls': len(a['calls']), 'tiles': tiles, 'words': words}}
    except Refused as e:
        return msl, {'refused': str(e)}
