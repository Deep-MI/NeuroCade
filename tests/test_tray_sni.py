"""The Linux status icon end to end on a private D-Bus session bus.

A fake panel owns ``org.kde.StatusNotifierWatcher`` and talks to a real
``neurocade-tray`` process the way GNOME's AppIndicator extension and KDE do:
it reads the item's properties, fetches the DBusMenu layout and clicks menu
entries. A small HTTP server stands in for the application and the bridge, and
a stub ``scripts/run.sh`` records the stop request.
"""

from __future__ import annotations

import contextlib
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

jeepney = pytest.importorskip("jeepney")
from jeepney import DBusAddress, HeaderFields, MatchRule, MessageType, new_method_call, new_method_return  # noqa: E402
from jeepney.bus_messages import message_bus  # noqa: E402
from jeepney.io.blocking import open_dbus_connection  # noqa: E402
from jeepney.low_level import Message  # noqa: E402

pytestmark = pytest.mark.skipif(shutil.which("dbus-daemon") is None, reason="needs dbus-daemon for a private bus")

WATCHER = "org.kde.StatusNotifierWatcher"
POLL_SECONDS = 0.2


@contextlib.contextmanager
def private_bus() -> Iterator[str]:
    # Unix socket paths are short; keep the bus out of deep pytest temp dirs.
    with tempfile.TemporaryDirectory(prefix="nc-bus-") as directory:
        daemon = subprocess.Popen(
            ["dbus-daemon", "--session", "--nofork", "--print-address=1", f"--address=unix:path={directory}/bus"],
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            assert daemon.stdout is not None
            yield daemon.stdout.readline().strip()
        finally:
            daemon.terminate()
            daemon.wait(timeout=10)


class FakeWatcher:
    """Owns the watcher name and records which items register."""

    def __init__(self, address: str) -> None:
        self.conn = open_dbus_connection(bus=address)
        reply = self.conn.send_and_get_reply(new_method_call(message_bus, "RequestName", "su", (WATCHER, 4)))
        assert reply.body == (1,)
        self.registrations: list[tuple[str, str]] = []
        self._running = True
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while self._running:
            try:
                message = self.conn.receive(timeout=0.1)
            except TimeoutError:
                continue
            except OSError:
                return
            fields = message.header.fields
            if message.header.message_type == MessageType.method_call:
                if fields.get(HeaderFields.member) == "RegisterStatusNotifierItem":
                    self.registrations.append((fields[HeaderFields.sender], message.body[0]))
                self.conn.send(new_method_return(message))

    def close(self) -> None:
        self._running = False
        self._thread.join(timeout=5)
        self.conn.close()


class Panel:
    """The host side, behaving like GNOME's AppIndicator extension.

    It follows the item's signals and keeps one property cache per menu item.
    A layout fetched after ``LayoutUpdated`` only merges the properties it
    contains into an item it already shows: a property the item leaves out
    keeps its old value. Items that disappear are forgotten, so one that
    reappears starts fresh.
    """

    def __init__(self, address: str, service: str) -> None:
        self.conn = open_dbus_connection(bus=address)
        self.service = service
        self.signals: deque[Message] = deque()
        self._filter = self.conn.filter(MatchRule(type="signal"), queue=self.signals, bufsize=10_000)
        rule = f"type='signal',sender='{service}'"
        self.conn.send_and_get_reply(new_method_call(message_bus, "AddMatch", "s", (rule,)), timeout=5)
        self.layout_updates: list[tuple[int, int]] = []
        self.tooltip_updates = 0
        self.revision = 0
        self.properties: dict[int, dict[str, Any]] = {}
        self.children: dict[int, list[int]] = {}
        self._fetch()

    def call(self, path: str, interface: str, member: str, signature: str | None = None, body: tuple = ()) -> Any:
        reply = self.conn.send_and_get_reply(
            new_method_call(DBusAddress(path, bus_name=self.service, interface=interface), member, signature, body),
            timeout=5,
        )
        if reply.header.message_type == MessageType.error:
            raise RuntimeError(f"{member}: {reply.header.fields.get(HeaderFields.error_name)} {reply.body}")
        return reply.body

    def _fetch(self) -> None:
        self.revision, layout = self.call("/MenuBar", "com.canonical.dbusmenu", "GetLayout", "iias", (0, -1, []))
        seen: set[int] = set()

        def merge(node: tuple) -> None:
            item_id, props, kids = node
            seen.add(item_id)
            self.properties.setdefault(item_id, {}).update({key: value for key, (_sig, value) in props.items()})
            self.children[item_id] = [kid[0] for _sig, kid in kids]
            for _sig, kid in kids:
                merge(kid)

        merge(layout)
        for gone in set(self.properties) - seen:
            del self.properties[gone]
            self.children.pop(gone, None)

    def sync(self) -> None:
        """Handle the signals received so far, as a panel would."""
        with contextlib.suppress(TimeoutError):
            while True:
                self.conn.recv_messages(timeout=0)
        while self.signals:
            signal = self.signals.popleft()
            fields = signal.header.fields
            member, path = fields.get(HeaderFields.member), fields.get(HeaderFields.path)
            if (path, member) == ("/MenuBar", "LayoutUpdated"):
                self.layout_updates.append(signal.body)
                self._fetch()
            elif (path, member) == ("/StatusNotifierItem", "NewToolTip"):
                self.tooltip_updates += 1

    def item(self) -> dict[str, Any]:
        (props,) = self.call("/StatusNotifierItem", "org.freedesktop.DBus.Properties", "GetAll", "s", ("org.kde.StatusNotifierItem",))
        return {key: value for key, (_signature, value) in props.items()}

    def entries(self, parent: int = 0) -> list[dict[str, Any]]:
        self.sync()
        return [{"id": i, **self.properties[i], "children": self.entries(i)} for i in self.children.get(parent, [])]

    def labels(self) -> list[str]:
        return ["---" if entry["type"] == "separator" else entry["label"] for entry in self.entries()]

    def entry(self, label: str) -> dict[str, Any]:
        for top in self.entries():
            for candidate in [top, *top["children"]]:
                if candidate.get("label") == label:
                    return candidate
        raise AssertionError(f"no menu entry {label!r} in {self.labels()}")

    def click(self, label: str) -> None:
        self.call("/MenuBar", "com.canonical.dbusmenu", "Event", "isvu", (self.entry(label)["id"], "clicked", ("i", 0), 0))

    def close(self) -> None:
        self.conn.close()


class Backend(http.server.BaseHTTPRequestHandler):
    active_runs = 0

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        if self.path == "/api/app/healthz":
            body = b"ok"
        elif self.path == "/v1/health" and self.headers.get("Authorization") == "Bearer test-token":
            body = json.dumps({"active_runs": type(self).active_runs}).encode()
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - http.server API
        return None


def wait_for(condition: Callable[[], Any], timeout: float = 10.0) -> Any:
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            value = condition()
            if value:
                return value
        except (RuntimeError, AssertionError, KeyError) as error:
            last_error = error
        time.sleep(0.05)
    raise AssertionError(f"condition not met in {timeout}s (last error: {last_error})")


@pytest.fixture
def installation(tmp_path: Path) -> Iterator[tuple[Path, int, type[Backend]]]:
    handler = type("TestBackend", (Backend,), {"active_runs": 0})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    root = tmp_path / "install dir"
    runtime = root / ".runtime"
    runtime.mkdir(parents=True)
    (runtime / "launch-id").write_text("launch-1\n", encoding="utf-8")
    (runtime / "app-url").write_text(f"http://127.0.0.1:{port}/\n", encoding="utf-8")
    (runtime / "bridge-token").write_text("test-token\n", encoding="utf-8")
    (root / "scripts").mkdir()
    (root / "scripts/run.sh").write_text(
        '#!/usr/bin/env bash\nprintf "%s\\n" "$*" >>"$(dirname "$0")/../stop-args.txt"\nexit "${STUB_STOP_EXIT:-0}"\n',
        encoding="utf-8",
    )
    try:
        yield root, port, handler
    finally:
        server.shutdown()


@contextlib.contextmanager
def tray(address: str, root: Path, port: int, **env: str) -> Iterator[subprocess.Popen[str]]:
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "neurocade_runtime_tools.tray.app",
            "--root",
            str(root),
            "--bridge-port",
            str(port),
            "--poll-seconds",
            str(POLL_SECONDS),
        ],
        env={**os.environ, "DBUS_SESSION_BUS_ADDRESS": address, "no_proxy": "", "http_proxy": "http://127.0.0.1:9", **env},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        yield process
    finally:
        if process.poll() is None:
            process.terminate()
        output, _ = process.communicate(timeout=10)
        print(output)


