"""Per-container CPU, memory and process caps carried to the Docker runtime."""

from __future__ import annotations

from pathlib import Path

import pytest
from neurocade_runtime_tools.bridge import _bounded_limit
from neurocade_runtime_tools.docker_runtime import build_docker_argv
from neurocade_runtime_tools.execution import BridgeBind, RuntimeContainerRunRequest
from neurocade_runtime_tools.protocol import RuntimeImageSpec


def _request(**limits) -> RuntimeContainerRunRequest:  # noqa: ANN003
    return RuntimeContainerRunRequest(
        image=RuntimeImageSpec("example/tool:1"),
        command=["true"],
        binds=[BridgeBind("case", "/case", "rw")],
        **limits,
    )


def test_limits_become_docker_flags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("neurocade_runtime_tools.docker_runtime.os.cpu_count", lambda: 8)
    (tmp_path / "case").mkdir()
    argv = build_docker_argv(_request(memory_mb=8192, cpus=2.0, pids_limit=512), data_root=tmp_path, platform="linux/amd64")
    rendered = " ".join(argv)

    assert "--memory 8192m --memory-swap 8192m" in rendered
    assert "--cpus 2" in rendered
    assert "--pids-limit 512" in rendered


def test_no_limits_means_no_flags(tmp_path: Path) -> None:
    (tmp_path / "case").mkdir()
    argv = build_docker_argv(_request(), data_root=tmp_path, platform="linux/amd64")

    assert not {"--memory", "--cpus", "--pids-limit"} & set(argv)


@pytest.mark.parametrize(
    ("value", "kind", "low", "high", "expected"),
    [(None, int, 64, 100, None), (128, int, 64, 4096, 128), (1.5, float, 0.1, 8, 1.5)],
)
def test_bridge_accepts_limits_in_range(value, kind, low, high, expected) -> None:  # noqa: ANN001
    assert _bounded_limit(value, kind, low, high, "limit") == expected


@pytest.mark.parametrize("value", [0, 10**9, "512", True])
def test_bridge_rejects_limits_out_of_range_or_of_the_wrong_type(value) -> None:  # noqa: ANN001
    with pytest.raises(ValueError, match="limit"):
        _bounded_limit(value, int, 16, 1_000_000, "limit")


@pytest.mark.parametrize(
    ("requested", "host_cpus", "expected"),
    [(2.0, 1, "1"), (2.0, 4, "2"), (0.5, 1, "0.5"), (3.0, None, "3")],
)
def test_cpu_cap_never_exceeds_the_host_cpus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, requested: float, host_cpus: int | None, expected: str
) -> None:
    """dockerd rejects --cpus above its CPU count, which failed every terminal command on one-CPU hosts."""
    monkeypatch.setattr("neurocade_runtime_tools.docker_runtime.os.cpu_count", lambda: host_cpus)
    (tmp_path / "case").mkdir()
    argv = build_docker_argv(_request(cpus=requested), data_root=tmp_path, platform="linux/amd64")

    assert argv[argv.index("--cpus") + 1] == expected


@pytest.mark.parametrize("value", [0.05, 0, 2000])
def test_terminal_cpus_outside_the_bridge_bounds_fail_at_config_load(value: float) -> None:
    from pydantic import ValidationError

    from backend_common.settings import Settings

    with pytest.raises(ValidationError, match="TERMINAL_CPUS"):
        Settings(TERMINAL_CPUS=value)


@pytest.mark.parametrize("value", [0.05, 2000])
def test_workflow_cpus_outside_the_bridge_bounds_fail_at_catalog_load(value: float) -> None:
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "api-service"))
    from api_service.runtime_tools.workflow_catalog import WorkflowExecution
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="cpus"):
        WorkflowExecution(cpus=value)
    assert WorkflowExecution(cpus=0.1).cpus == 0.1


def test_run_logs_are_never_written_through_a_link(tmp_path: Path) -> None:
    """A command could swap its log for a link to another file in the case."""
    from neurocade_runtime_tools.execution import _open_log_for_writing

    victim = tmp_path / "other.txt"
    victim.write_text("keep me", encoding="utf-8")
    log = tmp_path / "stdout.log"
    log.symlink_to(victim)
    with pytest.raises(OSError):
        _open_log_for_writing(log)
    assert victim.read_text(encoding="utf-8") == "keep me"

    plain = tmp_path / "stderr.log"
    plain.write_text("old", encoding="utf-8")
    with _open_log_for_writing(plain) as handle:
        handle.write("new")
    assert plain.read_text(encoding="utf-8") == "new"
