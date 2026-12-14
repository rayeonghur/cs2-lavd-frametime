#!/usr/bin/env bash
# Build greedy_wl (CPU load processes wl_hog and the periodic task wl_sleeper).
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
gcc -O2 -Wall -o "$DIR/greedy_wl" "$DIR/greedy_wl.c"
echo "built $DIR/greedy_wl"
