#!/usr/bin/env python3
"""series.py <run folder>... [--from f] [--to f] [--step n]: GPU span p50 per bucket of frames, one line a run: how each run evolves, and which runs sit in the slow state throughout."""
import argparse, collections

NAMES = ('@gpu_beg_ms', '@gpu_end_ms')


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('runs', nargs='+')
    ap.add_argument('--from', dest='lo', type=int, default=1600)
    ap.add_argument('--to', dest='hi', type=int, default=4600)
    ap.add_argument('--step', type=int, default=200)
    a = ap.parse_args()
    print('%-9s' % 'frame', ' '.join('%5d' % lo for lo in range(a.lo, a.hi, a.step)))
    for r in a.runs:
        d = collections.defaultdict(dict)
        for l in open(r.rstrip('/') + '/frames.tsv'):
            p = l.rstrip('\n').split('\t')
            if len(p) == 3 and p[1] in NAMES:
                try: d[int(p[0])][p[1]] = float(p[2])
                except ValueError: pass
        out = []
        for lo in range(a.lo, a.hi, a.step):
            s = sorted(x['@gpu_end_ms'] - x['@gpu_beg_ms'] for x in (d[f] for f in range(lo, lo + a.step) if len(d.get(f, ())) == 2))
            out.append('%5.1f' % s[len(s) // 2] if len(s) >= a.step // 2 else '    -')
        print('%-9s' % r, ' '.join(out))


if __name__ == '__main__':
    main()
