#!/usr/bin/env bash
# Repeat cs2_capture.sh N times per scheduler config, switching configs between runs.
# Usage: cs2_batch.sh -m <clean|trace> -n <runs> [-d secs] [-s eevdf,lavd] [-t tag] [-w secs] [-k key]
#                     [-L rate_limit_us] [-U rt_uclamp_min] [-B bg_comm_regex] [-N] [-R]
#   -m  capture mode passed to cs2_capture.sh (clean: frame times only, trace: also Perfetto)
#   -n  runs per config
#   -d  capture length in seconds (default 60)
#   -s  configs from scheds.conf, comma-separated (default eevdf,lavd)
#   -t  batch tag, e.g. the workload name (default bench)
#   -w  no Enter prompt (unattended): focus the CS2 window, then count down secs before each run.
#       Blocks screen blank/lock. Without -k the workload keeps running (e.g. one long demo).
#   -k  with -w: also press key at the start of each countdown, bound in CS2 to restart the
#       workload (e.g. bind "F8" "playdemo mydemo"); -w then covers the loading time.
#   -L  schedutil rate limit (us) for the whole batch. A frequency request inside the rate limit is
#       dropped, so it bounds how fast any config can change the clock. Restored at the end.
#   -U  sched_util_clamp_min_rt_default for the whole batch (default 1024: every RT task, e.g. the
#       nvidia IRQ thread, asks schedutil for the full clock). Restored at the end.
#   -B  regex for the comm of the background load threads (default ^wl_hog$, the greedy_wl CPU load
#       processes). Each run records their count, nice, cgroup and cores used (bg_* in meta.txt).
#   -N  allow a CS2 whose VKRenderThread nice is not CS2's own -10. Without -N the batch refuses
#       to start: a renice by an earlier tool stays until CS2 restarts.
#   -R  before each run, reset the EEVDF slice of every CS2 thread to the default (cs2_slice.py 0).
#       Without it, plain EEVDF under 8 CPU load processes sometimes moved to a state where CS2 got
#       ~1.9 instead of ~1.25 cores and nice no longer changed its share.
# Order is round-robin and the starting config rotates every round, so heat build-up does not
# always favor the same config. The scheduler is restarted before every run.
# After the last run, batch_check.py writes check.txt: runs whose CS2 work per frame, PL1 at start,
# CS2 nice or background load differ from the rest of the batch, and the rounds they spoil.
# Output: $TRACES/batch_<tag>_<mode>_<date>/
#   batch.txt (environment, scheduler binaries), runs.csv (one row per run), <config>_r<i>_*/ captures.
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
. "$DIR/env.sh"
MODE="" N="" DUR=60 SCHEDS="eevdf,lavd" TAG=bench WAIT="" KEY="" INHIBIT="" RLIM="" UCLAMP=""
ALLOW_NICE="" BG_COMM='^wl_hog$' RESET_SLICE=""
while getopts "m:n:d:s:t:w:k:L:U:B:NR" o; do
  case "$o" in
    m) MODE="$OPTARG" ;; n) N="$OPTARG" ;; d) DUR="$OPTARG" ;; s) SCHEDS="$OPTARG" ;;
    t) TAG="$OPTARG" ;; w) WAIT="$OPTARG" ;; k) KEY="$OPTARG" ;;
    L) RLIM="$OPTARG" ;; U) UCLAMP="$OPTARG" ;;
    B) BG_COMM="$OPTARG" ;; N) ALLOW_NICE=1 ;; R) RESET_SLICE=1 ;;
    *) awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "$0"; exit 1 ;;
  esac
