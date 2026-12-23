"""CPU threads handed to workflow scripts as ${THREADS}.

Tools such as FastSurfer use one thread unless told otherwise, which leaves a
CPU-only run on a single core. Workflow scripts receive a thread count instead:
by default the tool container's cores shared among the runs its queue may
execute at once.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from neurocade_runtime_tools.container_request import RuntimeBind
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "api-service"))

from api_service.jobs import job_manager  # noqa: E402
from api_service.runtime_tools import workflow_execution as execution_module  # noqa: E402
from api_service.runtime_tools.workflow_catalog import load_workflow_catalog  # noqa: E402

from backend_common.settings import Settings  # noqa: E402


def _threads_in_bash(lines: list[str], tmp_path: Path, *, cores: int) -> str:
    """Run the prologue lines with a stand-in nproc reporting ``cores``."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "nproc").write_text(f"#!/bin/sh\necho {cores}\n", encoding="utf-8")
    (bin_dir / "nproc").chmod(0o755)
    script = "\n".join([*lines, 'printf "%s" "$THREADS"'])
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    return subprocess.run(["bash", "-c", script], env=env, text=True, capture_output=True, check=True).stdout


@pytest.mark.parametrize(("cores", "concurrency", "expected"), [(10, 1, "10"), (10, 3, "3"), (2, 4, "1")])
def test_auto_shares_cores_among_concurrent_runs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cores: int, concurrency: int, expected: str
) -> None:
    monkeypatch.setattr(execution_module.settings, "workflow_threads", "auto")
    monkeypatch.setitem(job_manager._concurrency, "fastsurfer", concurrency)

    lines = execution_module._threads_prologue("fastsurfer")

    assert _threads_in_bash(lines, tmp_path, cores=cores) == expected


def test_other_queues_share_by_their_own_concurrency(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(execution_module.settings, "workflow_threads", "auto")
    monkeypatch.setitem(job_manager._concurrency, "api", 4)
    monkeypatch.setitem(job_manager._concurrency, "fastsurfer", 1)

    assert _threads_in_bash(execution_module._threads_prologue("api"), tmp_path, cores=16) == "4"


def test_a_fixed_setting_is_used_as_is(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(execution_module.settings, "workflow_threads", "6")
    assert execution_module._threads_prologue("fastsurfer") == ["THREADS=6"]


@pytest.mark.parametrize(("value", "expected"), [("auto", "auto"), (" AUTO ", "auto"), ("", "auto"), ("8", "8")])
def test_setting_accepts_auto_or_a_positive_number(value: str, expected: str) -> None:
    assert Settings(WORKFLOW_THREADS=value).workflow_threads == expected


@pytest.mark.parametrize("value", ["0", "-2", "many", "1.5", "\u0663", "\u00b2"])
def test_setting_rejects_other_values(value: str) -> None:
    with pytest.raises(ValidationError, match="WORKFLOW_THREADS"):
        Settings(WORKFLOW_THREADS=value)


def test_generated_script_defines_threads_before_the_tool_runs(tmp_path: Path) -> None:
    case_root = tmp_path / "case"
    case_root.mkdir()
    (case_root / "input.mgz").write_bytes(b"volume")
    prepared = execution_module.prepare_workflow(
        "fastsurfer_full",
        ["/case/input.mgz"],
        RuntimeBind(case_root, "/case", "rw"),
        run_id="run-1",
        gpu_enabled=False,
    )

    script = execution_module.workflow_script(prepared)

    assert script.index("THREADS=") < script.index("/fastsurfer/run_fastsurfer.sh")


def test_every_fastsurfer_workflow_passes_the_thread_count() -> None:
    fastsurfer = [workflow for workflow in load_workflow_catalog().tools if "run_fastsurfer.sh" in workflow.script]

    assert len(fastsurfer) == 3
    for workflow in fastsurfer:
        assert '--threads "${THREADS}"' in workflow.script, workflow.id


def test_a_cpu_limit_sets_the_thread_count(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(execution_module.settings, "workflow_threads", "auto")
    assert execution_module._threads_prologue("terminal", 2) == ["THREADS=2"]
    assert execution_module._threads_prologue("terminal", 0.5) == ["THREADS=1"]


def test_a_fixed_setting_never_exceeds_the_cpu_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(execution_module.settings, "workflow_threads", "8")
    assert execution_module._threads_prologue("terminal", 2) == ["THREADS=2"]
    assert execution_module._threads_prologue("terminal", 1.5) == ["THREADS=2"]
    assert execution_module._threads_prologue("terminal", 0.5) == ["THREADS=1"]
    assert execution_module._threads_prologue("terminal", 16) == ["THREADS=8"]


@pytest.mark.parametrize(("configured", "cpu_limit"), [("auto", None), ("auto", 2.0), ("4", None)])
def test_scripts_that_assign_threads_still_run(
    monkeypatch: pytest.MonkeyPatch, configured: str, cpu_limit: float | None
) -> None:
    """Workflow scripts written before ${THREADS} existed may set it themselves."""
    monkeypatch.setattr(execution_module.settings, "workflow_threads", configured)
    lines = execution_module._threads_prologue("fastsurfer", cpu_limit)
    script = "\n".join([*lines, "THREADS=8", 'printf "%s" "$THREADS"'])

    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script], text=True, capture_output=True, check=False
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == "8"
