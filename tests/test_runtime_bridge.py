"""Unit and protocol tests for the host-native runtime bridge."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import io
import json
import os
import ssl
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "api-service"))

from api_service import main as main_module
from neurocade_runtime_tools import bridge as bridge_module
from neurocade_runtime_tools import docker_runtime as docker_runtime_module
from neurocade_runtime_tools import execution as execution_module
from neurocade_runtime_tools.apptainer_runtime import NvidiaCapability
from neurocade_runtime_tools.bridge import BridgeRuntime
from neurocade_runtime_tools.bridge_cli import _CliImageProgress
from neurocade_runtime_tools.bridge_client import BridgeClient, BridgeError
from neurocade_runtime_tools.bridge_server import BridgeHTTPServer
from neurocade_runtime_tools.docker_runtime import build_docker_argv, configured_docker_platform
from neurocade_runtime_tools.execution import (
    BridgeBind,
    RuntimeContainerRunRequest,
    RuntimeExecutionRequest,
    RuntimeExecutionResult,
)
from neurocade_runtime_tools.images import (
    PreparedImage,
    _storage_preflight,
    clear_platform_resolutions,
    download_verified_file,
    load_named_image_manifest,
    prepare_image,
    resolve_docker_image_platform,
)
from neurocade_runtime_tools.protocol import PROTOCOL_VERSION, RuntimeImageSpec, relative_to_data_root
from neurocade_runtime_tools.pull_progress import _DockerPullProgress, _progress_frames, _pull_docker_image
from requests import Session


def _payload(root: Path, *, run_id: str = "run-1") -> dict:
    return {
        "protocol_version": PROTOCOL_VERSION,
        "run_id": run_id,
        "container": {
            "image": RuntimeImageSpec("example/tool:1.0").to_dict(),
            "command": ["true"],
            "binds": [{"source_relative": "case", "container_path": "/case", "mode": "rw"}],
            "env": {"LC_ALL": "C"},
            "cwd": "/case",
            "network_disabled": True,
            "gpu_enabled": False,
            "isolated": False,
        },
        "timeout_s": 5,
        "workdir_relative": "case",
        "capture_output": True,
        "log_lines": [],
    }


def test_runtime_image_spec_rejects_unpinned_tag_and_bad_checksums() -> None:
    with pytest.raises(ValueError, match="tagged"):
        RuntimeImageSpec("example/tool")
    with pytest.raises(ValueError, match="OCI digest"):
        RuntimeImageSpec("example/tool:1", oci_digest="latest")
    with pytest.raises(ValueError, match="together"):
        RuntimeImageSpec("example/tool:1", sif_url="https://example.test/tool.sif")


def test_tool_image_manifest_requires_named_immutable_pins(tmp_path: Path) -> None:
    manifest = tmp_path / "tool-images.json"
    manifest.write_text(
        json.dumps({"images": [{"id": "fastsurfer", "image": "deepmi/fastsurfer:cu128-v2.5.4"}]}),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="fastsurfer is missing its immutable OCI image pin"):
        load_named_image_manifest(manifest)


def test_tool_image_manifest_allows_version_scoped_neurodesk_latest(tmp_path: Path) -> None:
    manifest = tmp_path / "tool-images.json"
    manifest.write_text(
        json.dumps(
            {
                "images": [
                    {
                        "id": "fastsurfer",
                        "image": "vnmd/fastsurfer_2.5.4:latest",
                        "update_policy": "version_latest",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    spec = load_named_image_manifest(manifest)["fastsurfer"]

    assert spec.oci_reference == "vnmd/fastsurfer_2.5.4:latest"
    assert spec.oci_digest is None


@pytest.mark.parametrize(
    "image",
    ["vnmd/fastsurfer:latest", "deepmi/fastsurfer_2.5.4:latest", "vnmd/fastsurfer_2.5.4:20260910"],
)
def test_version_latest_policy_rejects_unscoped_or_non_neurodesk_images(tmp_path: Path, image: str) -> None:
    manifest = tmp_path / "tool-images.json"
    manifest.write_text(
        json.dumps(
            {"images": [{"id": "fastsurfer", "image": image, "update_policy": "version_latest"}]}
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="version-scoped Neurodesk latest image"):
        load_named_image_manifest(manifest)


def test_version_latest_policy_rejects_immutable_pins(tmp_path: Path) -> None:
    manifest = tmp_path / "tool-images.json"
    manifest.write_text(
        json.dumps(
            {
                "images": [
                    {
                        "id": "fastsurfer",
                        "image": "vnmd/fastsurfer_2.5.4:latest",
                        "update_policy": "version_latest",
                        "oci_digest": f"sha256:{'a' * 64}",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="cannot combine version_latest with immutable pins"):
        load_named_image_manifest(manifest)


def test_tool_image_manifest_rejects_duplicate_ids(tmp_path: Path) -> None:
    digest = f"sha256:{'a' * 64}"
    manifest = tmp_path / "tool-images.json"
    manifest.write_text(
        json.dumps(
            {
                "images": [
                    {"id": "fastsurfer", "image": "example/fastsurfer:1", "oci_digest": digest},
                    {"id": "fastsurfer", "image": "example/fastsurfer:2", "oci_digest": digest},
                ]
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="duplicate id: fastsurfer"):
        load_named_image_manifest(manifest)


def test_runtime_image_spec_uses_backend_compatible_digest_references() -> None:
    digest = f"sha256:{'a' * 64}"
    spec = RuntimeImageSpec("registry.example.test:5000/example/tool:1.0", oci_digest=digest)

    assert spec.docker_reference == f"registry.example.test:5000/example/tool:1.0@{digest}"
    assert spec.apptainer_reference == f"registry.example.test:5000/example/tool@{digest}"


def test_apptainer_pull_uses_digest_without_tag(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    digest = f"sha256:{'b' * 64}"
    commands: list[list[str]] = []

    def fake_run(command: list[str], **_kwargs):  # noqa: ANN202
        commands.append(command)
        Path(command[3]).write_bytes(b"sif")
        return 0, ""

    monkeypatch.setattr("neurocade_runtime_tools.pull_progress._run_pty_command", fake_run)
    prepared = prepare_image(
        RuntimeImageSpec("deepmi/fastsurfer:1.0", oci_digest=digest),
        backend="apptainer",
        image_dir=tmp_path,
    )

    assert Path(prepared).is_file()
    assert commands == [[
        "apptainer",
        "pull",
        "--force",
        str(tmp_path / "deepmi_fastsurfer_1.0.sif.partial"),
        f"docker://deepmi/fastsurfer@{digest}",
    ]]


def test_apptainer_prefers_verified_direct_sif(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    checksum = hashlib.sha256(b"direct-sif").hexdigest()
    downloads: list[tuple[str, Path, str | None]] = []

    def fake_download(url: str, target: Path, *, expected_sha256=None, **_kwargs):  # noqa: ANN202
        downloads.append((url, target, expected_sha256))
        target.write_bytes(b"direct-sif")
        return target

    monkeypatch.setattr("neurocade_runtime_tools.images.download_verified_file", fake_download)
    monkeypatch.setattr(
        "neurocade_runtime_tools.images.run_managed_command",
        lambda *_args, **_kwargs: pytest.fail("converted OCI image instead of downloading direct SIF"),
    )
    prepared = prepare_image(
        RuntimeImageSpec(
            "vnmd/fastsurfer_2.4.2:20260115",
            oci_digest=f"sha256:{'a' * 64}",
            sif_url="https://example.test/fastsurfer.simg",
            sif_sha256=checksum,
        ),
        backend="apptainer",
        image_dir=tmp_path,
    )

    assert prepared == str(tmp_path / "vnmd_fastsurfer_2.4.2_20260115.sif")
    assert downloads == [(
        "https://example.test/fastsurfer.simg",
        tmp_path / "vnmd_fastsurfer_2.4.2_20260115.sif",
        checksum,
    )]


def test_verified_download_uses_valid_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    target = tmp_path / "tool.sif"
    target.write_bytes(b"verified")
    checksum = hashlib.sha256(b"verified").hexdigest()
    monkeypatch.setattr("neurocade_runtime_tools.downloads.requests.get", lambda *_args, **_kwargs: pytest.fail("downloaded"))

    assert download_verified_file("https://example.test/tool.sif", target, expected_sha256=checksum) == target


def test_verified_download_retries_transient_http_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    target = tmp_path / "tool.sif"
    payload = b"verified"
    checksum = hashlib.sha256(payload).hexdigest()
    responses: list[requests.Response] = []
    for status, content in ((502, b""), (200, payload)):
        response = requests.Response()
        response.status_code = status
        response._content = content
        response._content_consumed = True
        response.url = "https://example.test/tool.sif"
        response.headers["Content-Length"] = str(len(content))
        responses.append(response)
    sleeps: list[int] = []
    progress: list[dict[str, object]] = []
    monkeypatch.setattr("neurocade_runtime_tools.downloads.requests.get", lambda *_args, **_kwargs: responses.pop(0))
    monkeypatch.setattr("neurocade_runtime_tools.downloads.time.sleep", sleeps.append)

    assert download_verified_file(
        "https://example.test/tool.sif",
        target,
        expected_sha256=checksum,
        progress_observer=progress.append,
    ) == target
    assert target.read_bytes() == payload
    assert sleeps == [2]
    assert any(update.get("phase") == "retrying" and update.get("attempt") == 2 for update in progress)


def test_verified_download_does_not_retry_permanent_http_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    target = tmp_path / "tool.sif"
    response = requests.Response()
    response.status_code = 404
    response._content_consumed = True
    response.url = "https://example.test/tool.sif"
    calls = 0

    def fail(*_args, **_kwargs):  # noqa: ANN202
        nonlocal calls
        calls += 1
        return response

    monkeypatch.setattr("neurocade_runtime_tools.downloads.requests.get", fail)
    monkeypatch.setattr(
        "neurocade_runtime_tools.downloads.time.sleep", lambda *_args: pytest.fail("retried permanent failure")
    )

    with pytest.raises(requests.HTTPError):
        download_verified_file("https://example.test/tool.sif", target)
    assert calls == 1


def test_verified_download_does_not_retry_tls_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    target = tmp_path / "tool.sif"
    calls = 0

    def fail(*_args, **_kwargs):  # noqa: ANN202
        nonlocal calls
        calls += 1
        verification = ssl.SSLCertVerificationError(1, "certificate verify failed")
        raise requests.exceptions.SSLError(verification) from verification

    monkeypatch.setattr("neurocade_runtime_tools.downloads.requests.get", fail)
    monkeypatch.setattr("neurocade_runtime_tools.downloads.time.sleep", lambda *_args: pytest.fail("retried TLS failure"))

    with pytest.raises(requests.exceptions.SSLError):
        download_verified_file("https://example.test/tool.sif", target)
    assert calls == 1


def test_capture_buffer_never_exceeds_protocol_limit() -> None:
    capture = bridge_module._CaptureBuffer(limit=100)
    capture.append("a" * 1000)
    assert len(capture.value()) <= 100
    assert "truncated" in capture.value()


def test_docker_pull_progress_tracks_download_and_extraction() -> None:
    updates: list[dict] = []
    tracker = _DockerPullProgress("example/tool:1.0", updates.append)

    for line in (
        "aaaa: Pulling fs layer",
        "bbbb: Pulling fs layer",
        "\x1b[2Kaaaa: Downloading [========>] 5MiB/10MiB\r",
        "bbbb: Downloading [===>] 2 MiB / 10 MiB",
    ):
        tracker.feed(line)

    assert updates[-1]["phase"] == "downloading"
    assert updates[-1]["current_bytes"] == 7 * 1024**2
    assert updates[-1]["total_bytes"] == 20 * 1024**2
    assert updates[-1]["progress"] == 0.35
    assert updates[-1]["total_layers"] == 2

    tracker.feed("aaaa: Extracting [====>] 4MiB/20MiB")
    assert updates[-1]["phase"] == "extracting"
    assert updates[-1]["progress"] == 0.2

    tracker.feed("aaaa: Pull complete")
    assert updates[-1]["phase"] == "preparing"
    assert "progress" not in updates[-1]


def test_docker_pull_progress_handles_cursor_redraws_and_digest_layer_ids() -> None:
    updates: list[dict] = []
    tracker = _DockerPullProgress("example/tool:1.0", updates.append)
    chunks = (
        "\x1b[?25l\x1b[2Ksha256:aaaa: Downloading [====>] 3.5MB / 10MB\x1b[1A",
        "\x1b[2Kbbbb: Downloading [=>] 1MB/5MB\rpartial",
    )
    pending = ""
    for chunk in chunks:
        frames, pending = _progress_frames(pending + chunk)
        for frame in frames:
            tracker.feed(frame)

    assert pending == "partial"
    assert updates[-1]["current_bytes"] == 4_500_000
    assert updates[-1]["total_bytes"] == 15_000_000
    assert updates[-1]["progress"] == 0.3


def test_docker_pull_unknown_output_refreshes_activity_without_false_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    updates: list[dict] = []
    clock = iter((10.0, 13.0, 13.0))
    monkeypatch.setattr("neurocade_runtime_tools.pull_progress.time.monotonic", lambda: next(clock))
    tracker = _DockerPullProgress("example/tool:1.0", updates.append)

    tracker.publish(phase="downloading", progress=0.0)
    assert tracker.feed("new Docker progress format") is False
    tracker.note_output()

    assert updates[-1]["phase"] == "downloading"
    assert "progress" not in updates[-1]


def test_cli_image_progress_reports_phases_bytes_and_cache_status() -> None:
    stream = io.StringIO()
    progress = _CliImageProgress(stream)

    progress({"image": "example/tool:1", "phase": "waiting"})
    progress({
        "image": "example/tool:1",
        "phase": "downloading",
        "progress": 0.5,
        "current_bytes": 5 * 1024**2,
        "total_bytes": 10 * 1024**2,
        "completed_layers": 2,
        "total_layers": 4,
    })
    progress({"image": "example/tool:1", "phase": "ready", "progress": 1.0, "cached": True})

    assert stream.getvalue().splitlines() == [
        "Waiting example/tool:1",
        "Downloading example/tool:1 (5.0 MiB / 10.0 MiB, 2/4 layers, 50%)",
        "Ready example/tool:1 (100%, cached)",
    ]


def test_image_storage_preflight_warns_and_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "neurocade_runtime_tools.images._docker_reclaimable_summary",
        lambda: {"Images": "12GB (80%)", "Build Cache": "3GB"},
    )
    monkeypatch.setattr(
        "neurocade_runtime_tools.images.shutil.disk_usage",
        lambda _path: SimpleNamespace(free=20 * 1024**3),
    )
    result = _storage_preflight()
    assert result["disk_free_bytes"] == 20 * 1024**3
    assert "20.0 GiB" in str(result["disk_warning"])
    assert result["reclaimable_storage"] == {"Images": "12GB (80%)", "Build Cache": "3GB"}

    monkeypatch.setattr(
        "neurocade_runtime_tools.images.shutil.disk_usage",
        lambda _path: SimpleNamespace(free=4 * 1024**3),
    )
    with pytest.raises(RuntimeError, match="requires at least 5 GiB"):
        _storage_preflight()


def test_relative_path_conversion_rejects_escape_and_symlink(tmp_path: Path) -> None:
    root = tmp_path / "data"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    assert relative_to_data_root(root / "case", root, label="case") == "case"
    with pytest.raises(ValueError, match="stay under"):
        relative_to_data_root(outside, root, label="case")
    (root / "link").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="stay under"):
        relative_to_data_root(root / "link" / "file", root, label="case")


def test_docker_builder_is_hardened_and_has_no_nested_privilege(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("NEUROCADE_DOCKER_PLATFORM", raising=False)
    source = tmp_path / "case"
    source.mkdir()
    request = RuntimeContainerRunRequest(
        image=RuntimeImageSpec("example/tool:1"),
        command=["tool", "--version"],
        binds=[BridgeBind("case", "/case", "ro")],
        scratch_paths=["/workflow_output"],
        cwd="/case",
        network_disabled=True,
        gpu_enabled=True,
        run_id="abc",
    )
    argv = build_docker_argv(request, data_root=tmp_path, platform="linux/arm64")
    rendered = " ".join(argv)
    assert argv[:5] == ["docker", "run", "--platform", "linux/arm64", "--rm"]
    assert "--network none" in rendered
    assert "--read-only" in argv and "--cap-drop ALL" in rendered
    assert "no-new-privileges" in argv and "--gpus all" in rendered
    assert "readonly" in rendered
    assert f"/workflow_output:rw,nosuid,nodev,noexec,uid={os.getuid()},gid={os.getgid()},mode=0755" in argv
    entrypoint_index = argv.index("--entrypoint")
    assert argv[entrypoint_index + 1] == "tool"
    assert argv[-2:] == ["example/tool:1", "--version"]
    assert "--privileged" not in argv and "/dev/fuse" not in rendered


@pytest.mark.parametrize("isolated", [False, True])
def test_docker_tmp_supports_runtime_libraries_but_keeps_probes_noexec(tmp_path: Path, isolated: bool) -> None:
    request = RuntimeContainerRunRequest(
        image=RuntimeImageSpec("example/tool:1"), command=["tool"], isolated=isolated,
    )
    argv = build_docker_argv(request, data_root=tmp_path, platform="linux/amd64")
    options = argv[argv.index("--tmpfs") + 1].split(",")
    assert ("exec" in options) is not isolated
    assert ("noexec" in options) is isolated
    assert "nosuid" in options and "nodev" in options


def test_docker_builder_propagates_resolved_tool_platform(tmp_path: Path) -> None:
    request = RuntimeContainerRunRequest(
        image=RuntimeImageSpec("vnmd/freesurfer_8.2.0:20260818"),
        command=["mri_info", "--help"],
        run_id="probe",
    )

    argv = build_docker_argv(
        request,
        data_root=tmp_path,
        platform="linux/amd64",
        launch_id="test-launch",
    )

    assert argv[:5] == ["docker", "run", "--platform", "linux/amd64", "--rm"]
    assert "org.neurocade.launch-id=test-launch" in argv


def test_configured_docker_platform_rejects_invalid_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEUROCADE_DOCKER_PLATFORM", "--privileged")
    with pytest.raises(ValueError, match="os/architecture"):
        configured_docker_platform()


@pytest.fixture(autouse=True)
def _forget_registry_platforms():
    clear_platform_resolutions()
    yield
    clear_platform_resolutions()


def test_prepare_image_uses_native_platform_for_pull_and_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    captured: dict[str, object] = {}
    monkeypatch.setenv("NEUROCADE_DOCKER_PLATFORM", "linux/amd64")
    manifest = SimpleNamespace(
        returncode=0,
        stdout=json.dumps({"manifests": [
            {"platform": {"os": "linux", "architecture": "arm64", "variant": "v8"}},
            {"platform": {"os": "linux", "architecture": "amd64"}},
        ]}),
        stderr="",
    )
    absent = SimpleNamespace(returncode=1, stdout="", stderr="")
    monkeypatch.setattr("neurocade_runtime_tools.images.detected_docker_host_platform", lambda: "linux/arm64")
    monkeypatch.setattr(
        "neurocade_runtime_tools.images.run_managed_command",
        lambda args, **_kwargs: manifest if args[:3] == ["docker", "manifest", "inspect"] else absent,
    )
    monkeypatch.setattr("neurocade_runtime_tools.images._storage_preflight", lambda: {})

    def fake_pull(reference: str, **kwargs) -> None:  # noqa: ANN003
        captured["reference"] = reference
        captured.update(kwargs)

    monkeypatch.setattr("neurocade_runtime_tools.images._pull_docker_image", fake_pull)

    prepared = prepare_image(
        RuntimeImageSpec("vnmd/freesurfer_8.2.0:20260818"),
        backend="docker",
        image_dir=tmp_path,
    )

    assert prepared == "vnmd/freesurfer_8.2.0:20260818"
    assert prepared.platform == "linux/arm64/v8"
    assert captured["platform"] == prepared.platform
    assert captured["metadata"] == {
        "image": "vnmd/freesurfer_8.2.0:20260818",
        "host_platform": "linux/arm64",
        "platform": "linux/arm64/v8",
        "supported_platforms": ["linux/amd64", "linux/arm64/v8"],
    }
    run_argv = build_docker_argv(
        RuntimeContainerRunRequest(
            image=RuntimeImageSpec(str(prepared)),
            command=["mri_info", "--help"],
        ),
        data_root=tmp_path,
        platform=prepared.platform,
    )
    assert run_argv[2:4] == ["--platform", captured["platform"]]


@pytest.mark.parametrize("pinned", [False, True])
@pytest.mark.parametrize("verbose", [False, True])
def test_prepare_image_prefetches_selected_manifest_before_registering_original_reference(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, pinned: bool, verbose: bool,
) -> None:
    spec = RuntimeImageSpec("example/tool:1", oci_digest="sha256:" + "f" * 64 if pinned else None)
    selected_digest = "sha256:" + "a" * 64
    descriptors = [
        {"platform": {"os": "linux", "architecture": "amd64"}, "digest": selected_digest},
        {"platform": {"os": "unknown", "architecture": "unknown"}, "digest": "sha256:" + "b" * 64},
    ]
    payload = [{"Descriptor": row} for row in descriptors] if verbose else {"manifests": descriptors}
    inspected: list[list[str]] = []
    pulls: list[str] = []

    def command(args, **_kwargs):  # noqa: ANN001, ANN003
        inspected.append(args)
        if args[:3] == ["docker", "manifest", "inspect"]:
            return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    def pull(reference, **kwargs):  # noqa: ANN001, ANN003
        pulls.append(reference)
        assert kwargs["platform"] == "linux/amd64"
        assert kwargs["metadata"]["image"] == spec.oci_reference

    monkeypatch.setattr("neurocade_runtime_tools.images.detected_docker_host_platform", lambda: "linux/arm64")
    monkeypatch.setattr("neurocade_runtime_tools.images.run_managed_command", command)
    monkeypatch.setattr("neurocade_runtime_tools.images._pull_docker_image", pull)
    monkeypatch.setattr("neurocade_runtime_tools.images._storage_preflight", lambda: {})

    prepared = prepare_image(spec, backend="docker", image_dir=tmp_path)

    assert inspected[0][-1] == spec.docker_reference
    assert pulls == [spec.docker_reference.split("@", 1)[0] + "@" + selected_digest, spec.docker_reference]
    assert prepared == spec.docker_reference
    assert prepared.platform == "linux/amd64"


def test_docker_platform_resolution_falls_back_to_amd64(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("neurocade_runtime_tools.images.detected_docker_host_platform", lambda: "linux/arm64")
    monkeypatch.setattr(
        "neurocade_runtime_tools.images.run_managed_command",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"Descriptor": {"platform": {"os": "linux", "architecture": "amd64"}}}),
            stderr="",
        ),
    )

    resolved, supported, reference = resolve_docker_image_platform("example/tool:1")

    assert resolved == "linux/amd64"
    assert reference == "example/tool:1"
    assert supported == {"linux/amd64"}


def test_docker_platform_resolution_rejects_unsupported_manifest(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("neurocade_runtime_tools.images.detected_docker_host_platform", lambda: "linux/arm64")
    monkeypatch.setattr(
        "neurocade_runtime_tools.images.run_managed_command",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"manifests": [
                {"platform": {"os": "linux", "architecture": "ppc64le"}},
                {"platform": {"os": "windows", "architecture": "amd64"}},
            ]}),
            stderr="",
        ),
    )

    with pytest.raises(
        RuntimeError,
        match=r"detected host linux/arm64.*linux/ppc64le, windows/amd64",
    ):
        resolve_docker_image_platform("example/tool:1")


def test_docker_pull_failure_preserves_registry_diagnostic(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}
    updates: list[dict] = []
    chunks = iter([b"Error response from daemon: no matching manifest for linux/arm64/v8\r"])

    class FakeProcess:
        def __init__(self, args, **_kwargs):  # noqa: ANN001, ANN003
            captured["args"] = args
            self.args = args

        @staticmethod
        def wait() -> int:
            return 1

    def fake_read(_fd: int, _size: int) -> bytes:
        try:
            return next(chunks)
        except StopIteration as exc:
            raise OSError(errno.EIO, "end of pseudo-terminal") from exc

    monkeypatch.setattr("neurocade_runtime_tools.pull_progress.subprocess.Popen", FakeProcess)
    monkeypatch.setattr("neurocade_runtime_tools.pull_progress.os.read", fake_read)
    monkeypatch.setattr("neurocade_runtime_tools.pull_progress._terminate_process_group", lambda _process: None)

    with pytest.raises(RuntimeError, match="no matching manifest for linux/arm64/v8"):
        _pull_docker_image(
            "vnmd/freesurfer_8.2.0:20260818",
            platform="linux/amd64",
            process_observer=None,
            progress_observer=updates.append,
        )

    assert updates[0]["phase"] == "downloading"
    assert "progress" not in updates[0]
    assert captured["args"] == [
        "docker",
        "pull",
        "--platform",
        "linux/amd64",
        "vnmd/freesurfer_8.2.0:20260818",
    ]


def test_docker_builder_requires_explicit_command(tmp_path: Path) -> None:
    request = RuntimeContainerRunRequest(
        image=RuntimeImageSpec("example/tool:1"),
        command=[],
    )
    with pytest.raises(ValueError, match="explicit command"):
        build_docker_argv(request, data_root=tmp_path, platform="linux/amd64")


def test_bridge_duplicate_run_ids_and_lifecycle(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    data_root = tmp_path / "data"
    (data_root / "case").mkdir(parents=True)
    runtime = BridgeRuntime(backend="docker", data_root=data_root, image_dir=tmp_path / "images")
    monkeypatch.setattr(
        bridge_module,
        "prepare_image",
        lambda *_args, **_kwargs: PreparedImage("example/tool:1", "linux/amd64"),
    )
    monkeypatch.setattr(
        bridge_module,
        "build_docker_argv",
        lambda *_args, **_kwargs: [sys.executable, "-c", "print('bridge-ok')"],
    )
    monkeypatch.setattr(runtime, "_confirm_container_stopped", lambda _record: None)
    payload = _payload(data_root)
    run, created = runtime.start(payload)
    assert created is True
    duplicate, created = runtime.start(payload)
    assert duplicate is run and created is False
    conflicting = json.loads(json.dumps(payload))
    conflicting["container"]["command"] = ["false"]
    with pytest.raises(FileExistsError):
        runtime.start(conflicting)
    for _ in range(100):
        if run.public()["state"] == "completed":
            break
        threading.Event().wait(0.01)
    assert run.public()["stdout"].strip() == "bridge-ok"


def test_linked_source_registry_scans_reads_and_builds_read_only_bind(tmp_path: Path) -> None:
    data_root = tmp_path / "data"
    data_root.mkdir()
    (data_root / "case").mkdir()
    linked = tmp_path / "external" / "subject-01"
    (linked / "mri").mkdir(parents=True)
    (linked / "stats").mkdir()
    (linked / "mri" / "orig.mgz").write_bytes(b"volume-data")
    (linked / "stats" / "aseg.stats").write_text("stats", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").write_text("secret", encoding="utf-8")
    (linked / "escape").symlink_to(outside, target_is_directory=True)

    runtime = BridgeRuntime(
        backend="docker",
        data_root=data_root,
        image_dir=tmp_path / "images",
        source_registry_path=tmp_path / "linked-sources.json",
    )
    registered = runtime.register_linked_source(str(linked))
    assert "path" not in registered
    assert (tmp_path / "linked-sources.json").stat().st_mode & 0o077 == 0
    source_id = registered["source_id"]
    assert runtime.register_linked_source(str(linked))["source_id"] != source_id

    manifest = runtime.linked_source_manifest(source_id)
    paths = {entry["path"] for entry in manifest["entries"]}
    assert {"mri/orig.mgz", "stats/aseg.stats"} <= paths
    assert "escape" not in paths
    assert manifest["skipped_symlinks"] == 1
    content, size = runtime.read_linked_source(source_id, "mri/orig.mgz", offset=2, length=4)
    assert content == b"lume"
    assert size == len(b"volume-data")
    with pytest.raises(ValueError, match="symbolic links"):
        runtime.read_linked_source(source_id, "escape/secret")

    payload = _payload(data_root)
    payload["container"]["binds"] = [{
        "linked_source_id": source_id,
        "linked_relative": ".",
        "container_path": "/source",
        "mode": "ro",
    }]
    request, _paths = runtime._validated_request(payload)
    assert request.binds[0].host_path == linked
    payload["container"]["binds"][0]["mode"] = "rw"
    with pytest.raises(ValueError, match="read-only"):
        runtime._validated_request(payload)

    assert runtime.revoke_linked_source(source_id) is True
    assert runtime.revoke_linked_source(source_id) is False
    with pytest.raises(ValueError, match="not authorized"):
        runtime.linked_source_manifest(source_id)


def test_linked_source_manifest_enforces_configured_file_limit(tmp_path: Path) -> None:
    data_root = tmp_path / "data"
    data_root.mkdir()
    linked = tmp_path / "external"
    linked.mkdir()
    (linked / "one.mgz").write_bytes(b"one")
    (linked / "two.mgz").write_bytes(b"two")
    runtime = BridgeRuntime(
        backend="docker",
        data_root=data_root,
        image_dir=tmp_path / "images",
        source_registry_path=tmp_path / "linked-sources.json",
        max_source_files=1,
    )

    source_id = runtime.register_linked_source(str(linked))["source_id"]
    manifest = runtime.linked_source_manifest(source_id)

    assert manifest["truncated"] is True
    assert len([entry for entry in manifest["entries"] if entry["type"] == "file"]) == 1


def test_linked_source_manifest_bounds_directory_entries(tmp_path: Path) -> None:
    data_root = tmp_path / "data"
    data_root.mkdir()
    linked = tmp_path / "external"
    linked.mkdir()
    for index in range(5):
        (linked / f"empty-{index}").mkdir()
    runtime = BridgeRuntime(
        backend="docker",
        data_root=data_root,
        image_dir=tmp_path / "images",
        source_registry_path=tmp_path / "linked-sources.json",
        max_source_files=1,
    )

    source_id = runtime.register_linked_source(str(linked))["source_id"]
    manifest = runtime.linked_source_manifest(source_id)

    assert manifest["truncated"] is True
    assert len(manifest["entries"]) == 4


def test_linked_source_manifest_reports_depth_truncation(tmp_path: Path) -> None:
    data_root = tmp_path / "data"
    data_root.mkdir()
    linked = tmp_path / "external"
    deepest = linked
    for index in range(34):
        deepest = deepest / f"level-{index}"
    deepest.mkdir(parents=True)
    (deepest / "volume.mgz").write_bytes(b"volume")
    runtime = BridgeRuntime(
        backend="docker",
        data_root=data_root,
        image_dir=tmp_path / "images",
        source_registry_path=tmp_path / "linked-sources.json",
    )

    source_id = runtime.register_linked_source(str(linked))["source_id"]
    manifest = runtime.linked_source_manifest(source_id)

    assert manifest["truncated"] is True
    assert not any(entry["path"].endswith("volume.mgz") for entry in manifest["entries"])


def test_bridge_writes_image_preparation_failure_to_requested_stderr(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data_root = tmp_path / "data"
    (data_root / "case" / "runs").mkdir(parents=True)
    runtime = BridgeRuntime(backend="docker", data_root=data_root, image_dir=tmp_path / "images")

    def fail_prepare(*_args, **_kwargs):  # noqa: ANN002, ANN003, ANN202
        raise RuntimeError('exec: "docker-credential-desktop": executable file not found in $PATH')

    monkeypatch.setattr(bridge_module, "prepare_image", fail_prepare)
    payload = _payload(data_root, run_id="failed-pull")
    payload["stderr_relative"] = "case/runs/stderr.log"
    run, _created = runtime.start(payload)
    for _ in range(100):
        if run.public()["state"] == "failed":
            break
        threading.Event().wait(0.01)

    diagnostic = (data_root / "case" / "runs" / "stderr.log").read_text(encoding="utf-8")
    assert "docker-credential-desktop" in diagnostic
    assert run.public()["stderr"].strip() == diagnostic.strip()


def test_capability_resolution_does_not_pull_when_host_has_no_gpu(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data_root = tmp_path / "data"
    data_root.mkdir()
    runtime = BridgeRuntime(backend="docker", data_root=data_root, image_dir=tmp_path / "images")
    runtime.global_gpu = NvidiaCapability(available=False, reason="No host GPU")
    monkeypatch.setattr(bridge_module, "prepare_image", lambda *_args, **_kwargs: pytest.fail("pulled image"))

    result = runtime.resolve_capability(RuntimeImageSpec("example/tool:1.0").to_dict())

    assert result == {
        "protocol_version": PROTOCOL_VERSION,
        "cpu": True,
        "cuda": False,
        "reason": "No host GPU",
    }


def _client_request(tmp_path: Path) -> RuntimeExecutionRequest:
    return RuntimeExecutionRequest(
        timeout_s=5,
        container_run=RuntimeContainerRunRequest(
            image=RuntimeImageSpec("example/tool:1.0"),
            command=["true"],
            isolated=True,
            run_id="client-run",
        ),
    )


def test_bridge_client_recovers_from_transient_poll_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    client = BridgeClient("http://bridge.test", "x" * 43, tmp_path, launch_id="test-launch", poll_interval_s=0)
    responses: list[dict | Exception] = [
        {},
        BridgeError("temporary disconnect"),
        {"state": "accepted"},
        {"state": "completed", "writer_stopped": True, "returncode": 0, "stdout": "ok"},
    ]

    def request(*_args, **_kwargs):  # noqa: ANN002, ANN003, ANN202
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(client, "_request", request)

    result = client.execute(_client_request(tmp_path))

    assert result.stdout == "ok"
    assert responses == []


def test_bridge_client_publishes_changed_progress(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    client = BridgeClient("http://bridge.test", "x" * 43, tmp_path, launch_id="test-launch", poll_interval_s=0)
    progress = {"kind": "image", "phase": "downloading", "progress": 0.5}
    responses = [
        {},
        {"state": "accepted", "progress": progress},
        {"state": "accepted", "progress": progress},
        {"state": "completed", "writer_stopped": True, "returncode": 0, "progress": {**progress, "progress": 1.0}},
    ]
    observed: list[dict] = []
    monkeypatch.setattr(client, "_request", lambda *_args, **_kwargs: responses.pop(0))
    token = execution_module.runtime_progress_observer.set(observed.append)
    try:
        client.execute(_client_request(tmp_path))
    finally:
        execution_module.runtime_progress_observer.reset(token)

    assert [item["progress"] for item in observed] == [0.5, 1.0]


def test_bridge_client_republishes_unchanged_progress_as_heartbeat(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = BridgeClient("http://bridge.test", "x" * 43, tmp_path, launch_id="test-launch", poll_interval_s=0)
    progress = {
        "kind": "image",
        "phase": "downloading",
        "progress": 0.5,
        "updated_at": 70.0,
    }
    responses = [
        {},
        {"state": "accepted", "progress": progress},
        {"state": "accepted", "progress": progress},
        {"state": "completed", "writer_stopped": True, "returncode": 0, "progress": {**progress, "progress": 1.0}},
    ]
    clock = iter((100.0, 106.0, 107.0))
    observed: list[dict] = []
    monkeypatch.setattr(client, "_request", lambda *_args, **_kwargs: responses.pop(0))
    monkeypatch.setattr("neurocade_runtime_tools.bridge_client.time.time", lambda: next(clock))
    token = execution_module.runtime_progress_observer.set(observed.append)
    try:
        client.execute(_client_request(tmp_path))
    finally:
        execution_module.runtime_progress_observer.reset(token)

    assert [item["progress"] for item in observed] == [0.5, 0.5, 1.0]
    assert observed[1]["stalled_seconds"] == 36
    assert observed[1]["process_active"] is True


def test_bridge_client_cancels_nonterminal_run_after_protocol_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = BridgeClient("http://bridge.test", "x" * 43, tmp_path, launch_id="test-launch", poll_interval_s=0)
    calls: list[tuple[str, str]] = []

    def request(method: str, path: str, **_kwargs):  # noqa: ANN003, ANN202
        calls.append((method, path))
        if method == "GET":
            return {"state": "not-a-state"}
        return {}

    monkeypatch.setattr(client, "_request", request)

    with pytest.raises(BridgeError, match="invalid run state"):
        client.execute(_client_request(tmp_path))

    assert calls[-1] == ("DELETE", "/v1/runs/client-run")


def test_async_runtime_cancellation_invokes_registered_backend_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    canceled = threading.Event()

    def execute(request: RuntimeExecutionRequest) -> RuntimeExecutionResult:
        observer = execution_module.cancellation_observer.get()
        assert observer is not None
        observer(canceled.set)
        started.set()
        canceled.wait(timeout=2)
        return RuntimeExecutionResult(request=request, returncode=0)

    monkeypatch.setattr(execution_module, "execute_runtime_request", execute)

    async def scenario() -> None:
        request = RuntimeExecutionRequest(argv=["true"])
        task = asyncio.create_task(execution_module.execute_runtime_request_async(request))
        await asyncio.to_thread(started.wait, 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert canceled.is_set()


def test_async_runtime_progress_returns_to_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    received: list[dict] = []

    def execute(request: RuntimeExecutionRequest) -> RuntimeExecutionResult:
        observer = execution_module.runtime_progress_observer.get()
        assert observer is not None
        observer({"kind": "image", "phase": "downloading", "progress": 0.25})
        return RuntimeExecutionResult(request=request, returncode=0)

    monkeypatch.setattr(execution_module, "execute_runtime_request", execute)

    async def scenario() -> None:
        async def observe(payload: dict) -> None:
            received.append(payload)

        await execution_module.execute_runtime_request_async(
            RuntimeExecutionRequest(argv=["true"]),
            progress_observer=observe,
        )
        await asyncio.sleep(0)

    asyncio.run(scenario())
    assert received == [{"kind": "image", "phase": "downloading", "progress": 0.25}]


def test_cancel_terminates_an_image_pull(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    data_root = tmp_path / "data"
    (data_root / "case").mkdir(parents=True)
    runtime = BridgeRuntime(backend="docker", data_root=data_root, image_dir=tmp_path / "images")

    def slow_prepare(_spec, *, process_observer, **_kwargs):  # noqa: ANN001, ANN202
        from neurocade_runtime_tools.execution import run_managed_command

        run_managed_command(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            check=True,
            process_observer=process_observer,
        )
        return PreparedImage("example/tool:1", "linux/amd64")

    monkeypatch.setattr(bridge_module, "prepare_image", slow_prepare)
    run, _created = runtime.start(_payload(data_root, run_id="cancel-pull"))
    for _ in range(100):
        if run.process is not None:
            break
        threading.Event().wait(0.01)
    assert run.process is not None
    runtime.cancel(run.run_id)
    for _ in range(100):
        if run.public()["state"] == "canceled" and run.process is None:
            break
        threading.Event().wait(0.01)
    assert run.public()["state"] == "canceled"
    assert run.process is None


def test_http_bridge_requires_token(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    data_root = tmp_path / "data"
    data_root.mkdir()
    runtime = BridgeRuntime(backend="docker", data_root=data_root, image_dir=tmp_path / "images")
    try:
        server = BridgeHTTPServer(
            ("127.0.0.1", 0),
            runtime,
            "x" * 43,
            launch_id="test-launch",
            source_token="s" * 43,
        )
    except PermissionError:
        pytest.skip("sandbox does not permit loopback listeners")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/v1/health"
    session = Session()
    try:
        assert session.get(url, timeout=2).status_code == 401
        assert session.get(
            url,
            headers={"Authorization": f"Bearer {'x' * 43}", "X-NeuroCade-Launch-ID": "wrong-launch"},
            timeout=2,
        ).status_code == 409
        response = session.get(
            url,
            headers={"Authorization": f"Bearer {'x' * 43}", "X-NeuroCade-Launch-ID": "test-launch"},
            timeout=2,
        )
        assert response.status_code == 200
        assert response.json()["protocol_version"] == PROTOCOL_VERSION
        assert response.json()["launch_id"] == "test-launch"
        register_url = f"http://127.0.0.1:{server.server_port}/v1/sources/register"
        body = {"protocol_version": PROTOCOL_VERSION, "host_path": str(data_root)}
        assert session.post(register_url, headers={
            "Authorization": f"Bearer {'x' * 43}",
            "X-NeuroCade-Launch-ID": "test-launch",
        }, json=body, timeout=2).status_code == 403
        registered = session.post(register_url, headers={
            "Authorization": f"Bearer {'x' * 43}",
            "X-NeuroCade-Launch-ID": "test-launch",
            "X-NeuroCade-Source-Authorization": "s" * 43,
        }, json=body, timeout=2)
        assert registered.status_code == 201
        assert "path" not in registered.json()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_application_startup_fails_when_bridge_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(main_module.settings, "neurocade_runtime", "docker")
    monkeypatch.setattr(
        main_module.BridgeClient,
        "from_environment",
        classmethod(lambda _cls: (_ for _ in ()).throw(RuntimeError("bridge unavailable"))),
    )
    main_module.app.state.skip_host_startup_services = False

    async def start() -> None:
        async with main_module.lifespan(main_module.app):
            pass

    with pytest.raises(RuntimeError, match="bridge unavailable"):
        asyncio.run(start())


def test_active_writers_reports_containers_the_bridge_no_longer_tracks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A restarted bridge still answers for a container it never launched."""
    runtime = BridgeRuntime(backend="docker", data_root=tmp_path, image_dir=tmp_path / "images")
    monkeypatch.setattr(bridge_module, "active_writer_run_ids", lambda **_: {"orphaned-run"})

    payload = runtime.active_writers()

    assert payload["determined"] is True
    assert payload["run_ids"] == ["orphaned-run"]


