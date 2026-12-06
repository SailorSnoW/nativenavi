#!/usr/bin/env python3
# A repeatable benchmark of the game in the Mac host along a route of dm/games/<id>/bench.tsv (docs/development.md#a-benchmark-on-the-mac).
# Usage: python3 scripts/bench.py <id>_build folder [--route NAME] [--save DIR] [--variant 'label:KEY=VALUE,…'] [--runs N] [--fps N] [--env KEY=VALUE] [--headless] [--out DIR]
#   Exit code 0 when every run gave frames and its host stayed up until the run ended, 1 otherwise, 130 when interrupted, 143 on SIGTERM (either way the host is stopped and --lock released first).
#   Compare variants of one invocation, not invocations: load on the Mac moves the numbers.
import argparse, contextlib, datetime, fcntl, json, math, os, re, shutil, signal, statistics, subprocess, sys, threading, time
from typing import Any, NoReturn
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / 'dm/tools'))
import romfs as rfs

HOST_GRACE = 5.0   # seconds between the host's SIGTERM and its SIGKILL
EXIT_TAIL = 2.0    # seconds the host runs after a timed window, for the screenshot after it


class Stopped(BaseException):   # main's SIGTERM: not an Exception, so it unwinds through run_one's finally
    pass


_defer_depth = 0
_pending_stop: int | None = None


def _on_signal(sig, frame):
    global _pending_stop
    if _defer_depth > 0:
        if _pending_stop is None or sig == signal.SIGTERM: _pending_stop = sig
        return
    _pending_stop = None
    raise Stopped() if sig == signal.SIGTERM else KeyboardInterrupt()


@contextlib.contextmanager
def _defer_stops():
    """Holds SIGTERM and SIGINT until the Popen or the lock file is bound. A flag, not pthread_sigmask: the host inherits an unblocked mask and SIG_DFL across execve"""
    global _defer_depth, _pending_stop
    _defer_depth += 1
    try:
        yield
    finally:
        _defer_depth -= 1
        if _defer_depth == 0 and _pending_stop is not None:
            sig, _pending_stop = _pending_stop, None
            raise Stopped() if sig == signal.SIGTERM else KeyboardInterrupt()


def fail(msg) -> NoReturn:
    print(f'error: {msg}', file=sys.stderr); sys.exit(1)


def newest(paths):
    vs = sorted((p for p in paths if re.fullmatch(r'v\d+', p.name.removeprefix('patched_'))), key=lambda p: int(p.name.removeprefix('patched_')[1:]))
    return vs[-1] if vs else None


def routes(gid):
    f = REPO / 'dm/games' / gid / 'bench.tsv'
    if not f.is_file(): return {}
    out = {}
    for ln in f.read_text().splitlines():
        if not ln.strip() or ln.startswith('#'): continue
        c = ln.split('\t')
        if len(c) < 4: fail(f'{f}: a route line needs name, keys, window start and window length: {ln!r}')
        by_frame = c[2].startswith('f')
        if by_frame != c[3].startswith('f'): fail(f'{f}: the window\'s start and length are both seconds or both frames (f<n>): {ln!r}')
        keys = c[1]
        if keys.startswith('@'):
            kf = f.parent / keys[1:]
            if not kf.is_file(): fail(f'{f}: route {c[0]!r}: no keys file {kf}')
            keys = '@' + str(kf)
        env = dict(kv.split('=', 1) for kv in c[5].split()) if len(c) > 5 and c[5].strip() else {}
        out[c[0]] = {'keys': keys, 'from': float(c[2].lstrip('f')), 'secs': float(c[3].lstrip('f')), 'about': c[4] if len(c) > 4 else '', 'frames': by_frame, 'env': env}
    return out


def pct(xs, p):   # nearest-rank percentile
    if not xs: return None
    s = sorted(xs); return s[min(len(s) - 1, max(0, math.ceil(p / 100 * len(s)) - 1))]


def window_rows(tsv, t0, t1, by_frame=False):
    """with by_frame, t0 and t1 are frame numbers"""
    rows = {}
    with open(tsv, errors='replace') as fh:
        for ln in fh:
            c = ln.rstrip('\n').split('\t')
            if len(c) != 3 or not c[1].startswith('@'): continue
            try: rows.setdefault(int(c[0]), {})[c[1]] = float(c[2])
            except ValueError: continue
    return [r for f, r in sorted(rows.items()) if '@t_s' in r and t0 <= (f if by_frame else r['@t_s']) < t1]


