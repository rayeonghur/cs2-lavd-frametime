# Usage: python3 workload_per_frame.py <batch dir> [...]
# Per run: CS2 instructions per frame, IPC, and CS2 cores used (perf stat cycles / duration / turbostat Bzy_MHz),
# to spot runs where CS2's own work per frame changed (same scene, any scheduler).
import csv, re, sys
from pathlib import Path

for b in map(Path, sys.argv[1:]):
    print(b.name)
    for r in csv.DictReader(open(b / "runs.csv")):
        d = b / Path(r["dir"]).name
        meta = dict(l.strip().split("=", 1) for l in open(d / "meta.txt") if "=" in l)
        p = {}
        for l in open(d / "perfstat.txt"):
            m = re.match(r"\s*([\d,]+)\s+(\S+)", l)
            if m:
                p[m.group(2)] = int(m.group(1).replace(",", ""))
        fr, dur = int(r["frames"] or 0), float(meta.get("duration_s", 60))
        if not fr or "instructions" not in p:
            continue
        cores = p["cycles"] / dur / (float(r["cpu_bzy_mhz"]) * 1e6)
        print(f"  {r['run']:>3} {r['sched']:16s} ins/frame {p['instructions'] / fr / 1e6:6.1f}M  "
              f"IPC {p['instructions'] / p['cycles']:.2f}  CS2 cores {cores:.2f}  FPS {fr / dur:6.1f}  "
              f"FPS/core {fr / dur / cores:5.1f}  start {meta.get('temp_start_c', '?')} C  pl1 {meta.get('rapl_pl1_w_start', '?')}/{r['pl1_min_w']} W")