def test_active_writers_never_reports_a_failed_query_as_idle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Absence and disconnection must not look alike to the caller."""
    runtime = BridgeRuntime(backend="docker", data_root=tmp_path, image_dir=tmp_path / "images")

    def unreachable(**_: object) -> set[str]:
        raise RuntimeError("Docker did not report the running tool containers")

    monkeypatch.setattr(bridge_module, "active_writer_run_ids", unreachable)

    payload = runtime.active_writers()

    assert payload["determined"] is False
    assert payload["run_ids"] == []


def test_apptainer_writers_are_undetermined_without_a_daemon(tmp_path: Path) -> None:
    """Apptainer has no daemon to interrogate, so absence is never provable."""
    runtime = BridgeRuntime(backend="apptainer", data_root=tmp_path, image_dir=tmp_path / "images")

    assert runtime.active_writers()["determined"] is False


def test_active_writer_run_ids_reads_the_run_id_label(monkeypatch: pytest.MonkeyPatch) -> None:
    """The daemon query filters on the managed label and returns run IDs."""
    recorded: list[list[str]] = []

    def fake_run(argv, **_: object) -> SimpleNamespace:
        recorded.append(list(argv))
        return SimpleNamespace(returncode=0, stdout="run-a\n\nrun-b\n", stderr="")

    monkeypatch.setattr(docker_runtime_module, "run_managed_command", fake_run)

    assert docker_runtime_module.active_writer_run_ids() == {"run-a", "run-b"}
    assert "label=org.neurocade.runtime=true" in recorded[0]
    assert '{{.Label "org.neurocade.run-id"}}' in recorded[0]


def test_active_writer_run_ids_raises_when_the_daemon_query_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """A non-zero query must raise rather than report an empty set."""
    monkeypatch.setattr(
        docker_runtime_module,
        "run_managed_command",
        lambda *_, **__: SimpleNamespace(returncode=1, stdout="", stderr="cannot connect"),
    )

    with pytest.raises(RuntimeError, match="did not report"):
        docker_runtime_module.active_writer_run_ids()

def _untimed_client_request() -> RuntimeExecutionRequest:
    """A workflow the catalog leaves without an execution timeout."""
    return RuntimeExecutionRequest(
        timeout_s=None,
        container_run=RuntimeContainerRunRequest(
            image=RuntimeImageSpec("example/tool:1.0"),
            command=["true"],
            isolated=True,
            run_id="client-run",
        ),
    )


def _clock_past_every_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """Advance the clock past any deadline after the first reading."""
    readings = {"count": 0}

    def fake_monotonic() -> float:
        readings["count"] += 1
        return (readings["count"] - 1) * 100_000.0

    monkeypatch.setattr("neurocade_runtime_tools.bridge_client.time.monotonic", fake_monotonic)


def test_untimed_workflow_is_not_abandoned_after_the_preparation_budget(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A workflow without a declared timeout has no execution budget to exceed.

    The image-preparation budget is not one. Treating it as a deadline gave
    every untimed workflow a fixed two-hour cap and abandoned healthy long
    runs while their container kept writing to the case.
    """
    client = BridgeClient("http://bridge.test", "x" * 43, tmp_path, launch_id="test-launch", poll_interval_s=0)
    _clock_past_every_budget(monkeypatch)
    responses: list[dict] = [
        {},
        {"state": "running"},
        {"state": "running"},
        {"state": "completed", "writer_stopped": True, "returncode": 0, "stdout": "ok"},
    ]
    monkeypatch.setattr(client, "_request", lambda *_args, **_kwargs: responses.pop(0))

    result = client.execute(_untimed_client_request())

    assert result.stdout == "ok"
    assert responses == []