def frames(tsv, t0, t1, by_frame=False):
    sel = window_rows(tsv, t0, t1, by_frame)
    ft = [r['@frame_ms'] for r in sel if r.get('@frame_ms', 0) > 0]
    shown = [r['@presented_ms'] for r in sel if r.get('@presented_ms', 0) > 0]
    gpu = [r['@gpu_ms'] for r in sel if r.get('@gpu_ms', -1) >= 0]
    dropped = sum(1 for r in sel if r.get('@presented_ms') == -1)
    return ft, shown, gpu, dropped, len(sel)


def summary(ft, shown, gpu, dropped, n, secs, budget):
    d = {'frames': n, 'fps': round(n / secs, 1) if secs else None, 'dropped': dropped}
    for name, xs in (('frame', ft), ('shown', shown), ('gpu', gpu)):
        for p in (50, 95, 99):
            v = pct(xs, p)
            d[f'{name}_p{p}'] = None if v is None else round(v, 2)
        d[f'{name}_max'] = round(max(xs), 2) if xs else None
    d['over_budget'] = sum(1 for x in ft if x > budget * 1.5)   # the spikes the Metal HUD shows
    return d


def means(sel):
    """Steadier than the percentiles for a change of a few percent; span: the GPU's first start to last end, which overlapping command buffers do not inflate"""
    def mean(k, ok=lambda x: x >= 0):
        xs = [r[k] for r in sel if k in r and ok(r[k])]
        return round(statistics.fmean(xs), 2) if xs else None
    span = [r['@gpu_end_ms'] - r['@gpu_beg_ms'] for r in sel if r.get('@gpu_end_ms', 0) > r.get('@gpu_beg_ms', 0) > 0]
    sp = pct(span, 50)
    return {'frame_mean': mean('@frame_ms', lambda x: x > 0), 'gpu_mean': mean('@gpu_ms'), 'span_p50': round(sp, 2) if sp is not None else None,
            'sub_cpu_mean': mean('@sub_cpu_ms'), 'passes': mean('@passes'), 'draws': mean('@draws')}


def submit_metrics(sel):
    """The submission's medians a frame and a draw (@draws, @sub_cpu_ms, @sub_instr): a change of a few percent of the replay's cost shows per draw when draw counts differ"""
    draws = [r['@draws'] for r in sel if r.get('@draws', 0) > 0]
    sub_cpu = [r['@sub_cpu_ms'] for r in sel if r.get('@sub_cpu_ms', -1) >= 0]
    sub_minstr = [r['@sub_instr'] / 1e6 for r in sel if r.get('@sub_instr', 0) > 0]
    us_draw = [r['@sub_cpu_ms'] * 1000.0 / r['@draws'] for r in sel if r.get('@draws', 0) > 0 and r.get('@sub_cpu_ms', -1) >= 0]
    kinstr_draw = [r['@sub_instr'] / r['@draws'] / 1e3 for r in sel if r.get('@draws', 0) > 0 and r.get('@sub_instr', 0) > 0]
    out = {}
    for k, xs, digits in (('draws_p50', draws, 0), ('sub_cpu_p50', sub_cpu, 2), ('sub_us_draw', us_draw, 2), ('sub_minstr_p50', sub_minstr, 2), ('sub_kinstr_draw', kinstr_draw, 2)):
        v = pct(xs, 50)
        if v is not None: out[k] = int(round(v)) if digits == 0 else round(v, digits)
    return out


def last_frame(tsv):
    try:
        with open(tsv, 'rb') as fh:
            fh.seek(0, 2); fh.seek(max(0, fh.tell() - 4096)); lines = fh.read().decode(errors='replace').splitlines()
    except OSError: return -1
    for ln in reversed(lines[1:] or lines):
        c = ln.split('\t')
        if len(c) == 3 and c[0].isdigit(): return int(c[0])
    return -1


