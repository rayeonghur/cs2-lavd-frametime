# Usage: python3 slowframes.py <trace run dir>   -> writes <dir>/slowframes.csv (finer per-frame breakdown, frames after the first 1 s)
# Per-frame breakdown with finer causes, for slow-frame attribution. Writes <run>/slowframes.csv
import shutil
import os
import csv, io, subprocess, sys, numpy as np
from collections import defaultdict
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from trace_report import frame_time
TP = os.environ.get("TRACE_PROCESSOR") or shutil.which("trace_processor_shell") or os.path.expanduser("~/.local/bin/trace_processor_shell")

def q(t, sql):
    out = subprocess.run([TP, "-Q", sql, t], capture_output=True, text=True).stdout
    return [["" if x == "[NULL]" else x for x in r] for r in list(csv.reader(io.StringIO(out)))[1:]]

d = sys.argv[1]; t = f"{d}/trace.pftrace"
pid = int(next(l.split("=")[1] for l in open(f"{d}/meta.txt") if l.startswith("pid=")))
t0, t1 = (int(x) for x in q(t, "select min(ts), max(ts + dur) from sched where dur > 0")[0])
fm = sorted((int(r[1]), int(r[0]), int(r[3])) for r in list(csv.reader(open(f"{d}/framemark.csv")))[1:] if t0 <= int(r[1]) <= t1)
rtid = max(set(r[2] for r in fm), key=[r[2] for r in fm].count)
b = np.array([r[0] for r in fm], dtype=np.int64) - t0
th = {}
for u, tid, name, p, idle in q(t, "select t.utid, t.tid, t.name, p.pid, t.is_idle from thread t left join process p using(upid)"):
    th[int(u)] = (int(tid or -1), name, int(p or -1), int(idle or 0))
def kind(u):
    tid, name, p, idle = th.get(u, (-1, "", -1, 0))
    if idle or tid == 0: return "idle"
    if p != pid: return "other"
    if tid == pid: return "main"
    if tid == rtid: return "render"
    if name.startswith("GlobPool"): return "GlobPool"
    if name.startswith("VKRenderThread"): return "rworker"
    return "helper"
main = next(u for u in th if th[u][0] == pid and th[u][2] == pid)
render = next(u for u in th if th[u][0] == rtid)
out = {"frame": np.array([r[1] for r in fm[1:]]), "t_s": b[1:] / 1e9, "interval": np.diff(b) / 1e6}
def sleep_kind(w, irq):
    if not w: return "S other"
    if irq == "1": return "S irq"
    k = kind(int(w))
    return {"idle": "S irq"}.get(k, "S " + k)
for name, u in (("main", main), ("render", render)):
    rows = q(t, f"select ts, dur, state, waker_utid, irq_context from thread_state where utid = {u} and dur > 0 order by ts")
    spans = defaultdict(list)
    for i, (ts, dur, st, _, _) in enumerate(rows):
        ts, dur = int(ts), int(dur)
        if st == "Running": c = "run"
        elif st in ("R", "R+"): c = "rq"
        elif st == "S":
            n = rows[i + 1] if i + 1 < len(rows) else None
            c = sleep_kind(n[3], n[4]) if n and n[2] in ("R", "R+") else "S other"
        elif st.startswith("D"): c = "D"
        else: continue
        spans[c].append((ts - t0, ts + dur - t0))
    for c in ("run", "rq", "S GlobPool", "S main", "S render", "S rworker", "S helper", "S irq", "S other", "D"):
        s = spans.get(c, [])
        out[f"{name} {c}"] = frame_time(b, *(np.array(x, dtype=np.int64) for x in zip(*s))) / 1e6 if s else np.zeros(len(b) - 1)
gp = [u for u in th if kind(u) == "GlobPool"]
for c, st in (("run", "'Running'"), ("rq", "'R', 'R+'")):
    rows = q(t, f"select ts, ts + dur from thread_state where utid in ({','.join(map(str, gp))}) and dur > 0 and state in ({st})")
    out[f"gp {c}"] = frame_time(b, *(np.array(x, dtype=np.int64) - t0 for x in zip(*rows))) / 1e6
# clock: pstate_sample freq (MHz) mean in frame; per-CPU min busy-time clock not available
rows = q(t, "select e.ts, extract_arg(e.arg_set_id, 'freq') from ftrace_event e where e.name = 'pstate_sample'")
nf = len(b) - 1
if rows:
    ts = np.array([int(r[0]) for r in rows]) - t0; f = np.array([int(r[1]) for r in rows]) / 1e3
    k = np.searchsorted(b, ts, side="right") - 1; ok = (k >= 0) & (k < nf) & (f > 0)
    n = np.bincount(k[ok], minlength=nf)
    out["clock"] = np.where(n > 0, np.bincount(k[ok], f[ok], nf) / np.maximum(n, 1), np.nan)
keep = out["t_s"] >= 1.0
keys = list(out)
with open(f"{d}/slowframes.csv", "w", newline="") as fh:
    w = csv.writer(fh); w.writerow(keys)
    for i in np.where(keep)[0]:
        w.writerow([f"{out[k][i]:.4f}" for k in keys])
print(d, int(keep.sum()), "frames")