@contextlib.contextmanager
def shown(address: str, root: Path, port: int, **env: str) -> Iterator[tuple[subprocess.Popen[str], Panel, FakeWatcher]]:
    """A running icon, registered with a fake panel that shows it."""
    watcher = FakeWatcher(address)
    try:
        with tray(address, root, port, **env) as process:
            _sender, service = wait_for(lambda: watcher.registrations and watcher.registrations[0])
            panel = Panel(address, service)
            try:
                yield process, panel, watcher
            finally:
                panel.close()
    finally:
        watcher.close()


def test_registers_shows_status_and_hides(installation: tuple[Path, int, type[Backend]]) -> None:
    root, port, _backend = installation
    with private_bus() as address, shown(address, root, port) as (process, panel, _watcher):
        item = panel.item()
        assert item["Id"] == "neurocade"
        assert item["Menu"] == "/MenuBar"
        assert item["ItemIsMenu"] is True
        assert sorted((w, h) for w, h, _ in item["IconPixmap"]) == [(22, 22), (44, 44)]
        assert all(len(pixels) == w * h * 4 for w, h, pixels in item["IconPixmap"])

        # The stub proxy proves local probes ignore proxy settings.
        wait_for(lambda: panel.labels()[0] == "NeuroCade is running")
        assert panel.labels() == ["NeuroCade is running", "---", "Open NeuroCade", "---", "Stop NeuroCade", "Hide This Icon"]
        assert panel.entry("Open NeuroCade")["enabled"] is True
        assert f"http://127.0.0.1:{port}/" in panel.item()["ToolTip"][3]
        # Every change arrived as signals, with the revision GetLayout reports.
        assert panel.layout_updates and panel.layout_updates[-1] == (panel.revision, 0)
        assert panel.tooltip_updates >= 1

        panel.click("Hide This Icon")
        assert process.wait(timeout=10) == 0


