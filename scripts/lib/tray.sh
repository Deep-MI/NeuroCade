#!/usr/bin/env bash
# shellcheck shell=bash
# Status icon (macOS menu bar / Linux top bar) for launches from a terminal.
# This library decides whether to show it, picks its implementation and owns
# its PID file.
#
# On Linux the icon is `neurocade-tray` from the bridge environment: a small
# Python process that speaks StatusNotifierItem over D-Bus and needs neither
# GTK nor Electron. It is used whenever the desktop provides a
# StatusNotifierWatcher (KDE, XFCE, Ubuntu GNOME's AppIndicator extension).
# Otherwise, and always on macOS, the Electron process client/electron/tray.mjs
# is used when the client's Electron dependency is installed.
#
# NEUROCADE_TRAY=auto (default) shows the icon for `start` and `start -d` in a
# desktop session when one of those is available; true does the same but
# explains why it was skipped; false (or `start --no-tray`) never shows it. A
# foreground start removes the icon when it exits. The desktop window launcher
# passes --no-tray: its window is the indicator.

TRAY_PID_FILE="$RUNTIME_DIR/tray.pid"
TRAY_LOG="$RUNTIME_DIR/tray.log"
TRAY_ELECTRON_IDENTITY="electron/tray.mjs"
TRAY_PYTHON_IDENTITY="bin/neurocade-tray"
TRAY_MODE="${NEUROCADE_TRAY:-auto}"

tray_platform() {
  printf '%s\n' "${TRAY_PLATFORM:-$(uname -s 2>/dev/null || true)}"
}

tray_mode() {
  case "$TRAY_MODE" in
    auto|AUTO|"") echo auto ;;
    1|true|TRUE|yes|YES|on|ON) echo true ;;
    0|false|FALSE|no|NO|off|OFF) echo false ;;
    *) echo invalid ;;
  esac
}

# Print the Electron executable installed for the client, if any. Electron's
# npm package downloads its binary on first use (or via its install-electron
# command) and records the relative path in path.txt. A start never triggers
# that download itself.
tray_electron_binary() {
  local package_dir="$ROOT_DIR/client/node_modules/electron" relative
  relative="$(sed -n '1p' "$package_dir/path.txt" 2>/dev/null)" || return 1
  [[ -n "$relative" && -x "$package_dir/dist/$relative" ]] || return 1
  printf '%s\n' "$package_dir/dist/$relative"
}

# Print the bridge environment's Python status icon, if installed. It exists
# on Linux only, where the bridge package depends on jeepney.
tray_python_binary() {
  local binary="${BRIDGE_VENV:-$RUNTIME_DIR/bridge-venv}/bin/neurocade-tray"
  [[ "$(tray_platform)" == Linux && -x "$binary" ]] || return 1
  printf '%s\n' "$binary"
}

# Pick the implementation that can show the icon: TRAY_BACKEND=python or
# electron. The Python icon needs a panel that hosts StatusNotifierItems;
# Electron falls back to legacy tray protocols on its own. On failure,
# TRAY_SKIP_REASON says why.
tray_backend() {
  local python_tray status=0
  TRAY_BACKEND=""
  TRAY_SKIP_REASON=""
  if python_tray="$(tray_python_binary)"; then
    TRAY_SKIP_REASON="$(timeout 5 "$python_tray" --check 2>&1)" || status=$?
    if (( status == 0 )); then
      TRAY_BACKEND=python
      return 0
    fi
    (( status == 124 )) && TRAY_SKIP_REASON="the desktop's session bus did not answer within 5 seconds"
  fi
  if tray_electron_binary >/dev/null; then
    TRAY_BACKEND=electron
    return 0
  fi
  if [[ -z "$TRAY_SKIP_REASON" ]]; then
    if [[ "$(tray_platform)" == Linux ]]; then
      TRAY_SKIP_REASON="the bridge environment has no neurocade-tray; rerun ./scripts/run.sh start, or install the client's Electron with 'npm --prefix client ci && npm --prefix client exec install-electron'"
    else
      TRAY_SKIP_REASON="the status icon needs the client's Electron binary; run ./scripts/desktop/run.sh once, or 'npm --prefix client ci && npm --prefix client exec install-electron'"
    fi
  fi
  return 1
}

