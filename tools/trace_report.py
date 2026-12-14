#!/usr/bin/env python3
"""vapormark-style report for one cs2_capture.sh capture (Perfetto + perf stat + MangoHud).

Usage: trace_report.py <capture_dir> [--scmon <dir>] [--out <dir>] [--keep-db]
Writes <out>/report.md, report.html and figures (default out: <capture_dir>/report).
"""
import os
import shutil
import argparse
import csv
import re
import sqlite3
import subprocess
from collections import Counter, defaultdict
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

HERE = Path(__file__).resolve().parent
TP = os.environ.get("TRACE_PROCESSOR") or shutil.which("trace_processor_shell") or os.path.expanduser("~/.local/bin/trace_processor_shell")

# Fixed group order and colors (categorical palette; same entity -> same color).
GROUPS = ["main", "GlobPool", "VKRender", "VKRender(worker)", "audio",
          "cs2(other)", "other", "AsyncPipeline"]
COLORS = dict(zip(GROUPS, ["#2a78d6", "#eb6834", "#1baf7a", "#eda100",
                           "#e87ba4", "#008300", "#6250d6", "#e34948"]))
INK, INK2, RULE = "#0b0b0b", "#52514e", "#dcdbd6"


def group_of(tid, pid, name):
    name = name or ""
    if tid == pid:
        return "main"
    if name.startswith("GlobPool"):
        return "GlobPool"
    if name == "VKRenderThread":
        return "VKRender"
    if name.startswith("VKRenderThread"):
        return "VKRender(worker)"
    if name.startswith("Async Pipeline"):
        return "AsyncPipeline"
    if name in ("AudioMixer", "pw-data-loop") or name.startswith("SDLAudio"):
        return "audio"
    if name == "cs2":
        return "cs2(other)"
    return "other"


def pct(a, q):
    return float(np.percentile(a, q)) if len(a) else float("nan")


def fmt(v, nd=1):
    if v is None or (isinstance(v, float) and np.isnan(v)):
        return "-"
    if isinstance(v, (int, np.integer)) or (isinstance(v, float) and v.is_integer() and abs(v) >= 100):
        return f"{int(v):,}"
    return f"{v:,.{nd}f}"


def md_table(header, rows, align=None):
    align = align or ["---"] + ["---:"] * (len(header) - 1)
    out = ["| " + " | ".join(header) + " |", "| " + " | ".join(align) + " |"]
    out += ["| " + " | ".join(str(c) for c in r) + " |" for r in rows]
    return "\n".join(out)


def style(ax):
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_color(RULE)
    ax.tick_params(colors=INK2, labelsize=8)
    ax.grid(color=RULE, linewidth=0.6, alpha=0.7)
    ax.set_axisbelow(True)


def save(fig, out, name):
    fig.tight_layout()
    fig.savefig(out / name, format="svg")
    plt.close(fig)
    return name


# ---------------------------------------------------------------- data loading

def export_db(trace, db):
    if not db.exists():
        subprocess.run([TP, "-Q", "select 1;", "-e", str(db), str(trace)],
                       check=True, capture_output=True)
    return sqlite3.connect(db)


def load_meta(d):
    meta = {}
    for line in (d / "meta.txt").read_text().splitlines():
        k, _, v = line.partition("=")
        meta[k] = v
    return meta


def load_perfstat(d):
    res = {}
    f = d / "perfstat.txt"
    if f.exists():
        for line in f.read_text().splitlines():
            m = re.match(r"\s*([\d,]+)\s+([\w-]+)", line)
            if m:
                res[m.group(2)] = int(m.group(1).replace(",", ""))
            m = re.match(r"\s*([\d.]+) seconds time elapsed", line)
            if m:
                res["elapsed"] = float(m.group(1))
    return res


def load_mangohud(d):
    files = sorted(f for f in d.glob("*.csv") if "summary" not in f.name and f.name != "framemark.csv")
    if not files:
        return None
    rows = list(csv.reader(open(files[0])))[3:]
    ft = np.array([float(r[1]) for r in rows])
    el = np.array([float(r[-1]) for r in rows]) / 1e9
    summ = {}
    sf = [f for f in d.glob("*_summary.csv")]
    if sf:
        r = list(csv.reader(open(sf[0])))
        summ = dict(zip(r[0], r[1]))
    return {"ft": ft, "t": el - el[0], "cpu": np.array([float(r[2]) for r in rows]),
            "gpu": np.array([float(r[3]) for r in rows]), "summary": summ}


def load_markers(d, con):
    """framemark frames inside the trace: frame numbers, ts (CLOCK_BOOTTIME = trace time) and
    vkQueuePresentKHR call dur, in ns. From framemark.csv (the /dev/shm frame log, which works
    inside Steam's container), else from "frame N" trace_marker slices."""
    f = d / "framemark.csv"
    if f.exists():
        t0, t1 = con.execute("select min(ts), max(ts + dur) from sched where dur > 0").fetchone()
        rows = [(int(r[0]), int(r[1]), int(r[2]), int(r[3])) for r in list(csv.reader(open(f)))[1:]]
        rows = [r for r in rows if t0 <= r[1] <= t1]
        src = "frame log"
    else:
        rows = [(int(name[6:]), ts, dur, 0) for name, ts, dur in con.execute(  # tid unknown
            "select name, ts, dur from slice where name glob 'frame *' order by ts")]
        src = "trace_marker"
    if not rows:
        return None
    n, ts, dur, tid = (np.array(c) for c in zip(*rows))
    return {"n": n, "ts": ts, "dur": dur, "tid": tid, "src": src}


