#!/usr/bin/env python3
"""Usage: batch_check.py <batch dir>   (cs2_batch.sh runs it at the end and saves check.txt)

Flags runs of a cs2_batch.sh batch whose measuring conditions differ from the rest, so that a paired
(by round) comparison does not mix them up. Checked per run:

  WORK  CS2's own work per frame (perf stat instructions / frames) is more than 5% away from the
        usual level of that config. Same scene, any scheduler: a shift means the game did something
        else (it moved between ~56M and ~97M within one night).
  PL1   RAPL PL1 at the start is more than 10 W below the highest start in the batch: thermald had
        lowered it after a hot run, so this run started power-limited (cs2_batch.sh -P waits for it).
  NICE  CS2's VKRenderThread nice differs from the batch start (configs without @nice), or the batch
        started with a CS2 that was already reniced (CS2 itself uses -10).
  BG    The number of background-load threads differs from the rest of the batch.

A round is "mixed" when its runs do not share one WORK level (some flagged, or flagged in opposite
directions), or when a run in it has a NICE or BG flag: compare its runs with care. A round whose runs
are all shifted the same way is "shifted": paired differences hold, absolute values do not.
Older batches without the new runs.csv columns fall back to perfstat.txt and meta.txt.
"""
import csv
import re
import statistics as st
import sys
from collections import Counter, defaultdict
from pathlib import Path

WORK_TOL = 0.05   # relative distance from the config's usual instructions per frame
PL1_TOL = 10      # W below the batch's highest PL1 at start


def num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def meta(d):
    try:
        return dict(l.rstrip("\n").split("=", 1) for l in open(d / "meta.txt") if "=" in l)
    except OSError:
        return {}


def perf(d):
    out = {}
    try:
        for l in open(d / "perfstat.txt"):
            m = re.match(r"\s*([\d,]+)\s+(\S+)", l)
            if m:
                out[m.group(2)] = int(m.group(1).replace(",", ""))
    except OSError:
        pass
    return out


def clusters(vals):
    """Candidate levels: (number of runs within WORK_TOL of v, their median) for each run v."""
    out = {}
    for v in vals:
        grp = [w for w in vals if abs(w / v - 1) <= WORK_TOL]
        out[round(st.median(grp), 3)] = len(grp)
    return out


def usual_levels(by_sched):
    """Per config, the level most of its runs sit near. A tie (e.g. 2 runs high, 2 low) goes to the
    candidate closest to the other configs' levels, since a shift of CS2's work hits every config."""
    cand = {s: clusters(v) for s, v in by_sched.items() if v}
    lvl, tied = {}, []
    for s, c in cand.items():
        top = max(c.values())
        best = [m for m, n in c.items() if n == top]
        if len(best) == 1:
            lvl[s] = best[0]
        else:
            tied.append((s, best))
    for s, best in tied:
        ref = st.median(lvl.values()) if lvl else st.median(by_sched[s])
        lvl[s] = min(best, key=lambda m: abs(m / ref - 1))
    return lvl


