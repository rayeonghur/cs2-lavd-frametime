#!/usr/bin/env bash
# Usage: greedy_check.sh [rounds]
# Non-CS2 check of LAVD's greedy flag. Configs (rotated order per round):
#   base  = patched scx_lavd ($LAVD_BIN) with default options, i.e. upstream behavior
#   fix   = base + --greedy-fix (avg_svc_time_iwgt averaged over tasks' cumulative service time)
#   eevdf = no sched_ext
# (The run in the report used two separate builds of upstream a730d683c, without and with the fix.)
# Per LAVD config: idle samples 10 s; then load = wl_sleeper (5 ms period, 50 us work) + 8 wl_hog:
#   phase A 20 s latency only (no sampler running), phase B: --monitor 1 for 5 s, samples for 10 s.
# EEVDF: phase A only. Outputs go to $TRACES/greedy_<ts>/; summarize with greedy_report.py.
set -euo pipefail
ROUNDS=${1:-3}
D=$(cd "$(dirname "$0")" && pwd)
. "$D/../env.sh"
WL=$GREEDY_WL
OUT=$TRACES/greedy_$(date +%Y%m%d_%H%M%S)
BIN=$LAVD_BIN
declare -A FLAGS=([base]="" [fix]="--greedy-fix")
PERIOD_US=5000 WORK_US=50 NHOG=8

state() { cat /sys/kernel/sched_ext/state; }
[ "$(state)" = disabled ] || { echo "stop the running sched_ext scheduler first"; exit 1; }
for b in "$BIN" "$WL"; do [ -x "$b" ] || { echo "missing $b"; exit 1; }; done
pgrep -x cs2 >/dev/null && { echo "close CS2 first"; exit 1; }
mkdir -p "$OUT"
sudo -v
( while sleep 50; do sudo -n true; done ) & KEEP=$!
cleanup() { kill $KEEP 2>/dev/null || true; pkill -x wl_hog 2>/dev/null || true; pkill -x wl_sleeper 2>/dev/null || true
            sudo pkill -INT -x scx_lavd 2>/dev/null || true; }
trap cleanup EXIT

dump_sysstat() {  # global sys_stat (avg_svc_time_iwgt etc.) of the running scheduler
	local id
	for id in $(sudo bpftool map list -j | python3 -c 'import json,sys
for m in json.load(sys.stdin):
    if m.get("name","").endswith((".bss",".data")): print(m["id"])'); do
		sudo bpftool map dump id "$id" -j > "$1" 2>/dev/null || continue
		grep -q avg_svc_time_iwgt "$1" && return 0
	done
	echo "sys_stat map not found" > "$1"
}

load() {  # load <tag> <secs>: hogs + sleeper, sleeper summary to <tag>.lat.txt
	"$WL" hog $NHOG $(($2 + 2)) & local H=$!
	sleep 1
	"$WL" sleeper "$2" $PERIOD_US $WORK_US "$OUT/$1.lat.csv" > "$OUT/$1.lat.txt"
	wait $H
	echo "  $1: $(cat "$OUT/$1.lat.txt")"
}

run_lavd() {  # run_lavd <cfg> <round>
	local cfg=$1 r=$2 bin=$BIN t="$1_r$2"
	# shellcheck disable=SC2086  # empty or one flag
	sudo "$bin" ${FLAGS[$cfg]} > "$OUT/$t.sched.log" 2>&1 &
	for _ in $(seq 30); do [ "$(state)" = enabled ] && break; sleep 0.5; done
	[ "$(state)" = enabled ] || { echo "$cfg failed to start (see $OUT/$t.sched.log)"; exit 1; }
	sleep 3
	sudo timeout -s INT 10 "$bin" --monitor-sched-samples 100 > "$OUT/$t.idle.samples.txt" 2>&1 || true
	dump_sysstat "$OUT/$t.idle.sysstat.json"
	load "$t.A" 20
	"$WL" hog $NHOG 18 & local H=$!
	"$WL" sleeper 17 $PERIOD_US $WORK_US "$OUT/$t.B.lat.csv" > "$OUT/$t.B.lat.txt" & local S=$!
	sleep 1
	sudo timeout -s INT 5 "$bin" --monitor 1 > "$OUT/$t.B.monitor.txt" 2>&1 || true
	sudo timeout -s INT 10 "$bin" --monitor-sched-samples 100 > "$OUT/$t.B.samples.txt" 2>&1 || true
	dump_sysstat "$OUT/$t.B.sysstat.json"
	wait $S $H
	sudo pkill -INT -x scx_lavd || true
	for _ in $(seq 30); do [ "$(state)" = disabled ] && break; sleep 0.5; done
	sleep 5
}

{
	echo "date $(date -Is)"; echo "kernel $(uname -r)"; echo "rounds $ROUNDS"
	echo "workload sleeper period ${PERIOD_US}us work ${WORK_US}us, hogs $NHOG"
	echo "bin $BIN $(sha256sum "$BIN" | cut -c1-12)"
	for c in "${!FLAGS[@]}"; do echo "flags.$c ${FLAGS[$c]}"; done
	echo "governor $(cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor)"
} > "$OUT/meta.txt"

ORDER=(base fix eevdf)
for r in $(seq "$ROUNDS"); do
	echo "round $r/$ROUNDS"
	for i in 0 1 2; do
		cfg=${ORDER[$(( (i + r - 1) % 3 ))]}
		echo " $cfg"
		if [ "$cfg" = eevdf ]; then load "eevdf_r$r.A" 20; sleep 5; else run_lavd "$cfg" "$r"; fi
	done
done
echo "done -> $OUT"
