"""Vertex outputs and pixel inputs declared as wide as their pair component writes (docs/reference/shaders.md, Varyings as wide as their vertex shaders write).
Metal links a vertex and a pixel function only when each varying has the same type in both, so a width belongs to a location of a whole component of the
pair tables: every vertex and pixel shader reachable from one another through pairs."""
import collections, re
import dmsh_meshstage

_DECL = re.compile(r'    (\w+) (\w+) \[\[user\(locn(\d+)\)([^\]]*)\]\];')
_TYPE = {1: 'float', 2: 'float2', 3: 'float3'}
_FILL = {1: 'float4(in.{}, 0.0, 0.0, 1.0)', 2: 'float4(in.{}, 0.0, 1.0)', 3: 'float4(in.{}, 1.0)'}


def widths(members):
    """members: (stage, SPH) of every shader of a component → {location: width} of the locations narrower than four components, or None when a member is
    neither a vertex nor a pixel shader (a mesh shader's outputs have their own widths, dmsh_meshstage._width). A component past the width is one no vertex
    shader of the component writes: every pixel shader of it reads there the (0, 0, 0, 1) a vertex output starts as, however it reads its inputs."""
    written = collections.Counter()
    for stage, sph in members:
        if stage == 'vs':
            for n, c in dmsh_meshstage.sph_outputs(sph):
                if isinstance(n, int): written[n] |= 1 << c
        elif stage != 'ps': return None
    return {n: w for n, m in written.items() if (w := max(m.bit_length(), 1)) < 4}


def _struct(msl, name):
    i = msl.find(f'struct {name}\n{{\n')
    j = msl.find('\n};', i)
    return (i, j) if i >= 0 and j >= 0 else None


def _retype(msl, at, width_of):
    """→ (the source with the struct's members retyped or dropped, {member: width})"""
    i, j = at
    lines, names = [], {}
    for ln in msl[i:j].split('\n'):
        m = _DECL.fullmatch(ln)
        n = width_of(int(m.group(3))) if m else 4
        if n < 4:
            assert m is not None
            if m.group(1) != 'float4': raise ValueError(f'the varying at location {m.group(3)} is a {m.group(1)}, not a float4')
            names[m.group(2)] = n
            if not n: continue
            ln = f'    {_TYPE[n]} {m.group(2)} [[user(locn{m.group(3)}){m.group(4)}]];'
        lines.append(ln)
    return msl[:i] + '\n'.join(lines), names


def pixel(msl, w):
    """Inputs at their component's widths; each read sees the four components as before, those past the width as the constants (0, 0, 0, 1)"""
    at = _struct(msl, 'main0_in')
    if not at or not w: return msl
    head, names = _retype(msl, at, lambda l: w.get(l, 4))
    if not names: return msl
    rest, alt = msl[at[1]:], '|'.join(map(re.escape, names))
    if re.search(rf'(?<!\bin)\.(?:{alt})\b', rest): raise ValueError('a narrowed input is read through another name than in')
    return head + re.sub(rf'\bin\.({alt})\b', lambda m: _FILL[names[m.group(1)]].format(m.group(1)), rest)


def vertex(msl, w, used):
    """Outputs at their component's widths, and none at a location no paired pixel shader declares (used: the locations they do). The entry points compute the
    four components in locals as before and copy the declared ones out at each return; msl: the vertex entry points last, each with a main0_out named out."""
    at = _struct(msl, 'main0_out')
    e = msl.find('\nvertex ')
    if not at or e < at[1]: raise ValueError('no main0_out struct before the vertex entry points')
    head, names = _retype(msl, at, lambda l: w.get(l, 4) if l in used else 0)
    if not names: return msl
    alt = '|'.join(map(re.escape, names))
    if re.search(rf'\.(?:{alt})\b', msl[at[1]:e]): raise ValueError('a narrowed output is used outside the entry points')
    body = msl[e:]
    if re.search(rf'(?<!\bout)\.(?:{alt})\b', body): raise ValueError('a narrowed output is written through another name than out')
    body = re.sub(rf'\bout\.({alt})\b', r'dm_o_\1', body)
    # Widths come from the SPHs, so a write the SPH does not name would be lost: every assignment is the initial value or a swizzle inside the width, and
    # no output goes whole into a call, which could take it by reference.
    for m in re.finditer(rf'\bdm_o_({alt})(\.[xyzw]+|\[[^\]]*\])?\s*((?:[-+*/%&|^]|<<|>>)?=)(?!=)( float4\(0\.0, 0\.0, 0\.0, 1\.0\);)?', body):
        n, sel, op, init = m.groups()
        k = names[n]
        if k and not (op == '=' and (init if not sel else sel[0] == '.' and all('xyzw'.index(c) < k for c in sel[1:]))):
            raise ValueError(f'output {n} is written past the {k} components its component\'s vertex shaders name')
    if m := re.search(rf'[(,]\s*dm_o_({"|".join(re.escape(n) for n, k in names.items() if k) or "(?!)"})\s*[,)]', body):
        raise ValueError(f'output {m.group(1)} is passed whole to a call')
    body = body.replace('main0_out out = {};', 'main0_out out = {};' + ''.join(f'\n    float4 dm_o_{n} = float4(0.0, 0.0, 0.0, 1.0);' for n in names))
    back = ' '.join(f'out.{n} = dm_o_{n}.{"xyz"[:k]};' for n, k in names.items() if k)
    return head + msl[at[1]:e] + (body.replace('return out;', '{ ' + back + ' return out; }') if back else body)