def load_scmon(scdir):
    calls, per_thread = Counter(), {}
    for f in sorted(Path(scdir).glob("*-scmon.*")):
        c = Counter()
        for line in open(f, errors="replace"):
            m = re.match(r"([a-z_0-9]+)\(", line)
            if not m:
                continue
            name = m.group(1)
            if name == "futex":
                name = "futex(wake)" if "FUTEX_WAKE" in line else "futex(wait)"
            c[name] += 1
        per_thread[f.name.rsplit(".", 1)[1]] = c
        calls.update(c)
    return calls, per_thread


# ---------------------------------------------------------------- analysis

def analyze(con, pid):
    q = lambda sql, *a: con.execute(sql, a).fetchall()
    t0, t1 = q("select min(ts), max(ts + dur) from sched where dur > 0")[0]
    secs = (t1 - t0) / 1e9
    threads = {}
    for utid, tid, name, ppid, pname, idle in q(
            "select t.utid, t.tid, t.name, p.pid, p.name, t.is_idle "
            "from thread t left join process p using(upid)"):
        threads[utid] = dict(tid=tid, name=name or "", pid=ppid, pname=pname or "",
                             idle=bool(idle) or tid == 0)
    cs2 = {u for u, t in threads.items() if t["pid"] == pid}
    for u in cs2:
        t = threads[u]
        t["grp"] = group_of(t["tid"], pid, t["name"])

    # Per-thread slices and migrations.
    st = defaultdict(lambda: dict(slices=[], cpus=[], waits=0, wakes=0, rq=[], wakers=Counter()))
    for utid, cpu, dur in q("select utid, cpu, dur from sched where dur > 0 order by ts"):
        if utid in cs2:
            st[utid]["slices"].append(dur)
            st[utid]["cpus"].append(cpu)
    for utid, state, dur, waker, irq in q(
            "select utid, state, dur, waker_utid, irq_context from thread_state"):
        if state in ("S", "D") and utid in cs2:
            st[utid]["waits"] += 1
        if state in ("R", "R+") and utid in cs2:
            st[utid]["rq"].append(dur)
        if state == "R" and waker is not None:
            src = "IRQ" if (irq == 1 or threads.get(waker, {}).get("idle")) else waker
            if src in cs2 and irq != 1:
                st[src]["wakes"] += 1
            if utid in cs2:
                st[utid]["wakers"][src] += 1

    tasks = []
    for u in cs2:
        s = np.array(st[u]["slices"], dtype=float)
        if not len(s) and not st[u]["wakes"]:
            continue
        cpus = st[u]["cpus"]
        rq = np.array(st[u]["rq"], dtype=float) / 1e3
        tasks.append(dict(
            utid=u, tid=threads[u]["tid"], name=threads[u]["name"], grp=threads[u]["grp"],
            cpu_ms=s.sum() / 1e6, cores=s.sum() / 1e9 / secs, sched=len(s),
            mig=sum(1 for a, b in zip(cpus, cpus[1:]) if a != b),
            wake=st[u]["wakes"], wait=st[u]["waits"],
            run_avg=s.mean() / 1e3 if len(s) else 0, run_p50=pct(s / 1e3, 50), run_p99=pct(s / 1e3, 99),
            rq_p50=pct(rq, 50), rq_p99=pct(rq, 99), rq_max=rq.max() if len(rq) else 0,
            rq_share=rq.sum() / (rq.sum() + s.sum() / 1e3) * 100 if len(s) else 0,
            slices=s / 1e3, rq=rq))
    tasks.sort(key=lambda t: -t["cpu_ms"])

    # Waker -> wakee edges into cs2 threads.
    edges = Counter()
    for u in cs2:
        for src, n in st[u]["wakers"].items():
            edges[(src, u)] += n

    # Process CPU.
    procs = Counter()
    for upid_name, tid, total in q(
            "select coalesce(p.name, t.name), t.tid, sum(s.dur) from sched s join thread t using(utid) "
            "left join process p using(upid) where s.dur > 0 group by t.utid"):
        if tid != 0:
            procs[upid_name or "?"] += total / 1e9 / secs

    # Per-CPU busy.
    ncpu = q("select max(cpu) + 1 from sched")[0][0]
    busy = np.zeros(ncpu)
    busy_cs2 = np.zeros(ncpu)
    for utid, cpu, total in q("select utid, cpu, sum(dur) from sched where dur > 0 group by utid, cpu"):
        if threads[utid]["idle"]:
            continue
        busy[cpu] += total
        if utid in cs2:
            busy_cs2[cpu] += total
    busy, busy_cs2 = busy / 1e9 / secs * 100, busy_cs2 / 1e9 / secs * 100

    # Parallelism sweep: running CPUs vs runnable-waiting threads over time.
    ev = []
    for ts, dur, utid in q("select ts, dur, utid from sched where dur > 0"):
        if not threads[utid]["idle"]:
            ev += [(ts, 1, 0), (ts + dur, -1, 0)]
    for ts, dur, utid in q("select ts, dur, utid from thread_state where state in ('R','R+') and dur > 0"):
        cs = 1 if utid in cs2 else 0
        ev += [(ts, 0, 1 + cs), (ts + dur, 0, -(1 + cs))]
    ev.sort(key=lambda e: e[0])
    run = wait = wait_cs2 = 0
    prev = ev[0][0]
    hist = defaultdict(float)            # (running, waiting>0) -> ns
    idle_while_cs2_waits = 0.0
    for ts, dr, dw in ev:
        span = ts - prev
        if span > 0 and t0 <= prev <= t1:
            hist[(min(run, ncpu), min(wait, 8))] += span
            if wait_cs2 > 0 and run < ncpu:
                idle_while_cs2_waits += span
        prev = ts
        run += dr
        if dw:
            wait += 1 if dw > 0 else -1
            if abs(dw) == 2:
                wait_cs2 += 1 if dw > 0 else -1
    total_ns = sum(hist.values())
    run_dist = np.zeros(ncpu + 1)
    for (r, _), v in hist.items():
        run_dist[r] += v
    wait_any = sum(v for (r, w), v in hist.items() if w > 0)

    return dict(secs=secs, ncpu=ncpu, threads=threads, cs2=cs2, tasks=tasks, edges=edges,
                procs=procs, busy=busy, busy_cs2=busy_cs2, run_dist=run_dist / total_ns * 100,
                wait_any_pct=wait_any / total_ns * 100,
                idle_while_cs2_waits_pct=idle_while_cs2_waits / total_ns * 100)


