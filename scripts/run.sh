#!/usr/bin/env bash
# Launch NeuroCade with a host-native bridge and a matched Docker or Apptainer app.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${ENV_FILE:-$ROOT_DIR/.env}"
cd "$ROOT_DIR"
source "$ROOT_DIR/scripts/lib/env.sh"
source "$ROOT_DIR/scripts/lib/managed_python.sh"
source "$ROOT_DIR/scripts/lib/docker_cli.sh"
source "$ROOT_DIR/scripts/lib/processes.sh"
source "$ROOT_DIR/scripts/lib/provenance.sh"
load_env_file
configure_docker_cli_path

RUNTIME="${NEUROCADE_RUNTIME:-}"
HOST_DATA_DIR="${HOST_DATA_DIR:-$ROOT_DIR/neurocade-data}"
[[ "$HOST_DATA_DIR" == /* ]] || HOST_DATA_DIR="$ROOT_DIR/$HOST_DATA_DIR"
# The bridge reports its data root in pathlib-normalized form (no "." segments or
# duplicate slashes), and bridge_health compares against this exact string.
normalize_path() {
  local path="$1"
  while [[ "$path" == *"//"* ]]; do path="${path//\/\//\/}"; done
  while [[ "$path" == *"/./"* ]]; do path="${path//\/.\//\/}"; done
  path="${path%/.}"
  while [[ "$path" == */ && "$path" != / ]]; do path="${path%/}"; done
  printf '%s' "$path"
}
HOST_DATA_DIR="$(normalize_path "$HOST_DATA_DIR")"
RUNTIME_DIR="$ROOT_DIR/.runtime"
INSTALL_ID_FILE="$RUNTIME_DIR/install-id"
INSTALL_ID=""
[[ -s "$INSTALL_ID_FILE" ]] && INSTALL_ID="$(sed -n '1p' "$INSTALL_ID_FILE")"
APPTAINER_DATABASE_DIR="$RUNTIME_DIR/database"
IMAGE_DIR="$RUNTIME_DIR/images"
BRIDGE_VENV="$RUNTIME_DIR/bridge-venv"
BRIDGE_BIN="$BRIDGE_VENV/bin/neurocade-runtime-bridge"
BRIDGE_TOKEN_FILE="$RUNTIME_DIR/bridge-token"
SOURCE_TOKEN_FILE="$RUNTIME_DIR/source-token"
BRIDGE_PID_FILE="$RUNTIME_DIR/bridge.pid"
BRIDGE_LOG="$RUNTIME_DIR/bridge.log"
LAUNCH_ID_FILE="$RUNTIME_DIR/launch-id"
LAUNCHER_LOCK_DIR="$RUNTIME_DIR/launcher.lock"
APP_PID_FILE="$RUNTIME_DIR/app.pid"
APP_LOG="$RUNTIME_DIR/app.log"
APP_URL_FILE="$RUNTIME_DIR/app-url"
BRIDGE_PORT="${NEUROCADE_BRIDGE_PORT:-8765}"
HTTP_BIND="${APP_HTTP_BIND:-127.0.0.1}"
MCP_ENABLED="${NEUROCADE_MCP_ENABLED:-false}"
MCP_ACCESS="${NEUROCADE_MCP_ACCESS:-standard}"
MCP_EXPLICIT=0
HTTP_PORT="${APP_HTTP_PORT:-8000}"
MAX_UPLOAD_FILES="${MAX_UPLOAD_FILES:-30000}"
STARTUP_TIMEOUT_SECONDS="${NEUROCADE_STARTUP_TIMEOUT_SECONDS:-120}"
IMAGE="${NEUROCADE_IMAGE:-docker.io/deepmi/neurocade:latest}"
CONTAINER_NAME="${NEUROCADE_CONTAINER_NAME:-neurocade}"
DATABASE_VOLUME="${NEUROCADE_DATABASE_VOLUME:-neurocade-database}"
DOCKER_PLATFORM="${NEUROCADE_DOCKER_PLATFORM:-}"
APP_SIF_MODE="${NEUROCADE_APP_SIF_MODE:-}"
APP_SIF="$IMAGE_DIR/neurocade-app-amd64.sif"
BRIDGE_PACKAGE="${NEUROCADE_BRIDGE_PACKAGE:-$ROOT_DIR/packages/neurocade-runtime-tools}"
TOOL_MANIFEST="$ROOT_DIR/config/tool_images.json"
DOCKER_ENV_FILE="$RUNTIME_DIR/docker.env"
SAMPLE_CASE_DIR="$ROOT_DIR/sample_case"
SAMPLE_CASE_NAME="${NEUROCADE_SAMPLE_CASE_NAME:-FastSurfer_Rhineland_0000}"
SAMPLE_CASE_URL="${NEUROCADE_SAMPLE_CASE_URL:-https://github.com/Deep-MI/NeuroCade/releases/download/v2026.6.7/neurocade-sample-case-FastSurfer_Rhineland_0000.tar.gz}"
SAMPLE_CASE_SHA256="${NEUROCADE_SAMPLE_CASE_SHA256:-71814b4687180e10543523bb07292725f4b165acce7d0f9d34148028daa061b7}"
source "$ROOT_DIR/scripts/lib/tray.sh"

