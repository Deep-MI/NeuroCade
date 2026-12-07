"""Verified image preparation primitives used only by the native bridge."""

from __future__ import annotations

import codecs
import errno
import hashlib
import json
import math
import os
import pty
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import cast
from urllib.parse import urlparse

import requests

from .docker_runtime import detected_docker_host_platform
from .execution import ProcessObserver, ProgressObserver, _terminate_process_group, run_managed_command
from .protocol import RuntimeImageSpec

_locks_guard = threading.Lock()
_locks: dict[str, threading.Lock] = {}
_ANSI_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))")
_ANSI_LINE_MOVEMENT = re.compile(r"\x1b\[[0-9;?]*[ABCDEFGHJKSTf]")
_DOCKER_LAYER_STATUS = re.compile(
    r"^(?:sha256:)?(?P<layer>[0-9a-f]{4,64}):\s+"
    r"(?P<status>Pulling fs layer|Waiting|Downloading|Verifying Checksum|Download complete|"
    r"Extracting|Pull complete|Already exists)(?P<detail>.*)$"
)
_DOCKER_BYTE_PROGRESS = re.compile(
    r"(?P<current>[0-9]+(?:\.[0-9]+)?)\s*(?P<current_unit>[kmgt]?i?b)\s*/\s*"
    r"(?P<total>[0-9]+(?:\.[0-9]+)?)\s*(?P<total_unit>[kmgt]?i?b)",
    re.IGNORECASE,
)
_BYTE_UNITS = {
    "b": 1,
    "kb": 1000,
    "mb": 1000**2,
    "gb": 1000**3,
    "tb": 1000**4,
    "kib": 1024,
    "mib": 1024**2,
    "gib": 1024**3,
    "tib": 1024**4,
}
_GIB = 1024**3
_DOWNLOAD_ATTEMPTS = 4
_DOWNLOAD_RETRY_DELAY_SECONDS = 2
_TRANSIENT_DOWNLOAD_STATUSES = {408, 425, 429, 500, 502, 503, 504}
_RATE_WINDOW_SECONDS = 10.0
_RATE_MINIMUM_SPAN_SECONDS = 1.0
_CONTENT_RANGE = re.compile(r"^bytes\s+(?P<start>[0-9]+)-[0-9]+/(?P<total>[0-9]+|\*)$", re.IGNORECASE)
_VERSION_SCOPED_NEURODESK_IMAGE = re.compile(
    r"^vnmd/[A-Za-z0-9][A-Za-z0-9._-]*_[A-Za-z0-9][A-Za-z0-9._-]*:latest$"
)


class PreparedImage(str):
    """A string-compatible prepared reference carrying Docker's resolved platform."""

    platform: str | None

    def __new__(cls, reference: str, platform: str | None = None) -> PreparedImage:
        value = super().__new__(cls, reference)
        value.platform = platform
        return value

    @property
    def reference(self) -> str:
        return str(self)


def _platform_name(value: object) -> str | None:
    if not isinstance(value, dict):
        return None
    os_name = str(value.get("os") or "").strip().lower()
    architecture = str(value.get("architecture") or "").strip().lower()
    variant = str(value.get("variant") or "").strip().lower()
    if not os_name or not architecture or os_name == "unknown" or architecture == "unknown":
        return None
    return "/".join(part for part in (os_name, architecture, variant) if part)


def _manifest_platforms(payload: object) -> set[str]:
    platforms: set[str] = set()
    if isinstance(payload, list):
        for value in payload:
            platforms.update(_manifest_platforms(value))
        return platforms
    if not isinstance(payload, dict):
        return platforms
    direct = _platform_name(payload.get("platform"))
    descriptor = payload.get("Descriptor")
    descriptor_platform = _platform_name(descriptor.get("platform")) if isinstance(descriptor, dict) else None
    for candidate in (direct, descriptor_platform):
        if candidate is not None:
            platforms.add(candidate)
    manifests = payload.get("manifests")
    if isinstance(manifests, list):
        for manifest in manifests:
            platforms.update(_manifest_platforms(manifest))
    return platforms