done
[ "$MODE" = clean ] || [ "$MODE" = trace ] || { echo "-m clean|trace required"; exit 1; }
[[ "$N" =~ ^[0-9]+$ ]] && [ "$N" -gt 0 ] || { echo "-n <runs> required"; exit 1; }
[ -z "$KEY" ] || [ -n "$WAIT" ] || { echo "-k needs -w <secs> (time for the restart to load)"; exit 1; }
[ -z "$RLIM" ] || [[ "$RLIM" =~ ^[0-9]+$ ]] || { echo "-L <rate limit us>"; exit 1; }
[ -z "$UCLAMP" ] || { [[ "$UCLAMP" =~ ^[0-9]+$ ]] && [ "$UCLAMP" -le 1024 ]; } || { echo "-U <0..1024>"; exit 1; }
export BG_COMM   # read by cs2_capture.sh
SUGOV_RL=/sys/devices/system/cpu/cpufreq/schedutil/rate_limit_us
UCLAMP_RT=/proc/sys/kernel/sched_util_clamp_min_rt_default
RLIM0="$(cat $SUGOV_RL)" UCLAMP0="$(cat $UCLAMP_RT)"

# scheds.conf: name -> command, with optional leading @nice=<n> / @slice=<us> (see scheds.conf).
declare -A CMD NIC SLC
while IFS= read -r line; do
  [[ "$line" =~ ^[[:space:]]*(#|$) ]] && continue
  name="$(echo "${line%%=*}" | xargs)"; cmd="$(echo "${line#*=}" | xargs)"
  while [[ "$cmd" =~ ^@(nice|slice)=(-?[0-9]+)[[:space:]]*(.*)$ ]]; do
    k="${BASH_REMATCH[1]}" v="${BASH_REMATCH[2]}" cmd="${BASH_REMATCH[3]}"
    case "$k" in
      nice) NIC[$name]="$v" ;;
      slice) [[ "$v" =~ ^[0-9]+$ ]] || { echo "$name: @slice=<us>"; exit 1; }
             SLC[$name]="$v" ;;
    esac
  done
  CMD[$name]="${cmd//\$LAVD/$LAVD_BIN}"
done < "$DIR/scheds.conf"
IFS=, read -ra ORDER <<<"$SCHEDS"
NIC_USED="" SLC_USED=""
for s in "${ORDER[@]}"; do
  [ -n "${CMD[$s]+x}" ] || { echo "unknown config '$s' (see scheds.conf)"; exit 1; }
  [ -z "${CMD[$s]}" ] || [ -x "${CMD[$s]%% *}" ] || { echo "$s: ${CMD[$s]%% *} not found (build scx_lavd, see README)"; exit 1; }
  [ -n "${NIC[$s]:-}" ] && NIC_USED=1
  [ -n "${SLC[$s]:-}" ] && SLC_USED=1
done

pgrep -x cs2 >/dev/null || { echo "cs2 not running"; exit 1; }
# CS2 sets VKRenderThread to nice -10 itself. Anything else means an earlier tool reniced it, and
# that stays until CS2 restarts.
RNICE=""
for t in /proc/"$(pgrep -xo cs2)"/task/*; do
  IFS= read -r c 2>/dev/null < "$t/comm" || continue
  [ "$c" = VKRenderThread ] && { RNICE="$(awk '{ sub(/.*\) /, ""); split($0, f, " "); print f[17] }' "$t/stat" 2>/dev/null || true)"; break; }
done
if [ "$RNICE" != -10 ] && [ -z "$ALLOW_NICE" ]; then
  echo "CS2 VKRenderThread nice is ${RNICE:-missing}, not CS2's own -10: an earlier batch or tool reniced CS2."
  echo "Restart CS2 (or pass -N to measure it as it is)."; exit 1
fi
[ "$(cat /sys/kernel/sched_ext/state)" = disabled ] \
  || { echo "a sched_ext scheduler is already running; stop it first"; exit 1; }
# scx_bpf_cpuperf_set() only takes effect under schedutil. thermald stays on; cs2_capture.sh
# records its PL1 changes per run.
CPUF=/sys/devices/system/cpu/cpu0/cpufreq
[ "$(cat $CPUF/scaling_governor)" = schedutil ] || echo "WARN: governor is $(cat $CPUF/scaling_governor), not" \
  "schedutil: LAVD frequency control is ignored (intel_pstate passive + cpupower frequency-set -g schedutil)"

BATCH="$TRACES/batch_${TAG}_${MODE}_$(date +%Y%m%d_%H%M%S)"
mkdir -p "$BATCH"
NICE_ORIG="$BATCH/cs2_nice_start.txt"   # per-thread nice at batch start (restored after @nice/@slice runs)
sudo -n true 2>/dev/null || sudo -v
( while sleep 50; do sudo -n true || exit; done ) & KEEPALIVE=$!
trap 'kill "$KEEPALIVE" $INHIBIT 2>/dev/null' EXIT   # until cleanup() takes over

# Unattended: a screen blank/lock would take focus from CS2, which then throttles itself.
if [ -n "$WAIT" ]; then
  . "$DIR/mango.sh"   # DISPLAY/XAUTHORITY of the desktop session for xdotool
  gnome-session-inhibit --inhibit idle:suspend --inhibit-only --reason cs2_batch >/dev/null 2>&1 &
  INHIBIT=$!
  sleep 1
  kill -0 "$INHIBIT" 2>/dev/null || echo "WARN: gnome-session-inhibit failed; turn off screen blank in Settings"
fi
focus_cs2() {  # MangoHud and restart keys go to the focused window
  timeout 5 xdotool search --class '^cs2$' windowactivate --sync >/dev/null 2>&1 \
    || echo "warn: could not focus the CS2 window"
  sleep 0.5
}
bin_info() {  # sha256 prefix and mtime of a command's binary
  local b="${1%% *}"
  [ -f "$b" ] && echo "$(sha256sum "$b" | cut -c1-16) $(date -r "$b" +%F_%T)" || echo "n/a"
}

{
  echo "args=$*"
  echo "date=$(date -Is)"
  echo "tag=$TAG"; echo "mode=$MODE"; echo "runs_per_sched=$N"; echo "duration_s=$DUR"
  echo "restart_key=${KEY:-none}"; echo "wait_s=${WAIT:-prompt}"
  echo "scheds=$SCHEDS"
  for s in "${ORDER[@]}"; do
    echo "sched.$s.cmd=${CMD[$s]:-<EEVDF>}"
    [ -n "${NIC[$s]:-}" ] && echo "sched.$s.cs2_nice=${NIC[$s]}"
    [ -n "${SLC[$s]:-}" ] && echo "sched.$s.cs2_slice_us=${SLC[$s]}"
    [ -n "${CMD[$s]}" ] && echo "sched.$s.bin=$(bin_info "${CMD[$s]}")"
  done
  echo "scx_git=$(git -C "$(dirname "$LAVD_BIN")" rev-parse --short HEAD 2>/dev/null || echo n/a)"
  echo "kernel=$(uname -r)"
  echo "cpu=$(grep -m1 'model name' /proc/cpuinfo | cut -d: -f2 | xargs)"
  echo "cpufreq_driver=$(cat $CPUF/scaling_driver)"
  echo "pstate_status=$(cat /sys/devices/system/cpu/intel_pstate/status 2>/dev/null || echo n/a)"
  echo "governor=$(cat $CPUF/scaling_governor)"
  echo "epp=$(cat $CPUF/energy_performance_preference 2>/dev/null || echo n/a)"
  echo "scaling_max_khz=$(cat $CPUF/scaling_max_freq)"
  echo "no_turbo=$(cat /sys/devices/system/cpu/intel_pstate/no_turbo 2>/dev/null || echo n/a)"
  echo "rapl_pl1_w=$(( $(cat /sys/class/powercap/intel-rapl:0/constraint_0_power_limit_uw) / 1000000 ))"
  echo "rapl_pl2_w=$(( $(cat /sys/class/powercap/intel-rapl:0/constraint_1_power_limit_uw) / 1000000 ))"
  echo "thermald=$(systemctl is-active thermald 2>/dev/null || true)"
  echo "cs2_exe=$(readlink "/proc/$(pgrep -x cs2 | head -1)/exe")"
  echo "mem_total_kb=$(awk '/^MemTotal:/ { print $2 }' /proc/meminfo)"
  echo "cs2_render_nice_start=${RNICE:-na}${ALLOW_NICE:+ (allowed by -N)}"
  echo "bg_comm=$BG_COMM"
  # || true: a thread that exits between the glob and the read makes grep return 2 (pipefail + set -e)
  echo "bg_threads_at_start=$( { grep -lE "$BG_COMM" /proc/[0-9]*/task/[0-9]*/comm 2>/dev/null || true; } | wc -l)"
  echo "reset_slice_each_run=${RESET_SLICE:-0}"
} > "$BATCH/batch.txt"
echo "run,sched,iter,dir,status,temp_start_c,temp_end_c,throttle_core,throttle_pkg,throttle_core_ms," \
     "cpu_bzy_mhz,pkg_w,pkg_energy_j,pl1_min_w,frames,ft_p99_ms,ft_p99_9_ms,swapin_pg,swapout_pg,cs2_swap_kb," \
     "pl1_start_w,ins_per_frame_m,ipc,cs2_cores,bg_cores,other_cores,bg_threads,cs2_render_nice,cs2_nice" \
  | tr -d ' ' > "$BATCH/runs.csv"
