# Usage: python3 greedy_report.py <greedy_* dir>
# Summarize greedy_check.sh output: greedy-flag share per task group (scx_lavd sched samples),
# sys_stat (avg_svc_time_iwgt, lat_cri threshold), nr_preempt, and wl_sleeper wake latency.
import glob, json, os, re, statistics as st, sys
from collections import defaultdict

D = sys.argv[1]
COLS = ["MSEQ", "PID", "COMM", "STAT", "CPU", "PRV_CPU", "SUG_CPU", "WKER_PID", "WKER_COMM", "SLC_NS",
        "SLC_USED_NS", "LAT_CRI", "AVG_LC", "ST_PRIO", "RERNBL_NS", "RESCHD_NS", "RUN_FREQ", "RUN_TM_NS",
        "WAIT_FREQ", "WAKE_FREQ", "PERF_CRI", "THR_PC", "CPUFREQ", "CPU_UTIL", "CPU_IUTIL", "STEAL_UTIL",
        "STEAL_IUTIL", "DPIN_UTIL", "DPIN_IUTIL", "NR_ACT", "DSQ_ID", "DSQ_LAT_NS", "LAT_HDR", "VLN_TH",
        "TSK_UTIL", "NRM_LC", "HEAT", "WARM_CPU"]


def samples(path):
    rows = []
    for line in open(path, errors="replace"):
        line = re.sub(r"\x1b\[[0-9;]*m", "", line)
        if not re.match(r"^\|\s*\d", line):
            continue
        f = [x.strip() for x in line.strip().strip("|").split("|")]
        if len(f) == len(COLS):
            rows.append(dict(zip(COLS, f)))
    return rows


def group(comm):
    if comm in ("wl_sleeper", "wl_hog"):
        return comm
    if re.match(r"(kworker|rcu_|ksoftirqd|migration|kthreadd|irq/|watchdog|cpuhp|idle_inject)", comm):
        return "kthreads"
    return "other"


def find(o, key):
    if isinstance(o, dict):
        if key in o:
            return o
        o = list(o.values())
    if isinstance(o, list):
        for v in o:
            r = find(v, key)
            if r is not None:
                return r
    return None


def sysstat(path):
    try:
        return find(json.load(open(path)), "avg_svc_time_iwgt")
    except Exception:
        return None


def lat(path):
    t = open(path).read().split()
    return {t[i]: float(t[i + 1]) for i in range(len(t) - 1) if not re.match(r"^-?[\d.]+$", t[i])
            and re.match(r"^-?[\d.]+$", t[i + 1])}


cfgs = sorted({os.path.basename(p).split("_r")[0] for p in glob.glob(f"{D}/*_r*")})
print(open(f"{D}/meta.txt").read())

print("== greedy flag (STAT[3]=='G') share of sched samples, median lat_cri")
for cfg in [c for c in cfgs if c != "eevdf"]:
    for ph in ("idle", "B"):
        by = defaultdict(list)
        for p in sorted(glob.glob(f"{D}/{cfg}_r*.{ph}.samples.txt")):
            for r in samples(p):
                by[group(r["COMM"])].append(r)
        allr = [r for g in by.values() for r in g]
        if not allr:
            continue
        cells = []
        for g in ("wl_sleeper", "wl_hog", "kthreads", "other"):
            rs = by.get(g, [])
            if rs:
                gp = sum(r["STAT"][3] == "G" for r in rs) / len(rs) * 100
                lc = st.median(int(r["LAT_CRI"]) for r in rs)
                cells.append(f"{g} n={len(rs)} G={gp:.0f}% lc={lc:.0f}")
        gp_all = sum(r["STAT"][3] == "G" for r in allr) / len(allr) * 100
        print(f"{cfg:5} {ph:4} all n={len(allr)} G={gp_all:.0f}% | " + " | ".join(cells))

print("\n== sys_stat at end of each phase")
for p in sorted(glob.glob(f"{D}/*.sysstat.json")):
    s = sysstat(p)
    if s:
        print(f"{os.path.basename(p):28} avg_svc_time_iwgt={s['avg_svc_time_iwgt']:>12} "
              f"avg_lat_cri={s.get('avg_lat_cri')} thr_lat_cri={s.get('thr_lat_cri')} "
              f"max_lat_cri={s.get('max_lat_cri')} nr_sched={s.get('nr_sched')} nr_preempt={s.get('nr_preempt')}")
    else:
        print(f"{os.path.basename(p):28} (not found)")

print("\n== wl_sleeper wake latency, phase A (no sampler), per round")
keys = ["mean", "p50", "p90", "p99", "p99.9", "max", "rq_wait_per_wake_us"]
for cfg in cfgs:
    runs = [lat(p) for p in sorted(glob.glob(f"{D}/{cfg}_r*.A.lat.txt"))]
    for i, r in enumerate(runs, 1):
        print(f"{cfg:5} r{i} " + " ".join(f"{k}={r.get(k, float('nan')):.1f}" for k in keys))
    if len(runs) > 1:
        print(f"{cfg:5} med " + " ".join(f"{k}={st.median(r.get(k, float('nan')) for r in runs):.1f}"
                                         for k in keys))