def test_an_entry_disabled_once_is_enabled_again(installation: tuple[Path, int, type[Backend]]) -> None:
    """GNOME keeps properties a layout leaves out, so defaults must be sent."""
    root, port, _backend = installation
    app_url = root / ".runtime/app-url"
    url = app_url.read_text(encoding="utf-8")
    app_url.unlink()
    with private_bus() as address, shown(address, root, port) as (_process, panel, _watcher):
        wait_for(lambda: panel.entry("Open NeuroCade")["enabled"] is False)
        app_url.write_text(url, encoding="utf-8")
        wait_for(lambda: panel.entry("Open NeuroCade")["enabled"] is True)


def test_running_workflows_need_confirmation_before_stopping(installation: tuple[Path, int, type[Backend]]) -> None:
    root, port, backend = installation
    backend.active_runs = 2
    with private_bus() as address, shown(address, root, port) as (process, panel, _watcher):
        wait_for(lambda: "2 workflows in progress" in panel.labels())
        assert panel.entry("Stop NeuroCade…")["children-display"] == "submenu"
        # Clicking the submenu's parent does nothing by itself.
        panel.click("Stop NeuroCade…")
        time.sleep(4 * POLL_SECONDS)
        assert not (root / "stop-args.txt").exists()

        panel.click("Stop NeuroCade Anyway")
        wait_for(lambda: (root / "stop-args.txt").exists())
        assert (root / "stop-args.txt").read_text(encoding="utf-8") == "stop --force\n"
        wait_for(lambda: panel.labels()[0] == "NeuroCade is stopping…")
        assert panel.entry("Stop NeuroCade")["enabled"] is False
        assert process.poll() is None, "the launcher's stop removes the icon, not the click"


def test_stop_becomes_a_plain_entry_again_when_workflows_finish(installation: tuple[Path, int, type[Backend]]) -> None:
    root, port, backend = installation
    backend.active_runs = 1
    with private_bus() as address, shown(address, root, port) as (_process, panel, _watcher):
        wait_for(lambda: "1 workflow in progress" in panel.labels())
        backend.active_runs = 0
        wait_for(lambda: "1 workflow in progress" not in panel.labels())
        stop = panel.entry("Stop NeuroCade")
        assert stop["children-display"] == "" and stop["children"] == [] and stop["enabled"] is True
        panel.click("Stop NeuroCade")
        wait_for(lambda: (root / "stop-args.txt").exists())
        # Unconfirmed, so the launcher makes the final check for workflows.
        assert (root / "stop-args.txt").read_text(encoding="utf-8") == "stop\n"


def test_failed_stop_restores_the_menu(installation: tuple[Path, int, type[Backend]]) -> None:
    root, port, _backend = installation
    with private_bus() as address, shown(address, root, port, STUB_STOP_EXIT="1") as (_process, panel, _watcher):
        wait_for(lambda: panel.labels()[0] == "NeuroCade is running")
        panel.click("Stop NeuroCade")
        wait_for(lambda: (root / "stop-args.txt").exists())
        wait_for(lambda: panel.labels()[0] == "NeuroCade is running")
        assert panel.entry("Stop NeuroCade")["enabled"] is True