usage() {
  cat <<'EOF'
Usage: ./scripts/run.sh [start|stop|restart|status|logs|pull|build|prepare-tools|doctor|repair] [options]

NEUROCADE_RUNTIME=docker|apptainer is required and selects both the application
artifact and the host tool runtime. Start options: -d, --detach, --build, --port PORT, --mcp, --mcp-access read|standard, --no-tray.

stop and restart refuse while workflows are running, since stopping ends them;
add --force to stop them anyway. restart stops NeuroCade and starts it again in
the background; with --build (Docker) it first rebuilds the application image.

A start in a desktop session shows a NeuroCade status icon in the macOS menu
bar or Linux top bar while NeuroCade runs (NEUROCADE_TRAY=auto|true|false,
default auto). A foreground start removes it when it exits.
EOF
}

fail() { echo "ERROR: $*" >&2; exit 1; }
# Distinct from failures, so callers (the status icons, update rollback) can
# tell "workflows are still running" apart from a stop that went wrong.
STOP_REFUSED_EXIT=3
truthy() { case "${1:-}" in 1|true|TRUE|yes|YES|on|ON) return 0 ;; *) return 1 ;; esac; }

print_browser_url() {
  local browser_url="$1"
  if [[ -n "${NO_COLOR+x}" || ! -t 1 ]]; then
    printf 'Open NeuroCade in a browser at %s\n' "$browser_url"
    return
  fi
  printf '\033[1;32mOpen NeuroCade in a browser at\033[0m \033[1;36m%s\033[0m\n' "$browser_url"
}

validate_configuration() {
  case "$RUNTIME" in docker|apptainer) ;; *) fail "NEUROCADE_RUNTIME=docker|apptainer is required. Rerun scripts/install.sh --runtime docker|apptainer." ;; esac
  [[ "$BRIDGE_PORT" =~ ^[0-9]+$ ]] && (( BRIDGE_PORT > 0 && BRIDGE_PORT < 65536 )) || fail "Invalid NEUROCADE_BRIDGE_PORT"
  [[ "$HTTP_PORT" =~ ^[0-9]+$ ]] && (( HTTP_PORT > 0 && HTTP_PORT < 65536 )) || fail "Invalid APP_HTTP_PORT"
  [[ "$MAX_UPLOAD_FILES" =~ ^[0-9]+$ ]] && (( MAX_UPLOAD_FILES > 0 )) || fail "Invalid MAX_UPLOAD_FILES"
  [[ "$DATABASE_VOLUME" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]+$ ]] || fail "Invalid NEUROCADE_DATABASE_VOLUME"
  if [[ "$RUNTIME" == "docker" ]]; then
    command -v docker >/dev/null 2>&1 || fail "Docker is required for the docker profile"
  else
    case "$APP_SIF_MODE" in release|source) ;; *) fail "The Apptainer artifact mode is missing; rerun scripts/install.sh" ;; esac
    [[ "$(uname -s)" == "Linux" && "$(uname -m)" == "x86_64" ]] || fail "Apptainer profile currently requires Linux amd64"
    [[ "$(id -u)" -ne 0 ]] || fail "The rootless Apptainer profile must be run as a non-root user"
    [[ -r /proc/sys/user/max_user_namespaces ]] && (( $(cat /proc/sys/user/max_user_namespaces) > 0 )) || fail "User namespaces are required"
    command -v apptainer >/dev/null 2>&1 || fail "Apptainer is required for the apptainer profile"
    apptainer exec --help 2>&1 | grep -q -- '--no-home' || fail "Apptainer does not support required rootless flags"
  fi
}