# empty columns after status, for runs that did not capture
NOVAL="$(head -1 "$BATCH/runs.csv" | awk -F, '{ for (i = 6; i <= NF; i++) printf "," }')"

# Scheduler control. CUR = active config, SCOMM = its process name, SPID = its sudo wrapper.
CUR="" SCOMM="" SPID=""
scx_state() { cat /sys/kernel/sched_ext/state; }
stop_sched() {
  # INT, then TERM, then KILL (the kernel unloads a sched_ext scheduler when its process dies).
  if [ -n "$SCOMM" ]; then
    local sig
    for sig in INT TERM KILL; do
      sudo pkill "-$sig" -x "$SCOMM" 2>/dev/null || true
      for _ in $(seq 10); do
        [ "$(scx_state)" = disabled ] && ! pgrep -x "$SCOMM" >/dev/null && break 2
        sleep 0.5
      done
      echo "warn: $SCOMM still running after SIG$sig"
    done
    wait "$SPID" 2>/dev/null || true
  fi
  CUR="" SCOMM="" SPID=""
}
# CS2 thread nice values: "<tid> <nice>" per thread (stat field 19; comm may contain spaces).
cs2_nice_list() {
  local pid; pid="$(pgrep -xo cs2)"
  [ -n "$pid" ] || return 0
  for t in /proc/"$pid"/task/*; do
    awk -v t="${t##*/}" '{ sub(/.*\) /, ""); split($0, f, " "); print t, f[17] }' "$t/stat" 2>/dev/null
  done
  return 0   # CS2 starts and ends threads all the time: a thread gone before its awk must not trip set -e
}
# $1 = cap: each thread goes to min(its batch-start nice, cap); "orig" restores the batch-start nice.
# Threads born after the batch start count as batch-start nice = current. Prints "nice:count ...".
set_cs2_nice() {
  local pairs
  pairs="$(cs2_nice_list | awk -v cap="$1" 'NR == FNR { o[$1] = $2; next }
    { b = ($1 in o) ? o[$1] : $2; w = (cap == "orig" || b + 0 < cap + 0) ? b : cap
      if (w != $2) print w, $1 }' "$NICE_ORIG" -)"
  [ -z "$pairs" ] || echo "$pairs" | sudo sh -c 'while read -r n t; do renice -n "$n" -p "$t" >/dev/null 2>&1; done'
  cs2_nice_list | awk '{ c[$2]++ } END { for (n in c) printf "%s:%d ", n, c[n]; print "" }'
}
start_sched() {
  local s="$1" bin
  stop_sched
  CUR="$s"
  [ -z "${CMD[$s]}" ] && return 0   # EEVDF
  bin="${CMD[$s]%% *}"; SCOMM="$(basename "$bin" | cut -c1-15)"
  echo "=== start $(date -Is) ===" >> "$BATCH/sched_$s.log"
  # shellcheck disable=SC2086  # command line from scheds.conf
  sudo setsid -w ${CMD[$s]} >> "$BATCH/sched_$s.log" 2>&1 < /dev/null &
  SPID=$!
  for _ in $(seq 30); do
    [ "$(scx_state)" = enabled ] && pgrep -x "$SCOMM" >/dev/null && return 0
    [ -d "/proc/$SPID" ] || break
    sleep 0.5
  done
  echo "error: config '$s' failed to attach (see sched_$s.log)"
  stop_sched; return 1
}
sched_alive() {
  [ -n "$CUR" ] || return 1
  if [ -z "${CMD[$CUR]}" ]; then [ "$(scx_state)" = disabled ]; return; fi
  pgrep -x "$SCOMM" >/dev/null && [ "$(scx_state)" = enabled ]
}

