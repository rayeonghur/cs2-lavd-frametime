# Paths shared by the scripts in tools/ (sourced). Each can be overridden from the environment.
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LAVD_BIN="${LAVD_BIN:-$REPO/scx/target/release/scx_lavd}"   # scx_lavd built with scx_lavd/*.patch
TRACES="${TRACES:-$REPO/traces}"                             # batch and capture output
TRACEBOX="${TRACEBOX:-$(command -v tracebox || echo "$HOME/.local/bin/tracebox")}"
GREEDY_WL="${GREEDY_WL:-$REPO/tools/greedy/greedy_wl}"      # CPU load processes (greedy/build.sh)