def _platform_manifest_reference(payload: object, reference: str, platform: str) -> str:
    """Resolve only a descriptor belonging to the inspected image and platform."""
    if isinstance(payload, list):
        candidates = payload
    elif isinstance(payload, dict):
        descriptor = payload.get("Descriptor", payload)
        if isinstance(descriptor, dict) and _platform_name(descriptor.get("platform")) == platform:
            digest = descriptor.get("digest")
            if isinstance(digest, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
                return reference.split("@", 1)[0] + "@" + digest
        candidates = payload.get("manifests", [])
    else:
        return reference
    if isinstance(candidates, list):
        for candidate in candidates:
            resolved = _platform_manifest_reference(candidate, reference, platform)
            if resolved != reference:
                return resolved
    return reference


def resolve_docker_image_platform(reference: str) -> tuple[str, set[str], str]:
    """Prefer the host-native image, with AMD64 as the portable emulation fallback."""
    host = detected_docker_host_platform()
    inspected = run_managed_command(
        ["docker", "manifest", "inspect", "--verbose", reference],
        capture_output=True,
        timeout=60,
    )
    if inspected.returncode != 0:
        detail = (inspected.stderr or inspected.stdout).strip()
        raise RuntimeError(
            f"Could not inspect Docker image platforms for {reference} on detected host {host}"
            + (f": {detail}" if detail else "")
        )
    try:
        payload = json.loads(inspected.stdout)
        supported = _manifest_platforms(payload)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"Docker returned invalid platform metadata for {reference} on detected host {host}"
        ) from exc
    # A variant-specific ARM manifest (for example linux/arm64/v8) satisfies
    # the corresponding native architecture request.
    native = next((value for value in sorted(supported) if value == host or value.startswith(host + "/")), None)
    if native is not None:
        return native, supported, _platform_manifest_reference(payload, reference, native)
    amd64 = next(
        (value for value in sorted(supported) if value == "linux/amd64" or value.startswith("linux/amd64/")),
        None,
    )
    if amd64 is not None:
        return amd64, supported, _platform_manifest_reference(payload, reference, amd64)
    rendered = ", ".join(sorted(supported)) or "none reported"
    raise RuntimeError(
        f"Docker image {reference} cannot run on detected host {host}: "
        f"neither a native image nor the linux/amd64 emulation fallback is available. "
        f"Supported image platforms: {rendered}"
    )


# Registry answers to "which platforms does this image offer", kept for the
# bridge's lifetime. Asking takes seconds per run; the answer rarely changes.
_platform_resolutions: dict[str, tuple[str, set[str], str]] = {}


def clear_platform_resolutions() -> None:
    """Forget remembered registry platform answers (tests, or a forced recheck)."""
    with _locks_guard:
        _platform_resolutions.clear()


def _remembered_platform_resolution(reference: str) -> tuple[str, set[str], str]:
    with _locks_guard:
        remembered = _platform_resolutions.get(reference)
    if remembered is not None:
        return remembered
    resolved = resolve_docker_image_platform(reference)
    with _locks_guard:
        _platform_resolutions[reference] = resolved
    return resolved


def _local_docker_platform(reference: str) -> str | None:
    """The platform of a locally stored image, or None when it is not stored."""
    present = run_managed_command(
        ["docker", "image", "inspect", "--format", "{{.Os}}/{{.Architecture}}{{if .Variant}}/{{.Variant}}{{end}}", reference],
        capture_output=True,
    )
    platform = present.stdout.strip() if present.returncode == 0 else ""
    return platform or None


def _is_native(platform: str, host_platform: str) -> bool:
    return platform == host_platform or platform.startswith(host_platform + "/")


def _storage_preflight() -> dict[str, object]:
    """Return host storage headroom without deleting any Docker data."""
    free = shutil.disk_usage(Path.home()).free
    warning_gib = max(1, int(os.environ.get("NEUROCADE_IMAGE_DISK_WARNING_GIB", "30")))
    minimum_gib = max(1, int(os.environ.get("NEUROCADE_IMAGE_DISK_MINIMUM_GIB", "5")))
    if free < minimum_gib * _GIB:
        raise RuntimeError(
            f"Only {free / _GIB:.1f} GiB of disk space is free; image preparation requires at least "
            f"{minimum_gib} GiB. Free Docker storage and retry."
        )
    warning = (
        f"Only {free / _GIB:.1f} GiB of disk space is free. Large images may fail while extracting."
        if free < warning_gib * _GIB
        else None
    )
    return {
        "disk_free_bytes": free,
        "disk_warning": warning,
        "reclaimable_storage": _docker_reclaimable_summary() if warning else {},
    }