cleanup() {
  trap - EXIT INT TERM
  stop_sched
  [ -n "$NIC_USED" ] && echo "cs2 nice back to batch start: $(set_cs2_nice orig)"
  [ -n "$SLC_USED" ] && echo "cs2 slice back to default: $(sudo "$DIR/cs2_slice.py" 0 2>&1)"
  [ -n "$RLIM" ] && echo "$RLIM0" | sudo tee "$SUGOV_RL" >/dev/null
  [ -n "$UCLAMP" ] && echo "$UCLAMP0" | sudo tee "$UCLAMP_RT" >/dev/null
  kill "$KEEPALIVE" $INHIBIT 2>/dev/null || true
  echo; echo "batch: $BATCH"
  column -s, -t "$BATCH/runs.csv" 2>/dev/null || cat "$BATCH/runs.csv"
  echo; python3 "$DIR/batch_check.py" "$BATCH" | tee "$BATCH/check.txt" || echo "warn: batch_check.py failed"
}
trap cleanup EXIT
trap 'echo "interrupted"; exit 130' INT TERM
# Batch-wide frequency environment (-L, -U); cleanup() puts the old values back.
[ -n "$RLIM" ] && echo "$RLIM" | sudo tee "$SUGOV_RL" >/dev/null
[ -n "$UCLAMP" ] && echo "$UCLAMP" | sudo tee "$UCLAMP_RT" >/dev/null
{ echo "sugov_rate_limit_us=$(cat $SUGOV_RL) (before batch $RLIM0)"
  echo "uclamp_min_rt_default=$(cat $UCLAMP_RT) (before batch $UCLAMP0)"; } >> "$BATCH/batch.txt"

