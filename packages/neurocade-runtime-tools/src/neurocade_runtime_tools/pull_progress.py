"""Container image pulls with structured progress for Docker and Apptainer.

Both tools draw their progress on a terminal, so pulls run on a
pseudo-terminal and the redrawn lines are parsed into byte counts, layers,
speed and phases.
"""

from __future__ import annotations

import codecs
import errno
import os
import pty
import re
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import cast

from .downloads import _TransferRate
from .execution import ProcessObserver, ProgressObserver, _terminate_process_group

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


def _byte_value(value: str, unit: str) -> int:
    return int(float(value) * _BYTE_UNITS[unit.lower()])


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


def _pull_failed(runtime: str, reference: str, output: str) -> RuntimeError:
    """The error for a failed pull, ending with the tool's last 20 output lines."""
    diagnostic = _ANSI_ESCAPE.sub("", output).replace("\r", "\n")
    lines = [line.strip() for line in diagnostic.splitlines() if line.strip()]
    detail = "\n".join(lines[-20:])
    return RuntimeError(f"{runtime} image pull failed for {reference}" + (f":\n{detail}" if detail else ""))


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
        raise _pull_failed("Docker", reference, output)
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
        raise _pull_failed("Apptainer", reference, output)