def _docker_reclaimable_summary() -> dict[str, str]:
    """Read Docker's cleanup estimates without pruning any data."""
    try:
        result = run_managed_command(
            ["docker", "system", "df", "--format", "{{json .}}"],
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if result.returncode != 0:
        return {}
    summary: dict[str, str] = {}
    for line in result.stdout.splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        resource_type = str(row.get("Type") or "").strip()
        reclaimable = str(row.get("Reclaimable") or "").strip()
        if resource_type and reclaimable:
            summary[resource_type] = reclaimable
    return summary


def _byte_value(value: str, unit: str) -> int:
    return int(float(value) * _BYTE_UNITS[unit.lower()])


class _TransferRate:
    """Recent transfer speed and the time left at that speed.

    Speed is averaged over a sliding window so short bursts and pauses do not
    make the estimate jump. A byte count that goes backwards (a restarted
    transfer) starts a new measurement.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._samples: deque[tuple[float, int]] = deque()

    def update(self, current: int, total: int | None) -> dict[str, int]:
        now = self._clock()
        if self._samples and current < self._samples[-1][1]:
            self._samples.clear()
        self._samples.append((now, current))
        while len(self._samples) > 2 and now - self._samples[1][0] >= _RATE_WINDOW_SECONDS:
            self._samples.popleft()
        started_at, started_bytes = self._samples[0]
        elapsed = now - started_at
        if elapsed < _RATE_MINIMUM_SPAN_SECONDS or current <= started_bytes:
            return {}
        rate = (current - started_bytes) / elapsed
        estimate = {"bytes_per_second": int(rate)}
        if total and total > current:
            estimate["eta_seconds"] = math.ceil((total - current) / rate)
        return estimate


class _DockerPullProgress:
    """Translate Docker's TTY layer and byte statuses into structured progress."""

    def __init__(
        self,
        image: str,
        observer: ProgressObserver | None,
        *,
        metadata: dict[str, object] | None = None,
    ) -> None:
        self.image = image
        self.observer = observer
        self.metadata = metadata or {}
        self.layers: set[str] = set()
        self.downloaded: set[str] = set()
        self.extracted: set[str] = set()
        self.download_bytes: dict[str, tuple[int, int]] = {}
        self.extraction_bytes: dict[str, tuple[int, int]] = {}
        self.last_payload: dict[str, object] | None = None
        self.last_activity_publish_at = 0.0
        self.download_rate = _TransferRate()

    def publish(
        self,
        *,
        phase: str,
        progress: float | None = None,
        current_bytes: int | None = None,
        total_bytes: int | None = None,
        bytes_per_second: int | None = None,
        eta_seconds: int | None = None,
        cached: bool = False,
    ) -> None:
        if self.observer is None:
            return
        payload: dict[str, object] = {
            "kind": "image",
            "image": self.image,
            "phase": phase,
            "completed_layers": len(self.extracted if phase == "extracting" else self.downloaded),
            "total_layers": len(self.layers),
            "cached": cached,
            **self.metadata,
        }
        if progress is not None:
            payload["progress"] = max(0.0, min(1.0, progress))
        if current_bytes is not None:
            payload["current_bytes"] = current_bytes
        if total_bytes is not None:
            payload["total_bytes"] = total_bytes
        if bytes_per_second is not None:
            payload["bytes_per_second"] = bytes_per_second
        if eta_seconds is not None:
            payload["eta_seconds"] = eta_seconds
        self.last_payload = payload
        self.last_activity_publish_at = time.monotonic()
        self.observer(payload)

    def note_output(self) -> None:
        """Keep active pulls live even when Docker emits an unknown progress format."""
        if self.observer is None or time.monotonic() - self.last_activity_publish_at < 2.0:
            return
        payload = dict(self.last_payload or {
            "kind": "image",
            "image": self.image,
            "phase": "downloading",
            "completed_layers": len(self.downloaded),
            "total_layers": len(self.layers),
            "cached": False,
            **self.metadata,
        })
        # An initial zero is only a placeholder. Once Docker is producing output,
        # omit it unless byte progress has actually been parsed.
        if not self.download_bytes and payload.get("progress") == 0.0:
            payload.pop("progress", None)
        self.last_payload = payload
        self.last_activity_publish_at = time.monotonic()
        self.observer(payload)

    def feed(self, line: str) -> bool:
        cleaned = _ANSI_ESCAPE.sub("", line).strip()
        match = _DOCKER_LAYER_STATUS.match(cleaned)
        if match is None:
            return False
        layer = match.group("layer")
        status = match.group("status")
        self.layers.add(layer)
        byte_progress = _DOCKER_BYTE_PROGRESS.search(match.group("detail"))
        if byte_progress is not None:
            current = _byte_value(byte_progress.group("current"), byte_progress.group("current_unit"))
            total = _byte_value(byte_progress.group("total"), byte_progress.group("total_unit"))
            target = self.extraction_bytes if status == "Extracting" else self.download_bytes
            target[layer] = (min(current, total), total)
        if status in {"Download complete", "Pull complete", "Already exists"}:
            self.downloaded.add(layer)
        if status in {"Pull complete", "Already exists"}:
            self.extracted.add(layer)
        if status == "Extracting":
            current_bytes = sum(current for current, _total in self.extraction_bytes.values())
            total_bytes = sum(total for _current, total in self.extraction_bytes.values())
            self.publish(
                phase="extracting",
                progress=current_bytes / total_bytes if total_bytes else None,
                current_bytes=current_bytes or None,
                total_bytes=total_bytes or None,
            )
            return True
        if status == "Downloading" and self.download_bytes:
            current_bytes = sum(current for current, _total in self.download_bytes.values())
            total_bytes = sum(total for _current, total in self.download_bytes.values())
            # Docker reports a layer's size only once that layer starts, so the
            # total is final (and a time estimate meaningful) only when every
            # layer has either reported its size or finished.
            sizes_known = self.layers <= set(self.download_bytes) | self.downloaded
            rate = self.download_rate.update(current_bytes, total_bytes if sizes_known else None)
            self.publish(
                phase="downloading",
                progress=current_bytes / total_bytes if total_bytes else None,
                current_bytes=current_bytes,
                total_bytes=total_bytes or None,
                bytes_per_second=rate.get("bytes_per_second"),
                eta_seconds=rate.get("eta_seconds"),
            )
            return True
        if status == "Pull complete":
            self.publish(phase="preparing")
        return True


def _progress_frames(value: str) -> tuple[list[str], str]:
    # Docker redraws a multi-line TTY display with cursor movement instead of
    # consistently terminating every layer row. Treat those movements as frame
    # boundaries before stripping the remaining ANSI decoration in feed().
    normalized = _ANSI_LINE_MOVEMENT.sub("\n", value).replace("\r", "\n")
    parts = normalized.split("\n")
    return parts[:-1], parts[-1]


def _run_pty_command(
    command: list[str],
    *,
    on_frame: Callable[[str], object],
    on_output: Callable[[], None],
    process_observer: ProcessObserver | None,
) -> tuple[int, str]:
    """Run a pull command on a pseudo-terminal so it draws its progress display.

    Each redrawn display line is passed to ``on_frame``; ``on_output`` runs after
    every chunk of output. Returns the exit status and the full output.
    """
    master_fd, slave_fd = pty.openpty()
    process: subprocess.Popen[bytes] | None = None
    output: list[str] = []
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    pending = ""
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=slave_fd,
            stderr=slave_fd,
            start_new_session=True,
        )
        os.close(slave_fd)
        slave_fd = -1
        if process_observer is not None:
            process_observer(cast(subprocess.Popen[str], process))
        while True:
            try:
                chunk = os.read(master_fd, 8192)
            except OSError as exc:
                if exc.errno == errno.EIO:
                    break
                raise
            if not chunk:
                break
            text = decoder.decode(chunk)
            output.append(text)
            frames, pending = _progress_frames(pending + text)
            for frame in frames:
                on_frame(frame)
            on_output()
        pending += decoder.decode(b"", final=True)
        if pending:
            on_frame(pending)
        return process.wait(), "".join(output)
    except BaseException:
        if process is not None:
            _terminate_process_group(process)
        raise
    finally:
        os.close(master_fd)
        if slave_fd >= 0:
            os.close(slave_fd)
        if process_observer is not None:
            process_observer(None)


