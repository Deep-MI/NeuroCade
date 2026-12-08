"""Pure presentation logic for the status icon.

Mirrors client/electron/trayStatus.mjs so both icons say the same thing;
tests/test_tray_status.py checks the two against each other.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

TRAY_POLL_SECONDS = 5.0

Health = Literal["starting", "running", "unresponsive"]


@dataclass
class TrayState:
    health: Health = "starting"
    active_runs: int | None = None
    app_url: str | None = None
    stopping: bool = False


@dataclass(frozen=True)
class TrayView:
    status_label: str
    runs_label: str | None
    tooltip: str
    can_open: bool
    can_stop: bool
    stop_needs_confirmation: bool
    stop_confirmation_detail: str | None


def tray_view(state: TrayState) -> TrayView:
    """Describe what the status icon shows for one poll result."""
    if state.stopping:
        status_label = "NeuroCade is stopping…"
    elif state.health == "running":
        status_label = "NeuroCade is running"
    elif state.health == "unresponsive":
        status_label = "NeuroCade is not responding"
    else:
        status_label = "NeuroCade is starting…"

    runs = state.active_runs if isinstance(state.active_runs, int) and state.active_runs > 0 else 0
    runs_label = f"{runs} workflow{'' if runs == 1 else 's'} in progress" if runs > 0 else None

    tooltip_parts = [status_label]
    if runs_label:
        tooltip_parts.append(runs_label)
    if state.app_url and not state.stopping:
        tooltip_parts.append(state.app_url)

    return TrayView(
        status_label=status_label,
        runs_label=runs_label,
        tooltip="\n".join(tooltip_parts),
        can_open=bool(state.app_url) and not state.stopping,
        can_stop=not state.stopping,
        # Stopping interrupts container workflows; only then ask first.
        stop_needs_confirmation=runs > 0,
        stop_confirmation_detail=(f"{runs_label}. Stopping NeuroCade interrupts {'it' if runs == 1 else 'them'}." if runs > 0 else None),
    )