def group_stats(a):
    out = {}
    for g in GROUPS:
        ts = [t for t in a["tasks"] if t["grp"] == g]
        if not ts:
            continue
        s = np.concatenate([t["slices"] for t in ts])
        r = np.concatenate([t["rq"] for t in ts]) if any(len(t["rq"]) for t in ts) else np.array([])
        out[g] = dict(n=len(ts), cores=sum(t["cores"] for t in ts), sched=sum(t["sched"] for t in ts),
                      mig=sum(t["mig"] for t in ts), wake=sum(t["wake"] for t in ts),
                      wait=sum(t["wait"] for t in ts), slices=s, rq=r,
                      rq_share=r.sum() / (r.sum() + s.sum()) * 100 if len(s) else 0)
    return out


# ---------------------------------------------------------------- per-frame breakdown

# How a key thread spent each frame. S is split by who ended the sleep: a GlobPool worker
# (fork-join), another cs2 thread, IRQ context or idle (GPU fences, timers), or another process.
COMPONENTS = ["running", "runnable", "S: GlobPool", "S: cs2", "S: IRQ", "S: other", "D"]
COMP_COLORS = dict(zip(COMPONENTS, ["#2a78d6", "#e34948", "#eb6834", "#1baf7a", "#a9a8a2",
                                    "#6250d6", "#eda100"]))


def frame_time(b, starts, ends):
    """Per frame [b[k], b[k+1]): total length of the [starts, ends) intervals inside it (int64 ns)."""
    s, e = np.sort(starts), np.sort(ends)
    cs, ce = np.concatenate([[0], np.cumsum(s)]), np.concatenate([[0], np.cumsum(e)])
    ns, ne = np.searchsorted(s, b, side="right"), np.searchsorted(e, b, side="right")
    return np.diff(ns * b - cs[ns] - (ne * b - ce[ne]))   # interval time before each bound


def frame_breakdown(con, a, fm, skip_s):
    """Per frame (between consecutive vkQueuePresentKHR calls of the render thread): how main
    and the render thread spent it, GlobPool totals and, if traced, the CPU clock. ms per frame.
    Frames ending in the first skip_s seconds are dropped (tracing start-up stalls frames)."""
    q = lambda sql, *args: con.execute(sql, args).fetchall()
    threads, cs2 = a["threads"], a["cs2"]
    t0 = int(fm["ts"][0])
    b = fm["ts"].astype(np.int64) - t0                   # frame k = [b[k], b[k+1])
    ns = lambda rows: [np.array(c, dtype=np.int64) - t0 for c in zip(*rows)] if rows else [np.zeros(0, np.int64)] * 2
    main = next(u for u in cs2 if threads[u]["grp"] == "main")
    tids, counts = np.unique(fm["tid"], return_counts=True)
    render = {threads[u]["tid"]: u for u in cs2}.get(int(tids[counts.argmax()]))
    if render is None:   # trace_marker frames: no tid
        render = max((t for t in a["tasks"] if t["grp"] == "VKRender"), key=lambda t: t["cpu_ms"])["utid"]

    def woken_by(waker, irq):
        if waker is None:
            return "S: other"
        if irq == 1 or threads.get(waker, {}).get("idle"):
            return "S: IRQ"
        if waker in cs2:
            return "S: GlobPool" if threads[waker]["grp"] == "GlobPool" else "S: cs2"
        return "S: other"

    out = {"frame": fm["n"][1:], "t_s": b[1:] / 1e9, "interval": np.diff(b) / 1e6}
    for name, u in (("main", main), ("render", render)):
        rows = q("select ts, dur, state, waker_utid, irq_context from thread_state "
                 "where utid = ? and dur > 0 order by ts", u)
        spans = defaultdict(list)
        for i, (ts, dur, state, _, _) in enumerate(rows):
            if state == "Running":
                c = "running"
            elif state in ("R", "R+"):
                c = "runnable"
            elif state == "S":   # the wakeup is recorded on the following runnable row
                nxt = rows[i + 1] if i + 1 < len(rows) else None
                c = woken_by(nxt[3], nxt[4]) if nxt and nxt[2] in ("R", "R+") else "S: other"
            elif state.startswith("D"):
                c = "D"
            else:
                continue
            spans[c].append((ts, ts + dur))
        for c in COMPONENTS:
            out[f"{name} {c}"] = frame_time(b, *ns(spans[c])) / 1e6
        # CPU changes (a slice on another CPU than the previous one): cold caches, slower running.
        sl = np.array(q("select ts, cpu from sched where utid = ? and dur > 0 order by ts", u), dtype=np.int64)
        k = np.searchsorted(b, sl[1:, 0][sl[1:, 1] != sl[:-1, 1]] - t0, side="right") - 1 if len(sl) > 1 else sl[:0, 0]
        out[f"{name} migrations"] = np.bincount(k[(k >= 0) & (k < len(b) - 1)], minlength=len(b) - 1)

    gp = [u for u in cs2 if threads[u]["grp"] == "GlobPool"]
    marks = ",".join("?" * len(gp))
    for c, states in (("running", "'Running'"), ("runnable", "'R', 'R+'")):
        rows = q(f"select ts, ts + dur from thread_state where utid in ({marks}) and dur > 0 "
                 f"and state in ({states})", *gp) if gp else []
        out[f"GlobPool {c}"] = frame_time(b, *ns(rows)) / 1e6

    # pstate_sample: freq = APERF/MPERF clock since the previous event on that CPU; to = target P-state.
    nf = len(b) - 1
    for col, key, scale, agg in (("clock MHz", "freq", 1e-3, "mean"), ("request max MHz", "to", 100, "max")):
        try:
            rows = q("select e.ts, a.int_value from ftrace_event e join args a using(arg_set_id) "
                     "where e.name = 'pstate_sample' and a.key = ?", key)
        except sqlite3.OperationalError:
            rows = []
        if not rows:
            continue
        ts, v = (np.array(c) for c in zip(*rows))
        k = np.searchsorted(b, ts - t0, side="right") - 1
        ok = (k >= 0) & (k < nf) & (v > 0)
        k, v = k[ok], v[ok] * scale
        if agg == "mean":
            n = np.bincount(k, minlength=nf)
            out[col] = np.where(n > 0, np.bincount(k, v, nf) / np.maximum(n, 1), np.nan)
        else:
            m = np.full(nf, np.nan)
            np.fmax.at(m, k, v)
            out[col] = m
    keep = out["t_s"] >= skip_s
    out = {k: v[keep] for k, v in out.items()}
    out["skipped"] = int((~keep).sum())
    out["main_name"] = f"{threads[main]['name'].strip()} [{threads[main]['tid']}]"
    out["render_name"] = f"{threads[render]['name'].strip()} [{threads[render]['tid']}]"
    return out


