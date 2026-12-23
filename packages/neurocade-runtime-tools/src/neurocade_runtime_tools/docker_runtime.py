"""Hardened Docker argv construction for the host-native bridge."""

from __future__ import annotations

import os
import platform as host_platform
import re
from pathlib import Path

from .execution import BridgeBind, RuntimeContainerRunRequest, run_managed_command, validate_synthetic_fixture
from .protocol import validate_environment

_DOCKER_PLATFORM = re.compile(
    r"^[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*(?:/[a-z0-9][a-z0-9._-]*)?$"
)
RUNTIME_LABEL = "org.neurocade.runtime"
RUN_ID_LABEL = "org.neurocade.run-id"
LAUNCH_ID_LABEL = "org.neurocade.launch-id"


def configured_docker_platform() -> str | None:
    """Return the launcher's validated application-container platform."""
    value = os.environ.get("NEUROCADE_DOCKER_PLATFORM", "").strip().lower()
    if not value:
        return None
    if not _DOCKER_PLATFORM.fullmatch(value):
        raise ValueError("NEUROCADE_DOCKER_PLATFORM must use os/architecture[/variant] syntax")
    return value


def detected_docker_host_platform() -> str:
    """Return the native Linux platform Docker uses for the local host."""
    architecture = host_platform.machine().strip().lower()
    architecture = {"aarch64": "arm64", "x86_64": "amd64"}.get(architecture, architecture)
    if not architecture or not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", architecture):
        raise RuntimeError(f"Unsupported host architecture reported by the operating system: {architecture!r}")
    return f"linux/{architecture}"


_MINIMUM_CPUS = 0.1


def _cpus_flag(cpus: float) -> str:
    """Render ``--cpus``, capped at the CPUs of this host.

    dockerd rejects a ``--cpus`` value above its own CPU count, so a default
    such as two CPUs would make every run fail on a one-CPU host. The bridge
    runs on the Docker host, whose CPU count is used as the cap; an unknown
    count leaves the value unchanged.
    """
    available = os.cpu_count()
    if available is not None:
        cpus = min(cpus, float(available))
    return f"{max(_MINIMUM_CPUS, cpus):g}"


def build_docker_argv(
    request: RuntimeContainerRunRequest,
    *,
    data_root: Path,
    platform: str,
    launch_id: str | None = None,
) -> list[str]:
    validate_synthetic_fixture(request, data_root)
    if request.isolated and request.binds and not (request.synthetic_fixture or request.workflow_test):
        raise ValueError("Isolated container execution cannot use bind mounts")
    command = [str(part) for part in request.command]
    if not command:
        raise ValueError("Docker container execution requires an explicit command")
    run_id = request.run_id or "unassigned"
    safe_id = "".join(c if c.isalnum() or c in "_.-" else "-" for c in run_id)[:80]
    if not _DOCKER_PLATFORM.fullmatch(platform):
        raise ValueError("Docker tool platform must use os/architecture[/variant] syntax")
    argv = ["docker", "run", "--platform", platform]
    argv.extend(
        [
            "--rm",
            "--name",
            f"neurocade-tool-{safe_id}",
            "--label",
            f"{RUNTIME_LABEL}=true",
            "--label",
            f"{RUN_ID_LABEL}={run_id}",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--tmpfs",
            # MATLAB Runtime extracts shared libraries here and needs executable mappings.
            "/tmp:rw,nosuid,nodev," + ("noexec" if request.isolated and not request.workflow_test else "exec"),
        ]
    )
    if launch_id:
        argv.extend(["--label", f"{LAUNCH_ID_LABEL}={launch_id}"])
    if request.network_disabled:
        argv.extend(["--network", "none"])
    if request.gpu_enabled:
        argv.extend(["--gpus", "all"])
    if request.workflow_test:
        argv.extend(["--pids-limit", "256", "--cpus", _cpus_flag(2), "--memory", "8g", "--memory-swap", "8g"])
    elif request.isolated:
        argv.extend(["--pids-limit", "64", "--memory", "512m", "--memory-swap", "512m"])
    else:
        if request.memory_mb is not None:
            argv.extend(["--memory", f"{request.memory_mb}m", "--memory-swap", f"{request.memory_mb}m"])
        if request.cpus is not None:
            argv.extend(["--cpus", _cpus_flag(request.cpus)])
        if request.pids_limit is not None:
            argv.extend(["--pids-limit", str(request.pids_limit)])
    for path in request.scratch_paths:
        # Docker Desktop reports bind roots as root-owned even when the macOS
        # source belongs to the caller. A private tmpfs gives tools an honest,
        # user-owned parent without weakening host directory permissions.
        options = f"{path}:rw,nosuid,nodev,noexec,uid={os.getuid()},gid={os.getgid()},mode=0755"
        argv.extend(["--tmpfs", options])
    for bind in request.binds:
        if not isinstance(bind, BridgeBind):
            raise TypeError("Docker adapter requires root-relative bridge binds")
        if bind.host_path is not None:
            if bind.mode != "ro":
                raise ValueError("Linked source binds must be read-only")
            source = bind.host_path.resolve(strict=True)
        else:
            source = (data_root / bind.source_relative).resolve()
            source.relative_to(data_root)
        mount = f"type=bind,src={source},dst={bind.container_path}"
        if bind.mode == "ro":
            mount += ",readonly"
        argv.extend(["--mount", mount])
    if request.cwd:
        argv.extend(["--workdir", request.cwd])
    for key, value in sorted(validate_environment(dict(request.env or {})).items()):
        argv.extend(["--env", f"{key}={value}"])
    # Runtime requests describe a complete command, not arguments for an
    # image-defined entrypoint. Override the entrypoint so tools such as
    # FastSurfer do not interpret `/bin/bash` as one of their own flags.
    argv.extend(["--entrypoint", command[0]])
    argv.append(request.image.docker_reference)
    argv.extend(command[1:])
    return argv


def active_writer_run_ids(*, timeout: float = 30) -> set[str]:
    """Return the run IDs whose tool containers the daemon still reports as running.

    The daemon is the authority here, not the bridge's memory: labels survive a
    bridge restart, so an interrupted launch session can still be asked whether
    a container is writing. A failed query raises instead of reporting an empty
    set, because absence and disconnection must never look alike.
    """
    listing = run_managed_command(
        [
            "docker", "container", "ls", "--no-trunc",
            "--filter", f"label={RUNTIME_LABEL}=true",
            "--format", "{{.Label \"" + RUN_ID_LABEL + "\"}}",
        ],
        timeout=timeout,
        capture_output=True,
    )
    if listing.returncode != 0:
        raise RuntimeError("Docker did not report the running tool containers")
    return {line.strip() for line in listing.stdout.splitlines() if line.strip()}