# A status icon needs a graphical login session on this machine: not an SSH
# shell on macOS, and an X11/Wayland display plus a D-Bus session bus (which
# carries the StatusNotifierItem protocol) on Linux.
tray_desktop_session() {
  case "$(tray_platform)" in
    Darwin)
      [[ -z "${SSH_CONNECTION:-}${SSH_TTY:-}" ]]
      ;;
    Linux)
      [[ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]] || return 1
      [[ -n "${DBUS_SESSION_BUS_ADDRESS:-}" || -S "${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/bus" ]]
      ;;
    *)
      return 1
      ;;
  esac
}

# Succeed when the icon should be shown; explain a skip only if it was
# explicitly requested.
tray_should_start() {
  local mode
  mode="$(tray_mode)"
  case "$mode" in
    false) return 1 ;;
    invalid)
      echo "WARN: NEUROCADE_TRAY must be auto, true or false; not showing the status icon" >&2
      return 1
      ;;
  esac
  if ! tray_desktop_session; then
    [[ "$mode" == true ]] && echo "WARN: no desktop session; not showing the NeuroCade status icon" >&2
    return 1
  fi
  if ! tray_backend; then
    [[ "$mode" == true ]] && echo "WARN: not showing the NeuroCade status icon: $TRAY_SKIP_REASON" >&2
    return 1
  fi
}

# Print the identity of the recorded icon process, if it is still ours.
tray_running_identity() {
  local identity
  for identity in "$TRAY_PYTHON_IDENTITY" "$TRAY_ELECTRON_IDENTITY"; do
    if pid_matches "$TRAY_PID_FILE" "$identity"; then
      printf '%s\n' "$identity"
      return 0
    fi
  done
  return 1
}

tray_running() {
  tray_running_identity >/dev/null
}

start_tray() {
  # A running icon is reused as is, without probing the desktop again.
  tray_running && return 0
  tray_should_start || return 0
  rm -f "$TRAY_PID_FILE"
  local pid where
  local -a command=()
  if [[ "$TRAY_BACKEND" == python ]]; then
    command=("$(tray_python_binary)" --root "$ROOT_DIR" --runtime-dir "$RUNTIME_DIR" --bridge-port "$BRIDGE_PORT")
  else
    command=("$(tray_electron_binary)")
    # Match scripts/desktop/run.sh: Ubuntu's AppArmor policy blocks Chromium's
    # unprivileged user-namespace sandbox for binaries outside /opt.
    [[ "$(tray_platform)" == Linux ]] && command+=(--no-sandbox --disable-gpu-sandbox --disable-setuid-sandbox)
    command+=("$ROOT_DIR/client/electron/tray.mjs")
  fi
  NEUROCADE_ROOT="$ROOT_DIR" \
    NEUROCADE_RUNTIME_DIR="$RUNTIME_DIR" \
    NEUROCADE_BRIDGE_PORT="$BRIDGE_PORT" \
    nohup "${command[@]}" >>"$TRAY_LOG" 2>&1 </dev/null &
  pid=$!
  disown "$pid" 2>/dev/null || true
  # /proc start times exist only on Linux; elsewhere the PID and command
  # identity still guard against a recycled PID.
  write_pid_file "$pid" "$TRAY_PID_FILE" 2>/dev/null || printf '%s\n' "$pid" >"$TRAY_PID_FILE"
  where="$( [[ "$(tray_platform)" == Darwin ]] && echo "menu bar" || echo "top bar" )"
  echo "Status icon: shown in the $where (disable with --no-tray or NEUROCADE_TRAY=false)"
}

stop_tray() {
  local identity
  identity="$(tray_running_identity)" || identity="$TRAY_PYTHON_IDENTITY"
  # With no live icon of ours, stop_pid_file removes a stale record and
  # refuses to touch an unrelated live process.
  stop_pid_file "$TRAY_PID_FILE" "$identity"
}