def _clean_run_dir(out):
    """The files a run writes, from an earlier run in a reused --out: its frames, log and shots would be read as this run's"""
    for name in ('frames.tsv', 'log.txt', 'ctl'):
        (out / name).unlink(missing_ok=True)
    for p in out.iterdir():
        # shot_f<N>.png too: a frame-keyed run stops once its last one exists
        if re.fullmatch(r'shot_(\d+s|f\d+)\.png', p.name) and (p.is_file() or p.is_symlink()):
            p.unlink(missing_ok=True)
    shutil.rmtree(out / 'save', ignore_errors=True)
    shutil.rmtree(out / 'temp', ignore_errors=True)


def _write_atomic(path, text):
    tmp = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    try:
        tmp.write_text(text)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


@contextlib.contextmanager
def hold_out_lock(out):
    """An exclusive flock on <out>/.bench.lock, not waited for: two invocations with one --out would write over each other's runs"""
    out.mkdir(parents=True, exist_ok=True)
    fh = open(out / '.bench.lock', 'a+')
    locked = False
    try:
        try: fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB); locked = True
        except BlockingIOError: fail(f'another bench.py process is already writing to {out}')
        fh.seek(0); fh.truncate(); fh.write(f'{os.getpid()}\n'); fh.flush()
        yield
    finally:
        if locked:
            try: fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError: pass
        fh.close()


def run_one(a, gid, build, var, route, out, lock):
    build, out = build.resolve(), out.expanduser().resolve()
    var = {k: str(Path(v).expanduser().resolve()) if k in ('host', 'patched', 'msl', 'shmap') else v for k, v in var.items()}
    env = dict(os.environ)
    host = Path(var.get('host') or build / 'tools/dmhost')
    patched = Path(var.get('patched') or newest(build.glob('patched_v*')) or fail(f'no rewritten modules (patched_v*) in {build}'))
    ver = patched.name.removeprefix('patched_')
    romfs = rfs.source(build / 'extract' / ver)
    if not romfs.is_dir(): romfs = rfs.source(newest(build.glob('extract/v*')))
    prof = build / 'profile' / gid if (build / 'profile' / gid / 'game.tsv').is_file() else REPO / 'dm/games' / gid
    out.mkdir(parents=True, exist_ok=True); save, temp = out / 'save', out / 'temp'
    _clean_run_dir(out)
    shutil.copytree(a.save, save); temp.mkdir(exist_ok=True)
    env.update(DM_ROOT=str(build), DM_ROMFS=str(romfs), DM_SAVE=str(save), DM_TEMP=str(temp), DM_MSL_DIR=str(var.get('msl') or build / 'shader/cache'),
               DM_FONT_DIR=str(build / 'font'), DM_NVN_SHMAP=str(var.get('shmap') or prof / 'shader_map.tsv'), DM_AUDIO='0', DM_DISCORD='0', DM_KEYS=route['keys'],
               DM_NVN_TSV=str(out / 'frames.tsv'), DM_NVN_TSV_CALLS='0', DM_CTL=str(out / 'ctl'), DM_METAL_HUD='0' if a.no_hud else '1')
    headless = getattr(a, 'headless', False)
    if headless: env.pop('DM_WINDOW', None); env['DM_METAL_HUD'] = '0'
    else: env['DM_WINDOW'] = '1'
    env.update(route.get('env') or {})   # --env and the variants override the route's own switches
    if (build / 'pso/mac').is_dir(): env.setdefault('DM_PSO_BUNDLE', str(build / 'pso/mac'))   # as the Mac app's launcher sets it; without it every base is rebuilt before the first frame
    if (build / 'aoc').is_dir(): env['DM_AOC_DIR'] = str(build / 'aoc')
    archive = var.get('pso') or a.pso_archive
    if archive: env['DM_PSO_ARCHIVE'] = archive if archive == 'off' else str(Path(archive).expanduser().resolve())
    if a.fps: env['DM_FPS_TARGET'] = str(a.fps)
    if a.fps and a.fps > 60: env.update(DM_PRESENT_HZ=str(a.fps), DM_PRESENT_LINK='2')   # at 60 or 30 the host matches the display link to the cap itself
    for kv in a.env: k, _, v = kv.partition('='); env[k] = v
    for k, v in var.items():
        if k not in ('host', 'msl', 'shmap', 'patched', 'pso'): env[k] = v
    (out / 'ctl').write_text('')
    by_frame = route.get('frames', False)
    end = route['from'] + route['secs'] + EXIT_TAIL
    # a capture can stall a frame: the default shot is after the window
    shots = sorted(a.shots) if a.shots else [route['from'] + route['secs'] + (20 if by_frame else 0.5)]
    if by_frame:
        env['DM_NVN_SHOT'] = ','.join(str(int(f)) for f in shots) + f':{out}/shot_f%d.png'
        last_shot, end_frame, shots = int(shots[-1]), int(max(shots[-1], route['from'] + route['secs'])), []
        end = getattr(a, 'timeout', None) or 600
    p = None
    host_exit: int | None = None
    with hold_lock(lock):
        try:
            with open(out / 'log.txt', 'w') as log, _defer_stops():
                p = subprocess.Popen([str(host), str(patched)], cwd=out, env=env, stdout=log, stderr=subprocess.STDOUT)
            t0 = time.monotonic()
            while time.monotonic() - t0 < end and p.poll() is None:
                if by_frame and last_frame(out / 'frames.tsv') > end_frame and (out / f'shot_f{last_shot}.png').is_file(): break
                el = time.monotonic() - t0
                while shots and el >= shots[0]:
                    with open(out / 'ctl', 'a') as c: c.write(f'shot {out}/shot_{int(shots.pop(0))}s.png\n')
                time.sleep(0.2)
        finally:
            if p is not None:
                host_exit = p.poll()   # None when this script stops the host; its status when it ended on its own first
                stop_host(p)
    budget = 1000.0 / (a.fps or 60)
    s: dict[str, Any] = {'frames': 0}
    if (out / 'frames.tsv').is_file():
        sel = window_rows(out / 'frames.tsv', route['from'], route['from'] + route['secs'], by_frame)
        secs = route['secs']
        if by_frame:
            secs = (sel[-1]['@t_s'] - sel[0]['@t_s'] + sel[-1].get('@frame_ms', 0) / 1000) if len(sel) > 1 else 0
            if len(sel) < route['secs']: print(f'  [RED] the run stopped before the window\'s end: {len(sel)} of {route["secs"]:g} frames (see {out / "log.txt"})', flush=True)
        s = summary(*frames(out / 'frames.tsv', route['from'], route['from'] + route['secs'], by_frame), secs, budget)
        s.update(means(sel)); s.update(submit_metrics(sel))
    log_text = (out / 'log.txt').read_text(errors='replace')
    m = re.findall(r'frame step: game time [\d.]+ s in [\d.]+ s \(([\d.]+) of real time\)', log_text)
    if m: s['game_speed'] = float(m[-1])
    s['red_lines'] = sum(1 for ln in log_text.splitlines() if '[RED]' in ln)
    if host_exit is not None: s['host_exit'] = host_exit   # kept in results.json, left out of the medians (run_ok)
    return s