def main(b):
    b = Path(b)
    batch = dict(l.rstrip("\n").split("=", 1) for l in open(b / "batch.txt") if "=" in l)
    niced = {k.split(".")[1] for k in batch if k.startswith("sched.") and k.endswith(".cs2_nice")}
    rnice0 = batch.get("cs2_render_nice_start", "").split(" ")[0] or None
    runs, skipped = [], []
    for r in csv.DictReader(open(b / "runs.csv")):
        if r["status"] != "ok":
            skipped.append(f"{r['run']} {r['sched']} r{r['iter']}: {r['status']}")
            continue
        d = b / r["dir"]
        m, p = meta(d), perf(d)
        frames = num(r.get("frames"))
        ipf = num(r.get("ins_per_frame_m"))
        if ipf is None and frames and p.get("instructions"):
            ipf = p["instructions"] / frames / 1e6
        cores = num(r.get("cs2_cores")) or num(m.get("cs2_cores"))
        est = False
        if cores is None and p.get("cycles") and num(r.get("cpu_bzy_mhz")):
            cores = p["cycles"] / float(m.get("duration_s", 60)) / (float(r["cpu_bzy_mhz"]) * 1e6)
            est = True
        runs.append(dict(run=int(r["run"]), sched=r["sched"], it=int(r["iter"]), ipf=ipf,
                         ipc=num(r.get("ipc")) or (p["instructions"] / p["cycles"] if p.get("cycles") else None),
                         pl1=num(r.get("pl1_start_w")) or num(m.get("rapl_pl1_w_start")),
                         wait=r.get("pl1_wait_s") or m.get("pl1_wait_s") or "",
                         rnice=r.get("cs2_render_nice") or m.get("cs2_render_nice"),
                         bg=num(r.get("bg_threads")) if r.get("bg_threads") else num(m.get("bg_threads_start")),
                         cores=cores, est=est, bgc=num(r.get("bg_cores")) or num(m.get("bg_cores")),
                         thr=r.get("throttle_core", ""), low1=None, flags=[]))
    if not runs:
        print(f"{b.name}: no captured runs"); return

    # WORK: per config, distance from its usual level
    lvl = usual_levels({s: [x["ipf"] for x in runs if x["sched"] == s and x["ipf"]]
                        for s in {x["sched"] for x in runs}})
    for x in runs:
        if x["ipf"] and x["sched"] in lvl:
            dev = x["ipf"] / lvl[x["sched"]] - 1
            x["dev"] = dev
            if abs(dev) > WORK_TOL:
                x["flags"].append(f"WORK{dev:+.0%}")
    # PL1 at start
    pl1s = [x["pl1"] for x in runs if x["pl1"]]
    pl1max = max(pl1s) if pl1s else None
    for x in runs:
        if pl1max and x["pl1"] and x["pl1"] < pl1max - PL1_TOL:
            x["flags"].append(f"PL1 {x['pl1']:.0f}W")
    # NICE
    for x in runs:
        if x["sched"] not in niced and rnice0 and x["rnice"] not in (None, "", "na") and x["rnice"] != rnice0:
            x["flags"].append(f"NICE {x['rnice']}")
    # BG
    bgs = [x["bg"] for x in runs if x["bg"] is not None]
    bgmode = Counter(bgs).most_common(1)[0][0] if bgs else None
    for x in runs:
        if bgmode is not None and x["bg"] is not None and x["bg"] != bgmode:
            x["flags"].append(f"BG {x['bg']:.0f} threads")

    print(f"== {b.name}: {len(runs)} runs checked" + (f", {len(skipped)} not captured" if skipped else ""))
    if rnice0 and rnice0 != "-10":
        print(f"!! CS2 VKRenderThread nice was {rnice0} at batch start (CS2's own value is -10): "
              "every run measured a reniced CS2")
    elif not rnice0:
        print("   (no CS2 nice record: batch made before 2026-12-05)")
    print(f"   {'run':>3} {'sched':16s} {'rnd':>3} {'ins/frame':>9} {'vs usual':>8} {'IPC':>5} {'CS2 cores':>9} "
          f"{'bg cores':>8} {'PL1 start':>9} {'wait':>5}  flags")
    def fmt(v, f):
        return "-" if v is None else format(v, f)

    for x in sorted(runs, key=lambda x: x["run"]):
        dev = fmt(x.get("dev"), "+.1%")
        ipf = fmt(x["ipf"], ".1f") + ("M" if x["ipf"] else "")
        cores = fmt(x["cores"], ".2f") + ("~" if x["est"] else "")
        pl1 = fmt(x["pl1"], ".0f") + (" W" if x["pl1"] else "")
        print(f"   {x['run']:>3} {x['sched']:16s} {x['it']:>3} {ipf:>9} {dev:>8} {fmt(x['ipc'], '.2f'):>5} "
              f"{cores:>9} {fmt(x['bgc'], '.2f'):>8} {pl1:>9} {x['wait'] or '-':>5}  {', '.join(x['flags'])}")
    if any(x["est"] for x in runs):
        print("   ~ = estimated from perf cycles / turbostat Bzy_MHz (no cs2_cores record)")
    print("   usual instructions per frame: " + ", ".join(f"{s} {v:.1f}M" for s, v in sorted(lvl.items())))

    # Rounds
    print("   rounds:")
    by = defaultdict(list)
    for x in runs:
        by[x["it"]].append(x)
    bad = []
    for it in sorted(by):
        rs = by[it]
        w = [x for x in rs if any(f.startswith("WORK") for f in x["flags"])]
        signs = {x["dev"] > 0 for x in w}
        other = [f"{x['sched']} {f}" for x in rs for f in x["flags"] if f.startswith(("NICE", "BG"))]
        if (w and len(w) < len(rs)) or len(signs) > 1 or other:
            why = [f"{x['sched']} {f}" for x in w for f in x["flags"] if f.startswith("WORK")] + other
            print(f"     round {it}: MIXED ({'; '.join(why)}) -> paired differences in this round are not comparable")
            bad.append(it)
        elif w:
            print(f"     round {it}: shifted (all runs {'+' if signs.pop() else '-'}, work level differs from "
                  "other rounds) -> paired differences hold, absolute values do not")
        else:
            print(f"     round {it}: ok")
    if pl1s:
        print(f"   PL1 at start: {min(pl1s):.0f}-{pl1max:.0f} W"
              + (" (all below 100 W: this box reaches 115 W only when cool; an uncapped CS2 keeps it low, equally for every config)" if pl1max < 100 else ""))
    low = [x for x in runs if any(f.startswith("PL1") for f in x["flags"])]
    if low:
        cnt = Counter(x["sched"] for x in low)
        print(f"   PL1: {len(low)} runs started >{PL1_TOL} W below the batch's highest start ({pl1max:.0f} W): "
              + ", ".join(f"{s} {n}" for s, n in cnt.most_common())
              + ("" if any(x["wait"] for x in runs) else ". Use cs2_batch.sh -P to wait for it"))
    for s in skipped:
        print(f"   not captured: {s}")
    print(f"   verdict: {len(bad)} of {len(by)} rounds mixed" + (f" ({', '.join(map(str, bad))})" if bad else ""))


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__); sys.exit(1)
    main(sys.argv[1])
