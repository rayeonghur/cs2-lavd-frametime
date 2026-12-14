#!/usr/bin/env bash
# Capture CS2 with Perfetto + perf stat + MangoHud + turbostat over the same window.
# Usage: cs2_capture.sh <label> [duration_s] [trace|clean]   e.g. cs2_capture.sh live_1 20
#   trace : MangoHud + perf stat + turbostat + Perfetto (cause analysis, default)
#   clean : MangoHud + perf stat + turbostat only (outcome metrics, no tracing overhead)
# OUT_ROOT overrides the parent directory (default: $TRACES from env.sh).
set -euo pipefail

LABEL="${1:?usage: $0 <label> [duration_s] [trace|clean]}"
DUR="${2:-20}"
MODE="${3:-trace}"
[ "$MODE" = trace ] || [ "$MODE" = clean ] || { echo "mode must be trace or clean"; exit 1; }
DIR="$(cd "$(dirname "$0")" && pwd)"
. "$DIR/env.sh"
OUT="${OUT_ROOT:-$TRACES}/${LABEL}_$(date +%Y%m%d_%H%M%S)"

. "$DIR/mango.sh"

# Thermal throttle counters: core summed over CPUs, package from cpu0 (one socket).
# Prints "core_events core_ms pkg_events pkg_ms pkg_temp_c".
TT=/sys/devices/system/cpu
PKG_TZ="$(grep -l x86_pkg_temp /sys/class/thermal/thermal_zone*/type 2>/dev/null | head -1 || true)"
thermal_snap() {
  local c=0 cm=0 f
  for f in "$TT"/cpu[0-9]*/thermal_throttle/core_throttle_count; do c=$((c + $(cat "$f"))); done
  for f in "$TT"/cpu[0-9]*/thermal_throttle/core_throttle_total_time_ms; do cm=$((cm + $(cat "$f"))); done
  echo "$c $cm $(cat "$TT"/cpu0/thermal_throttle/package_throttle_count)" \
       "$(cat "$TT"/cpu0/thermal_throttle/package_throttle_total_time_ms)" \
       "$([ -n "$PKG_TZ" ] && echo $(( $(cat "${PKG_TZ%/type}/temp") / 1000 )) || echo na)"
}
# RAPL PL1 (W); thermald (kept running) lowers it when hot.
pl1_w() { local v; read -r v < /sys/class/powercap/intel-rapl:0/constraint_0_power_limit_uw; echo $((v / 1000000)); }

