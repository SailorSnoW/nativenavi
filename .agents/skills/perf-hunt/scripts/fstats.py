#!/usr/bin/env python3
"""fstats.py <run folder>... [--win name:lo:hi ...]: per run and frame window, from frames.tsv: fps, frame time, GPU span (first encoder's start to last end), summed GPU time, counters.
The default windows are the Hyrule Field route's (standing 2800-3290, walk 3300-4440)."""
import argparse, collections, statistics as st

NAMES = ('@frame_ms', '@gpu_ms', '@gpu_beg_ms', '@gpu_end_ms', '@draws', '@sub_cpu_ms', '@pso_new', '@passes')


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('runs', nargs='+')
    ap.add_argument('--win', action='append', help='name:first:last (frames)')
    a = ap.parse_args()
    wins = [(n, int(lo), int(hi)) for n, lo, hi in (w.split(':') for w in a.win or ('standing:2800:3290', 'walk:3300:4440'))]
    for r in a.runs:
        d = collections.defaultdict(dict)
        for l in open(r.rstrip('/') + '/frames.tsv'):
            p = l.rstrip('\n').split('\t')
            if len(p) == 3 and p[1] in NAMES:
                try: d[int(p[0])][p[1]] = float(p[2])
                except ValueError: pass
        for name, lo, hi in wins:
            fs = [d[f] for f in range(lo, hi + 1) if len(d.get(f, ())) == len(NAMES)]
            if len(fs) < (hi - lo) * 0.9: print('%-10s %-8s only %d frames' % (r, name, len(fs))); continue
            fm = [x['@frame_ms'] for x in fs]; span = [x['@gpu_end_ms'] - x['@gpu_beg_ms'] for x in fs]; g = [x['@gpu_ms'] for x in fs]
            q = lambda v, p: sorted(v)[int(len(v) * p)]
            print('%-10s %-8s fps %5.1f  frame p50 %5.2f p95 %5.2f ms  span p50 %5.2f p95 %5.2f mean %5.2f  gpu sum p50 %5.2f  sub cpu %4.2f  draws %4.0f  passes %3.0f  new pipelines %d' % (
                r, name, 1000 / st.mean(fm), q(fm, .5), q(fm, .95), q(span, .5), q(span, .95), st.mean(span), q(g, .5), st.mean(x['@sub_cpu_ms'] for x in fs),
                st.mean(x['@draws'] for x in fs), st.mean(x['@passes'] for x in fs), sum(x['@pso_new'] for x in fs)))


if __name__ == '__main__':
    main()