def _failure_detail(output: str) -> str:
    diagnostic = _ANSI_ESCAPE.sub("", output).replace("\r", "\n")
    lines = [line.strip() for line in diagnostic.splitlines() if line.strip()]
    return "\n".join(lines[-20:])


def _pull_docker_image(
    reference: str,
    *,
    platform: str | None,
    process_observer: ProcessObserver | None,
    progress_observer: ProgressObserver | None,
    metadata: dict[str, object] | None = None,
) -> None:
    tracker = _DockerPullProgress(reference, progress_observer, metadata=metadata)
    tracker.publish(phase="downloading")
    command = ["docker", "pull"]
    if platform is not None:
        command.extend(["--platform", platform])
    command.append(reference)
    returncode, output = _run_pty_command(
        command,
        on_frame=tracker.feed,
        on_output=tracker.note_output,
        process_observer=process_observer,
    )
    if returncode != 0:
        detail = _failure_detail(output)
        message = f"Docker image pull failed for {reference}"
        if detail:
            message += f":\n{detail}"
        raise RuntimeError(message)
    tracker.publish(phase="verifying")
    tracker.publish(phase="ready", progress=1.0)


_APPTAINER_BLOB = re.compile(r"^Copying (?:blob|config) (?:sha256:)?(?P<blob>[0-9a-f]{6,64})\b(?P<detail>.*)$")
_APPTAINER_CONVERTING = re.compile(r"Creating SIF file|Extracting OCI image|Inserting Apptainer configuration")


