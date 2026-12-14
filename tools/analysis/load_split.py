# Usage: python3 load_split.py <trace run dir>   (window = frames inside the trace, first second skipped)
# Under background hogs: who gets the CPUs, and where a frame's time goes on main
# (run / sleep / wait after wake / preempted), incl. join time while a GlobPool worker is queued.
import shutil
import os
import csv, io, subprocess, sys, numpy as np
from collections import Counter
TP = os.environ.get("TRACE_PROCESSOR") or shutil.which("trace_processor_shell") or os.path.expanduser("~/.local/bin/trace_processor_shell")
def q(trace, sql):
    out = subprocess.run([TP, "-Q", sql, trace], capture_output=True, text=True).stdout
    return [["" if x == "[NULL]" else x for x in r] for r in list(csv.reader(io.StringIO(out)))[1:]]
d = sys.argv[1].rstrip("/"); tr = f"{d}/trace.pftrace"
pid = int(next(l.split("=")[1] for l in open(f"{d}/meta.txt") if l.startswith("pid=")))
fmr = list(csv.reader(open(f"{d}/framemark.csv")))[1:]
fm = np.sort(np.array([int(r[1]) for r in fmr], dtype=np.int64))
b0, b1 = (int(x) for x in q(tr, "select min(ts), max(ts + dur) from sched where dur > 0")[0])
fm = fm[(fm >= b0 + 1_000_000_000) & (fm <= b1)]; lo, hi = int(fm[0]), int(fm[-1])  # frames inside the trace only
rtid = int(Counter(r[3] for r in fmr).most_common(1)[0][0])
RES = 10_000; nb = (hi - lo) // RES + 1
th = {int(u): (int(t) if t else -1, n, int(p) if p else -1, int(i) if i else 0)
      for u, t, n, p, i in q(tr, "select t.utid, t.tid, t.name, p.pid, t.is_idle from thread t left join process p using(upid)")}
G = ["idle", "main", "GlobPool", "render", "VKworkers", "cs2other", "hog", "other"]
def grp(u):
    tid, name, p, idle = th.get(u, (-1, "", -1, 0))
    if idle or tid == 0: return 0
    if (name or "").startswith("wl_hog"): return 6
    if p != pid: return 7
    if tid == pid: return 1
    if name.startswith("GlobPool"): return 2
    if tid == rtid: return 3
    if name.startswith("VKRender"): return 4
    return 5
run = np.zeros((8, nb + 1), np.int16); tot = np.zeros(8)
for ts, dur, u in q(tr, f"select ts, dur, utid from sched where dur > 0 and ts < {hi} and ts + dur > {lo}"):
    g = grp(int(u)); a = max(int(ts), lo) - lo; e = min(int(ts) + int(dur), hi) - lo
    tot[g] += e - a
    if e // RES > a // RES: run[g, a // RES] += 1; run[g, e // RES] -= 1
run = np.cumsum(run, axis=1)[:, :nb]
def states(utids):
    return q(tr, f"select utid, ts, dur, state from thread_state where utid in ({','.join(map(str, utids))}) and dur > 0 and ts < {hi} and ts + dur > {lo} order by utid, ts")
mu = next(u for u in th if th[u][2] == pid and th[u][0] == pid)
ru = next(u for u in th if th[u][0] == rtid)
gps = [u for u in th if th[u][2] == pid and (th[u][1] or "").startswith("GlobPool")]
def fill(utid):
    st = np.zeros(nb, np.int8); prev = None; waits = []
    for _, ts, dur, s in states([utid]):
        a = (max(int(ts), lo) - lo) // RES; e = (min(int(ts) + int(dur), hi) - lo) // RES
        if s == "Running": v = 1
        elif s in ("S", "I"): v = 2
        elif s.startswith("D"): v = 5
        else:
            v = 3 if prev in (2, 5) else 4
            waits.append(int(dur) / 1e3)
        st[a:e] = v; prev = v if v not in (3, 4) else prev
    return st, np.array(waits)
ms, mw = fill(mu); rs, rw = fill(ru)
gpq = np.zeros(nb + 1, np.int16); gw = []
for _, ts, dur, s in states(gps):
    if s not in ("R", "R+"): continue
    gw.append(int(dur) / 1e3)
    a = (max(int(ts), lo) - lo) // RES; e = (min(int(ts) + int(dur), hi) - lo) // RES
    if e > a: gpq[a] += 1; gpq[e] -= 1
gpq = np.cumsum(gpq)[:nb]; gw = np.array(gw)
idx = ((fm - lo) // RES).astype(np.int64); iv = np.diff(fm) / 1e6
f = lambda x: np.add.reduceat(x.astype(np.int64), idx[:-1]) * RES / 1e3
slow = iv >= np.percentile(iv, 99); norm = ~slow
T = hi - lo
print(f"== {d.split('/')[-1][:16]}: {len(iv)/(T/1e9):.1f} FPS, frame median {np.median(iv):.2f} ms, p99 {np.percentile(iv,99):.2f}, slowest-1% mean {iv[slow].mean():.2f} ms ({1000/iv[slow].mean():.1f} FPS), >16.7ms {int((iv>16.7).sum())}")
print("  cores used: " + ", ".join(f"{G[g]} {tot[g]/T:.2f}" for g in range(8)))
join = ms == 2
cols = {"main run": f(ms == 1), "main sleep": f(join), "main wait after wake": f(ms == 3), "main preempted (runnable)": f(ms == 4),
        "main asleep & GlobPool queued": f(join & (gpq > 0)), "main asleep & GlobPool running, none queued": f(join & (gpq == 0) & (run[2] > 0)),
        "main asleep & render waiting for CPU": f(join & ((rs == 3) | (rs == 4))),
        "render wait for CPU": f((rs == 3) | (rs == 4)), "hog core-us": f(run[6])}
for k, v in cols.items():
    print(f"  {k:44s} mean/frame {v[norm].mean():6.0f} us | slowest 1% {v[slow].mean():6.0f} us")
for n, w in (("main", mw), ("render", rw), ("GlobPool", gw)):
    print(f"  {n:8s} CPU waits: {len(w)/(T/1e9):6.0f}/s, sum {w.sum()/(T/1e6):5.1f} ms/s, p50 {np.percentile(w,50):6.1f} us, p90 {np.percentile(w,90):7.1f}, p99 {np.percentile(w,99):7.1f}, >1ms {int((w>1000).sum())/(T/1e9):5.1f}/s")
m = join & (gpq > 0)
print("  while main asleep & GlobPool queued, CPUs run: " + ", ".join(f"{G[g]} {run[g][m].mean():.2f}" for g in range(8)))
