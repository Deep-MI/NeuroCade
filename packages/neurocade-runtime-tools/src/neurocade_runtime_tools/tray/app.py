"""``neurocade-tray``: the Linux status icon process.

Behaves like client/electron/tray.mjs: it reports whether the application is
up and how many container workflows run, offers "Open NeuroCade", "Stop
NeuroCade" and "Hide This Icon", and exits on its own once the launch session
ends, so it never outlives the application it describes.

A stop while workflows run needs confirmation. Panels cannot show dialogs for
an icon, so the confirmation is a submenu instead of a message box.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import queue
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

from .sni import WATCHER_NAME, MenuItem, Pixmap, StatusNotifier, name_has_owner, open_session_bus, request_name
from .status import TRAY_POLL_SECONDS, TrayState, TrayView, tray_view

# A missing launch session for this many consecutive polls means NeuroCade
# was stopped by other means (terminal, desktop launcher, uninstall).
SESSION_GONE_LIMIT = 2
HTTP_TIMEOUT_SECONDS = 2.5
# The menu stays responsive while a poll's HTTP requests are in flight.
LOOP_TICK_SECONDS = 0.25

EXIT_OK = 0
EXIT_NO_HOST = 3
# scripts/run.sh stop refuses with this code while workflows are running.
STOP_REFUSED_WORKFLOWS_RUNNING = 3

MENU_STATUS, MENU_RUNS, MENU_OPEN, MENU_STOP, MENU_STOP_DETAIL, MENU_STOP_CONFIRM, MENU_HIDE = 1, 2, 4, 6, 61, 62, 7
# Raw ARGB32 (big-endian) pixels of client/electron/assets/tray-linux{,@2x}.png,
# the form StatusNotifierItem hosts take icons in.
ICON_SIZES = (22, 44)


def log(message: str) -> None:
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}", file=sys.stderr, flush=True)


def read_trimmed(path: Path) -> str | None:
    try:
        value = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return value or None


@dataclass(frozen=True)
class Poll:
    launch_id: str | None
    app_url: str | None
    healthy: bool
    active_runs: int | None


class Probe:
    """Reads the launch session files and asks the application and bridge."""

    def __init__(self, runtime_dir: Path, bridge_port: int) -> None:
        self.runtime_dir = runtime_dir
        self.bridge_port = bridge_port
        # Both endpoints are local; never route them through a configured proxy.
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def application_healthy(self, app_url: str | None) -> bool:
        if not app_url:
            return False
        try:
            with self.opener.open(urllib.parse.urljoin(app_url, "/api/app/healthz"), timeout=HTTP_TIMEOUT_SECONDS) as response:
                return 200 <= response.status < 300
        except (OSError, ValueError):
            return False

    def bridge_active_runs(self, launch_id: str) -> int | None:
        token = read_trimmed(self.runtime_dir / "bridge-token")
        if not token:
            return None
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.bridge_port}/v1/health",
            headers={"Authorization": f"Bearer {token}", "X-NeuroCade-Launch-ID": launch_id},
        )
        try:
            with self.opener.open(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
                payload = json.load(response)
        except (OSError, ValueError):
            return None
        runs = payload.get("active_runs") if isinstance(payload, dict) else None
        return runs if isinstance(runs, int) and not isinstance(runs, bool) else None

    def poll(self) -> Poll:
        launch_id = read_trimmed(self.runtime_dir / "launch-id")
        app_url = read_trimmed(self.runtime_dir / "app-url")
        healthy = self.application_healthy(app_url)
        active_runs = self.bridge_active_runs(launch_id) if launch_id else None
        return Poll(launch_id, app_url, healthy, active_runs)


def build_menu(view: TrayView, *, open_app, stop: Callable[..., None], hide) -> list[MenuItem]:
    """The menu for one view; ids are stable so panels keep their place."""
    items = [MenuItem(MENU_STATUS, view.status_label, enabled=False)]
    if view.runs_label:
        items.append(MenuItem(MENU_RUNS, view.runs_label, enabled=False))
    items += [MenuItem(3, separator=True), MenuItem(MENU_OPEN, "Open NeuroCade", enabled=view.can_open, on_click=open_app)]
    items.append(MenuItem(5, separator=True))
    if view.stop_needs_confirmation and view.can_stop:
        confirm = [
            MenuItem(MENU_STOP_DETAIL, view.stop_confirmation_detail or "", enabled=False),
            MenuItem(MENU_STOP_CONFIRM, "Stop NeuroCade Anyway", on_click=lambda: stop(force=True)),
        ]
        items.append(MenuItem(MENU_STOP, "Stop NeuroCade…", children=confirm))
    else:
        items.append(MenuItem(MENU_STOP, "Stop NeuroCade", enabled=view.can_stop, on_click=stop))
    items.append(MenuItem(MENU_HIDE, "Hide This Icon", on_click=hide))
    return items


def load_pixmaps() -> list[Pixmap]:
    assets = resources.files(__package__).joinpath("assets")
    return [Pixmap(size, size, assets.joinpath(f"tray-{size}.argb").read_bytes()) for size in ICON_SIZES]


def instance_name(runtime_dir: Path) -> str:
    """One icon per installation: a bus name derived from its runtime dir."""
    digest = hashlib.sha256(str(runtime_dir.resolve()).encode()).hexdigest()[:16]
    return f"org.neurocade.Tray.i{digest}"


class TrayApp:
    def __init__(self, root: Path, runtime_dir: Path, bridge_port: int, *, poll_seconds: float = TRAY_POLL_SECONDS) -> None:
        self.root = root
        self.runtime_dir = runtime_dir
        self.launcher = root / "scripts" / "run.sh"
        self.stop_log = runtime_dir / "tray-stop.log"
        self.probe = Probe(runtime_dir, bridge_port)
        self.poll_seconds = poll_seconds
        self.state = TrayState()
        self.session_gone = 0
        self.running = True
        self.stop_process: subprocess.Popen[bytes] | None = None
        self.polls: queue.Queue[Poll] = queue.Queue()
        self.last_view: TrayView | None = None
        self.notifier: StatusNotifier  # created in run(), before any callback can fire

    # -- actions ----------------------------------------------------------

    def open_app(self) -> None:
        if not self.state.app_url:
            return
        # Like Electron's shell.openExternal: hand off and never wait.
        try:
            subprocess.Popen(
                ["xdg-open", self.state.app_url],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as error:
            log(f"Could not open {self.state.app_url}: {error}")

    def hide(self) -> None:
        self.running = False

    def stop(self, force: bool = False) -> None:
        """Run the launcher's stop; ``force`` only after the user confirmed.

        The menu's run count can be up to one poll old, so an unconfirmed stop
        leaves the final check for running workflows to the launcher.
        """
        if self.state.stopping:
            return
        self.state.stopping = True
        self.render()
        # The launcher stops the application, the bridge and finally this
        # icon. Its own session keeps it alive when that stop ends us.
        try:
            with self.stop_log.open("ab") as stop_log:
                self.stop_process = subprocess.Popen(
                    ["bash", str(self.launcher), "stop", *(["--force"] if force else [])],
                    cwd=self.root,
                    stdin=subprocess.DEVNULL,
                    stdout=stop_log,
                    stderr=stop_log,
                    start_new_session=True,
                )
        except OSError as error:
            self.stop_failed(str(error))

    def stop_failed(self, detail: str) -> None:
        self.stop_process = None
        self.state.stopping = False
        self.render()
        message = f"{detail}\n\nSee {self.stop_log}, or run ./scripts/run.sh stop --force from the installation directory."
        log(f"NeuroCade could not be stopped: {message}")
        self.notifier.notify("NeuroCade could not be stopped", message)

    def stop_refused(self) -> None:
        """Workflows started since the last poll: ask through the menu next."""
        self.stop_process = None
        self.state.stopping = False
        # Until the next poll reports the count, show the confirmation anyway.
        self.state.active_runs = max(self.state.active_runs or 0, 1)
        self.render()
        self.notifier.notify(
            "NeuroCade is still running workflows",
            "Stopping now would interrupt them. Use “Stop NeuroCade…” in the status icon to stop anyway.",
        )

    # -- state ------------------------------------------------------------

    def apply(self, poll: Poll) -> None:
        if poll.launch_id is None:
            self.session_gone += 1
            if self.session_gone >= SESSION_GONE_LIMIT:
                log("The NeuroCade launch session ended; removing the icon.")
                self.running = False
                return
        else:
            self.session_gone = 0
        self.state.app_url = poll.app_url
        if poll.healthy:
            self.state.health = "running"
        elif self.state.health != "starting":
            self.state.health = "unresponsive"
        self.state.active_runs = poll.active_runs
        self.render()

    def render(self) -> None:
        view = tray_view(self.state)
        if view == self.last_view:
            return
        self.last_view = view
        self.notifier.set_tooltip(view.tooltip)
        self.notifier.set_menu(build_menu(view, open_app=self.open_app, stop=self.stop, hide=self.hide))

    def _poll_forever(self) -> None:
        while self.running:
            started = time.monotonic()
            try:
                self.polls.put(self.probe.poll())
            except Exception as error:  # a failed poll must not end polling
                log(f"Status poll failed: {error!r}")
            time.sleep(max(0.0, self.poll_seconds - (time.monotonic() - started)))

    # -- main loop --------------------------------------------------------

    def run(self) -> int:
        conn = open_session_bus()
        try:
            if not request_name(conn, instance_name(self.runtime_dir)):
                log("A NeuroCade status icon for this installation is already shown.")
                return EXIT_OK
            self.notifier = StatusNotifier(conn, item_id="neurocade", title="NeuroCade", pixmaps=load_pixmaps(), log=log)
            self.render()
            self.notifier.start()
            threading.Thread(target=self._poll_forever, name="neurocade-tray-poll", daemon=True).start()
            while self.running:
                self.notifier.process(timeout=LOOP_TICK_SECONDS)
                while True:
                    try:
                        self.apply(self.polls.get_nowait())
                    except queue.Empty:
                        break
                if self.stop_process is not None:
                    code = self.stop_process.poll()
                    if code == STOP_REFUSED_WORKFLOWS_RUNNING:
                        self.stop_refused()
                    elif code is not None and code != 0:
                        self.stop_failed(f"The launcher exited with code {code}.")
            return EXIT_OK
        except (ConnectionError, EOFError):
            # The session ended (logout) or the bus restarted: nothing to show on.
            log("The D-Bus session bus closed; removing the icon.")
            return EXIT_OK
        finally:
            conn.close()


def check_host() -> int:
    """Exit 0 when a panel on the session bus can show the icon."""
    try:
        conn = open_session_bus()
    except (OSError, ValueError) as error:
        print(f"no D-Bus session bus: {error}", file=sys.stderr)
        return EXIT_NO_HOST
    try:
        if name_has_owner(conn, WATCHER_NAME):
            return EXIT_OK
        print("the desktop shows no StatusNotifierItem icons (on GNOME, enable the AppIndicator extension)", file=sys.stderr)
        return EXIT_NO_HOST
    except (OSError, TimeoutError) as error:
        print(f"could not query the session bus: {error}", file=sys.stderr)
        return EXIT_NO_HOST
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="neurocade-tray", description="NeuroCade status icon for Linux panels.")
    parser.add_argument("--check", action="store_true", help="only test whether the desktop can show the icon")
    parser.add_argument("--root", type=Path, help="NeuroCade installation directory")
    parser.add_argument("--runtime-dir", type=Path, help="launch session directory (default: ROOT/.runtime)")
    parser.add_argument("--bridge-port", type=int, default=8765, help="runtime bridge port")
    parser.add_argument("--poll-seconds", type=float, default=TRAY_POLL_SECONDS, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.check:
        return check_host()
    if args.root is None:
        parser.error("--root is required")
    root = args.root.resolve()
    runtime_dir = (args.runtime_dir or root / ".runtime").resolve()
    try:
        return TrayApp(root, runtime_dir, args.bridge_port, poll_seconds=args.poll_seconds).run()
    except KeyboardInterrupt:
        return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
