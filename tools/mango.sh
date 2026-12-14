# MangoHud 0.6.x logging control via its toggle_logging hotkey (sourced by capture scripts).
# Logging start creates <name>.csv; stop writes <name>_summary.csv. Keys can be missed
# while the game is not presenting frames, so every toggle is verified and retried.

# Log folder = output_folder of the config the running game uses (MANGOHUD_CONFIGFILE in its
# environment, e.g. cs2_shm.conf to log to tmpfs), else of the default config.
_mango_conf="$(tr '\0' '\n' 2>/dev/null < "/proc/$(pgrep -xo cs2)/environ" | grep -m1 '^MANGOHUD_CONFIGFILE=' | cut -d= -f2- || true)"
MANGO_DIR="${MANGO_DIR:-$(sed -n 's/^output_folder=//p' "${_mango_conf:-$HOME/.config/MangoHud/MangoHud.conf}" 2>/dev/null | tail -1 || true)}"
MANGO_DIR="${MANGO_DIR:-$HOME/mangologs-vapormark}"
mkdir -p "$MANGO_DIR"
# Unset (e.g. VSCode shell): take the desktop session's display from the Steam client,
# since it differs between Xorg (:1, gdm Xauthority) and Wayland (Xwayland :0, mutter auth).
_steam_env() { tr '\0' '\n' 2>/dev/null < "/proc/$(pgrep -xo steam)/environ" | grep -m1 "^$1=" | cut -d= -f2-; }
export DISPLAY="${DISPLAY:-$(_steam_env DISPLAY)}"
export DISPLAY="${DISPLAY:-:1}"
export XAUTHORITY="${XAUTHORITY:-$(_steam_env XAUTHORITY)}"
export XAUTHORITY="${XAUTHORITY:-/run/user/$(id -u)/gdm/Xauthority}"

# Must match toggle_logging in MangoHud.conf (Shift_L+F2 collides with the CS2 demo UI).
MANGO_MOD="${MANGO_MOD:-Shift_R}"
MANGO_KEY="${MANGO_KEY:-F9}"
_mango_key() { xdotool keydown "$MANGO_MOD" keydown "$MANGO_KEY" sleep 0.1 keyup "$MANGO_KEY" keyup "$MANGO_MOD"; }
_mango_ls() { ls "$MANGO_DIR"/*.csv 2>/dev/null | sort; }
_mango_new() { comm -13 <(echo "$1") <(_mango_ls); }

# Start a fresh log; prints its CSV path.
mango_start() {
  local before new log
  for _ in 1 2 3 4 5; do
    before="$(_mango_ls)"
    _mango_key
    sleep 1.5
    new="$(_mango_new "$before")"
    log="$(echo "$new" | grep -v '_summary\.csv$' | head -1)"
    # Started and not immediately stopped (double toggle) -> done.
    if [ -n "$log" ] && [ ! -f "${log%.csv}_summary.csv" ]; then
      echo "$log"
      return 0
    fi
    # Otherwise the key was missed, or it stopped a stale log; retry.
    [ -n "$new" ] && echo "mango: stray log stopped: $new" >&2
  done
  echo "mango: failed to start logging" >&2
  return 1
}

# Stop the log started by mango_start; waits for its summary.
mango_stop() {
  local log="$1" before new
  for _ in 1 2 3 4 5; do
    before="$(_mango_ls)"
    _mango_key
    sleep 1.5
    [ -f "${log%.csv}_summary.csv" ] && return 0
    new="$(_mango_new "$before" | grep -v '_summary\.csv$' || true)"
    if [ -n "$new" ]; then
      # Logging was already off and we started a new one; stop and drop it.
      echo "mango: log was not running; discarding $new" >&2
      sleep 0.5; _mango_key; sleep 1.5
      rm -f "$new" "${new%.csv}_summary.csv"
      return 1
    fi
  done
  echo "mango: failed to stop logging (press Shift_R+F9 in game)" >&2
  return 1
}