ensure_directories() {
  mkdir -p "$RUNTIME_DIR" "$IMAGE_DIR" "$HOST_DATA_DIR/output" "$HOST_DATA_DIR/.tmp" "$APPTAINER_DATABASE_DIR" "$SAMPLE_CASE_DIR"
}

ensure_bridge_environment() {
  local python_bin managed_identity bridge_identity=""
  require_managed_uv || fail "Managed Python tooling is unavailable"
  python_bin="$(managed_python_path)" || fail "Managed Python $NEUROCADE_PYTHON_VERSION is missing; rerun scripts/install.sh"
  managed_identity="$(python_runtime_identity "$python_bin")"
  if [[ -x "$BRIDGE_VENV/bin/python" ]]; then
    bridge_identity="$(python_runtime_identity "$BRIDGE_VENV/bin/python" 2>/dev/null || true)"
  fi
  if [[ "$bridge_identity" != "$managed_identity" ]]; then
    managed_uv venv --clear --python "$python_bin" "$BRIDGE_VENV"
  fi
  [[ -e "$BRIDGE_PACKAGE" ]] || fail "The matched runtime bridge package is missing; rerun scripts/install.sh"
  ensure_bridge_package "$BRIDGE_PACKAGE" "$BRIDGE_BIN" "$BRIDGE_VENV/.package-fingerprint" "$managed_identity"
  [[ -x "$BRIDGE_BIN" ]] || fail "Managed runtime bridge installation failed"
  if [[ "$MCP_ENABLED" == true ]]; then
    ensure_bridge_package "$ROOT_DIR/packages/neurocade-mcp" "$BRIDGE_VENV/bin/neurocade-mcp" "$BRIDGE_VENV/.mcp-fingerprint" "$managed_identity"
    echo "Local agent connector: $BRIDGE_VENV/bin/neurocade-mcp"
  fi
}

ensure_bridge_package() {
  local package="$1" executable="$2" marker="$3" identity="$4" fingerprint installed_fingerprint=""
  fingerprint="$("$BRIDGE_VENV/bin/python" "$ROOT_DIR/scripts/package_fingerprint.py" "$package" "$identity")"
  [[ ! -f "$marker" ]] || installed_fingerprint="$(cat "$marker")"
  if [[ ! -x "$executable" || "$fingerprint" != "$installed_fingerprint" || "${COMMAND:-}" == repair ]]; then
    managed_uv pip install --reinstall --python "$BRIDGE_VENV/bin/python" "$package"
    printf '%s\n' "$fingerprint" >"$marker"
  fi
}

python_runtime_identity() {
  "$1" -c 'import platform; print(f"{platform.python_version()}:{platform.machine()}")'
}

report_managed_toolchain() {
  local process_arch host_arch python_bin python_details
  process_arch="$(neurocade_process_arch)"
  host_arch="$(neurocade_host_arch)"
  echo "OK: host is $(uname -s) $host_arch"
  if neurocade_is_rosetta; then
    echo "INFO: installer shell uses Rosetta ($process_arch); managed tools target native $host_arch"
  fi
  echo "OK: $("$MANAGED_UV_BIN" --version) at $MANAGED_UV_BIN"
  python_bin="$(managed_python_path)" || fail "Managed Python $NEUROCADE_PYTHON_VERSION is missing"
  python_details="$("$python_bin" -c 'import platform; print(f"Python {platform.python_version()} ({platform.machine()})")')"
  echo "OK: $python_details at $python_bin"
  [[ -z "$DOCKER_PLATFORM" ]] || echo "OK: Docker application platform is $DOCKER_PLATFORM"
  if [[ "$host_arch" == "arm64" && "$python_details" != *"(arm64)"* ]]; then
    echo "WARN: managed Python is translated; rerun scripts/install.sh to install native arm64 tools" >&2
  fi
}

