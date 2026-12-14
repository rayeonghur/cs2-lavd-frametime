# Usage: python3 paired_runs.py <batch dir> [a-b,a-b,...]
# Paired-by-round comparison of a cs2_batch.sh batch (runs.csv): per-scheduler medians, then for
# each pair a-b the mean difference with a bootstrap 95% CI and how many rounds a was lower.
import csv, sys, random, statistics as st
from pathlib import Path
rows = list(csv.DictReader(open(Path(sys.argv[1]) / "runs.csv")))
d = {}
for r in rows:
    if r['status'] == 'ok':
        d.setdefault(r['sched'], {})[int(r['iter'])] = r
cols = ['ft_p99_ms', 'ft_p99_9_ms', 'throttle_core', 'throttle_core_ms', 'cpu_bzy_mhz', 'pkg_w', 'pkg_energy_j', 'frames', 'temp_start_c']
pairs = [p.split('-') for p in sys.argv[2].split(',')] if len(sys.argv) > 2 else []
print("median per sched")
for s in d:
    print(f"  {s:12s}", "  ".join(f"{c}={st.median(float(d[s][i][c]) for i in d[s]):.2f}" for c in cols))
def boot(x, n=20000):
    random.seed(1)
    m = sorted(st.mean(random.choices(x, k=len(x))) for _ in range(n))
    return m[int(.025 * n)], m[int(.975 * n)]
for a, b in pairs:
    its = sorted(set(d[a]) & set(d[b]))
    print(f"\n{a} - {b} (paired by round, n={len(its)}): mean [95% CI], rounds a<b")
    for c in cols:
        x = [float(d[a][i][c]) - float(d[b][i][c]) for i in its]
        lo, hi = boot(x)
        print(f"  {c:16s} {st.mean(x):+9.3f} [{lo:+9.3f}, {hi:+9.3f}]  median {st.median(x):+8.3f}  a<b {sum(v < 0 for v in x)}/{len(x)}")
    e = [100 * (float(d[a][i]['pkg_energy_j']) / float(d[b][i]['pkg_energy_j']) - 1) for i in its]
    lo, hi = boot(e)
    print(f"  energy %         {st.mean(e):+9.2f} [{lo:+9.2f}, {hi:+9.2f}]")