class _ApptainerPullProgress:
    """Structured progress for ``apptainer pull docker://...``.

    Apptainer prints a "Copying blob" line per layer, with byte counts while a
    terminal is attached, then converts the layers into a SIF file. Layer sizes
    appear only as each layer starts, so no total or time estimate is reported;
    received bytes, speed and the conversion phase are.
    """

    def __init__(self, observer: Callable[[dict[str, object]], None]) -> None:
        self.observer = observer
        self.blob_bytes: dict[str, int] = {}
        self.completed: set[str] = set()
        self.phase = "downloading"
        self.rate = _TransferRate()

    def feed(self, line: str) -> None:
        cleaned = _ANSI_ESCAPE.sub("", line).strip()
        if _APPTAINER_CONVERTING.search(cleaned):
            if self.phase != "converting":
                self.phase = "converting"
                self.observer({"phase": "converting"})
            return
        match = _APPTAINER_BLOB.match(cleaned)
        if match is None or self.phase != "downloading":
            return
        blob, detail = match.group("blob"), match.group("detail")
        byte_progress = _DOCKER_BYTE_PROGRESS.search(detail)
        if byte_progress is not None:
            current = _byte_value(byte_progress.group("current"), byte_progress.group("current_unit"))
            total = _byte_value(byte_progress.group("total"), byte_progress.group("total_unit"))
            self.blob_bytes[blob] = min(current, total)
        if re.search(r"\b(?:done|skipped)\b", detail):
            self.completed.add(blob)
        current_bytes = sum(self.blob_bytes.values())
        update: dict[str, object] = {"phase": "downloading", "completed_layers": len(self.completed)}
        if self.blob_bytes:
            estimate = self.rate.update(current_bytes, None)
            if current_bytes:
                update["current_bytes"] = current_bytes
                update.update(estimate)
        self.observer(update)