ensure_token() {
  if [[ ! -s "$BRIDGE_TOKEN_FILE" ]]; then
    umask 077
    "$BRIDGE_VENV/bin/python" -c 'import secrets; print(secrets.token_urlsafe(32))' >"$BRIDGE_TOKEN_FILE"
  fi
  chmod 600 "$BRIDGE_TOKEN_FILE"
  if [[ ! -s "$SOURCE_TOKEN_FILE" ]]; then
    umask 077
    "$BRIDGE_VENV/bin/python" -c 'import secrets; print(secrets.token_urlsafe(32))' >"$SOURCE_TOKEN_FILE"
  fi
  chmod 600 "$SOURCE_TOKEN_FILE"
}

load_launch_id() {
  LAUNCH_ID=""
  [[ -s "$LAUNCH_ID_FILE" ]] && LAUNCH_ID="$(sed -n '1p' "$LAUNCH_ID_FILE")"
  return 0
}

new_launch_id() {
  umask 077
  LAUNCH_ID="$("$BRIDGE_VENV/bin/python" -c 'import uuid; print(uuid.uuid4())')"
  printf '%s\n' "$LAUNCH_ID" >"$LAUNCH_ID_FILE"
  chmod 600 "$LAUNCH_ID_FILE"
}

port_in_use() {
  local port="$1"
  if command -v lsof >/dev/null 2>&1; then
    lsof -nP -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1
    return
  fi
  if command -v ss >/dev/null 2>&1; then
    ss -H -ltn "sport = :$port" 2>/dev/null | grep -q .
    return
  fi
  return 1
}

describe_port_owner() {
  local port="$1" pid
  command -v lsof >/dev/null 2>&1 || return 0
  pid="$(lsof -nP -iTCP:"$port" -sTCP:LISTEN -t 2>/dev/null | sed -n '1p')"
  [[ "$pid" =~ ^[0-9]+$ ]] || return 0
  printf 'PID %s (%s)' "$pid" "$(ps -p "$pid" -o comm= 2>/dev/null | sed -n '1p')"
}

select_http_port() {
  local requested="$HTTP_PORT"
  while port_in_use "$HTTP_PORT"; do
    (( HTTP_PORT < 65535 )) || fail "No available application port"
    HTTP_PORT=$((HTTP_PORT + 1))
  done
  [[ "$HTTP_PORT" == "$requested" ]] || echo "Port $requested is occupied; using $HTTP_PORT."
}

bridge_health() {
  [[ -n "${LAUNCH_ID:-}" ]] || return 1
  "$BRIDGE_VENV/bin/python" -c 'import sys,requests; from neurocade_runtime_tools.protocol import PROTOCOL_VERSION; h={"Authorization":"Bearer "+open(sys.argv[2]).read().strip(),"X-NeuroCade-Launch-ID":sys.argv[4]}; r=requests.get(sys.argv[1]+"/v1/health",headers=h,timeout=5); r.raise_for_status(); p=r.json(); expected={"protocol_version":PROTOCOL_VERSION,"backend":sys.argv[3],"launch_id":sys.argv[4],"docker_platform":sys.argv[5] or None,"data_root":sys.argv[6],"image_dir":sys.argv[7]}; raise SystemExit(0 if all(p.get(k)==v for k,v in expected.items()) else 1)' \
    "http://127.0.0.1:$BRIDGE_PORT" "$BRIDGE_TOKEN_FILE" "$RUNTIME" "$LAUNCH_ID" \
    "$DOCKER_PLATFORM" "$HOST_DATA_DIR" "$IMAGE_DIR" >/dev/null 2>&1
}

bridge_active_runs() {
  local launch_header="${LAUNCH_ID:-}"
  "$BRIDGE_VENV/bin/python" -c 'import sys,requests; h={"Authorization":"Bearer "+open(sys.argv[2]).read().strip()}; sys.argv[3] and h.update({"X-NeuroCade-Launch-ID":sys.argv[3]}); r=requests.get(sys.argv[1]+"/v1/health",headers=h,timeout=5); r.raise_for_status(); print(int(r.json().get("active_runs",0)))' \
    "http://127.0.0.1:$BRIDGE_PORT" "$BRIDGE_TOKEN_FILE" "$launch_header" 2>/dev/null
}

