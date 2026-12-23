"""Contracts for the background status icon owned by scripts/lib/tray.sh.

A launch from a terminal in a desktop session shows a menu-bar / top-bar icon. The
launcher decides whether that is possible (desktop session, a panel for the
Python icon or an installed Electron, opt-out), picks the implementation and
owns the icon's PID file, so a restart never stacks a second icon and a stop
never leaves one behind. Stub binaries stand in for the Python icon from the
bridge environment and for Electron.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
LIBS = (REPO_ROOT / "scripts/lib/processes.sh", REPO_ROOT / "scripts/lib/tray.sh")

_FAKE_ELECTRON = """#!/usr/bin/env bash
trap 'exit 0' TERM
printf '%s\\n' "$*" >>"$FAKE_ELECTRON_ARGS"
while :; do sleep 0.2; done
"""


_FAKE_PYTHON_TRAY = """#!/usr/bin/env bash
if [[ "${1:-}" == --check ]]; then
  [[ "${FAKE_TRAY_HOST:-yes}" == yes ]] && exit 0
  echo "the desktop shows no StatusNotifierItem icons (on GNOME, enable the AppIndicator extension)" >&2
  exit 3
fi
trap 'exit 0' TERM
printf '%s\\n' "$*" >>"$FAKE_PYTHON_TRAY_ARGS"
while :; do sleep 0.2; done
"""


def _fake_root(tmp_path: Path, *, electron: bool = True, python_tray: bool = False) -> Path:
    root = tmp_path / "root"
    (root / ".runtime").mkdir(parents=True)
    (root / "client/electron").mkdir(parents=True)
    (root / "client/electron/tray.mjs").write_text("// stub\n", encoding="utf-8")
    if electron:
        package = root / "client/node_modules/electron"
        (package / "dist").mkdir(parents=True)
        binary = package / "dist/electron"
        binary.write_text(_FAKE_ELECTRON, encoding="utf-8")
        binary.chmod(0o755)
        (package / "path.txt").write_text("electron", encoding="utf-8")
    if python_tray:
        binary = root / ".runtime/bridge-venv/bin/neurocade-tray"
        binary.parent.mkdir(parents=True)
        binary.write_text(_FAKE_PYTHON_TRAY, encoding="utf-8")
        binary.chmod(0o755)
    return root


def _run(root: Path, script: str, **env_overrides: str) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": os.environ["PATH"],
        "HOME": os.environ.get("HOME", str(root)),
        "ROOT_DIR": str(root),
        "RUNTIME_DIR": str(root / ".runtime"),
        "BRIDGE_PORT": "8765",
        "FAKE_ELECTRON_ARGS": str(root / "electron-args.txt"),
        "FAKE_PYTHON_TRAY_ARGS": str(root / "python-tray-args.txt"),
        # Default to a Linux desktop session; tests override what they probe.
        "TRAY_PLATFORM": "Linux",
        "DISPLAY": ":0",
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/nonexistent/bus",
    }
    env.update(env_overrides)
    env = {key: value for key, value in env.items() if value != "<unset>"}
    sources = " ".join(f'source "{lib}";' for lib in LIBS)
    return subprocess.run(
        ["bash", "-c", f"set -euo pipefail; {sources} {script}"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _should_start(root: Path, **env: str) -> subprocess.CompletedProcess[str]:
    return _run(root, "tray_should_start", **env)


def _tray_pid(root: Path) -> int:
    return int((root / ".runtime/tray.pid").read_text(encoding="utf-8").splitlines()[0])


def _electron_args(root: Path, timeout: float = 10.0, name: str = "electron-args.txt") -> str:
    """Arguments the stub Electron recorded; it writes them after it starts."""
    args_file = root / name
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if args_file.exists() and args_file.read_text(encoding="utf-8").endswith("\n"):
            return args_file.read_text(encoding="utf-8")
        time.sleep(0.05)
    raise AssertionError("the stub Electron never started")


def _wait_gone(pid: int, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.1)
    return False


def test_linux_desktop_session_with_electron_shows_the_icon(tmp_path: Path) -> None:
    assert _should_start(_fake_root(tmp_path)).returncode == 0


def test_wayland_session_counts_as_a_desktop(tmp_path: Path) -> None:
    result = _should_start(_fake_root(tmp_path), DISPLAY="<unset>", WAYLAND_DISPLAY="wayland-0")
    assert result.returncode == 0


def test_linux_without_a_display_is_headless(tmp_path: Path) -> None:
    result = _should_start(_fake_root(tmp_path), DISPLAY="<unset>")
    assert result.returncode != 0
    assert result.stderr == ""


def test_linux_without_a_session_bus_cannot_host_an_indicator(tmp_path: Path) -> None:
    result = _should_start(
        _fake_root(tmp_path),
        DBUS_SESSION_BUS_ADDRESS="<unset>",
        XDG_RUNTIME_DIR=str(tmp_path / "no-runtime-dir"),
    )
    assert result.returncode != 0


def test_macos_login_session_shows_the_icon(tmp_path: Path) -> None:
    result = _should_start(_fake_root(tmp_path), TRAY_PLATFORM="Darwin", DISPLAY="<unset>")
    assert result.returncode == 0


def test_macos_over_ssh_does_not(tmp_path: Path) -> None:
    result = _should_start(_fake_root(tmp_path), TRAY_PLATFORM="Darwin", SSH_CONNECTION="10.0.0.1 22 10.0.0.2 22")
    assert result.returncode != 0


def test_other_platforms_never_show_the_icon(tmp_path: Path) -> None:
    assert _should_start(_fake_root(tmp_path), TRAY_PLATFORM="FreeBSD").returncode != 0


def test_missing_electron_download_skips_quietly_by_default(tmp_path: Path) -> None:
    result = _should_start(_fake_root(tmp_path, electron=False))
    assert result.returncode != 0
    assert result.stderr == ""


def test_python_icon_is_preferred_on_linux_and_stops_cleanly(tmp_path: Path) -> None:
    root = _fake_root(tmp_path, python_tray=True)
    started = _run(root, "start_tray")
    assert started.returncode == 0, started.stderr
    assert "top bar" in started.stdout
    pid = _tray_pid(root)
    try:
        args = _electron_args(root, name="python-tray-args.txt")
        assert args.split() == ["--root", str(root), "--runtime-dir", str(root / ".runtime"), "--bridge-port", "8765"]
        assert not (root / "electron-args.txt").exists()
        assert _run(root, "tray_running").returncode == 0
        assert _run(root, "start_tray").returncode == 0
        assert _tray_pid(root) == pid
        stopped = _run(root, "stop_tray")
        assert stopped.returncode == 0, stopped.stderr
        assert _wait_gone(pid)
        assert not (root / ".runtime/tray.pid").exists()
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, 9)


def test_desktop_without_a_status_notifier_host_falls_back_to_electron(tmp_path: Path) -> None:
    root = _fake_root(tmp_path, python_tray=True)
    started = _run(root, "start_tray", FAKE_TRAY_HOST="no")
    assert started.returncode == 0, started.stderr
    pid = _tray_pid(root)
    try:
        assert "tray.mjs" in _electron_args(root)
        assert not (root / "python-tray-args.txt").exists()
    finally:
        _run(root, "stop_tray")
        _wait_gone(pid)


def test_without_any_icon_host_the_explicit_request_names_the_panel_problem(tmp_path: Path) -> None:
    root = _fake_root(tmp_path, electron=False, python_tray=True)
    assert _should_start(root, FAKE_TRAY_HOST="no").returncode != 0
    explained = _should_start(root, FAKE_TRAY_HOST="no", NEUROCADE_TRAY="true")
    assert explained.returncode != 0
    assert "AppIndicator" in explained.stderr


def test_macos_never_uses_the_python_icon(tmp_path: Path) -> None:
    root = _fake_root(tmp_path, electron=False, python_tray=True)
    assert _should_start(root, TRAY_PLATFORM="Darwin", DISPLAY="<unset>").returncode != 0


def test_explicit_request_explains_a_skip(tmp_path: Path) -> None:
    result = _should_start(_fake_root(tmp_path, electron=False), NEUROCADE_TRAY="true")
    assert result.returncode != 0
    assert "install-electron" in result.stderr


def test_opt_out_and_invalid_values_never_show_the_icon(tmp_path: Path) -> None:
    root = _fake_root(tmp_path)
    assert _should_start(root, NEUROCADE_TRAY="false").returncode != 0
    invalid = _should_start(root, NEUROCADE_TRAY="sometimes")
    assert invalid.returncode != 0
    assert "NEUROCADE_TRAY must be" in invalid.stderr


def test_start_records_one_icon_and_stop_removes_it(tmp_path: Path) -> None:
    root = _fake_root(tmp_path)
    started = _run(root, "start_tray")
    assert started.returncode == 0, started.stderr
    assert "Status icon" in started.stdout
    pid = _tray_pid(root)
    try:
        assert _run(root, "tray_running").returncode == 0
        args = _electron_args(root)
        assert "--no-sandbox" in args
        assert str(root / "client/electron/tray.mjs") in args

        # A second detached start (e.g. `start -d` on a running app) reuses it.
        again = _run(root, "start_tray")
        assert again.returncode == 0, again.stderr
        assert _tray_pid(root) == pid
        assert _electron_args(root).count("tray.mjs") == 1

        stopped = _run(root, "stop_tray")
        assert stopped.returncode == 0, stopped.stderr
        assert _wait_gone(pid)
        assert not (root / ".runtime/tray.pid").exists()
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, 9)


def test_macos_launch_keeps_the_chromium_sandbox(tmp_path: Path) -> None:
    root = _fake_root(tmp_path)
    started = _run(root, "start_tray", TRAY_PLATFORM="Darwin", DISPLAY="<unset>")
    assert started.returncode == 0, started.stderr
    pid = _tray_pid(root)
    try:
        assert "--no-sandbox" not in _electron_args(root)
        assert "menu bar" in started.stdout
    finally:
        _run(root, "stop_tray")
        _wait_gone(pid)


def test_opt_out_start_launches_nothing(tmp_path: Path) -> None:
    root = _fake_root(tmp_path)
    result = _run(root, "start_tray", NEUROCADE_TRAY="false")
    assert result.returncode == 0
    assert not (root / ".runtime/tray.pid").exists()


def test_stop_without_an_icon_succeeds(tmp_path: Path) -> None:
    assert _run(_fake_root(tmp_path), "stop_tray").returncode == 0


def test_stop_refuses_to_kill_an_unrelated_process_in_the_pid_file(tmp_path: Path) -> None:
    root = _fake_root(tmp_path)
    unrelated = subprocess.Popen(["sleep", "30"])
    try:
        (root / ".runtime/tray.pid").write_text(f"{unrelated.pid}\n", encoding="utf-8")
        result = _run(root, "stop_tray")
        assert result.returncode != 0
        assert unrelated.poll() is None
    finally:
        unrelated.kill()
        unrelated.wait()


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="process start times come from Linux /proc")
def test_recorded_start_time_survives_reparenting(tmp_path: Path) -> None:
    """A detached process outlives its launcher; its identity must not change."""
    pid_file = tmp_path / "child.pid"
    script = f'source "{LIBS[0]}"; nohup sleep 30 >/dev/null 2>&1 </dev/null & pid=$!; write_pid_file "$pid" "{pid_file}"; echo "$pid"'
    launcher = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=True)
    pid = int(launcher.stdout.strip())
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        start_time = stat.rsplit(") ", 1)[1].split()[19]
        assert pid_file.read_text(encoding="utf-8").splitlines()[1] == start_time
        # The launching shell has exited, so the child now has another parent.
        check = subprocess.run(
            ["bash", "-c", f'source "{LIBS[0]}"; pid_matches "{pid_file}" sleep'],
            check=False,
        )
        assert check.returncode == 0
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, 9)


def _run_sh_function(name: str) -> str:
    """The text of one function from scripts/run.sh, to run it against stubs."""
    run_sh = (REPO_ROOT / "scripts/run.sh").read_text(encoding="utf-8")
    start = run_sh.index(f"{name}() {{\n")
    return run_sh[start : run_sh.index("\n}\n", start) + 3]


def _foreground_cleanup(tmp_path: Path, *, recorded: str | None, launch_id: str) -> list[str]:
    launch_file = tmp_path / "launch-id"
    if recorded is not None:
        launch_file.write_text(f"{recorded}\n", encoding="utf-8")
    stubs = "".join(f'{step}() {{ echo {step}; }}; ' for step in ("stop_mcp_discovery", "stop_application", "stop_bridge", "stop_tray"))
    script = f'set -euo pipefail; {stubs}{_run_sh_function("foreground_cleanup")}\nLAUNCH_ID_FILE="$1"; LAUNCH_ID="$2"; foreground_cleanup'
    result = subprocess.run(["bash", "-c", script, "cleanup", str(launch_file), launch_id], capture_output=True, text=True, check=True)
    return result.stdout.split()


def test_foreground_cleanup_stops_everything_and_the_icon_last(tmp_path: Path) -> None:
    steps = _foreground_cleanup(tmp_path, recorded="launch-1", launch_id="launch-1")
    assert steps == ["stop_mcp_discovery", "stop_application", "stop_bridge", "stop_tray"]


def test_foreground_cleanup_leaves_a_newer_launch_alone(tmp_path: Path) -> None:
    """A restart from another terminal owns the teardown and its new application."""
    assert _foreground_cleanup(tmp_path, recorded="launch-2", launch_id="launch-1") == ["stop_mcp_discovery"]
    assert _foreground_cleanup(tmp_path, recorded=None, launch_id="launch-1") == ["stop_mcp_discovery"]


def test_foreground_start_installs_its_cleanup_before_the_icon() -> None:
    """Pin the wiring the function tests cannot reach: the start flow."""
    run_sh = (REPO_ROOT / "scripts/run.sh").read_text(encoding="utf-8")
    trap = run_sh.index("trap foreground_cleanup EXIT INT TERM")
    assert trap < run_sh.index("      start_tray\n    fi\n    runtime_start_application")
    for runtime in ("runtime_docker.sh", "runtime_apptainer.sh"):
        assert "trap " not in (REPO_ROOT / "scripts/lib" / runtime).read_text(encoding="utf-8").split("runtime_follow_logs")[0], runtime


def _refuse(tmp_path: Path, *, force: int, bridge_ours: bool, runs: str) -> subprocess.CompletedProcess[str]:
    stubs = (
        f"pid_matches() {{ {'true' if bridge_ours else 'false'}; }}; "
        f"bridge_active_runs() {{ printf '%s' {runs!r}; }}; "
    )
    script = f'set -euo pipefail; STOP_REFUSED_EXIT=3; FORCE={force}; BRIDGE_PID_FILE=x; {stubs}{_run_sh_function("refuse_while_workflows_run")}\nrefuse_while_workflows_run stop; echo proceeding'
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)


def test_stop_refuses_with_its_own_exit_code_while_workflows_run(tmp_path: Path) -> None:
    refused = _refuse(tmp_path, force=0, bridge_ours=True, runs="2")
    assert refused.returncode == 3
    assert "2 workflow(s) are still running" in refused.stderr
    assert "proceeding" not in refused.stdout


def test_stop_proceeds_when_forced_idle_or_the_bridge_cannot_be_asked(tmp_path: Path) -> None:
    assert _refuse(tmp_path, force=1, bridge_ours=True, runs="2").stdout.strip() == "proceeding"
    assert _refuse(tmp_path, force=0, bridge_ours=True, runs="0").stdout.strip() == "proceeding"
    assert _refuse(tmp_path, force=0, bridge_ours=True, runs="").stdout.strip() == "proceeding"
    assert _refuse(tmp_path, force=0, bridge_ours=False, runs="2").stdout.strip() == "proceeding"


def test_restart_forwards_start_options_and_lets_stop_check_again() -> None:
    run_sh = (REPO_ROOT / "scripts/run.sh").read_text(encoding="utf-8")
    assert "FORWARDED_START_OPTIONS+=(--mcp)" in run_sh
    assert 'FORWARDED_START_OPTIONS+=(--mcp-access "$2")' in run_sh
    restart = run_sh[run_sh.index("  restart)\n") : run_sh.index("  stop)\n")]
    assert "stop --force" not in restart


def test_desktop_window_launcher_never_adds_an_icon() -> None:
    main = (REPO_ROOT / "client/electron/main.mjs").read_text(encoding="utf-8")
    assert "[runtimeLauncher, 'start', '--no-tray']" in main


def test_status_icons_force_a_stop_only_after_a_confirmation() -> None:
    """The menus' run counts can be a poll old; unconfirmed stops let run.sh check."""
    tray_mjs = (REPO_ROOT / "client/electron/tray.mjs").read_text(encoding="utf-8")
    assert "[launcher, 'stop', ...(force ? ['--force'] : [])]" in tray_mjs
    assert "STOP_REFUSED_WORKFLOWS_RUNNING = 3" in tray_mjs
