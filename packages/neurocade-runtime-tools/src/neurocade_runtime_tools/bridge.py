"""Validated process lifecycle for the host-native runtime bridge."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .apptainer_runtime import build_container_argv, nvidia_capability
from .bridge_paths import container_path as _container_path
from .bridge_paths import resolve_relative as _resolve_relative
from .docker_runtime import active_writer_run_ids, build_docker_argv, configured_docker_platform
from .execution import (
    BridgeBind,
    ProcessObserver,
    RuntimeContainerRunRequest,
    _terminate_process_group,
    run_managed_command,
)
from .images import prepare_image
from .linked_sources import MAX_SOURCE_READ_BYTES, LinkedSourceRegistry
from .protocol import (
    ACTIVE_RUN_STATES,
    BUILD_VERSION,
    MAX_CAPTURE_BYTES,
    PROTOCOL_VERSION,
    TERMINAL_RESULT_TTL_SECONDS,
    TERMINAL_RUN_STATES,
    RunState,
    RuntimeImageSpec,
    require_protocol,
    validate_environment,
    validate_relative_path,
)


def _bounded(value: str, limit: int = MAX_CAPTURE_BYTES) -> str:
    encoded = value.encode("utf-8", errors="replace")
    if len(encoded) <= limit:
        return value
    marker = b"\n...[runtime bridge output truncated]...\n"
    budget = max(0, limit - len(marker))
    return (encoded[: budget // 2] + marker + encoded[-(budget - budget // 2) :]).decode("utf-8", errors="replace")




@dataclass
class RunRecord:
    run_id: str
    request_hash: str
    backend: str
    process: subprocess.Popen[Any] | None = None
    state: RunState = RunState.accepted
    returncode: int | None = None
    stdout: str = ""
    stderr: str = ""
    finished_at: float | None = None
    writer_stopped: bool = False
    cancel_requested: bool = False
    cancellation_error: str | None = None
    docker_name: str | None = None
    progress: dict[str, Any] | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)

    def public(self) -> dict[str, Any]:
        with self.lock:
            payload = {
                "protocol_version": PROTOCOL_VERSION,
                "run_id": self.run_id,
                "state": self.state.value,
                "returncode": self.returncode,
                "writer_stopped": self.writer_stopped or (
                    self.state in TERMINAL_RUN_STATES and self.docker_name is None and self.process is None
                ),
                "stdout": self.stdout,
                "stderr": self.stderr,
                "cancellation": "requested" if self.cancel_requested and self.state in ACTIVE_RUN_STATES else None,
            }
            if self.progress is not None:
                payload["progress"] = dict(self.progress)
            return payload


class _CaptureBuffer:
    """Keep bounded head/tail text while continuously draining a pipe."""

    def __init__(self, limit: int = MAX_CAPTURE_BYTES, log: Any = None) -> None:
        self.limit = limit
        self.log = log
        self.log_chars = 0
        self.head = ""
        self.tail = ""
        self.total = 0

    def append(self, value: str) -> None:
        if self.log is not None and self.log_chars < 10 * 1024 * 1024:
            remaining = 10 * 1024 * 1024 - self.log_chars
            encoded = value.encode("utf-8", errors="replace")
            self.log.write(encoded[:remaining].decode("utf-8", errors="ignore"))
            self.log_chars += min(len(encoded), remaining)
            if len(encoded) >= remaining:
                self.log.write("\n[log truncated at 10 MiB of text]\n")
            self.log.flush()
        self.total += len(value)
        half = self.limit // 2
        if len(self.head) < half:
            take = min(half - len(self.head), len(value))
            self.head += value[:take]
            value = value[take:]
        if value:
            self.tail = (self.tail + value)[-half:]

    def value(self) -> str:
        if self.total <= self.limit:
            return self.head + self.tail
        marker = f"\n...[runtime bridge output truncated; received {self.total} characters]...\n"
        budget = max(0, self.limit - len(marker))
        return self.head[: budget // 2] + marker + self.tail[-(budget - budget // 2) :]


def _drain_stream(stream: Any, capture: _CaptureBuffer) -> None:
    try:
        for chunk in iter(lambda: stream.read(8192), ""):
            capture.append(chunk)
    finally:
        stream.close()


@dataclass(frozen=True, slots=True)
class PreparedRunPaths:
    cwd: Path
    stdout: Path | None
    stderr: Path | None
    timeout: float | None
    capture_output: bool
    log_lines: tuple[str, ...]


def _bounded_limit(value: Any, kind: type, low: float, high: float, label: str) -> Any:
    """Validate an optional per-container resource limit from a request."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a number")
    converted = kind(value)
    if not low <= converted <= high:
        raise ValueError(f"{label} must be between {low} and {high}")
    return converted