# Stopping ends running workflows, so stop and restart refuse unless --force.
# When the bridge cannot be asked, stopping still proceeds: stop must work for
# a launch that is already broken.
refuse_while_workflows_run() {
  local action="$1" active_runs
  [[ "$FORCE" -eq 1 ]] && return 0
  pid_matches "$BRIDGE_PID_FILE" "neurocade-runtime-bridge" || return 0
  active_runs="$(bridge_active_runs || true)"
  [[ "$active_runs" =~ ^[0-9]+$ ]] && (( active_runs > 0 )) || return 0
  echo "ERROR: $active_runs workflow(s) are still running and would be stopped. Wait for them to finish, or run ./scripts/run.sh $action --force." >&2
  exit "$STOP_REFUSED_EXIT"
}

# Cleanup for a foreground start: whatever ends it (the application exiting,
# Ctrl-C, a failed step) takes its bridge and status icon along. When the
# launch session is no longer this start's, another `stop` or `restart` owns
# the teardown and may already have started a newer application.
foreground_cleanup() {
  stop_mcp_discovery || true
  [[ -n "${LAUNCH_ID:-}" && "$(sed -n '1p' "$LAUNCH_ID_FILE" 2>/dev/null)" == "$LAUNCH_ID" ]] || return 0
  stop_application || true
  stop_bridge || true
  # Last, as in `stop`: the icon reports a stop that fails before it.
  stop_tray || true
}

begin_launch_session() {
  local active_runs=""
  load_launch_id
  if pid_matches "$BRIDGE_PID_FILE" "neurocade-runtime-bridge"; then
    active_runs="$(bridge_active_runs || true)"
    [[ "$active_runs" =~ ^[0-9]+$ ]] || fail \
      "The existing runtime bridge cannot be identified safely; run ./scripts/run.sh stop before restarting"
    (( active_runs == 0 )) || fail \
      "The previous application stopped while $active_runs workflow(s) remain active; wait for them to finish before restarting"
    echo "Restarting the runtime bridge for a new application launch session."
    stop_bridge || fail "The previous runtime bridge could not be stopped; run ./scripts/run.sh stop before restarting"
  fi
  new_launch_id
}

start_bridge() {
  if pid_matches "$BRIDGE_PID_FILE" "neurocade-runtime-bridge"; then
    local existing_deadline=$((SECONDS + 15))
    while (( SECONDS < existing_deadline )); do
      bridge_health && return
      sleep 1
    done
    fail "The existing runtime bridge process is not healthy; run ./scripts/run.sh stop before restarting"
  fi
  if [[ -f "$BRIDGE_PID_FILE" ]]; then
    echo "Removing stale bridge PID file." >&2
    rm -f "$BRIDGE_PID_FILE"
  fi
  if port_in_use "$BRIDGE_PORT"; then
    local owner
    owner="$(describe_port_owner "$BRIDGE_PORT")"
    fail "Bridge port $BRIDGE_PORT is already in use${owner:+ by $owner}. Another NeuroCade installation on this machine may own it; stop that installation or set NEUROCADE_BRIDGE_PORT to a free port"
  fi
  local bind_host=127.0.0.1
  [[ "$RUNTIME" == "docker" ]] && bind_host=0.0.0.0
  "$BRIDGE_BIN" serve --runtime "$RUNTIME" --data-root "$HOST_DATA_DIR" --image-dir "$IMAGE_DIR" \
    --host "$bind_host" --port "$BRIDGE_PORT" --token-file "$BRIDGE_TOKEN_FILE" \
    --source-token-file "$SOURCE_TOKEN_FILE" \
    --max-source-files "$MAX_UPLOAD_FILES" \
    --launch-id "$LAUNCH_ID" \
    --daemonize --pid-file "$BRIDGE_PID_FILE" --log-file "$BRIDGE_LOG"
  local deadline=$((SECONDS + STARTUP_TIMEOUT_SECONDS))
  while (( SECONDS < deadline )); do
    bridge_health && return
    pid_matches "$BRIDGE_PID_FILE" "neurocade-runtime-bridge" || { tail -n 100 "$BRIDGE_LOG" >&2 || true; fail "Runtime bridge exited during startup"; }
    sleep 1
  done
  fail "Runtime bridge did not become healthy"
}

prepare_tools() {
  "$BRIDGE_BIN" prepare-images --runtime "$RUNTIME" --data-root "$HOST_DATA_DIR" --image-dir "$IMAGE_DIR" --manifest "$TOOL_MANIFEST"
}

