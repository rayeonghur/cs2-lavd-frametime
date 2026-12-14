#!/usr/bin/env python3
"""Usage: latcri_peaks.py <samples.txt> [cs2 main tid]
sqrt(lat_cri) per thread group from scx_lavd --monitor-sched-samples. A missing wake boost
(x129) shows up as a second peak exactly log2(129) = 7 below the main one. Prints, per group,
the two most common rounded sqrt(lat_cri) values and the share of samples >= 5 below the top peak."""
import re, sys
from collections import Counter, defaultdict
from math import isqrt
COLS = 38; I_PID, I_COMM, I_LC = 1, 2, 11
tid = int(sys.argv[2]) if len(sys.argv) > 2 else -1
by = defaultdict(list)
for line in open(sys.argv[1], errors="replace"):
    line = re.sub(r"\x1b\[[0-9;]*m", "", line)
    if not re.match(r"^\|\s*\d", line): continue
    f = [x.strip() for x in line.strip().strip("|").split("|")]
    if len(f) != COLS: continue
    pid, comm, lc = int(f[I_PID]), f[I_COMM], int(f[I_LC])
    g = "cs2 main" if pid == tid else next((p + "*" for p in ("GlobPool", "VKRender") if comm.startswith(p)),
                                           (comm if comm == "cs2" else re.sub(r"[/:]\d+.*$|\d+$", "", comm) or comm))
    by[g].append(isqrt(lc))
print(f"== {sys.argv[1]}: {sum(map(len, by.values()))} samples")
print(f"{'group':18} {'n':>6} {'peak':>5} {'2nd':>5} {'gap':>4} {'low%':>5}")
order = ["cs2 main", "GlobPool*", "VKRender*"] + [k for k, v in sorted(by.items(), key=lambda x: -len(x[1]))
                                                  if k not in ("cs2 main", "GlobPool*", "VKRender*")][:8]
for g in order:
    v = by.get(g)
    if not v: continue
    c = Counter(v); top = max(c, key=lambda k: (c[k], k))
    # second peak: most common value at least 3 away from the top one
    rest = {k: n for k, n in c.items() if abs(k - top) >= 3}
    sec = max(rest, key=lambda k: (rest[k], k)) if rest else None
    hi = max(k for k in c if c[k] >= 0.1 * c[top])   # upper peak among the big bins
    low = sum(n for k, n in c.items() if k <= hi - 5) / len(v) * 100
    print(f"{g[:18]:18} {len(v):6} {top:5} {sec if sec is not None else '-':>5} "
          f"{(abs(top - sec) if sec is not None else '-'):>4} {low:5.1f}")