def stop_host(p):
    """SIGTERM, HOST_GRACE s, then SIGKILL, and reaped. A second stop during the grace goes straight to the kill and is raised again once the host is gone"""
    if p is None or p.poll() is not None: return
    late = None
    try:
        p.send_signal(signal.SIGTERM); p.wait(HOST_GRACE); return
    except subprocess.TimeoutExpired: pass
    except BaseException as e: late = e
    while True:   # a stop here only repeats the kill and the wait
        try:
            p.kill(); p.wait(); break
        except BaseException as e: late = e
    if late is not None: raise late


def lock_holder(lock):
    """0 for a lock naming no ID or a dead one while a game runs; None for a free or stale lock"""
    try: text = Path(lock).read_text()
    except OSError: return None
    m = re.search(r'(?:^|pid )(\d+)\s*$', text.strip())
    if not m: return 0
    pid = int(m.group(1))
    try: os.kill(pid, 0); return pid
    except PermissionError: return pid
    except ProcessLookupError: pass
    return 0 if subprocess.run(['pgrep', '-x', 'dmhost'], capture_output=True).returncode == 0 else None


def _try_lock(lock, payload):   # one atomic attempt; a half-written file is removed
    try: fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError: return False
    try: os.write(fd, payload)
    except BaseException:
        os.close(fd); Path(lock).unlink(missing_ok=True); raise
    os.close(fd); return True


def _drop_stale(lock):
    if lock_holder(lock) is not None: return False
    print(f'removing the stale measuring lock {lock} ({Path(lock).read_text(errors="replace").strip()[:80]}: its process is gone, no game runs)', flush=True)
    Path(lock).unlink(missing_ok=True); return True