# ---------------------------------------------------------------- figures

def fig_frames(mh, out):
    fig, ax = plt.subplots(figsize=(8, 2.8))
    ax.plot(mh["t"], mh["ft"], color=COLORS["main"], linewidth=0.8)
    ax.axhline(16.7, color=INK2, linewidth=0.8, linestyle="--")
    ax.text(mh["t"][-1], 16.7, " 16.7 ms", va="center", fontsize=8, color=INK2)
    ax.set_xlabel("time (s)", fontsize=9, color=INK2)
    ax.set_ylabel("frame time (ms)", fontsize=9, color=INK2)
    ax.set_ylim(0, max(20, pct(mh["ft"], 99.9) * 1.3))
    style(ax)
    a = save(fig, out, "frametime-ts.svg")
    fig, ax = plt.subplots(figsize=(4.2, 2.8))
    x = np.sort(mh["ft"])
    ax.plot(x, np.arange(1, len(x) + 1) / len(x) * 100, color=COLORS["main"], linewidth=2)
    ax.set_xlim(0, pct(x, 99.9) * 1.2)
    ax.set_xlabel("frame time (ms)", fontsize=9, color=INK2)
    ax.set_ylabel("CDF (%)", fontsize=9, color=INK2)
    style(ax)
    return a, save(fig, out, "frametime-cdf.svg")


def fig_cores(gs, out):
    gl = [g for g in GROUPS if g in gs][::-1]
    fig, ax = plt.subplots(figsize=(6, 0.42 * len(gl) + 0.8))
    vals = [gs[g]["cores"] for g in gl]
    ax.barh(gl, vals, color=[COLORS[g] for g in gl], height=0.6)
    for i, v in enumerate(vals):
        ax.text(v, i, f" {v:.2f}", va="center", fontsize=8, color=INK2)
    ax.set_xlabel("CPU cores used", fontsize=9, color=INK2)
    style(ax)
    ax.grid(axis="y", visible=False)
    return save(fig, out, "group-cores.svg")


def fig_runtime_curve(tasks, out):
    ts = sorted([t for t in tasks if t["sched"] >= 50], key=lambda t: t["run_avg"])
    fig, ax = plt.subplots(figsize=(6, 3))
    for i, t in enumerate(ts):
        ax.bar(i, t["run_avg"], color=COLORS[t["grp"]], width=0.9)
    ax.set_yscale("log")
    ax.axhline(1000, color=INK2, linewidth=0.8, linestyle="--")
    ax.text(len(ts) - 1, 1000, "1 ms", va="bottom", ha="right", fontsize=8, color=INK2)
    ax.set_xlabel("tasks (sorted, >=50 schedules)", fontsize=9, color=INK2)
    ax.set_ylabel("avg runtime per schedule (us)", fontsize=9, color=INK2)
    style(ax)
    legend(ax, {t["grp"] for t in ts})
    return save(fig, out, "task-runtime-avg.svg")


def legend(ax, present):
    from matplotlib.patches import Patch
    hs = [Patch(color=COLORS[g], label=g) for g in GROUPS if g in present]
    ax.legend(handles=hs, fontsize=7, frameon=False, loc="best")


