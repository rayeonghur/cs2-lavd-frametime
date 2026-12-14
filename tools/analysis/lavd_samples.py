# Usage: python3 lavd_samples.py <samples.txt> [main tid]
# Summarize scx_lavd --monitor-sched-samples output (from lavd_samples.sh) per task group:
# latency criticality, greedy flag, runtime, wake/wait frequency, slice. Groups: CS2 main (by tid,
# default = the running cs2), GlobPool*, VKRender*, then the most frequent other comms.
import re, subprocess, sys, numpy as np
from collections import defaultdict
COLS = ["MSEQ", "PID", "COMM", "STAT", "CPU", "PRV_CPU", "SUG_CPU", "WKER_PID", "WKER_COMM", "SLC_NS",
        "SLC_USED_NS", "LAT_CRI", "AVG_LC", "ST_PRIO", "RERNBL_NS", "RESCHD_NS", "RUN_FREQ", "RUN_TM_NS",
        "WAIT_FREQ", "WAKE_FREQ", "PERF_CRI", "THR_PC", "CPUFREQ", "CPU_UTIL", "CPU_IUTIL", "STEAL_UTIL",
        "STEAL_IUTIL", "DPIN_UTIL", "DPIN_IUTIL", "NR_ACT", "DSQ_ID", "DSQ_LAT_NS", "LAT_HDR", "VLN_TH",
        "TSK_UTIL", "NRM_LC", "HEAT", "WARM_CPU"]
main_tid = int(sys.argv[2]) if len(sys.argv) > 2 else int(subprocess.run(
    ["pgrep", "-xo", "cs2"], capture_output=True, text=True).stdout.strip() or -1)
rows = []
for line in open(sys.argv[1], errors="replace"):
    line = re.sub(r"\x1b\[[0-9;]*m", "", line)
    if not re.match(r"^\|\s*\d", line): continue
    f = [x.strip() for x in line.strip().strip("|").split("|")]
    if len(f) != len(COLS): continue
    rows.append(dict(zip(COLS, f)))
def group(r):
    if int(r["PID"]) == main_tid: return "cs2 main"
    for p in ("GlobPool", "VKRender"):
        if r["COMM"].startswith(p): return p + "*"
    return re.sub(r"[/:]\d+.*$|\d+$", "", r["COMM"]) or r["COMM"]
by = defaultdict(list)
for r in rows: by[group(r)].append(r)
n = len(rows)
num = lambda g, k: np.array([float(r[k]) for r in g])
print(f"{n} samples; system avg lat_cri (median of AVG_LC) {np.median(num(rows, 'AVG_LC')):.0f}, "
      f"max sampled lat_cri {num(rows, 'LAT_CRI').max():.0f}")
order = ["cs2 main", "GlobPool*", "VKRender*"] + [k for k, _ in sorted(by.items(), key=lambda x: -len(x[1]))
                                                  if k not in ("cs2 main", "GlobPool*", "VKRender*")][:12]
print(f"{'group':18} {'share':>6} {'lat_cri':>8} {'/avg':>5} {'nrm_lc':>6} {'L%':>4} {'G%':>4} "
      f"{'run_us':>7} {'run/s':>6} {'wait/s':>6} {'wake/s':>6} {'slc_us':>7} {'used_us':>7}  top wakers")
for k in order:
    g = by.get(k)
    if not g: continue
    lc, avg = num(g, "LAT_CRI"), num(g, "AVG_LC")
    wk = defaultdict(int)
    for r in g: wk[group({"PID": r["WKER_PID"], "COMM": r["WKER_COMM"]})] += 1
    top = ", ".join(f"{w} {c / len(g) * 100:.0f}%" for w, c in sorted(wk.items(), key=lambda x: -x[1])[:3])
    print(f"{k[:18]:18} {len(g) / n * 100:5.1f}% {np.median(lc):8.0f} {np.median(lc / np.maximum(avg, 1)):5.2f} "
          f"{np.median(num(g, 'NRM_LC')):6.0f} {np.mean([r['STAT'][0] == 'L' for r in g]) * 100:4.0f} "
          f"{np.mean([len(r['STAT']) > 3 and r['STAT'][3] == 'G' for r in g]) * 100:4.0f} "
          f"{np.median(num(g, 'RUN_TM_NS')) / 1e3:7.1f} {np.median(num(g, 'RUN_FREQ')):6.0f} "
          f"{np.median(num(g, 'WAIT_FREQ')):6.0f} {np.median(num(g, 'WAKE_FREQ')):6.0f} "
          f"{np.median(num(g, 'SLC_NS')) / 1e3:7.0f} {np.median(num(g, 'SLC_USED_NS')) / 1e3:7.1f}  {top}")