@contextlib.contextmanager
def hold_lock(lock, owner=''):   # removes only a lock it took: a stop while another process holds it leaves that one
    if not lock:
        yield; return
    payload = (f'{owner} pid {os.getpid()}' if owner else str(os.getpid())).encode()
    taken = False
    try:
        while not taken:
            with _defer_stops(): taken = _try_lock(lock, payload)
            if not taken and not _drop_stale(lock): time.sleep(2)
        yield
    finally:
        if taken:
            with _defer_stops(): Path(lock).unlink(missing_ok=True)


def wait_lock(lock, owner=''):   # taken atomically; a stale one is removed
    payload = (f'{owner} pid {os.getpid()}' if owner else str(os.getpid())).encode()
    while True:
        taken = False
        try:
            with _defer_stops(): taken = _try_lock(lock, payload)
        except BaseException:
            if taken: Path(lock).unlink(missing_ok=True)
            raise
        if taken: return
        if not _drop_stale(lock): time.sleep(2)


def run_ok(r):
    """Frames, from a host that stayed up until this script stopped it: what the medians and exit status 0 count"""
    return bool(r.get('frames')) and r.get('host_exit') is None


def table(results, keys):
    def cell(ok, k):
        values = [r[k] for r in ok if r.get(k) is not None]
        if not values: return '–'
        return f'{statistics.median(values):g}' + (f' ({min(values):g}–{max(values):g})' if len(values) > 1 else '')
    head = ['variant', 'runs'] + keys
    rows = ['| ' + ' | '.join(head) + ' |', '|' + '---|' * len(head)]
    for label, rs in results.items():
        ok = [r for r in rs if run_ok(r)]
        rows.append('| ' + ' | '.join([label, str(len(ok))] + [cell(ok, k) for k in keys]) + ' |')
    return '\n'.join(rows)


def main():
    # Python's default SIGTERM ends the process without run_one's finally. The handlers are set only while main runs, and only in the main thread (Python's rule)
    global _pending_stop
    _pending_stop = None
    saved = {}
    if threading.current_thread() is threading.main_thread():
        saved[signal.SIGTERM] = signal.signal(signal.SIGTERM, _on_signal)
        if signal.getsignal(signal.SIGINT) is signal.default_int_handler:
            saved[signal.SIGINT] = signal.signal(signal.SIGINT, _on_signal)
    code = None
    try: run_benchmark()
    except KeyboardInterrupt:
        print('interrupted', file=sys.stderr); code = 130
    except Stopped:
        print('stopped (SIGTERM)', file=sys.stderr); code = 143
    finally:
        for sig, h in saved.items(): signal.signal(sig, signal.SIG_DFL if h is None else h)   # None: a handler not set from Python
    if code is not None: sys.exit(code)