ensure_sample_case() {
  truthy "${NEUROCADE_SKIP_SAMPLE_CASE:-false}" && return
  [[ -d "$SAMPLE_CASE_DIR/$SAMPLE_CASE_NAME" ]] && return
  local archive="$RUNTIME_DIR/sample-case.tar.gz"
  "$BRIDGE_BIN" download-verified --url "$SAMPLE_CASE_URL" --sha256 "$SAMPLE_CASE_SHA256" --target "$archive"
  if tar --help 2>&1 | grep -q -- '--warning'; then
    tar --warning=no-unknown-keyword -xzf "$archive" -C "$SAMPLE_CASE_DIR"
  else
    tar -xzf "$archive" -C "$SAMPLE_CASE_DIR"
  fi
}

ensure_application() {
  runtime_application_exists || runtime_pull_application
}

application_url() {
  if [[ -s "$APP_URL_FILE" ]]; then
    sed -n '1p' "$APP_URL_FILE"
  else
    printf 'http://127.0.0.1:%s\n' "$HTTP_PORT"
  fi
}

application_health() {
  "$BRIDGE_VENV/bin/python" -c 'import sys,urllib.request; urllib.request.urlopen(sys.argv[1],timeout=2).read()' "$(application_url)/api/app/healthz" >/dev/null 2>&1
}

write_application_url() {
  local display_host="$HTTP_BIND"
  [[ "$display_host" == "0.0.0.0" || "$display_host" == "::" ]] && display_host=localhost
  printf 'http://%s:%s\n' "$display_host" "$HTTP_PORT" >"$APP_URL_FILE"
}

wait_for_application() {
  local deadline=$((SECONDS + STARTUP_TIMEOUT_SECONDS))
  while (( SECONDS < deadline )); do application_health && return; sleep 1; done
  tail -n 100 "$APP_LOG" >&2 2>/dev/null || true
  runtime_tail_application_logs
  fail "NeuroCade did not become healthy"
}

stop_application() {
  runtime_stop_application
}
stop_bridge() { stop_pid_file "$BRIDGE_PID_FILE" "neurocade-runtime-bridge"; }

release_launcher_lock() {
  local owner=""
  [[ -f "$LAUNCHER_LOCK_DIR/pid" ]] && owner="$(sed -n '1p' "$LAUNCHER_LOCK_DIR/pid")"
  if [[ "$owner" == "$$" ]]; then
    rm -f "$LAUNCHER_LOCK_DIR/pid"
    rmdir "$LAUNCHER_LOCK_DIR" 2>/dev/null || true
  fi
}

acquire_launcher_lock() {
  local deadline=$((SECONDS + STARTUP_TIMEOUT_SECONDS)) owner=""
  while ! mkdir "$LAUNCHER_LOCK_DIR" 2>/dev/null; do
    [[ -f "$LAUNCHER_LOCK_DIR/pid" ]] && owner="$(sed -n '1p' "$LAUNCHER_LOCK_DIR/pid")"
    if [[ ! "$owner" =~ ^[0-9]+$ ]] || ! kill -0 "$owner" 2>/dev/null; then
      rm -f "$LAUNCHER_LOCK_DIR/pid"
      rmdir "$LAUNCHER_LOCK_DIR" 2>/dev/null || true
      continue
    fi
    (( SECONDS < deadline )) || fail "Another NeuroCade launcher operation is still running (PID $owner)"
    sleep 1
  done
  printf '%s\n' "$$" >"$LAUNCHER_LOCK_DIR/pid"
  trap release_launcher_lock EXIT
}

