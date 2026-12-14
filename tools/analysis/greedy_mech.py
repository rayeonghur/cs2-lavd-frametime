# Usage: python3 greedy_mech.py <trace batch dir>
# Mechanism check for --greedy-fix under CPU hogs (comm wl_hog): per run, how often a CS2 thread
# takes a CPU from a running hog (preemption: hog switched out while still runnable, CS2 next),
# how often a hog takes it from CS2, and how long main / render / GlobPool wait while runnable.
import os
import shutil
import csv, io, subprocess, sys
from collections import defaultdict
from pathlib import Path
import numpy as np

TP = os.environ.get("TRACE_PROCESSOR") or shutil.which("trace_processor_shell") or os.path.expanduser("~/.local/bin/trace_processor_shell")


def q(trace, sql):
    out = subprocess.run([TP, "-Q", sql, trace], capture_output=True, text=True).stdout
    return [["" if x == "[NULL]" else x for x in r] for r in list(csv.reader(io.StringIO(out)))[1:]]


def run(d):
    trace = str(d / "trace.pftrace")
    pid = int(next(l.split("=")[1] for l in open(d / "meta.txt") if l.startswith("pid=")))
    th = {}
    for u, t, n, p in q(trace, "select t.utid, t.tid, t.name, p.pid from thread t left join process p using(upid)"):
        th[int(u)] = (int(t) if t else -1, n, int(p) if p else -1)

    def grp(u):
        tid, name, p = th.get(u, (-1, "", -1))
        if tid == 0: return "idle"
        if name == "wl_hog": return "hog"
        if p != pid: return "other"
        if tid == pid: return "main"
        if name.startswith("VKRender"): return "render"
        if name.startswith("GlobPool"): return "GlobPool"
        return "cs2"
    rows = q(trace, """select ts, dur, utid, end_state,
                         lead(utid) over (partition by cpu order by ts) from sched where dur > 0""")
    span = (int(rows[-1][0]) - int(rows[0][0])) / 1e9
    pre = defaultdict(int)
    for ts, dur, u, st, nx in rows:
        if not nx or st not in ("R", "R+"): continue
        a, b = grp(int(u)), grp(int(nx))
        cs = ("main", "render", "GlobPool", "cs2")
        if a == "hog" and b in cs: pre["cs2>hog"] += 1
        if a in cs and b == "hog": pre["hog>cs2"] += 1
        if a == "hog" and b == "main": pre["main>hog"] += 1
        if a == "main" and b == "hog": pre["hog>main"] += 1
    # runnable waits from thread_state
    wait = defaultdict(list)
    for u, dur in q(trace, "select utid, dur from thread_state where state in ('R', 'R+') and dur > 0"):
        g = grp(int(u))
        if g in ("main", "render", "GlobPool"): wait[g].append(int(dur) / 1e6)
    out = {k: v / span for k, v in pre.items()}
    for g, w in wait.items():
        w = np.array(w)
        out[g + "_wait_ms_s"] = w.sum() / span          # runnable ms per second
        out[g + "_wait_p99"] = np.percentile(w, 99)
        out[g + "_wait_n_s"] = len(w) / span
    return out


b = Path(sys.argv[1])
per = defaultdict(list)
for r in csv.DictReader(open(b / "runs.csv")):
    if r["status"] != "ok" or not r["dir"]: continue
    per[r["sched"]].append(run(b / r["dir"]))
keys = ["cs2>hog", "hog>cs2", "main>hog", "hog>main", "main_wait_ms_s", "main_wait_p99", "main_wait_n_s",
        "render_wait_ms_s", "render_wait_p99", "GlobPool_wait_ms_s", "GlobPool_wait_p99"]
print("per second (median of runs); *_wait_ms_s = runnable ms per s, *_p99 = p99 single wait ms")
print(f"{'':12s}" + "".join(f"{k:>19s}" for k in keys))
for s, rs in per.items():
    print(f"{s:12s}" + "".join(f"{np.median([r.get(k, 0) for r in rs]):19.2f}" for k in keys) + f"  n={len(rs)}")