def run_benchmark():
    ap = argparse.ArgumentParser(description='Benchmark a game in the Mac host along a fixed route (see the comment at the top of this file).')
    ap.add_argument('build', help='the <id>_build folder of a --platform mac build')
    ap.add_argument('--route', help='a route name from dm/games/<id>/bench.tsv (default: its first)')
    ap.add_argument('--save', help='the save folder the route starts from (default <id>_build/run/save)')
    ap.add_argument('--variant', action='append', default=[], help="'label:KEY=VALUE,…' (repeatable); keys host, msl, shmap, patched, pso take paths")
    ap.add_argument('--runs', type=int, default=2)
    ap.add_argument('--fps', type=int, help='DM_FPS_TARGET for every variant (above 60 with the display link at that rate)')
    ap.add_argument('--env', action='append', default=[], help='KEY=VALUE for every variant (repeatable)')
    ap.add_argument('--pso-archive', help='DM_PSO_ARCHIVE for every variant (the pipeline archive; default the host\'s own)')
    ap.add_argument('--lock', default='', help='a lock file to hold while a game runs, shared with other measuring runs on this Mac')
    ap.add_argument('--shots', type=lambda v: [float(x.lstrip('f')) for x in v.split(',')], help='screenshot times in seconds from host start, or presented frames for a frame route, comma-separated (default: after the measurement window; in-window captures perturb timing)')
    ap.add_argument('--no-hud', action='store_true', help='no Metal performance HUD')
    ap.add_argument('--headless', action='store_true', help='no window: no display link or compositing, nothing on the screen')
    ap.add_argument('--timeout', type=float, default=600, help='seconds a run of a frame route may take before it is stopped (default 600)')
    ap.add_argument('--out', help='the output folder (default <id>_build/bench/<date-time>)')
    a = ap.parse_args()
    build = Path(a.build).expanduser().resolve()
    m = re.match(r'([0-9A-Fa-f]{16})_build$', build.name)
    if not m or not build.is_dir(): fail(f'{build} is not an <id>_build folder of the packing script')
    gid = m.group(1).upper()
    rs = routes(gid)
    if a.route: route = rs.get(a.route) or fail(f'no route {a.route!r} in dm/games/{gid}/bench.tsv (routes: {", ".join(rs) or "none"})')
    elif rs: a.route, route = next(iter(rs.items()))
    else: fail(f'dm/games/{gid}/bench.tsv has no route')
    a.save = Path(a.save).expanduser() if a.save else build / 'run/save'
    if not a.save.is_dir(): fail(f'no save folder {a.save}')
    variants = {}
    for v in a.variant or ['base:']:
        label, _, kvs = v.partition(':')
        variants[label] = dict(kv.split('=', 1) for kv in kvs.split(',') if kv)
    out = Path(a.out).expanduser().resolve() if a.out else build / 'bench' / datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
    lock = Path(a.lock) if a.lock else None
    unit = 'frames' if route.get('frames') else 's'
    print(f'{gid}, route {a.route!r} ({route["about"]}): window {route["from"]:g}–{route["from"] + route["secs"]:g} {unit}; {len(variants)} variant(s) × {a.runs} run(s) → {out}', flush=True)
    results = {k: [] for k in variants}
    with hold_out_lock(out):
        for name in ('results.md', 'results.json'): (out / name).unlink(missing_ok=True)
        for i in range(a.runs):
            for label, var in variants.items():
                d = out / f'{label}-{i + 1}'
                s = run_one(a, gid, build, var, route, d, lock); results[label].append(s)
                sub_note = f', submission {s["sub_cpu_p50"]} ms ({s["sub_us_draw"]} us a draw)' if s.get('sub_us_draw') is not None else ''
                if s.get('host_exit') is not None: line = f'host exited early with {s["host_exit"]} (see {d / "log.txt"})'
                elif s.get('frames'): line = f'{s["fps"]} fps, frame p50 {s["frame_p50"]} / p99 {s["frame_p99"]} / max {s["frame_max"]} ms, GPU p50 {s["gpu_p50"]} / mean {s.get("gpu_mean")} ms, span p50 {s.get("span_p50")} ms{sub_note}'
                else: line = f'no frames (see {d / "log.txt"})'
                print(f'  {label} run {i + 1}: {line}', flush=True)
        keys = ['fps', 'frame_p50', 'frame_p95', 'frame_p99', 'frame_max', 'frame_mean', 'shown_p99', 'shown_max', 'dropped', 'over_budget', 'gpu_p50', 'gpu_p95', 'gpu_mean', 'span_p50',
                'sub_cpu_mean', 'passes', 'draws']
        sub_keys = ['draws_p50', 'sub_cpu_p50', 'sub_us_draw', 'sub_minstr_p50', 'sub_kinstr_draw']
        if any(r.get(k) is not None for rs_ in results.values() for r in rs_ if run_ok(r) for k in sub_keys): keys += sub_keys
        keys += ['game_speed', 'red_lines']
        md = (f'{gid}, route `{a.route}` ({route["about"]}), window {route["secs"]:g} {unit}, fps target {a.fps or "profile"}; '
              f'medians over runs (range); times in ms; over_budget = frames longer than 1.5 frame times\n\n' + table(results, keys) + '\n')
        _write_atomic(out / 'results.md', md)
        options = {k: v for k, v in vars(a).items() if k not in ('build', 'save')}
        _write_atomic(out / 'results.json', json.dumps({'game': gid, 'route': a.route, **options, 'save': str(a.save), 'variants': variants, 'results': results}, indent=1, default=str))
    print('\n' + md)
    sys.exit(0 if all(run_ok(r) for rs_ in results.values() for r in rs_) else 1)


if __name__ == '__main__':
    main()