def fig_cdf(gs, key, xlabel, name, out):
    fig, ax = plt.subplots(figsize=(4.6, 3))
    for g in ("main", "GlobPool", "VKRender", "VKRender(worker)", "audio"):
        if g in gs and len(gs[g][key]):
            x = np.sort(gs[g][key])
            ax.plot(x, np.arange(1, len(x) + 1) / len(x) * 100, color=COLORS[g], linewidth=2, label=g)
    ax.set_xscale("log")
    ax.set_xlabel(xlabel, fontsize=9, color=INK2)
    ax.set_ylabel("CDF (%)", fontsize=9, color=INK2)
    style(ax)
    ax.legend(fontsize=7, frameon=False)
    return save(fig, out, name)


def fig_wake_wait(tasks, out):
    ts = [t for t in tasks if t["sched"] >= 50]
    fig, ax = plt.subplots(figsize=(4.6, 3.4))
    for t in ts:
        ax.scatter(t["wait"] + 1, t["wake"] + 1, s=28, color=COLORS[t["grp"]],
                   edgecolor="white", linewidth=1)
    for t in ts:
        if t["grp"] in ("main", "VKRender") and t["sched"] > 1000:
            ax.annotate(t["name"].strip() or str(t["tid"]), (t["wait"] + 1, t["wake"] + 1),
                        fontsize=7, color=INK2, xytext=(4, 2), textcoords="offset points")
    ax.set_xscale("log")
    ax.set_yscale("log")
    ax.set_xlabel("num_wait (sleeps)", fontsize=9, color=INK2)
    ax.set_ylabel("num_wake (wakeups issued)", fontsize=9, color=INK2)
    style(ax)
    legend(ax, {t["grp"] for t in ts})
    return save(fig, out, "wake-vs-wait.svg")


def fig_cpu_busy(a, out):
    fig, ax = plt.subplots(figsize=(4.6, 2.8))
    x = np.arange(a["ncpu"])
    ax.bar(x, a["busy_cs2"], color=COLORS["main"], width=0.6, label="cs2")
    ax.bar(x, a["busy"] - a["busy_cs2"], bottom=a["busy_cs2"], color=COLORS["other"],
           width=0.6, label="other")
    ax.set_xticks(x)
    ax.set_xlabel("CPU", fontsize=9, color=INK2)
    ax.set_ylabel("busy (%)", fontsize=9, color=INK2)
    ax.set_ylim(0, 100)
    style(ax)
    ax.legend(fontsize=7, frameon=False)
    return save(fig, out, "cpu-busy.svg")


def fig_parallelism(a, out):
    fig, ax = plt.subplots(figsize=(4.6, 2.8))
    x = np.arange(len(a["run_dist"]))
    ax.bar(x, a["run_dist"], color=COLORS["main"], width=0.6)
    ax.set_xticks(x)
    ax.set_xlabel("CPUs running a task at the same time", fontsize=9, color=INK2)
    ax.set_ylabel("time (%)", fontsize=9, color=INK2)
    style(ax)
    return save(fig, out, "parallelism.svg")


def fig_frame_breakdown(fb, classes, out):
    bars = [(f"{th} · {cl}", th, m) for th in ("main", "render") for cl, m in classes][::-1]
    fig, ax = plt.subplots(figsize=(7.5, 0.4 * len(bars) + 1.2))
    for i, (_, th, m) in enumerate(bars):
        left = 0.0
        for c in COMPONENTS:
            v = fb[f"{th} {c}"][m].mean()
            ax.barh(i, v, left=left, color=COMP_COLORS[c], height=0.6, label=c if i == 0 else None)
            left += v
    ax.set_yticks(range(len(bars)), [lbl for lbl, _, _ in bars], fontsize=8)
    ax.set_xlabel("mean time per frame (ms)", fontsize=9, color=INK2)
    style(ax)
    ax.grid(axis="y", visible=False)
    ax.legend(fontsize=7, frameon=False, ncol=len(COMPONENTS), loc="lower center", bbox_to_anchor=(0.5, 1.0))
    return save(fig, out, "frame-breakdown.svg")


