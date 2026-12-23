"""Docker image preparation without a registry round trip on every run.

Asking the registry which platforms an image offers took about 3.5 s per run.
A stored image built for the host needs no answer at all; otherwise the answer
is remembered for the bridge's lifetime, and a stored fallback copy still runs
when the registry cannot be reached.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from neurocade_runtime_tools.images import clear_platform_resolutions, prepare_image
from neurocade_runtime_tools.protocol import RuntimeImageSpec

SPEC = RuntimeImageSpec("vnmd/fastsurfer_2.5.4:latest")


class _FakeDocker:
    """Answers `docker image inspect` and `docker manifest inspect`, counting registry calls."""

    def __init__(self, *, local: str | None, offered: list[str] | None) -> None:
        self.local = local
        self.offered = offered
        self.registry_calls = 0
        self.pulls: list[tuple[str, str]] = []

    def run(self, args: list[str], **_kwargs) -> SimpleNamespace:  # noqa: ANN003
        if args[:3] == ["docker", "image", "inspect"]:
            return SimpleNamespace(returncode=0 if self.local else 1, stdout=self.local or "", stderr="")
        if args[:3] == ["docker", "manifest", "inspect"]:
            self.registry_calls += 1
            if self.offered is None:
                return SimpleNamespace(returncode=1, stdout="", stderr="dial tcp: lookup registry-1.docker.io: no such host")
            manifests = [
                {"platform": dict(zip(("os", "architecture", "variant"), platform.split("/"), strict=False))}
                for platform in self.offered
            ]
            return SimpleNamespace(returncode=0, stdout=json.dumps({"manifests": manifests}), stderr="")
        raise AssertionError(f"unexpected command {args}")

    def pull(self, reference: str, *, platform: str, **_kwargs) -> None:  # noqa: ANN003
        self.pulls.append((reference, platform))
        self.local = platform


@pytest.fixture
def docker(monkeypatch: pytest.MonkeyPatch):
    clear_platform_resolutions()
    fake = _FakeDocker(local=None, offered=None)
    monkeypatch.setattr("neurocade_runtime_tools.images.run_managed_command", fake.run)
    monkeypatch.setattr("neurocade_runtime_tools.images._pull_docker_image", fake.pull)
    monkeypatch.setattr("neurocade_runtime_tools.images._storage_preflight", lambda: {})
    yield fake
    clear_platform_resolutions()


def _prepare(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host: str):
    monkeypatch.setattr("neurocade_runtime_tools.images.detected_docker_host_platform", lambda: host)
    return prepare_image(SPEC, backend="docker", image_dir=tmp_path)


def test_a_stored_native_image_runs_without_asking_the_registry(docker, tmp_path, monkeypatch) -> None:
    docker.local, docker.offered = "linux/amd64", ["linux/amd64"]

    for _ in range(3):
        prepared = _prepare(tmp_path, monkeypatch, "linux/amd64")

    assert prepared.platform == "linux/amd64"
    assert docker.registry_calls == 0 and docker.pulls == []


def test_the_emulated_fallback_asks_the_registry_once_per_bridge(docker, tmp_path, monkeypatch) -> None:
    docker.local, docker.offered = "linux/amd64", ["linux/amd64"]

    for _ in range(3):
        prepared = _prepare(tmp_path, monkeypatch, "linux/arm64")

    assert prepared.platform == "linux/amd64"
    assert docker.registry_calls == 1 and docker.pulls == []


def test_a_native_build_offered_later_is_still_pulled(docker, tmp_path, monkeypatch) -> None:
    docker.local, docker.offered = "linux/amd64", ["linux/amd64", "linux/arm64/v8"]

    first = _prepare(tmp_path, monkeypatch, "linux/arm64")
    second = _prepare(tmp_path, monkeypatch, "linux/arm64")

    assert first.platform == second.platform == "linux/arm64/v8"
    assert docker.pulls == [(SPEC.docker_reference, "linux/arm64/v8")]
    assert docker.registry_calls == 1


def test_an_unreachable_registry_does_not_stop_a_stored_fallback_image(docker, tmp_path, monkeypatch) -> None:
    docker.local, docker.offered = "linux/amd64", None

    assert _prepare(tmp_path, monkeypatch, "linux/arm64").platform == "linux/amd64"


def test_an_unreachable_registry_still_fails_when_nothing_is_stored(docker, tmp_path, monkeypatch) -> None:
    docker.local, docker.offered = None, None

    with pytest.raises(RuntimeError, match="no such host"):
        _prepare(tmp_path, monkeypatch, "linux/arm64")
