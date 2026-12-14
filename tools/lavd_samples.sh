#!/usr/bin/env bash
# Usage: lavd_samples.sh <out.txt> <secs> [scx_lavd options...]
# Start the patched scx_lavd ($LAVD_BIN) with the given options, record its per-task scheduling samples
# (--monitor-sched-samples: lat_cri, greedy flag, slice, ...) for <secs> s, then stop it.
# Run while the workload (CS2 demo) plays. Parse with analysis/lavd_samples.py.
set -euo pipefail
. "$(dirname "$0")/env.sh"
OUT="$1"; SECS="$2"; shift 2
BIN="$LAVD_BIN"
[ "$(cat /sys/kernel/sched_ext/state)" = disabled ] || { echo "stop the running sched_ext scheduler first"; exit 1; }
sudo -n true 2>/dev/null || sudo -v
sudo "$BIN" "$@" > "${OUT%.txt}.sched.log" 2>&1 &
for _ in $(seq 30); do [ "$(cat /sys/kernel/sched_ext/state)" = enabled ] && break; sleep 0.5; done
[ "$(cat /sys/kernel/sched_ext/state)" = enabled ] || { echo "scx_lavd failed to start (see ${OUT%.txt}.sched.log)"; exit 1; }
sleep 3   # let the per-task statistics settle
echo "sampling for $SECS s..."
sudo timeout -s INT "$SECS" "$BIN" --monitor-sched-samples 100 > "$OUT" 2>&1 || true
sudo pkill -INT -x scx_lavd || true
wait || true
echo "samples: $(grep -c '^| *[0-9]' "$OUT") -> $OUT"
