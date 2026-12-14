#!/usr/bin/env bash
# --wake-lat-fix alone, under 4 CPU load processes (idle CPUs exist, so the select_cpu direct path is common).
#  1) FPS: cs2_batch.sh lavd vs lavd_wake, interleaved rounds (default 6)
#  2) lat_cri: --monitor-sched-samples for lavd and lavd --wake-lat-fix (default 2 x 60 s each, alternating)
# Before: CS2 running with the demo loaded, F8 bound ("demo_gototick 33680; demo_resume"), no sched_ext running.
# Usage: run_wake_check.sh [rounds] [sample_rounds]    (asks for sudo once)
set -euo pipefail
T="$(cd "$(dirname "$0")/.." && pwd)"   # tools/
. "$T/env.sh"
ROUNDS=${1:-6}; SROUNDS=${2:-2}; SECS=60
OUT=$TRACES/wakecheck_$(date +%Y%m%d_%H%M%S); mkdir -p "$OUT"
[ "$(cat /sys/kernel/sched_ext/state)" = disabled ] || { echo "stop the running sched_ext scheduler first"; exit 1; }
pgrep -xo cs2 >/dev/null || { echo "start CS2 first"; exit 1; }
[ "$(cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor)" = schedutil ] || { echo "governor is not schedutil (cpupower frequency-set -g schedutil)"; exit 1; }
sudo -n true 2>/dev/null || sudo -v

# 4 CPU load processes in app.slice, as in the load4 batches
systemd-run --user --scope --slice=app.slice "$GREEDY_WL" hog 4 86400 >"$OUT/hogs.log" 2>&1 &
HOGS=$!
cleanup() { kill $(ps -eo pid,comm | awk '$2=="wl_hog"{print $1}') 2>/dev/null || true; }   # hogs fork; kill each by PID
trap cleanup EXIT
sleep 2; NH=$(ps -eLo comm | grep -cx wl_hog || true); echo "load threads: $NH"
[ "$NH" = 4 ] || { echo "expected 4 load threads"; cat "$OUT/hogs.log"; exit 1; }

# 1) FPS batch
"$T/cs2_batch.sh" -m clean -n "$ROUNDS" -d 60 -s lavd,lavd_wake -t load4wake -w 12 -k F8 -R \
  | tee "$OUT/batch.log"
ln -sfn "$(ls -dt "$TRACES"/batch_load4wake_clean_* | head -1)" "$OUT/batch"

# 2) lat_cri samples
. "$T/mango.sh"   # DISPLAY/XAUTHORITY for xdotool
CS2=$(pgrep -xo cs2); echo "$CS2" > "$OUT/cs2_pid"
for i in $(seq "$SROUNDS"); do
  for cfg in base wake; do
    flags=(--performance); [ $cfg = wake ] && flags+=(--wake-lat-fix)
    timeout 5 xdotool search --class '^cs2$' windowactivate --sync >/dev/null 2>&1 || true
    sleep 0.5; xdotool keydown F8 sleep 0.1 keyup F8; sleep 12
    "$T/lavd_samples.sh" "$OUT/${cfg}_r$i.txt" "$SECS" "${flags[@]}"
    sleep 3
  done
done
for f in "$OUT"/*_r*.txt; do python3 "$T/wake/latcri_peaks.py" "$f" "$CS2"; done | tee "$OUT/latcri_peaks.txt"
echo "done -> $OUT"