# Field i of a task's stat after "pid (comm) " (comm may contain spaces): 12 utime, 13 stime, 17 nice.
task_field() { awk -v i="$2" '{ sub(/.*\) /, ""); split($0, f, " "); print f[i] }' "$1/stat" 2>/dev/null; }
# "nice:count;..." over the tasks given on stdin (one /proc/.../task/<tid> path per line)
nice_dist() {
  while read -r t; do task_field "$t" 17; done | sort -n | uniq -c \
    | awk '{ printf "%s%s:%s", s, $2, $1; s = ";" } END { print "" }'
}
# CS2 sets some thread nice values itself (VKRenderThread -10, AsyncIOService etc. -15). A renice by
# another tool stays until CS2 restarts, so record them every run.
cs2_render_nice() {
  local t c
  for t in /proc/"$PID"/task/*; do
    IFS= read -r c 2>/dev/null < "$t/comm" || continue
    [ "$c" = VKRenderThread ] && { task_field "$t" 17; return; }
  done
  echo na
}
# "slice_ns:weight:threads;..." from /proc/<pid>/task/*/sched (EEVDF slice and load weight per thread).
# Under 8 CPU load processes, plain EEVDF sometimes gave CS2 ~1.9 instead of ~1.25 cores, and nice
# then no longer changed CS2's share. Recorded to tell the two states apart.
sched_attr_dist() {
  local t
  for t in "$@"; do
    awk '/^se.slice/ { s = $3 } /^se.load.weight/ { w = $3 } END { if (s != "") print s ":" w }' "$t/sched" 2>/dev/null
  done | sort | uniq -c | awk '{ printf "%s%s:%s", sep, $2, $1; sep = ";" } END { print "" }'
}
# Background load (cs2_batch.sh -B, default the wl_hog CPU load processes of greedy/greedy_wl): its threads,
# matched by comm. CPU time is summed over the threads present at both start and end.
BG_RE="${BG_COMM:-^wl_hog\$}"
bg_tasks() { grep -lE "$BG_RE" /proc/[0-9]*/task/[0-9]*/comm 2>/dev/null | sed 's|/comm$||' || true; }
bg_ticks() {  # "tid utime+stime" per task; a task that exited in between is skipped
  local t v
  while read -r t; do
    v="$(awk '{ sub(/.*\) /, ""); split($0, f, " "); print f[12] + f[13] }' "$t/stat" 2>/dev/null)" || continue
    [ -n "$v" ] && echo "${t##*/} $v"
  done
  return 0
}
# CPU time snapshot: "cs2_ticks sys_busy_ticks sys_total_ticks" (CS2 = all its threads, from /proc/PID/stat)
cpu_snap() {
  echo "$(( $(task_field "/proc/$PID" 12) + $(task_field "/proc/$PID" 13) ))" \
       "$(awk '/^cpu / { print $2 + $3 + $4 + $7 + $8 + $9, $2 + $3 + $4 + $5 + $6 + $7 + $8 + $9; exit }' /proc/stat)"
}
# Per-run CPU clock and power from turbostat's 1 s summary rows (scaling_cur_freq is wrong
# under intel_cpufreq). Bzy_MHz = clock while busy; PkgWatt summed over 1 s rows = joules.
turbostat_summary() {
  awk '!hdr && /Bzy_MHz/ { for (i = 1; i <= NF; i++) col[$i] = i; hdr = 1; next }
    hdr && $col["PkgWatt"] ~ /^[0-9.]+$/ {
      n++; bzy += $col["Bzy_MHz"]; avg += $col["Avg_MHz"]; busy += $col["Busy%"]; w += $col["PkgWatt"]
      if ($col["PkgTmp"] > tmax) tmax = $col["PkgTmp"] }
    END { if (n) printf "cpu_bzy_mhz=%.0f\ncpu_avg_mhz=%.0f\ncpu_busy_pct=%.1f\npkg_w=%.1f\npkg_energy_j=%.0f\npkg_temp_max_c=%d\n",
                        bzy / n, avg / n, busy / n, w / n, w, tmax }' "$1"
}

command -v xdotool >/dev/null || { echo "xdotool required: sudo apt install xdotool"; exit 1; }
PID="$(pgrep -x cs2 | head -1 || true)"
[ -n "$PID" ] || { echo "cs2 not running"; exit 1; }

mkdir -p "$OUT"
sudo -n true 2>/dev/null || sudo -v

# framemark layer: frame log of each Vulkan process in /dev/shm. Drop logs of exited processes.
FMLOG="/dev/shm/framemark-$PID.bin"
for f in /dev/shm/framemark-*.bin; do
  p="${f##*-}"
  if [ -e "$f" ] && [ ! -d "/proc/${p%.bin}" ]; then rm -f "$f"; fi
done
boot_ns() { awk '{ printf "%.0f\n", $1 * 1e9 }' /proc/uptime; }   # CLOCK_BOOTTIME = trace time
# Swap and memory over the run (a swap-in stalls the game on the HDD): pswpin pswpout pgmajfault
# allocstall MemAvailable_kB cs2_VmSwap_kB
mem_snap() {
  awk 'FILENAME == "/proc/vmstat" { v[$1] = $2; next } /^MemAvailable:/ { ma = $2 }
       END { printf "%d %d %d %d %d", v["pswpin"], v["pswpout"], v["pgmajfault"],
             v["allocstall_normal"] + v["allocstall_movable"], ma }' /proc/vmstat /proc/meminfo
  echo " $(awk '/^VmSwap:/ { s = $2 } END { print s + 0 }' "/proc/$PID/status" 2>/dev/null || echo 0)"
}
{
  echo "label=$LABEL"
  echo "mode=$MODE"
  echo "pid=$PID"
  echo "duration_s=$DUR"
  echo "scx_state=$(cat /sys/kernel/sched_ext/state 2>/dev/null || echo n/a)"
  echo "scx_ops=$(cat /sys/kernel/sched_ext/root/ops 2>/dev/null || echo none)"
  # skip kernel threads such as [scx_enable_helper]
  echo "scx_cmd=$(pgrep -a '^scx_' | awk '$2 !~ /^\[/ { $1 = ""; print substr($0, 2); exit }')"
  echo "kernel=$(uname -r)"
  # Frequency policy: LAVD's frequency requests apply only under schedutil.
  echo "cpufreq_driver=$(cat "$TT"/cpu0/cpufreq/scaling_driver)"
  echo "pstate_status=$(cat "$TT"/intel_pstate/status 2>/dev/null || echo n/a)"
  echo "governor=$(cat "$TT"/cpu0/cpufreq/scaling_governor)"
  echo "epp=$(cat "$TT"/cpu0/cpufreq/energy_performance_preference 2>/dev/null || echo n/a)"
  echo "thermald=$(systemctl is-active thermald 2>/dev/null || true)"
  echo "rapl_pl1_w_start=$(pl1_w)"
  echo "framemark=$(grep -q libframemark "/proc/$PID/maps" 2>/dev/null && echo loaded || echo no)"
  # MangoHud log writes on the HDD can block the render thread on the ext4 journal (tens to
  # hundreds of ms); cs2_shm.conf logs to tmpfs instead
  echo "mango_dir=$MANGO_DIR"
  echo "mango_dir_fs=$(stat -f -c %T "$MANGO_DIR" 2>/dev/null || echo unknown)"
  # Frequency environment (cs2_batch.sh -L, -U)
  echo "sugov_rate_limit_us=$(cat "$TT"/cpufreq/schedutil/rate_limit_us 2>/dev/null || echo n/a)"
  echo "uclamp_min_rt_default=$(cat /proc/sys/kernel/sched_util_clamp_min_rt_default 2>/dev/null || echo n/a)"
  echo "cs2_cgroup=$(cut -d: -f3 "/proc/$PID/cgroup" 2>/dev/null | head -1)"
  CG="/sys/fs/cgroup$(cut -d: -f3 "/proc/$PID/cgroup" 2>/dev/null | head -1)"
  echo "cs2_memory_swap_max=$(cat "$CG/memory.swap.max" 2>/dev/null || echo n/a)"
  # Thread nice of CS2 and the background load (FPS under load follows the CPU share CS2 gets)
  echo "cs2_threads=$(ls /proc/"$PID"/task | wc -l)"
  echo "cs2_render_nice=$(cs2_render_nice)"
  echo "cs2_nice=$(ls -d /proc/"$PID"/task/* | nice_dist)"
  echo "cs2_sched_attr_start=$(sched_attr_dist /proc/"$PID"/task/*)"
  BGT="$(bg_tasks)"
  echo "bg_comm=$BG_RE"
  echo "bg_threads_start=$(echo -n "$BGT" | grep -c . || true)"
  if [ -n "$BGT" ]; then
    echo "bg_nice=$(echo "$BGT" | nice_dist)"
    echo "bg_sched_attr=$(sched_attr_dist $BGT)"
    echo "bg_cgroups=$(echo "$BGT" | while read -r t; do cut -d: -f3 "$t/cgroup" 2>/dev/null | head -1; done \
      | sort -u | paste -sd';')"
  fi
} > "$OUT/meta.txt"
if [ "$(stat -f -c %T "$MANGO_DIR" 2>/dev/null)" != tmpfs ]; then
  echo "warn: MangoHud logs to $MANGO_DIR (not tmpfs). Launch CS2 with" \
       "MANGOHUD_CONFIGFILE=$HOME/.config/MangoHud/cs2_shm.conf in its launch options."
fi

echo "cs2 pid=$PID, starting in 3s (switch to game)..."
sleep 3

read -r C0 CM0 P0 PM0 T0 <<<"$(thermal_snap)"
read -r SI0 SO0 MF0 AS0 MA0 CS0 <<<"$(mem_snap)"
{
  echo "temp_start_c=$T0"
  echo "mem_avail_kb_start=$MA0"
  echo "cs2_swap_kb_start=$CS0"
} >> "$OUT/meta.txt"
FM0="$(boot_ns)"

# MangoHud first (verified, may retry), then the timed tools.
MLOG="$(mango_start || true)"
[ -n "$MLOG" ] || echo "warn: continuing without MangoHud"
echo "mango_start_epoch=$(date +%s.%N)" >> "$OUT/meta.txt"

# Perfetto runs a bit longer to cover tracebox startup.
TB=""
if [ "$MODE" = trace ]; then
  sed -e "s/^duration_ms:.*/duration_ms: $(((DUR + 3) * 1000))/" "$DIR/sched.cfg" \
    | sudo "$TRACEBOX" -o "$OUT/trace.pftrace" --txt -c - >"$OUT/tracebox.log" 2>&1 &
  TB=$!
  sleep 1
fi

echo "start_epoch=$(date +%s.%N)" >> "$OUT/meta.txt"
# CPU time of CS2, the background load and the whole system over the perf stat window
bg_tasks | bg_ticks > "$OUT/bg_ticks_start.txt"
read -r CT0 SB0 ST0 <<<"$(cpu_snap)"; W0=$(date +%s.%N)
# turbostat briefly runs on every CPU once per second (same small perturbation for every scheduler).
sudo turbostat -q -S -s Time_Of_Day_Seconds,Busy%,Avg_MHz,Bzy_MHz,PkgTmp,PkgWatt,CorWatt \
  -i 1 -n "$DUR" -o "$OUT/turbostat.txt" 2>"$OUT/turbostat.log" &
TS=$!
( while :; do pl1_w; sleep 1; done ) > "$OUT/pl1.txt" &   # catches thermald lowering PL1 mid-run
PL=$!
sudo perf stat -p "$PID" -o "$OUT/perfstat.txt" \
  -e cycles,instructions,cache-references,cache-misses,branch-misses,context-switches,cpu-migrations,page-faults \
  -- sleep "$DUR"
read -r CT1 SB1 ST1 <<<"$(cpu_snap)"; W1=$(date +%s.%N)
bg_tasks | bg_ticks > "$OUT/bg_ticks_end.txt"
echo "end_epoch=$(date +%s.%N)" >> "$OUT/meta.txt"
# Cores used = CPU seconds / wall seconds. other = everything else (Xorg, tools, kernel threads, ...).
HZ="$(getconf CLK_TCK)" NCPU="$(nproc)"
BGD="$(awk 'NR == FNR { s[$1] = $2; next } ($1 in s) { d += $2 - s[$1] } END { print d + 0 }' \
  "$OUT/bg_ticks_start.txt" "$OUT/bg_ticks_end.txt")"
awk -v ct=$((CT1 - CT0)) -v sb=$((SB1 - SB0)) -v st=$((ST1 - ST0)) -v bg="$BGD" -v hz="$HZ" -v n="$NCPU" \
    -v w="$(echo "$W1 - $W0" | bc)" -v bgn="$(grep -c . "$OUT/bg_ticks_end.txt" || true)" '
  BEGIN { sys = st > 0 ? sb / st * n : 0; cs = ct / hz / w; b = bg / hz / w
          printf "cs2_cores=%.2f\nbg_cores=%.2f\nsys_busy_cores=%.2f\nother_cores=%.2f\nbg_threads_end=%d\n",
                 cs, b, sys, sys - cs - b, bgn }' >> "$OUT/meta.txt"
# perf stat totals of CS2 (instructions per frame is computed by cs2_batch.sh with the frame count)
awk '$1 ~ /^[0-9,]+$/ && ($2 == "instructions" || $2 == "cycles") { gsub(",", "", $1); print "perf_" $2 "=" $1 }' \
  "$OUT/perfstat.txt" >> "$OUT/meta.txt"
wait "$TS" || echo "warn: turbostat failed (see turbostat.log)"
kill "$PL" 2>/dev/null || true

# Throttling, clock and energy are outcomes of the scheduler's frequency policy, not reasons
# to drop a run.
read -r C1 CM1 P1 PM1 T1 <<<"$(thermal_snap)"
read -r SI1 SO1 MF1 AS1 MA1 CS1 <<<"$(mem_snap)"
{
  echo "temp_end_c=$T1"
  echo "swapin_pages=$((SI1 - SI0))"
  echo "swapout_pages=$((SO1 - SO0))"
  echo "majfault=$((MF1 - MF0))"
  echo "allocstall=$((AS1 - AS0))"
  echo "mem_avail_kb_end=$MA1"
  echo "cs2_swap_kb_end=$CS1"
  echo "throttle_core_events=$((C1 - C0))"
  echo "throttle_core_ms=$((CM1 - CM0))"
  echo "throttle_pkg_events=$((P1 - P0))"
  echo "throttle_pkg_ms=$((PM1 - PM0))"
  echo "rapl_pl1_w_end=$(pl1_w)"
  echo "rapl_pl1_w_min=$(sort -n "$OUT/pl1.txt" | head -1)"
  if [ -s "$OUT/turbostat.txt" ]; then turbostat_summary "$OUT/turbostat.txt"; fi
} >> "$OUT/meta.txt"
{ grep -E "^(cpu_bzy_mhz|pkg_w|pkg_energy_j|pkg_temp_max_c|rapl_pl1_w_min)=" "$OUT/meta.txt" || true; } | tr '\n' ' '
echo "throttle core +$((C1 - C0)) ($((CM1 - CM0)) ms) pkg +$((P1 - P0)) ($((PM1 - PM0)) ms)"
echo "swap in +$((SI1 - SI0)) out +$((SO1 - SO0)) pages, cs2 swapped ${CS0} -> ${CS1} kB"

if [ -n "$MLOG" ] && mango_stop "$MLOG"; then
  mv "$MLOG" "${MLOG%.csv}_summary.csv" "$OUT/"
else
  echo "warn: no valid MangoHud log for this capture"
fi
[ -n "$TB" ] && { wait "$TB" || true; }

# Frames of the whole capture window (+-1 s) from the framemark log.
if [ -f "$FMLOG" ]; then
  python3 "$DIR/framemark/extract.py" "$FMLOG" $((FM0 - 1000000000)) $(($(boot_ns) + 1000000000)) \
    > "$OUT/framemark.csv" || echo "warn: framemark extract failed"
  echo "framemark: $(($(wc -l < "$OUT/framemark.csv") - 1)) frames"
else
  echo "warn: no framemark log ($FMLOG); is CS2 started with FRAMEMARK=1?"
fi

sudo chown -R "$(id -u):$(id -g)" "$OUT"
# Write this run's files (trace ~60 MB) to the HDD now; otherwise writeback starts ~30 s later
# (dirty_expire_centisecs) and competes with CS2's disk reads in the next run.
S0=$(date +%s.%N); sync; echo "sync_s=$(echo "$(date +%s.%N) - $S0" | bc)" >> "$OUT/meta.txt"
echo "saved: $OUT"; ls -la "$OUT"