COMMAND="${1:-start}"
case "$COMMAND" in start|stop|restart|status|logs|pull|build|prepare-tools|doctor|repair) shift || true ;; -h|--help) usage; exit 0 ;; *) COMMAND=start ;; esac
DETACH=0
BUILD=0
FORCE=0
FORWARDED_START_OPTIONS=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    -d|--detach) DETACH=1; shift ;;
    --build) BUILD=1; shift ;;
    --force) FORCE=1; shift ;;
    --mcp) MCP_ENABLED=true; MCP_EXPLICIT=1; FORWARDED_START_OPTIONS+=(--mcp); shift ;;
    --mcp-access) [[ $# -ge 2 ]] || fail "--mcp-access requires read or standard"; MCP_ACCESS="$2"; MCP_EXPLICIT=1; FORWARDED_START_OPTIONS+=(--mcp-access "$2"); shift 2 ;;
    --port) [[ $# -ge 2 ]] || fail "--port requires a value"; HTTP_PORT="$2"; FORWARDED_START_OPTIONS+=(--port "$2"); shift 2 ;;
    --port=*) HTTP_PORT="${1#*=}"; FORWARDED_START_OPTIONS+=("$1"); shift ;;
    --no-tray) TRAY_MODE=false; FORWARDED_START_OPTIONS+=(--no-tray); shift ;;
    -h|--help) usage; exit 0 ;;
    *) fail "Unknown argument: $1" ;;
  esac
done

case "$MCP_ENABLED" in true|1) MCP_ENABLED=true ;; false|0) MCP_ENABLED=false ;; *) fail "NEUROCADE_MCP_ENABLED must be true or false" ;; esac
case "$MCP_ACCESS" in read|standard) ;; *) fail "MCP access must be read or standard" ;; esac
if [[ "$MCP_ENABLED" == true ]]; then
  [[ "${DEPLOYMENT_PROFILE:-local}" == local ]] || fail "MCP is available only in local deployments"
  [[ "$HTTP_BIND" == 127.0.0.1 || "$HTTP_BIND" == localhost || "$HTTP_BIND" == ::1 ]] || fail "MCP requires loopback host publication"
elif [[ "$MCP_EXPLICIT" == 1 ]]; then
  fail "--mcp-access requires --mcp or NEUROCADE_MCP_ENABLED=true"
fi
validate_configuration
ensure_directories
source "$ROOT_DIR/scripts/lib/runtime_${RUNTIME}.sh"
source "$ROOT_DIR/scripts/lib/mcp.sh"
case "$COMMAND" in start|stop|doctor|prepare-tools|pull|repair) acquire_launcher_lock ;; esac