def test_declared_timeout_still_bounds_a_bridge_that_never_finishes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = BridgeClient("http://bridge.test", "x" * 43, tmp_path, launch_id="test-launch", poll_interval_s=0)
    _clock_past_every_budget(monkeypatch)
    monkeypatch.setattr(client, "_request", lambda *_args, **_kwargs: {"state": "running"})

    with pytest.raises(TimeoutError, match="terminal result"):
        client.execute(_client_request(tmp_path))


@pytest.mark.parametrize("advancing", [True, False])
def test_image_preparation_uses_progress_idle_budget(monkeypatch, tmp_path, advancing):
    client = BridgeClient("http://bridge.test", "x" * 43, tmp_path, launch_id="test-launch", poll_interval_s=0)
    monkeypatch.setenv("NEUROCADE_BRIDGE_PREPARE_TIMEOUT_SECONDS", "60")
    clock = iter((0.0, 40.0, 80.0, 120.0, 160.0))
    monkeypatch.setattr("neurocade_runtime_tools.bridge_client.time.monotonic", lambda: next(clock))
    statuses = iter([
        *({"state": "accepted", "progress": {
            "phase": "downloading", "current_bytes": step if advancing else 0, "updated_at": step,
        }} for step in range(3)),
        {"state": "running"},
        {"state": "completed", "writer_stopped": True, "returncode": 0, "stdout": "ok"},
    ])
    cancellations = []

    def request(method, path, **_kwargs):
        if method == "POST":
            return {}
        if method == "DELETE":
            cancellations.append(path)
            return {}
        return next(statuses)

    monkeypatch.setattr(client, "_request", request)
    if advancing:
        assert client.execute(_client_request(tmp_path)).stdout == "ok"
        assert not cancellations
    else:
        with pytest.raises(TimeoutError, match="no progress"):
            client.execute(_client_request(tmp_path))
        assert cancellations == ["/v1/runs/client-run"]
