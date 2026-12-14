#!/usr/bin/env python3
"""Set the EEVDF custom slice of every thread of a process (sched_setattr sched_runtime).

Usage: cs2_slice.py <slice_us> [pid]   (pid defaults to the running cs2; 0 = default slice)

EEVDF (6.12+) takes sched_runtime of SCHED_OTHER as the task's slice (clamped 0.1-100 ms). With
PREEMPT_SHORT, a waking task with a shorter slice preempts the running one instead of waiting
for its slice to end (RUN_TO_PARITY). Under 8 CPU hogs this did not help CS2 (1% low 34.9 -> 35.6),
while nice -10 did (-> 49.1): with one hog per CPU the share, not the wake-up order, is short.
Each thread keeps its nice. Prints "<threads set>/<threads>". Needs root for other users' tasks.
"""
import ctypes, os, subprocess, sys

SYS_sched_setattr = 314  # x86_64
SCHED_OTHER = 0


class SchedAttr(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("sched_policy", ctypes.c_uint32),
                ("sched_flags", ctypes.c_uint64), ("sched_nice", ctypes.c_int32),
                ("sched_priority", ctypes.c_uint32), ("sched_runtime", ctypes.c_uint64),
                ("sched_deadline", ctypes.c_uint64), ("sched_period", ctypes.c_uint64)]


def main():
    us = int(sys.argv[1])
    pid = int(sys.argv[2]) if len(sys.argv) > 2 else int(
        subprocess.check_output(["pgrep", "-xo", "cs2"]).split()[0])
    libc = ctypes.CDLL(None, use_errno=True)
    ok = total = 0
    for tid in os.listdir(f"/proc/{pid}/task"):
        total += 1
        try:
            nice = os.getpriority(os.PRIO_PROCESS, int(tid))  # per thread on Linux
        except OSError:
            continue
        a = SchedAttr(ctypes.sizeof(SchedAttr), SCHED_OTHER, 0, nice, 0, us * 1000, 0, 0)
        if libc.syscall(SYS_sched_setattr, int(tid), ctypes.byref(a), 0) == 0:
            ok += 1
    print(f"{ok}/{total}")


if __name__ == "__main__":
    main()
