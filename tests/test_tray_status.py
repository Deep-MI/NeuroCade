"""The Linux status icon's presentation logic and its menu.

neurocade_runtime_tools.tray.status mirrors client/electron/trayStatus.mjs so
both icons say the same thing; the parity test runs the JavaScript original
under Node when it is available.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from neurocade_runtime_tools.tray.app import (
    MENU_RUNS,
    MENU_STOP,
    MENU_STOP_CONFIRM,
    build_menu,
    instance_name,
)
from neurocade_runtime_tools.tray.status import TrayState, tray_view

REPO_ROOT = Path(__file__).resolve().parent.parent
RUNNING = TrayState(health="running", active_runs=0, app_url="http://127.0.0.1:8000/", stopping=False)

STATES = [
    RUNNING,
    TrayState("running", 1, "http://127.0.0.1:8000/", False),
    TrayState("running", 2, "http://127.0.0.1:8000/", False),
    TrayState("running", None, "http://127.0.0.1:8000/", False),
    TrayState("starting", None, None, False),
    TrayState("unresponsive", 0, "http://127.0.0.1:8001/", False),
    TrayState("running", 3, "http://127.0.0.1:8000/", True),
    TrayState("running", 0, None, False),
]


def _noop() -> None:
    return None


def _menu(state: TrayState):
    return build_menu(tray_view(state), open_app=_noop, stop=_noop, hide=_noop)


def test_running_workflows_turn_stop_into_a_confirmation_submenu() -> None:
    state = TrayState("running", 2, "http://127.0.0.1:8000/", False)
    items = {item.id: item for item in _menu(state)}
    assert items[MENU_RUNS].label == "2 workflows in progress"
    stop = items[MENU_STOP]
    assert stop.on_click is None, "the first click must not stop anything"
    detail, confirm = stop.children
    assert not detail.enabled and detail.label.endswith("interrupts them.")
    assert confirm.id == MENU_STOP_CONFIRM and confirm.on_click is not None


def test_menu_ids_are_unique_for_every_state() -> None:
    for state in STATES:
        ids: list[int] = []
        stack = list(_menu(state))
        while stack:
            item = stack.pop()
            ids.append(item.id)
            stack.extend(item.children)
        assert 0 not in ids
        assert len(ids) == len(set(ids)), state


def test_one_icon_per_installation(tmp_path: Path) -> None:
    first, second = tmp_path / "a/.runtime", tmp_path / "b/.runtime"
    assert instance_name(first) == instance_name(first)
    assert instance_name(first) != instance_name(second)
    # D-Bus name elements must not start with a digit.
    assert all(not part[0].isdigit() for part in instance_name(first).split("."))


@pytest.mark.skipif(shutil.which("node") is None, reason="Node runs the Electron icon's presentation logic")
def test_matches_the_electron_icon() -> None:
    module = (REPO_ROOT / "client/electron/trayStatus.mjs").as_uri()
    states = [{"health": s.health, "activeRuns": s.active_runs, "appUrl": s.app_url, "stopping": s.stopping} for s in STATES]
    script = f"import {{ trayView }} from {json.dumps(module)};console.log(JSON.stringify({json.dumps(states)}.map(trayView)));"
    result = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, check=True)
    for state, js in zip(STATES, json.loads(result.stdout), strict=True):
        view = tray_view(state)
        assert {
            "statusLabel": view.status_label,
            "runsLabel": view.runs_label,
            "tooltip": view.tooltip,
            "canOpen": view.can_open,
            "canStop": view.can_stop,
            "stopNeedsConfirmation": view.stop_needs_confirmation,
            "stopConfirmationDetail": view.stop_confirmation_detail,
        } == js, state