def test_a_stop_refused_for_new_workflows_asks_through_the_menu(installation: tuple[Path, int, type[Backend]]) -> None:
    """Workflows started after the last poll: run.sh refuses with exit 3."""
    root, port, _backend = installation
    with private_bus() as address, shown(address, root, port, STUB_STOP_EXIT="3") as (_process, panel, _watcher):
        wait_for(lambda: panel.labels()[0] == "NeuroCade is running")
        panel.click("Stop NeuroCade")
        wait_for(lambda: (root / "stop-args.txt").exists())
        assert (root / "stop-args.txt").read_text(encoding="utf-8") == "stop\n"
        wait_for(lambda: panel.entry("Stop NeuroCade…")["children-display"] == "submenu")


def test_exits_when_the_launch_session_ends(installation: tuple[Path, int, type[Backend]]) -> None:
    root, port, _backend = installation
    with private_bus() as address, shown(address, root, port) as (process, _panel, _watcher):
        (root / ".runtime/launch-id").unlink()
        assert process.wait(timeout=10) == 0


def test_exits_quietly_when_the_session_bus_goes_away(installation: tuple[Path, int, type[Backend]]) -> None:
    root, port, _backend = installation
    with tempfile.TemporaryDirectory(prefix="nc-bus-") as directory:
        daemon = subprocess.Popen(
            ["dbus-daemon", "--session", "--nofork", "--print-address=1", f"--address=unix:path={directory}/bus"],
            stdout=subprocess.PIPE,
            text=True,
        )
        assert daemon.stdout is not None
        address = daemon.stdout.readline().strip()
        watcher = FakeWatcher(address)
        with tray(address, root, port) as process:
            wait_for(lambda: watcher.registrations)
            daemon.terminate()
            daemon.wait(timeout=10)
            assert process.wait(timeout=10) == 0
            output = process.stdout.read() if process.stdout else ""
            assert "Traceback" not in output
        with contextlib.suppress(OSError):
            watcher.close()


def test_registers_when_the_panel_appears_later(installation: tuple[Path, int, type[Backend]]) -> None:
    root, port, _backend = installation
    with private_bus() as address, tray(address, root, port) as process:
        time.sleep(4 * POLL_SECONDS)
        watcher = FakeWatcher(address)
        try:
            wait_for(lambda: watcher.registrations)
            assert process.poll() is None
        finally:
            watcher.close()


def test_registers_again_when_the_panel_restarts(installation: tuple[Path, int, type[Backend]]) -> None:
    root, port, _backend = installation
    with private_bus() as address:
        first = FakeWatcher(address)
        with tray(address, root, port) as process:
            wait_for(lambda: first.registrations)
            first.close()
            second = FakeWatcher(address)
            try:
                wait_for(lambda: second.registrations)
                assert process.poll() is None
            finally:
                second.close()


def test_a_second_icon_for_the_same_installation_exits(installation: tuple[Path, int, type[Backend]]) -> None:
    root, port, _backend = installation
    with private_bus() as address, shown(address, root, port) as (_process, _panel, watcher):
        with tray(address, root, port) as duplicate:
            assert duplicate.wait(timeout=10) == 0
        assert len(watcher.registrations) == 1


def test_check_reports_whether_a_panel_can_show_the_icon() -> None:
    command = [sys.executable, "-m", "neurocade_runtime_tools.tray.app", "--check"]
    with private_bus() as address:
        env = {**os.environ, "DBUS_SESSION_BUS_ADDRESS": address}
        missing = subprocess.run(command, env=env, capture_output=True, text=True, check=False)
        assert missing.returncode == 3
        assert "AppIndicator" in missing.stderr
        watcher = FakeWatcher(address)
        try:
            assert subprocess.run(command, env=env, check=False).returncode == 0
        finally:
            watcher.close()
    no_bus = subprocess.run(
        command, env={**os.environ, "DBUS_SESSION_BUS_ADDRESS": "unix:path=/nonexistent/bus"}, capture_output=True, check=False
    )
    assert no_bus.returncode == 3


def test_check_finds_the_bus_at_its_standard_socket(tmp_path: Path) -> None:
    """Launchers may lack DBUS_SESSION_BUS_ADDRESS although systemd provides the bus."""
    with private_bus() as address:
        runtime_dir = Path(address.removeprefix("unix:path=").split(",")[0]).parent
        env = {key: value for key, value in os.environ.items() if key != "DBUS_SESSION_BUS_ADDRESS"}
        env["XDG_RUNTIME_DIR"] = str(runtime_dir)
        watcher = FakeWatcher(address)
        try:
            result = subprocess.run(
                [sys.executable, "-m", "neurocade_runtime_tools.tray.app", "--check"], env=env, capture_output=True, text=True, check=False
            )
            assert result.returncode == 0, result.stderr
        finally:
            watcher.close()