class BridgeRuntime:
    """Validated process registry. It intentionally has no queue or persistence."""

    def __init__(
        self,
        *,
        backend: str,
        data_root: Path,
        image_dir: Path,
        launch_id: str = "test-launch",
        terminal_ttl_s: int = TERMINAL_RESULT_TTL_SECONDS,
        source_registry_path: Path | None = None,
        max_source_files: int = 30_000,
    ) -> None:
        if backend not in {"docker", "apptainer"}:
            raise ValueError("NEUROCADE_RUNTIME must be docker or apptainer")
        if backend == "apptainer" and os.geteuid() == 0:
            raise RuntimeError("The Apptainer bridge must run as the invoking non-root user")
        self.backend = backend
        self.launch_id = launch_id
        self.data_root = data_root.expanduser().resolve(strict=True)
        self.image_dir = image_dir.expanduser().resolve()
        self.linked_sources = LinkedSourceRegistry(
            source_registry_path or self.image_dir.parent / "linked-sources.json",
            max_files=max_source_files,
        )
        self.terminal_ttl_s = terminal_ttl_s
        self._runs: dict[str, RunRecord] = {}
        self._capabilities: dict[str, dict[str, Any]] = {}
        self._auxiliary_processes: set[subprocess.Popen[str]] = set()
        self._lock = threading.Lock()
        self.global_gpu = nvidia_capability()

    def _prune(self) -> None:
        cutoff = time.monotonic() - self.terminal_ttl_s
        expired = [key for key, run in self._runs.items() if run.finished_at is not None and run.finished_at < cutoff]
        for key in expired:
            del self._runs[key]

    @staticmethod
    def _preparation_process_observer(record: RunRecord, process: subprocess.Popen[Any] | None) -> None:
        cancel_process = False
        with record.lock:
            if process is None:
                record.process = None
            elif record.cancel_requested:
                cancel_process = True
            else:
                record.process = process
        if cancel_process:
            assert process is not None
            _terminate_process_group(process)

    @staticmethod
    def _is_canceled(record: RunRecord) -> bool:
        with record.lock:
            return record.cancel_requested

    @staticmethod
    def _register_running_process(record: RunRecord, process: subprocess.Popen[Any]) -> bool:
        with record.lock:
            if record.cancel_requested:
                record.process = process
                return False
            record.process = process
            record.state = RunState.running
            return True

    def _auxiliary_process_observer(self) -> ProcessObserver:
        observed: list[subprocess.Popen[str]] = []

        def observe(process: subprocess.Popen[str] | None) -> None:
            with self._lock:
                if process is None:
                    if observed:
                        self._auxiliary_processes.discard(observed.pop())
                else:
                    observed.append(process)
                    self._auxiliary_processes.add(process)

        return observe

    def health(self) -> dict[str, Any]:
        with self._lock:
            self._prune()
            active = sum(run.state in ACTIVE_RUN_STATES for run in self._runs.values())
        return {
            "protocol_version": PROTOCOL_VERSION,
            "build_version": BUILD_VERSION,
            "backend": self.backend,
            "launch_id": self.launch_id,
            "architecture": platform.machine(),
            "docker_platform": configured_docker_platform() if self.backend == "docker" else None,
            "data_root": str(self.data_root),
            "image_dir": str(self.image_dir),
            "gpu": {"available": self.global_gpu.available, "reason": self.global_gpu.reason},
            "active_runs": active,
        }

    def active_writers(self) -> dict[str, Any]:
        """Report which runs still have a live writer, and whether that is knowable.

        Docker labels outlive this process, so a run started by an interrupted
        launch session can still be answered authoritatively. Apptainer runs are
        direct children with no daemon to interrogate, so only this session's
        records are observable there; ``determined`` says which case applies so
        the caller never mistakes an unanswerable question for a negative answer.
        """
        with self._lock:
            self._prune()
            tracked = {run_id for run_id, run in self._runs.items() if run.state in ACTIVE_RUN_STATES}
        if self.backend != "docker":
            return {"protocol_version": PROTOCOL_VERSION, "determined": False, "run_ids": sorted(tracked)}
        try:
            observed = active_writer_run_ids()
        except (OSError, RuntimeError, subprocess.SubprocessError):
            return {"protocol_version": PROTOCOL_VERSION, "determined": False, "run_ids": sorted(tracked)}
        return {"protocol_version": PROTOCOL_VERSION, "determined": True, "run_ids": sorted(tracked | observed)}

    def resolve_capability(self, image_value: Any) -> dict[str, Any]:
        spec = RuntimeImageSpec.from_dict(image_value) if isinstance(image_value, dict) else RuntimeImageSpec(str(image_value))
        key = json.dumps(spec.to_dict(), sort_keys=True)
        with self._lock:
            cached = self._capabilities.get(key)
        if cached is not None:
            return cached
        if not self.global_gpu.available:
            result = {
                "protocol_version": PROTOCOL_VERSION,
                "cpu": True,
                "cuda": False,
                "reason": self.global_gpu.reason,
            }
            with self._lock:
                self._capabilities[key] = result
            return result
        process_observer = self._auxiliary_process_observer()
        prepared = prepare_image(
            spec,
            backend=self.backend,
            image_dir=self.image_dir,
            process_observer=process_observer,
        )
        probe = RuntimeContainerRunRequest(
            image=spec,
            command=["python3", "-c", "import torch,sys; sys.exit(0 if torch.cuda.is_available() else 1)"],
            network_disabled=True,
            gpu_enabled=True,
            run_id="capability-probe-" + hashlib.sha256(key.encode()).hexdigest()[:16],
        )
        argv = (
            build_docker_argv(
                probe,
                data_root=self.data_root,
                platform=prepared.platform or "",
                launch_id=self.launch_id,
            )
            if self.backend == "docker"
            else build_container_argv(probe, data_root=self.data_root, prepared_image=prepared.reference)
        )
        try:
            completed = run_managed_command(
                argv,
                timeout=30,
                capture_output=True,
                process_observer=process_observer,
            )
            available = completed.returncode == 0
            reason = (
                "CUDA initialized inside the tool image"
                if available
                else (completed.stderr or completed.stdout).strip() or "CUDA did not initialize inside the tool image"
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            available = False
            reason = f"Tool image CUDA probe failed: {exc}"
        result = {
            "protocol_version": PROTOCOL_VERSION,
            "cpu": True,
            "cuda": available,
            "reason": reason,
        }
        with self._lock:
            self._capabilities[key] = result
        return result

    def register_linked_source(self, host_path: str) -> dict[str, Any]:
        result = self.linked_sources.register(host_path)
        return {"protocol_version": PROTOCOL_VERSION, **result}

    def linked_source_manifest(self, source_id: str) -> dict[str, Any]:
        return self.linked_sources.manifest(source_id)

    def revoke_linked_source(self, source_id: str) -> bool:
        return self.linked_sources.revoke(source_id)

    def read_linked_source(self, source_id: str, relative_path: str, *, offset: int = 0, length: int = MAX_SOURCE_READ_BYTES) -> tuple[bytes, int]:
        if offset < 0:
            raise ValueError("Linked source read offset must not be negative")
        if length <= 0 or length > MAX_SOURCE_READ_BYTES:
            raise ValueError(f"Linked source reads are limited to {MAX_SOURCE_READ_BYTES} bytes")
        path = self.linked_sources.resolve_path(source_id, relative_path, file_only=True)
        size = path.stat().st_size
        with path.open("rb") as handle:
            handle.seek(offset)
            return handle.read(length), size

    def _validated_request(self, payload: dict[str, Any]) -> tuple[RuntimeContainerRunRequest, PreparedRunPaths]:
        require_protocol(payload)
        run_id = str(payload.get("run_id") or "")
        if not run_id or len(run_id) > 128 or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-" for c in run_id):
            raise ValueError("Invalid run ID")
        container = payload.get("container")
        if not isinstance(container, dict):
            raise ValueError("container is required")
        image_value = container.get("image")
        spec = RuntimeImageSpec.from_dict(image_value) if isinstance(image_value, dict) else RuntimeImageSpec(str(image_value))
        command = container.get("command")
        if not isinstance(command, list) or not command or any("\x00" in str(part) for part in command):
            raise ValueError("Container command must be a non-empty argument array")
        isolated = bool(container.get("isolated", False))
        synthetic_fixture = bool(container.get("synthetic_fixture", False))
        workflow_test = bool(container.get("workflow_test", False))
        binds: list[BridgeBind] = []
        for value in container.get("binds", []):
            if not isinstance(value, dict) or value.get("mode") not in {"ro", "rw"}:
                raise ValueError("Invalid runtime bind")
            linked_source_id = value.get("linked_source_id")
            if linked_source_id is not None:
                if value.get("mode") != "ro":
                    raise ValueError("Linked source binds must be read-only")
                source_relative = validate_relative_path(
                    str(value.get("linked_relative") or "."), label="Linked bind source", allow_dot=True
                )
                source = self.linked_sources.resolve_path(str(linked_source_id), source_relative)
            else:
                source_relative = validate_relative_path(str(value.get("source_relative") or ""), label="Bind source", allow_dot=True)
                source = _resolve_relative(self.data_root, source_relative, label="Bind source", must_exist=True)
            if not source.is_dir() and not source.is_file():
                raise ValueError("Bind source must be a regular file or directory")
            binds.append(
                BridgeBind(
                    source_relative,
                    _container_path(str(value.get("container_path") or ""), label="Bind target"),
                    value["mode"],
                    source if linked_source_id is not None else None,
                )
            )
        scratch_paths = tuple(
            _container_path(str(value), label="Scratch path")
            for value in container.get("scratch_paths", [])
        )
        if len(set(scratch_paths)) != len(scratch_paths) or "/" in scratch_paths:
            raise ValueError("Scratch paths must be unique non-root container paths")
        if isolated and ((binds and not (synthetic_fixture or workflow_test)) or container.get("gpu_enabled")):
            raise ValueError("Isolated runs cannot use binds or GPUs")
        request = RuntimeContainerRunRequest(
            image=spec,
            command=[str(part) for part in command],
            binds=binds,
            scratch_paths=scratch_paths,
            env=validate_environment(dict(container.get("env") or {})),
            cwd=_container_path(container["cwd"], label="Container working directory") if container.get("cwd") else None,
            network_disabled=bool(container.get("network_disabled", True)),
            gpu_enabled=bool(container.get("gpu_enabled", False)),
            isolated=isolated,
            synthetic_fixture=synthetic_fixture,
            workflow_test=workflow_test,
            run_id=run_id,
            memory_mb=_bounded_limit(container.get("memory_mb"), int, 64, 4 * 1024 * 1024, "memory_mb"),
            cpus=_bounded_limit(container.get("cpus"), float, 0.1, 1024, "cpus"),
            pids_limit=_bounded_limit(container.get("pids_limit"), int, 16, 1_000_000, "pids_limit"),
        )
        from .execution import validate_synthetic_fixture
        validate_synthetic_fixture(request, self.data_root)
        if synthetic_fixture and any(payload.get(key) is not None for key in ("stdout_relative", "stderr_relative", "workdir_relative")):
            raise ValueError("Synthetic tests cannot select host log files or working directories")
        if workflow_test:
            if payload.get("workdir_relative") is not None:
                raise ValueError("Workflow tests cannot select host working directories")
            first_bind = request.binds[0]
            assert isinstance(first_bind, BridgeBind)
            test_root = Path(first_bind.source_relative).parent
            for key, filename in (("stdout_relative", "stdout.log"), ("stderr_relative", "stderr.log")):
                expected = test_root / "logs" / filename
                if payload.get(key) != expected.as_posix():
                    raise ValueError("Workflow-test logs must stay outside the mounted copied case")
                lexical = self.data_root / expected
                if lexical.resolve() != lexical:
                    raise ValueError("Workflow-test logs cannot use symlinks")
        timeout = float(payload["timeout_s"]) if payload.get("timeout_s") is not None else None
        if synthetic_fixture and (timeout is None or timeout > 30):
            raise ValueError("Synthetic tests require a timeout of at most 30 seconds")
        if workflow_test and (timeout is None or not 0 < timeout <= 86400):
            raise ValueError("Workflow tests require a bounded timeout (1 second to 24 hours)")
        if timeout is not None and (timeout <= 0 or timeout > 7 * 24 * 3600):
            raise ValueError("Runtime timeout is outside the allowed range")
        paths = PreparedRunPaths(
            cwd=(
                _resolve_relative(self.data_root, payload["workdir_relative"], label="Working directory", must_exist=True)
                if payload.get("workdir_relative")
                else self.data_root
            ),
            stdout=(
                _resolve_relative(self.data_root, payload["stdout_relative"], label="stdout log", must_exist=False)
                if payload.get("stdout_relative")
                else None
            ),
            stderr=(
                _resolve_relative(self.data_root, payload["stderr_relative"], label="stderr log", must_exist=False)
                if payload.get("stderr_relative")
                else None
            ),
            timeout=timeout,
            capture_output=bool(payload.get("capture_output", True)),
            log_lines=tuple(str(line) for line in payload.get("log_lines", [])),
        )
        return request, paths

    def start(self, payload: dict[str, Any]) -> tuple[RunRecord, bool]:
        request, paths = self._validated_request(payload)
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        request_hash = hashlib.sha256(canonical).hexdigest()
        assert request.run_id is not None
        with self._lock:
            self._prune()
            existing = self._runs.get(request.run_id)
            if existing is not None:
                if existing.request_hash != request_hash:
                    raise FileExistsError("Run ID already exists with a different request")
                return existing, False
            record = RunRecord(request.run_id, request_hash, self.backend)
            self._runs[request.run_id] = record
        threading.Thread(
            target=self._launch,
            args=(record, request, paths),
            name=f"bridge-prepare-{request.run_id}",
            daemon=True,
        ).start()
        return record, True

    def _launch(self, record: RunRecord, request: RuntimeContainerRunRequest, paths: PreparedRunPaths) -> None:
        """Prepare the image and launch asynchronously so POST remains responsive."""
        stdout_handle = stderr_handle = None
        try:
            def update_progress(payload: dict[str, Any]) -> None:
                with record.lock:
                    previous = record.progress or {}
                    previous_value = previous.get("progress")
                    next_value = payload.get("progress")
                    if (
                        previous.get("phase") == payload.get("phase")
                        and previous.get("total_bytes") == payload.get("total_bytes")
                        and isinstance(previous_value, (int, float))
                        and isinstance(next_value, (int, float))
                    ):
                        payload["progress"] = max(float(previous_value), float(next_value))
                    payload["updated_at"] = time.time()
                    record.progress = dict(payload)

            prepared = prepare_image(
                request.image,
                backend=self.backend,
                image_dir=self.image_dir,
                process_observer=lambda process: self._preparation_process_observer(record, process),
                is_cancelled=lambda: self._is_canceled(record),
                progress_observer=update_progress,
            )
            with record.lock:
                if record.cancel_requested:
                    record.state = RunState.canceled
                    record.finished_at = time.monotonic()
                    return
            argv = (
                build_docker_argv(
                    request,
                    data_root=self.data_root,
                    platform=prepared.platform or "",
                    launch_id=self.launch_id,
                )
                if self.backend == "docker"
                else build_container_argv(request, data_root=self.data_root, prepared_image=prepared.reference)
            )
            if self.backend == "docker":
                record.docker_name = f"neurocade-tool-{request.run_id}"[:95]
            stdout_target: Any = subprocess.PIPE if paths.capture_output and paths.stdout is None else subprocess.DEVNULL
            stderr_target: Any = subprocess.PIPE if paths.capture_output and paths.stderr is None else subprocess.DEVNULL
            if paths.stdout is not None:
                paths.stdout.parent.mkdir(parents=True, exist_ok=True)
                stdout_handle = paths.stdout.open("w", encoding="utf-8")
                if paths.log_lines:
                    stdout_handle.write("".join(line if line.endswith("\n") else line + "\n" for line in paths.log_lines))
                    stdout_handle.flush()
                stdout_target = stdout_handle
            if paths.stderr is not None:
                paths.stderr.parent.mkdir(parents=True, exist_ok=True)
                stderr_handle = paths.stderr.open("w", encoding="utf-8")
                stderr_target = stderr_handle
            if request.workflow_test:
                stdout_target = stderr_target = subprocess.PIPE
            process = subprocess.Popen(
                argv, cwd=paths.cwd, text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
                stdout=stdout_target, stderr=stderr_target, start_new_session=True,
            )
            if not self._register_running_process(record, process):
                self.cancel(record.run_id)
                process.communicate()
                with record.lock:
                    record.state = RunState.canceled
                    record.finished_at = time.monotonic()
                return
            stdout_capture = _CaptureBuffer(log=stdout_handle if request.workflow_test else None) if process.stdout is not None else None
            stderr_capture = _CaptureBuffer(log=stderr_handle if request.workflow_test else None) if process.stderr is not None else None
            capture_threads = []
            for stream, capture in ((process.stdout, stdout_capture), (process.stderr, stderr_capture)):
                if stream is not None and capture is not None:
                    thread = threading.Thread(target=_drain_stream, args=(stream, capture), daemon=True)
                    thread.start()
                    capture_threads.append(thread)
            threading.Thread(
                target=self._watch,
                args=(record, paths.timeout, stdout_handle, stderr_handle, stdout_capture, stderr_capture, capture_threads),
                name=f"bridge-run-{request.run_id}", daemon=True,
            ).start()
        except Exception as exc:  # noqa: BLE001 - expose backend failure through run state
            if stdout_handle is not None:
                stdout_handle.close()
            if stderr_handle is not None:
                stderr_handle.close()
            diagnostic = _bounded(str(exc))
            if paths.stderr is not None:
                try:
                    paths.stderr.parent.mkdir(parents=True, exist_ok=True)
                    with paths.stderr.open("a", encoding="utf-8") as error_log:
                        error_log.write(diagnostic.rstrip() + "\n")
                except OSError:
                    # The protocol response remains the authoritative fallback
                    # when the requested host log itself cannot be written.
                    pass
            with record.lock:
                record.returncode = 1
                record.stderr = diagnostic
                if record.cancellation_error or (record.process is not None and record.process.poll() is None):
                    record.state = RunState.running
                else:
                    record.state = RunState.canceled if record.cancel_requested else RunState.failed
                    record.finished_at = time.monotonic()

    @staticmethod
    def _confirm_container_stopped(record: RunRecord) -> None:
        if not record.docker_name:
            return
        removed = run_managed_command(["docker", "rm", "-f", record.docker_name], timeout=30, capture_output=True)
        if removed.returncode == 0:
            return
        # --rm can already have removed a completed container. A successful
        # daemon query is required to distinguish absence from disconnection.
        listing = run_managed_command(
            ["docker", "container", "ls", "--all", "--quiet", "--filter", f"name=^/{record.docker_name}$"],
            timeout=30, capture_output=True,
        )
        if listing.returncode != 0 or listing.stdout.strip():
            raise RuntimeError("Docker did not confirm that the output writer stopped")

    def _watch(
        self,
        record: RunRecord,
        timeout: float | None,
        stdout_handle: Any,
        stderr_handle: Any,
        stdout_capture: _CaptureBuffer | None,
        stderr_capture: _CaptureBuffer | None,
        capture_threads: list[threading.Thread],
    ) -> None:
        process = record.process
        assert process is not None
        terminal = RunState.completed
        try:
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                terminal = RunState.timed_out
                _terminate_process_group(process)
                process.wait()
            try:
                self._confirm_container_stopped(record)
            except Exception as exc:
                with record.lock:
                    record.cancellation_error = str(exc)
                    record.stderr = str(exc)
                return
            for thread in capture_threads:
                thread.join(timeout=5)
            with record.lock:
                record.cancellation_error = None
                if record.cancel_requested:
                    terminal = RunState.canceled
                elif terminal != RunState.timed_out and process.returncode != 0:
                    terminal = RunState.failed
                record.writer_stopped = True
                record.returncode = process.returncode
                record.stdout = stdout_capture.value() if stdout_capture is not None else ""
                record.stderr = stderr_capture.value() if stderr_capture is not None else ""
                record.state = terminal
                record.finished_at = time.monotonic()
                record.process = None
        finally:
            if stdout_handle is not None:
                stdout_handle.close()
            if stderr_handle is not None:
                stderr_handle.close()

    def get(self, run_id: str) -> RunRecord | None:
        with self._lock:
            self._prune()
            return self._runs.get(run_id)

    def cancel(self, run_id: str) -> RunRecord | None:
        record = self.get(run_id)
        if record is None:
            return None
        with record.lock:
            process = record.process
            was_active = record.state in ACTIVE_RUN_STATES
            if was_active:
                record.cancel_requested = True
                record.cancellation_error = "Stop confirmation pending"
        if not was_active:
            return record
        try:
            self._confirm_container_stopped(record)
            if process is not None:
                _terminate_process_group(process)
                if process.poll() is None:
                    raise RuntimeError("Runtime process did not confirm termination")
        except Exception as exc:
            with record.lock:
                record.cancellation_error = str(exc)
            raise
        with record.lock:
            record.cancellation_error = None
            # A preparation thread may still be launching. It observes the
            # request and publishes terminal state only after its cleanup.
            if process is not None and process.poll() is not None:
                record.state = RunState.canceled
                record.writer_stopped = True
                record.returncode = process.returncode
                record.finished_at = time.monotonic()
        return record

    def shutdown(self) -> None:
        with self._lock:
            ids = list(self._runs)
            auxiliary_processes = list(self._auxiliary_processes)
        for run_id in ids:
            self.cancel(run_id)
        for process in auxiliary_processes:
            _terminate_process_group(process)