def _pull_apptainer_image(
    reference: str,
    destination: Path,
    *,
    process_observer: ProcessObserver | None,
    progress_observer: Callable[[dict[str, object]], None],
) -> None:
    tracker = _ApptainerPullProgress(progress_observer)
    progress_observer({"phase": "downloading"})
    returncode, output = _run_pty_command(
        ["apptainer", "pull", "--force", str(destination), f"docker://{reference}"],
        on_frame=tracker.feed,
        on_output=lambda: None,
        process_observer=process_observer,
    )
    if returncode != 0:
        detail = _failure_detail(output)
        message = f"Apptainer image pull failed for {reference}"
        if detail:
            message += f":\n{detail}"
        raise RuntimeError(message)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(4 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _image_lock(key: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(key, threading.Lock())


def sif_cache_path(spec: RuntimeImageSpec, image_dir: Path) -> Path:
    stem = spec.oci_reference.replace("/", "_").replace(":", "_")
    return image_dir / f"{stem}.sif"


def _resume_offset(response: requests.Response, offset: int) -> tuple[int, int | None] | None:
    """Return where a ranged response continues and the full size, if it does."""
    if response.status_code != 206:
        return None
    match = _CONTENT_RANGE.match(response.headers.get("Content-Range", "").strip())
    if match is None or int(match.group("start")) != offset:
        return None
    total = match.group("total")
    return offset, None if total == "*" else int(total)


def _download_file_once(
    url: str,
    partial: Path,
    *,
    is_cancelled: Callable[[], bool] | None,
    progress_observer: ProgressObserver | None,
    label: str,
    rate: _TransferRate,
) -> None:
    """Fetch ``url`` into ``partial``, continuing an existing partial file when possible."""
    offset = partial.stat().st_size if partial.is_file() else 0
    headers = {"Range": f"bytes={offset}-"} if offset else None
    with requests.get(url, stream=True, timeout=(15, 60), headers=headers) as response:
        if offset and response.status_code == 416:
            # Nothing left to fetch past the partial file. It is either complete
            # (the checksum decides) or not a prefix of this resource.
            return
        response.raise_for_status()
        resumed = _resume_offset(response, offset) if offset else None
        if resumed is not None:
            current, total = resumed
            mode = "ab"
        else:
            # The server ignored the range request and sent the whole file.
            current, mode = 0, "wb"
            total = int(response.headers.get("Content-Length") or 0) or None
        with partial.open(mode) as output:
            for chunk in response.iter_content(4 * 1024 * 1024):
                if is_cancelled is not None and is_cancelled():
                    raise InterruptedError(f"{label} was canceled")
                if chunk:
                    output.write(chunk)
                    current += len(chunk)
                    if progress_observer is not None:
                        progress_observer({
                            "kind": "image",
                            "phase": "downloading",
                            "progress": current / total if total else None,
                            "current_bytes": current,
                            "total_bytes": total,
                            **rate.update(current, total),
                        })


def _retryable_download_error(exc: requests.RequestException) -> bool:
    status = exc.response.status_code if exc.response is not None else None
    if status is not None:
        return status in _TRANSIENT_DOWNLOAD_STATUSES
    if isinstance(exc, requests.exceptions.SSLError):
        return False
    # A connection dropped mid-body surfaces as ChunkedEncodingError.
    return isinstance(exc, (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError))


def _partial_size(partial: Path) -> int:
    return partial.stat().st_size if partial.is_file() else 0


def download_verified_file(
    url: str,
    target: Path,
    *,
    expected_sha256: str | None = None,
    is_cancelled: Callable[[], bool] | None = None,
    progress_observer: ProgressObserver | None = None,
    label: str = "Download",
) -> Path:
    """Download an HTTPS resource atomically and optionally verify its SHA-256.

    Interrupted transfers continue from the bytes already received, using an
    HTTP range request. With an expected checksum the partial file is also kept
    when the download fails or is canceled, so a later call continues it; the
    checksum still decides whether the assembled file is accepted. Without a
    checksum nothing could vouch for an old partial file, so each call starts
    fresh. Only failures that make no progress count against the retry limit.
    """
    if target.is_file() and (expected_sha256 is None or sha256_file(target) == expected_sha256):
        return target
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError(f"{label} URL must use HTTPS")
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_suffix(target.suffix + ".partial")
    keep_partial = expected_sha256 is not None
    if not keep_partial:
        partial.unlink(missing_ok=True)
    rate = _TransferRate()
    failures = 0
    restarted = False
    succeeded = False
    try:
        while True:
            before = _partial_size(partial)
            try:
                _download_file_once(
                    url,
                    partial,
                    is_cancelled=is_cancelled,
                    progress_observer=progress_observer,
                    label=label,
                    rate=rate,
                )
            except requests.RequestException as exc:
                if not _retryable_download_error(exc):
                    raise
                failures = 0 if _partial_size(partial) > before else failures + 1
                if failures >= _DOWNLOAD_ATTEMPTS:
                    raise
                if is_cancelled is not None and is_cancelled():
                    raise InterruptedError(f"{label} was canceled") from exc
                if progress_observer is not None:
                    progress_observer({
                        "kind": "image",
                        "phase": "retrying",
                        "attempt": failures + 1,
                        "attempts": _DOWNLOAD_ATTEMPTS,
                        "current_bytes": _partial_size(partial),
                    })
                time.sleep(_DOWNLOAD_RETRY_DELAY_SECONDS * max(1, failures))
                continue
            if expected_sha256 is not None:
                actual = sha256_file(partial) if partial.is_file() else None
                if actual != expected_sha256:
                    partial.unlink(missing_ok=True)
                    # A partial file left by an earlier, different resource can
                    # only be detected here; fetch the whole file once more.
                    if before > 0 and not restarted:
                        restarted = True
                        continue
                    raise RuntimeError(f"{label} checksum mismatch: expected {expected_sha256}, got {actual}")
            elif not partial.is_file():
                raise RuntimeError(f"{label} returned no content")
            os.replace(partial, target)
            succeeded = True
            return target
    finally:
        if not succeeded and not keep_partial:
            partial.unlink(missing_ok=True)


def prepare_image(
    spec: RuntimeImageSpec,
    *,
    backend: str,
    image_dir: Path,
    process_observer: ProcessObserver | None = None,
    is_cancelled: Callable[[], bool] | None = None,
    progress_observer: ProgressObserver | None = None,
) -> PreparedImage:
    """Prepare a policy-validated runtime image, serializing concurrent cache misses."""
    if backend == "docker":
        host_platform = detected_docker_host_platform()
        tracker = _DockerPullProgress(spec.oci_reference, progress_observer, metadata={"host_platform": host_platform})
        tracker.publish(phase="waiting")
        with _image_lock(f"docker:{spec.docker_reference}"):
            local_platform = _local_docker_platform(spec.docker_reference)
            # A stored image built for this host is already the best choice, so
            # the registry is not asked at all.
            if local_platform is not None and _is_native(local_platform, host_platform):
                _DockerPullProgress(
                    spec.oci_reference, progress_observer, metadata={"host_platform": host_platform, "platform": local_platform}
                ).publish(phase="ready", progress=1.0, cached=True)
                return PreparedImage(spec.docker_reference, local_platform)
            if progress_observer is not None:
                progress_observer({
                    "kind": "image",
                    "image": spec.oci_reference,
                    "phase": "resolving_platform",
                    "host_platform": host_platform,
                })
            try:
                resolved_platform, supported_platforms, pull_reference = _remembered_platform_resolution(
                    spec.docker_reference
                )
            except RuntimeError:
                # The registry is unreachable or unclear, but a stored copy
                # that ran before (the amd64 fallback) still runs.
                if local_platform not in {"linux/amd64"}:
                    raise
                _DockerPullProgress(
                    spec.oci_reference, progress_observer, metadata={"host_platform": host_platform, "platform": local_platform}
                ).publish(phase="ready", progress=1.0, cached=True)
                return PreparedImage(spec.docker_reference, local_platform)
            metadata: dict[str, object] = {
                "host_platform": host_platform,
                "platform": resolved_platform,
                "supported_platforms": sorted(supported_platforms),
            }
            if local_platform != resolved_platform:
                preflight = {**_storage_preflight(), **metadata}
                # Docker can suppress all byte updates when pulling an index with
                # attestations. Fetch the selected manifest first, then register the
                # original tag/index using the now-cached layers for normal execution.
                for reference in dict.fromkeys((pull_reference, spec.docker_reference)):
                    _pull_docker_image(
                        reference,
                        platform=resolved_platform,
                        process_observer=process_observer,
                        progress_observer=progress_observer,
                        metadata={**preflight, "image": spec.oci_reference},
                    )
            else:
                _DockerPullProgress(spec.oci_reference, progress_observer, metadata=metadata).publish(
                    phase="ready", progress=1.0, cached=True
                )
        return PreparedImage(spec.docker_reference, resolved_platform)
    if backend != "apptainer":
        raise ValueError(f"Unsupported runtime backend: {backend}")

    def publish_apptainer(payload: dict[str, object]) -> None:
        if progress_observer is not None:
            progress_observer({"kind": "image", "image": spec.oci_reference, **payload})

    publish_apptainer({"phase": "waiting"})
    image_dir.mkdir(parents=True, exist_ok=True)
    target = sif_cache_path(spec, image_dir)
    with _image_lock(str(target)):
        accepted = {checksum for checksum in (spec.sif_sha256, spec.converted_sif_sha256) if checksum}
        if target.is_file() and (not accepted or sha256_file(target) in accepted):
            publish_apptainer({"phase": "ready", "progress": 1.0, "cached": True})
            return PreparedImage(str(target))
        target.unlink(missing_ok=True)
        if spec.sif_url:
            assert spec.sif_sha256 is not None
            download_verified_file(
                spec.sif_url,
                target,
                expected_sha256=spec.sif_sha256,
                is_cancelled=is_cancelled,
                progress_observer=publish_apptainer,
                label="SIF download",
            )
        else:
            partial = target.with_suffix(".sif.partial")
            partial.unlink(missing_ok=True)
            try:
                _pull_apptainer_image(
                    spec.apptainer_reference,
                    partial,
                    process_observer=process_observer,
                    progress_observer=publish_apptainer,
                )
                if spec.converted_sif_sha256:
                    actual = sha256_file(partial)
                    if actual != spec.converted_sif_sha256:
                        raise RuntimeError(
                            f"Converted SIF checksum mismatch: expected {spec.converted_sif_sha256}, got {actual}"
                        )
                os.replace(partial, target)
            finally:
                partial.unlink(missing_ok=True)
        publish_apptainer({"phase": "ready", "progress": 1.0, "cached": False})
    return PreparedImage(str(target))


def is_version_scoped_neurodesk_image(reference: str) -> bool:
    """Return whether a Neurodesk latest tag is scoped by a versioned repository."""
    return _VERSION_SCOPED_NEURODESK_IMAGE.fullmatch(reference) is not None


def load_named_image_manifest(path: Path) -> dict[str, RuntimeImageSpec]:
    """Load installer-managed images with explicit immutable or version-latest policies."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(f"Tool image manifest was not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"Tool image manifest is invalid JSON: {path}: {exc}") from exc
    rows = payload.get("images", payload) if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        raise ValueError("Tool image manifest must contain an images array")

    result: dict[str, RuntimeImageSpec] = {}
    references: set[str] = set()
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise ValueError(f"Tool image manifest entry {index} must be an object")
        image_id = row.get("id")
        if not isinstance(image_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", image_id):
            raise ValueError(f"Tool image manifest entry {index} has an invalid or missing id")
        if image_id in result:
            raise ValueError(f"Tool image manifest contains duplicate id: {image_id}")
        image = row.get("oci_reference") or row.get("image")
        if not isinstance(image, str):
            raise ValueError(f"Tool image manifest entry {image_id} has no image reference")
        update_policy = row.get("update_policy", "immutable")
        if update_policy not in {"immutable", "version_latest"}:
            raise ValueError(f"Tool image manifest entry {image_id} has an unsupported update policy")
        if update_policy == "version_latest":
            if not is_version_scoped_neurodesk_image(image):
                raise ValueError(
                    f"Tool image manifest entry {image_id} must use a version-scoped Neurodesk latest image"
                )
            if any(
                row.get(field)
                for field in (
                    "oci_digest",
                    "sif_url",
                    "direct_url",
                    "sif_sha256",
                    "direct_sha256",
                    "converted_sif_sha256",
                    "sha256",
                )
            ):
                raise ValueError(
                    f"Tool image manifest entry {image_id} cannot combine version_latest with immutable pins"
                )
        try:
            spec = RuntimeImageSpec(
                oci_reference=image,
                oci_digest=row.get("oci_digest"),
                sif_url=row.get("sif_url") or row.get("direct_url"),
                sif_sha256=row.get("sif_sha256") or row.get("direct_sha256"),
                converted_sif_sha256=row.get("converted_sif_sha256") or row.get("sha256"),
            )
        except ValueError as exc:
            raise ValueError(f"Invalid tool image manifest entry {image_id}: {exc}") from exc
        if update_policy == "immutable" and not spec.oci_digest:
            raise ValueError(f"Tool image manifest entry {image_id} is missing its immutable OCI image pin")
        if spec.oci_reference in references:
            raise ValueError(f"Tool image manifest contains duplicate image reference: {spec.oci_reference}")
        references.add(spec.oci_reference)
        result[image_id] = spec
    return result


def load_image_manifest(path: Path) -> list[RuntimeImageSpec]:
    """Load installer-managed image specs in their declared order."""
    return list(load_named_image_manifest(path).values())
