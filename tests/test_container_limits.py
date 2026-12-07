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


def test_limits_become_docker_flags(tmp_path: Path) -> None:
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