case "$COMMAND" in
  build)
    [[ "$RUNTIME" == "docker" ]] || fail "The canonical application build is the Docker image; Apptainer uses the published SIF"
    exec "$ROOT_DIR/scripts/build_image.sh"
    ;;
  repair) ensure_bridge_environment ;;
  pull) ensure_bridge_environment; runtime_pull_application ;;
  prepare-tools) ensure_bridge_environment; ensure_token; prepare_tools ;;
  doctor)
    ensure_bridge_environment
    ensure_token
    load_launch_id
    [[ -n "$LAUNCH_ID" ]] || new_launch_id
    mcp_status
    report_managed_toolchain
    "$BRIDGE_BIN" doctor --runtime "$RUNTIME" --data-root "$HOST_DATA_DIR" --image-dir "$IMAGE_DIR"
    BRIDGE_WAS_RUNNING=0
    if pid_matches "$BRIDGE_PID_FILE" "neurocade-runtime-bridge" && bridge_health; then BRIDGE_WAS_RUNNING=1; fi
    [[ "$BRIDGE_WAS_RUNNING" -eq 1 ]] || trap 'stop_bridge || true' EXIT INT TERM
    start_bridge
    bridge_health || fail "Bridge health check failed"
    echo "OK: bridge protocol $("$BRIDGE_VENV/bin/python" -c 'from neurocade_runtime_tools.protocol import PROTOCOL_VERSION; print(PROTOCOL_VERSION)'), backend $RUNTIME"
    if [[ "$BRIDGE_WAS_RUNNING" -eq 0 ]]; then
      stop_bridge || echo "WARN: the diagnostic runtime bridge could not be stopped" >&2
      trap - EXIT INT TERM
    fi
    ;;
  restart)
    # Fail fast before a long build; `stop` checks again under the launcher
    # lock, so a workflow submitted during the build is not stopped unasked.
    load_launch_id
    refuse_while_workflows_run restart
    if [[ "$BUILD" -eq 1 ]]; then
      [[ "$RUNTIME" == docker ]] || fail "--build is only valid with docker"
      "$ROOT_DIR/scripts/build_image.sh"
    fi
    stop_options=()
    [[ "$FORCE" -eq 1 ]] && stop_options=(--force)
    bash "$ROOT_DIR/scripts/run.sh" stop ${stop_options[@]+"${stop_options[@]}"}
    exec bash "$ROOT_DIR/scripts/run.sh" start -d ${FORWARDED_START_OPTIONS[@]+"${FORWARDED_START_OPTIONS[@]}"}
    ;;
  stop)
    load_launch_id
    refuse_while_workflows_run stop
    # The launch session is this installation's claim on its application and
    # its outputs. Surrendering it while the application may still be running
    # leaves a state no later command can repair.
    stop_application || fail "NeuroCade could not be stopped; the launch session was kept so it can be stopped again"
    stop_bridge || fail "The runtime bridge could not be stopped; the launch session was kept so it can be stopped again"
    rm -f "$LAUNCH_ID_FILE" "$RUNTIME_DIR/mcp.json"
    # Last, because the icon's own "Stop NeuroCade" runs this command: on a
    # failure above it stays up to report it. It also exits by itself once the
    # launch session is gone.
    stop_tray || echo "WARN: the NeuroCade status icon could not be stopped" >&2
    ;;
  status)
    installed_version="$(provenance_value "$ROOT_DIR" version)"
    installed_revision="$(provenance_value "$ROOT_DIR" source_revision)"
    [[ -z "$installed_version" ]] || echo "Installed release: $installed_version (${installed_revision:0:12})"
    mcp_status
    load_launch_id
    if bridge_health; then echo "Runtime bridge: running"; else echo "Runtime bridge: stopped"; fi
    if runtime_application_running && application_health; then
      echo "NeuroCade: running at $(application_url)"
    elif application_health; then
      echo "NeuroCade: stopped (another process answers at $(application_url))"
    else
      echo "NeuroCade: stopped"
    fi
    if tray_running; then echo "Status icon: shown"; fi
    ;;
  logs)
    runtime_follow_logs
    ;;
  start)
    ensure_bridge_environment
    ensure_token
    [[ "$BUILD" -eq 0 ]] || { [[ "$RUNTIME" == docker ]] || fail "--build is only valid with docker"; "$ROOT_DIR/scripts/build_image.sh"; }
    ensure_application
    runtime_prepare_database
    ensure_sample_case
    load_launch_id
    if runtime_application_running && application_health; then
      mcp_check_existing || exit 1
      start_bridge
      start_tray
      print_browser_url "$(application_url)"
      exit 0
    fi
    begin_launch_session
    # Release the published port before selecting one, so a superseded
    # application of our own does not push this launch onto a different port.
    stop_application || fail "A previous NeuroCade application could not be stopped; resolve it before restarting"
    prepare_tools
    start_bridge
    rm -f "$APP_URL_FILE" "$RUNTIME_DIR/mcp.json"
    select_http_port
    write_application_url
    if [[ "$DETACH" -eq 0 ]]; then
      # A foreground application outlives the short launcher operation. Release
      # the lock before waiting so a second terminal can stop or inspect it.
      release_launcher_lock
      trap - EXIT
    fi
    MCP_LAUNCHER_PID=$$
    if [[ "$DETACH" -eq 0 && "$MCP_ENABLED" == true ]]; then
      trap 'foreground_cleanup; rm -f "$RUNTIME_DIR/mcp.json"; exit 1' USR1
    fi
    (
      if ! publish_mcp_descriptor; then
        if [[ "$DETACH" -eq 0 ]]; then kill -USR1 "$MCP_LAUNCHER_PID"; fi
        exit 1
      fi
    ) &
    MCP_DISCOVERY_PID=$!
    # A foreground start shows the icon while it waits on the application; its
    # exit handler removes the icon again. The desktop window passes --no-tray.
    if [[ "$DETACH" -eq 0 ]]; then
      # From here on, anything that ends this start cleans up after it.
      trap foreground_cleanup EXIT INT TERM
      start_tray
    fi
    runtime_start_application
    if [[ "$DETACH" -eq 1 ]]; then
      wait_for_application
      wait "$MCP_DISCOVERY_PID"
      start_tray
      print_browser_url "$(sed -n '1p' "$APP_URL_FILE")"
    else
      kill "$MCP_DISCOVERY_PID" >/dev/null 2>&1 || true
      rm -f "$RUNTIME_DIR/mcp.json"
    fi
    ;;
esac