# ---------------------------------------------------------------- report

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("capture")
    ap.add_argument("--scmon")
    ap.add_argument("--out")
    ap.add_argument("--keep-db", action="store_true")
    ap.add_argument("--skip-s", type=float, default=1.0,
                    help="leave the first seconds of the trace out of the per-frame breakdown")
    args = ap.parse_args()
    d = Path(args.capture).resolve()
    out = Path(args.out).resolve() if args.out else d / "report"
    out.mkdir(parents=True, exist_ok=True)
    meta = load_meta(d)
    pid = int(meta["pid"])

    db = out / "trace.db"
    con = export_db(d / "trace.pftrace", db)
    a = analyze(con, pid)
    fm = load_markers(d, con)
    fb = frame_breakdown(con, a, fm, args.skip_s) if fm is not None and len(fm["ts"]) > 2 else None
    con.close()
    if not args.keep_db:
        db.unlink()
    gs = group_stats(a)
    mh = load_mangohud(d)
    perf = load_perfstat(d)
    secs = a["secs"]

    md = [f"---\ntitle: CS2 scheduling report — {d.name}\n---\n",
          "```{=html}\n<style>body{max-width:1100px} table{font-size:13px} "
          "img{max-width:100%} td,th{padding:3px 8px}</style>\n```\n"]

    # Overview
    md.append("## Overview\n")
    cs2_cores = sum(t["cores"] for t in a["tasks"])
    if "throttle_pkg_events" in meta:
        throttle = (f"core {meta['throttle_core_events']} ({meta['throttle_core_ms']} core-ms), "
                    f"pkg {meta['throttle_pkg_events']} ({meta['throttle_pkg_ms']} ms)")
        temp = f"{meta.get('temp_start_c', '?')} → {meta.get('temp_end_c', '?')} °C"
    else:
        throttle = temp = "not recorded"
    freq_policy = (f"{meta['cpufreq_driver']} / {meta['governor']} (EPP {meta.get('epp', '?')}), "
                   f"thermald {meta.get('thermald', '?')}" if "governor" in meta else "not recorded")
    if "rapl_pl1_w_min" in meta:
        freq_policy += (f", RAPL PL1 {meta['rapl_pl1_w_start']} → {meta['rapl_pl1_w_end']} W "
                        f"(min {meta['rapl_pl1_w_min']} W)")
    clock = (f"{meta['cpu_bzy_mhz']} MHz while busy, {meta['pkg_w']} W, {meta['pkg_energy_j']} J, "
             f"max {meta['pkg_temp_max_c']} °C (turbostat)" if "cpu_bzy_mhz" in meta else "not recorded")
    lost = 0 if fm is None else int(fm["n"][-1] - fm["n"][0] + 1 - len(fm["n"]))
    markers = "none" if fm is None else f"{len(fm['n']):,} ({lost} lost, {fm['src']})"
    md.append(md_table(["item", "value"], [
        ["capture", d.name], ["scheduler", meta.get("scx_ops", "none").replace("none", "EEVDF")],
        ["kernel", meta.get("kernel", "")], ["cs2 pid", pid], ["trace length", f"{secs:.1f} s"],
        ["CPUs", a["ncpu"]], ["cs2 threads (ran or woke)", len(a["tasks"])],
        ["cs2 CPU cores used", f"{cs2_cores:.2f}"],
        ["CPU frequency policy", freq_policy], ["CPU clock / package power", clock],
        ["thermal throttle during capture", throttle], ["CPU package temp", temp],
        ["frame markers (framemark)", markers],
    ], ["---", "---"]))

    # Frames
    if mh is not None:
        ft = mh["ft"]
        md.append("\n## Frames (MangoHud)\n")
        sm = mh["summary"]
        md.append(md_table(["avg FPS", "1% low FPS", "0.1% low FPS", "frame p50 ms", "p99 ms",
                            "p99.9 ms", "max ms", ">16.7 ms", ">33 ms", "CPU load med %", "GPU load med %"],
                           [[fmt(1000 / ft.mean()), sm.get("1% Min FPS", "-"), sm.get("0.1% Min FPS", "-"),
                             fmt(pct(ft, 50), 2), fmt(pct(ft, 99), 2), fmt(pct(ft, 99.9), 2), fmt(ft.max()),
                             int((ft > 16.7).sum()), int((ft > 33.3).sum()),
                             fmt(np.median(mh["cpu"])), fmt(np.median(mh["gpu"]))]],
                           ["---:"] * 11))
        md.append("\n*1% / 0.1% low: MangoHud summary definition.*\n")
        ts_svg, cdf_svg = fig_frames(mh, out)
        md.append(f"\n![frame time over time]({ts_svg})\n\n![frame time CDF]({cdf_svg})\n")

    if fm is not None and len(fm["ts"]) > 1:
        iv = np.diff(fm["ts"]) / 1e6
        rows = [["framemark (trace)", fmt(1000 / iv.mean()), fmt(pct(iv, 50), 2), fmt(pct(iv, 99), 2),
                 fmt(pct(iv, 99.9), 2), fmt(iv.max()), fmt(pct(fm["dur"] / 1e3, 50))]]
        if mh is not None:
            ft = mh["ft"]
            rows.append(["MangoHud", fmt(1000 / ft.mean()), fmt(pct(ft, 50), 2), fmt(pct(ft, 99), 2),
                         fmt(pct(ft, 99.9), 2), fmt(ft.max()), "-"])
        md.append("\n## Frame markers (framemark)\n")
        md.append(md_table(["source", "FPS", "interval p50 ms", "p99 ms", "p99.9 ms", "max ms",
                            "present call p50 µs"], rows, ["---"] + ["---:"] * 6))
        md.append(f"\n*Interval between consecutive vkQueuePresentKHR calls; {lost} marker(s) lost. "
                  "FPS should match MangoHud within 1% (the two windows differ slightly).*\n")

    # Per-frame breakdown
    if fb is not None:
        iv = fb["interval"]
        classes = [("all", iv >= 0), ("slowest 1%", iv >= pct(iv, 99)), ("slowest 0.1%", iv >= pct(iv, 99.9))]
        md.append("\n## Per-frame breakdown\n")
        md.append(f"Frame = interval between consecutive vkQueuePresentKHR calls of the render thread "
                  f"{fb['render_name']}; main = {fb['main_name']}. A thread's components add up to the frame "
                  "interval. S is split by who ended the sleep: IRQ = hardirq/softirq context or idle (GPU "
                  "fences, timers); other = another process (e.g. Xorg) or unknown. Mean ms per frame; "
                  f"per-frame values in `frames.csv`. The first {args.skip_s:g} s of the trace "
                  f"({fb['skipped']} frames) are left out: tracing start-up stalls frames.\n\n")
        rows = [[th, cl, fmt(iv[m].mean(), 2)] + [fmt(fb[f"{th} {c}"][m].mean(), 2) for c in COMPONENTS]
                for th in ("main", "render") for cl, m in classes]
        md.append(md_table(["thread", "frames", "interval"] + COMPONENTS, rows, ["---", "---"] + ["---:"] * 8))
        md.append(f"\n\n![per-frame breakdown]({fig_frame_breakdown(fb, classes, out)})\n")

        clock = [k for k in ("clock MHz", "request max MHz") if k in fb]
        rows = [[cl, int(m.sum()), fmt(iv[m].mean(), 2), fmt(fb["GlobPool running"][m].mean(), 2),
                 fmt(fb["GlobPool runnable"][m].mean(), 2), fmt(fb["main migrations"][m].mean(), 2),
                 fmt(fb["render migrations"][m].mean(), 2)] + [fmt(np.nanmean(fb[k][m]), 0) for k in clock]
                for cl, m in classes]
        md.append("\n" + md_table(["frames", "n", "interval", "GlobPool running (sum)", "GlobPool runnable (sum)",
                                   "main migrations", "render migrations"] + clock,
                                  rows, ["---"] + ["---:"] * (6 + len(clock))))
        md.append("\n\n*GlobPool: summed over its threads, so it can exceed the interval. "
                  + ("Clock: power/pstate_sample in the frame (freq = APERF/MPERF since that CPU's previous "
                     "sample; request = highest target P-state on any CPU).*\n" if clock
                     else "No CPU clock: the trace has no power/pstate_sample events.*\n"))

        slow = classes[1][1]
        d_iv = iv[slow].mean() - iv.mean()
        rows = []
        for th in ("main", "render"):
            dv = [fb[f"{th} {c}"][slow].mean() - fb[f"{th} {c}"].mean() for c in COMPONENTS]
            rows.append([th, f"{d_iv:+.2f}"] + [f"{v:+.2f} ({v / d_iv * 100:+.0f}%)" for v in dv])
        md.append("\nWhat grows in the slowest 1% (mean minus all-frame mean, ms; share of the extra interval):\n\n"
                  + md_table(["thread", "interval"] + COMPONENTS, rows, ["---"] + ["---:"] * 8))

        top = np.argsort(iv)[::-1][:10]
        cols = ["main running", "main runnable", "main S: GlobPool", "main migrations", "render running",
                "render runnable", "render S: GlobPool", "GlobPool runnable"] + clock
        rows = [[int(fb["frame"][k]), f"{fb['t_s'][k]:.3f}", fmt(iv[k], 2)] + [fmt(fb[c][k], 2 if "MHz" not in c else 0)
                for c in cols] for k in top]
        md.append("\n\nSlowest 10 frames (t = seconds from the first marker):\n\n"
                  + md_table(["frame", "t", "interval"] + cols, rows))

        keys = [k for k, v in fb.items() if isinstance(v, np.ndarray)]
        with open(out / "frames.csv", "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(keys)
            for i in range(len(iv)):
                w.writerow([f"{fb[k][i]:.4f}" if fb[k].dtype.kind == "f" else int(fb[k][i]) for k in keys])

    # System
    md.append("\n## System-wide\n")
    md.append(f"- Time with at least one runnable task waiting for a CPU: **{a['wait_any_pct']:.1f}%**\n"
              f"- Time a cs2 thread was waiting while at least one CPU was idle: "
              f"**{a['idle_while_cs2_waits_pct']:.1f}%** (not a CPU shortage: includes normal wakeup-to-run "
              f"latency and placement on a busy CPU while another is idle)\n")
    md.append(f"\n![per-CPU busy]({fig_cpu_busy(a, out)}) ![parallelism]({fig_parallelism(a, out)})\n")
    md.append("\nTop processes by CPU:\n\n" + md_table(
        ["process", "cores"],
        [[Path(p).name if "/" in p else p, f"{c:.2f}"] for p, c in a["procs"].most_common(10)]))

    # Groups
    md.append("\n\n## Task groups\n")
    md.append(f"![cores per group]({fig_cores(gs, out)})\n\n")
    rows = []
    for g in GROUPS:
        if g not in gs:
            continue
        s, r = gs[g]["slices"], gs[g]["rq"]
        rows.append([g, gs[g]["n"], f"{gs[g]['cores']:.2f}", fmt(gs[g]["sched"] / secs, 0),
                     fmt(gs[g]["mig"] / secs, 0), fmt(gs[g]["wake"] / secs, 0), fmt(gs[g]["wait"] / secs, 0),
                     fmt(pct(s, 50)), fmt(pct(s, 99)), fmt(pct(r, 50)), fmt(pct(r, 99)),
                     fmt(r.max() if len(r) else 0, 0), f"{gs[g]['rq_share']:.1f}"])
    md.append(md_table(["group", "threads", "cores", "sched/s", "mig/s", "wake/s", "wait/s",
                        "run p50 us", "run p99 us", "runnable p50 us", "runnable p99 us",
                        "runnable max us", "runnable %"], rows))
    md.append("\n\n*wake/s: wakeups this group issued (task context only). wait/s: times it went to sleep. "
              "runnable %: runnable time / (runnable + running).*\n")
    md.append(f"\n![runtime CDF]({fig_cdf(gs, 'slices', 'runtime per schedule (us)', 'runtime-cdf.svg', out)}) "
              f"![runnable CDF]({fig_cdf(gs, 'rq', 'runnable delay (us)', 'runnable-cdf.svg', out)})\n")

    # Tasks
    md.append("\n## Tasks\n")
    md.append(f"![avg runtime per task]({fig_runtime_curve(a['tasks'], out)}) "
              f"![wake vs wait]({fig_wake_wait(a['tasks'], out)})\n")
    ws = [t for t in a["tasks"] if t["sched"] >= 50]
    if len(ws) > 2:
        pcc = np.corrcoef(np.log1p([t["wake"] for t in ws]), np.log1p([t["wait"] for t in ws]))[0, 1]
        md.append(f"\n*PCC(log num_wake, log num_wait) over {len(ws)} tasks with >=50 schedules: {pcc:.2f}*\n")
    rows = [[t["tid"], t["name"].strip() or "-", t["grp"], fmt(t["cpu_ms"], 0), f"{t['cores']:.3f}",
             fmt(t["sched"]), fmt(t["mig"]), fmt(t["wake"]), fmt(t["wait"]), fmt(t["run_avg"]),
             fmt(t["rq_p50"]), fmt(t["rq_p99"]), fmt(t["rq_max"], 0), f"{t['rq_share']:.1f}"]
            for t in a["tasks"] if t["sched"] >= 10]
    hidden = sum(1 for t in a["tasks"] if t["sched"] < 10)
    if hidden:
        md.append(f"\n*{hidden} threads with fewer than 10 schedules are omitted.*\n")
    md.append("\n" + md_table(["tid", "name", "group", "cpu ms", "cores", "num_sched", "num_mig",
                               "num_wake", "num_wait", "run avg us", "runnable p50 us",
                               "runnable p99 us", "runnable max us", "runnable %"],
                              rows, ["---:", "---", "---"] + ["---:"] * 11))

    # Waker-waiter
    md.append("\n\n## Waker → wakee\n")
    trace = str(d / "trace.pftrace")
    for suffix, extra in (("grouped", ["--groups"]), ("threads", [])):
        subprocess.run(["python3", str(HERE / "wakegraph.py"), trace, str(out / f"wake-{suffix}"), "50"] + extra,
                       check=True, capture_output=True)
        for ext in ("dot", "png"):
            (out / f"wake-{suffix}.{ext}").unlink(missing_ok=True)
    md.append("Edges >= 50/s; width ~ log rate. IRQ = woken from hardirq/softirq context or by idle.\n\n"
              "![grouped](wake-grouped.svg)\n\n![threads](wake-threads.svg)\n")

    def who(u):
        if u == "IRQ":
            return "IRQ"
        t = a["threads"][u]
        if u in a["cs2"]:
            return f"{t['name'].strip() or 'cs2'} [{t['tid']}]"
        return f"{Path(t['pname']).name or t['name']} ({t['name']}) [{t['tid']}]"

    total = sum(a["edges"].values())
    rows = [[who(w), who(e), fmt(n / secs, 0), f"{n / total * 100:.1f}"]
            for (w, e), n in a["edges"].most_common(25)]
    md.append("\nTop 25 waker → wakee edges into cs2 threads:\n\n" +
              md_table(["waker", "wakee", "per s", "% of cs2 wakeups"], rows, ["---", "---", "---:", "---:"]))
    src = Counter()
    for (w, e), n in a["edges"].items():
        kind = "IRQ context" if w == "IRQ" else ("cs2 thread" if w in a["cs2"] else "other process")
        src[(a["threads"][e]["grp"], kind)] += n
    rows = []
    for g in GROUPS:
        tot = sum(v for (gg, _), v in src.items() if gg == g)
        if tot:
            rows.append([g, fmt(tot / secs, 0)] + [f"{src[(g, k)] / tot * 100:.1f}"
                                                  for k in ("cs2 thread", "IRQ context", "other process")])
    md.append("\n\nWho wakes each group:\n\n" + md_table(
        ["wakee group", "wakeups/s", "by cs2 thread %", "IRQ context %", "other process %"], rows))

    # Syscalls
    if args.scmon:
        calls, per_thread = load_scmon(args.scmon)
        tot = sum(calls.values())
        md.append(f"\n\n## System calls (scmon: {args.scmon})\n")
        md.append(md_table(["syscall", "count", "%"],
                           [[k, fmt(v), f"{v / tot * 100:.2f}"] for k, v in calls.most_common(15)]))
        tid2 = {str(t["tid"]): t for t in a["tasks"]}
        rows = []
        for tid, c in sorted(per_thread.items(), key=lambda kv: -sum(kv[1].values()))[:12]:
            t = tid2.get(tid)
            rows.append([tid, (t["name"].strip() or "-") if t else "?", t["grp"] if t else "?",
                         fmt(sum(c.values())), ", ".join(f"{k} {v / sum(c.values()) * 100:.0f}%"
                                                        for k, v in c.most_common(3))])
        md.append("\n\nBusiest threads by syscall count (tids match this trace only if same game process):\n\n"
                  + md_table(["tid", "name", "group", "calls", "top syscalls"], rows,
                             ["---:", "---", "---", "---:", "---"]))

    # perf stat
    if perf:
        el = perf.get("elapsed", secs)
        md.append("\n\n## perf stat (cs2 process)\n")
        md.append(md_table(["IPC", "cache miss %", "Gcycles/s", "ctx-sw/s", "migrations/s", "branch-miss/s (M)"],
                           [[f"{perf['instructions'] / perf['cycles']:.2f}",
                             f"{perf['cache-misses'] / perf['cache-references'] * 100:.1f}",
                             f"{perf['cycles'] / el / 1e9:.2f}", fmt(perf["context-switches"] / el, 0),
                             fmt(perf["cpu-migrations"] / el, 0), f"{perf['branch-misses'] / el / 1e6:.1f}"]],
                           ["---:"] * 6))

    (out / "report.md").write_text("\n".join(md) + "\n")
    subprocess.run(["pandoc", "--standalone", "--toc", "report.md", "-o", "report.html"],
                   cwd=out, check=True)
    print(f"report: {out / 'report.html'}")


if __name__ == "__main__":
    main()