meta_get() { grep -m1 "^$2=" "$1/meta.txt" 2>/dev/null | cut -d= -f2- || true; }
frame_stats() {  # frames p99 p99.9 (ms) from the capture's MangoHud log
  python3 - "$1" <<EOF 2>/dev/null || echo "na na na"
import sys; sys.path.insert(0, "$DIR")
from pathlib import Path
import numpy as np, trace_report as tr
m = tr.load_mangohud(Path(sys.argv[1]))
print("na na na" if m is None else "%d %.2f %.2f" % (len(m["ft"]), np.percentile(m["ft"], 99), np.percentile(m["ft"], 99.9)))
EOF
}

cs2_nice_list > "$NICE_ORIG"
echo "cs2_nice_start=$(awk '{ c[$2]++ } END { for (n in c) printf "%s:%d ", n, c[n] }' "$NICE_ORIG")" >> "$BATCH/batch.txt"
K=${#ORDER[@]} RUN=0
for i in $(seq "$N"); do
  for j in $(seq 0 $((K - 1))); do
    s="${ORDER[$(((i - 1 + j) % K))]}"
    RUN=$((RUN + 1))
    echo; echo "### run $RUN/$((N * K)): $s (round $i/$N)"
    # Fresh scheduler every run so each run starts from the same state.
    start_sched "$s" || { echo "$RUN,$s,$i,,sched_failed$NOVAL" >> "$BATCH/runs.csv"; continue; }
    sleep 5
    if [ -n "$WAIT" ]; then
      focus_cs2
      msg="workload keeps running"
      if [ -n "$KEY" ]; then xdotool keydown "$KEY" sleep 0.1 keyup "$KEY"; msg="sent $KEY to restart"; fi
      for t in $(seq "$WAIT" -1 1); do printf '\r%s; capture in %2ds ' "$msg" "$t"; sleep 1; done; echo
    else
      read -rp "restart the map, press Enter, then switch to the game within 3s (s=skip, q=quit): " ans < /dev/tty
      case "$ans" in s) echo "$RUN,$s,$i,,skipped$NOVAL" >> "$BATCH/runs.csv"; continue ;; q) exit 0 ;; esac
    fi

    if [ -n "$NIC_USED" ]; then
      nv="${NIC[$s]:-orig}"; echo "cs2 nice $nv: $(set_cs2_nice "$nv")" | tee -a "$BATCH/sched_$s.log"
    fi
    if [ -n "$SLC_USED" ] || [ -n "$RESET_SLICE" ]; then  # after nice: cs2_slice.py keeps each thread's nice
      sv="${SLC[$s]:-0}"; echo "cs2 slice ${sv}us: $(sudo "$DIR/cs2_slice.py" "$sv" 2>&1) threads" | tee -a "$BATCH/sched_$s.log"
    fi
    status=ok
    OUT_ROOT="$BATCH" "$DIR/cs2_capture.sh" "${s}_r${i}" "$DUR" "$MODE" 2>&1 \
      | tee "$BATCH/capture_${s}_r${i}.log" || status=capture_failed
    d="$(ls -d "$BATCH/${s}_r${i}_"* 2>/dev/null | tail -1 || true)"
    sched_alive || status=sched_died
    if [ -n "$d" ]; then read -r frames p99 p999 <<<"$(frame_stats "$d")"; else frames=na p99=na p999=na; fi
    # CS2's own work per frame (same scene, any scheduler) and IPC: a shift means the game did
    # something else in this run (batch_check.py flags it)
    read -r ipf ipc <<<"$(awk -v i="$(meta_get "$d" perf_instructions)" -v c="$(meta_get "$d" perf_cycles)" \
      -v f="$frames" 'BEGIN { if (i > 0 && f > 0) printf "%.1f ", i / f / 1e6; else printf "na ";
                             if (i > 0 && c > 0) printf "%.3f\n", i / c; else print "na" }')"
    [ "$frames" = na ] && [ "$status" = ok ] && status=no_mango
    tc="$(meta_get "$d" throttle_core_events)" tp="$(meta_get "$d" throttle_pkg_events)"
    mhz="$(meta_get "$d" cpu_bzy_mhz)" pw="$(meta_get "$d" pkg_w)" ej="$(meta_get "$d" pkg_energy_j)"
    pl1="$(meta_get "$d" rapl_pl1_w_min)"
    echo "$RUN,$s,$i,$(basename "$d"),$status,$(meta_get "$d" temp_start_c),$(meta_get "$d" temp_end_c),$tc,$tp," \
         "$(meta_get "$d" throttle_core_ms),$mhz,$pw,$ej,$pl1,$frames,$p99,$p999," \
         "$(meta_get "$d" swapin_pages),$(meta_get "$d" swapout_pages),$(meta_get "$d" cs2_swap_kb_start)," \
         "$(meta_get "$d" rapl_pl1_w_start),$ipf,$ipc,$(meta_get "$d" cs2_cores),$(meta_get "$d" bg_cores)," \
         "$(meta_get "$d" other_cores),$(meta_get "$d" bg_threads_start),$(meta_get "$d" cs2_render_nice)," \
         "$(meta_get "$d" cs2_nice)" \
      | tr -d ' ' >> "$BATCH/runs.csv"
    echo "-> $status  frames=$frames p99=${p99}ms p99.9=${p999}ms  ${mhz}MHz ${pw}W ${ej}J PL1min=${pl1}W" \
         " throttle core+$tc pkg+$tp  ins/frame=${ipf}M cs2=$(meta_get "$d" cs2_cores) bg=$(meta_get "$d" bg_cores) cores"
  done
done
