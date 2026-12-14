#!/usr/bin/env python3
"""Read a framemark frame log (/dev/shm/framemark-<pid>.bin, written by the layer).

  extract.py LOG [start_ns end_ns]   CSV frame,begin_ns,dur_ns,tid (CLOCK_BOOTTIME window) to stdout
  extract.py LOG --summary           record count and recent FPS
"""
import sys
import time

import numpy as np

REC = np.dtype([("frame", "<u8"), ("begin_ns", "<u8"), ("dur_ns", "<u4"), ("tid", "<u4")])


def read(path):
    raw = open(path, "rb").read()
    if raw[:8] != b"FRMARK01":
        sys.exit(f"{path}: not a framemark log")
    rec_size, cap = np.frombuffer(raw, "<u4", 2, 8)
    if rec_size != REC.itemsize:
        sys.exit(f"{path}: record size {rec_size}, expected {REC.itemsize}")
    r = np.frombuffer(raw, REC, int(cap), 64)
    r = r[r["frame"] > 0]
    return r[np.argsort(r["frame"])]


def main():
    if len(sys.argv) not in (2, 3, 4):
        sys.exit(__doc__)
    r = read(sys.argv[1])
    if sys.argv[2:] == ["--summary"]:
        if not len(r):
            print("0 frames")
            return
        last = int(r["begin_ns"][-1])
        recent = int((r["begin_ns"] > last - 1_000_000_000).sum())
        lost = int(r["frame"][-1] - r["frame"][0] + 1 - len(r))
        age = (time.clock_gettime_ns(time.CLOCK_BOOTTIME) - last) / 1e9
        print(f"{len(r)} frames (#{r['frame'][0]}..#{r['frame'][-1]}, {lost} missing), "
              f"{recent} FPS in the last second logged, last frame {age:.1f} s ago")
        return
    if len(sys.argv) == 4:
        lo, hi = int(sys.argv[2]), int(sys.argv[3])
        r = r[(r["begin_ns"] >= lo) & (r["begin_ns"] <= hi)]
    out = ["frame,begin_ns,dur_ns,tid"]
    out += [f"{f},{b},{d},{t}" for f, b, d, t in r.tolist()]
    print("\n".join(out))


if __name__ == "__main__":
    main()
