# Usage: slowanalyze.py <trace batch dir> [sched,sched,...]   (after slowframes.py on each run)
# Attributes each run's slowest 1% frames to causes
import csv, sys, numpy as np
from pathlib import Path
from collections import Counter, defaultdict
B = Path(sys.argv[1])
S = tuple(sys.argv[2].split(",")) if len(sys.argv) > 2 else ("eevdf", "lavd", "lavd_nofreq")
MC = ["run", "rq", "S GlobPool", "S render", "S helper", "S rworker", "S irq", "S other", "D"]
RC = ["run", "rq", "S GlobPool", "S main", "S rworker", "S helper", "S irq", "S other", "D"]
def load(f):
    r = list(csv.DictReader(open(f))); return {k: np.array([float(x[k]) for x in r]) for k in r[0]}
agg = {s: defaultdict(list) for s in S}
for s in S:
    for f in sorted(B.glob(f"{s}_r*/slowframes.csv")):
        c = load(f); iv = c["interval"]
        msum = sum(c[f"main {k}"] for k in MC)
        c["main gap"] = iv - msum   # time in no classified state (gaps in thread_state)
        slow = iv >= np.percentile(iv, 99)
        med = {k: np.nanmedian(v) for k, v in c.items()}
        clk = np.where(np.isnan(c["clock"]), med["clock"], c["clock"])
        cyc = c["main run"] * clk / 1e3; medcyc = np.nanmedian(cyc)
        work = (cyc - medcyc) / med["clock"] * 1e3          # ms of extra main run from more cycles
        clockp = c["main run"] - cyc / med["clock"] * 1e3    # ms of extra main run from lower clock
        ts = c["t_s"][slow]
        near = np.array([np.any((np.abs(ts - x) < 0.1) & (ts != x)) for x in ts])
        agg[s]["near"].append(near); agg[s]["nslow"].append(slow.sum())
        gaps = np.diff(np.sort(ts)); agg[s]["events"].append(1 + int(np.sum(gaps > 0.1)) if len(ts) else 0)
        for i in np.where(slow)[0]:
            ex = {"main work (more cycles)": work[i], "main clock (lower GHz)": clockp[i], "main CPU wait": c["main rq"][i] - med["main rq"],
                  "main waits GlobPool": c["main S GlobPool"][i] - med["main S GlobPool"],
                  "main waits render": c["main S render"][i] - med["main S render"],
                  "main waits helper/rworker": c["main S helper"][i] + c["main S rworker"][i] - med["main S helper"] - med["main S rworker"],
                  "main long sleep (irq/other/D)": c["main S irq"][i] + c["main S other"][i] + c["main D"][i] - med["main S irq"] - med["main S other"] - med["main D"],
                  "unclassified (trace gap)": c["main gap"][i] - np.median(c["main gap"])}
            dom = max(ex, key=ex.get)
            agg[s]["dom"].append(dom); agg[s]["iv"].append(iv[i]); agg[s]["ivx"].append(iv[i] - med["interval"])
            for k, v in ex.items(): agg[s]["ex " + k].append(v)
            agg[s]["clock"].append(c["clock"][i]); agg[s]["medclock"].append(med["clock"])
            if dom == "main waits render":
                rx = {"render work": c["render run"][i] - med["render run"], "render CPU wait": c["render rq"][i] - med["render rq"],
                      "render waits GlobPool": c["render S GlobPool"][i] - med["render S GlobPool"],
                      "render waits workers": c["render S rworker"][i] - med["render S rworker"],
                      "render waits main": c["render S main"][i] - med["render S main"],
                      "render waits irq/other (GPU/Xorg)": c["render S irq"][i] + c["render S other"][i] + c["render S helper"][i] - med["render S irq"] - med["render S other"] - med["render S helper"]}
                agg[s]["rdom"].append(max(rx, key=rx.get))
                for k, v in rx.items(): agg[s]["rex " + k].append(v)
for s in S:
    a = agg[s]; n = len(a["dom"]); ivx = np.mean(a["ivx"])
    near = np.concatenate(a["near"])
    print(f"\n===== {s}: {n} slow frames (>= run p99), interval mean {np.mean(a["iv"]):.2f} / median {np.median(a["iv"]):.2f} ms (mean +{ivx:.2f}, median +{np.median(a["ivx"]):.2f}); "
          f"{near.mean()*100:.0f}% within 100 ms of another slow frame; {sum(a['events'])} separate events")
    print("  dominant cause:", "  ".join(f"{k} {v/n*100:.0f}%" for k, v in Counter(a["dom"]).most_common()))
    print("  mean excess (ms) / share of extra interval:")
    for k in ("main work (more cycles)", "main clock (lower GHz)", "main CPU wait", "main waits GlobPool", "main waits render", "main waits helper/rworker", "main long sleep (irq/other/D)", "unclassified (trace gap)"):
        v = np.mean(a["ex " + k]); md = np.median(a["ex " + k]); print(f"     {k:30} mean {v:+6.2f} ({v/ivx*100:+4.0f}%)  median {md:+6.2f}")
    if a["rdom"]:
        m = len(a["rdom"])
        print(f"  when main waited for render ({m} frames), render's dominant:", "  ".join(f"{k} {v/m*100:.0f}%" for k, v in Counter(a["rdom"]).most_common()))
        print("     render mean excess:", "  ".join(f"{k} {np.mean(a['rex ' + k]):+.2f}" for k in ("render work", "render CPU wait", "render waits GlobPool", "render waits workers", "render waits main", "render waits irq/other (GPU/Xorg)")))
    cl = np.array(a["clock"]); print(f"  slow-frame clock: median {np.nanmedian(cl):.0f} MHz (run median {np.median(a['medclock']):.0f}); <3 GHz {np.nanmean(cl < 3000)*100:.0f}%")
    big = np.array(a["iv"]) > 16.7
    print(f"  frames > 16.7 ms: {big.sum()}  dominant: " + "  ".join(f"{k} {v}" for k, v in Counter(np.array(a['dom'])[big]).most_common()))
