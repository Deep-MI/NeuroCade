"""Verified, resumable HTTPS downloads of tool images and other artifacts.

An interrupted transfer continues from the bytes already received with an
HTTP range request; a pinned SHA-256 decides whether the assembled file is
accepted. Progress reports carry the recent transfer speed and time left.
"""

from __future__ import annotations

import errno
import hashlib
import math
import os
import re
import ssl
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlparse

import requests

from .execution import ProgressObserver

_DOWNLOAD_ATTEMPTS = 4


_DOWNLOAD_RETRY_DELAY_SECONDS = 2


_TRANSIENT_DOWNLOAD_STATUSES = {408, 425, 429, 500, 502, 503, 504}


_RATE_WINDOW_SECONDS = 10.0


_RATE_MINIMUM_SPAN_SECONDS = 1.0


# A partial file kept after these errors would keep the disk full.
_DISK_FULL_ERRNOS = frozenset(code for code in (errno.ENOSPC, getattr(errno, "EDQUOT", None)) if code is not None)


_CONTENT_RANGE = re.compile(r"^bytes\s+(?P<start>[0-9]+)-[0-9]+/(?P<total>[0-9]+|\*)$", re.IGNORECASE)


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


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(4 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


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
    offset = _partial_size(partial)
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


def _certificate_error_in_chain(exc: BaseException) -> bool:
    """Return whether ``exc`` was caused by a TLS certificate verification failure.

    requests and urllib3 wrap the original error in their own exceptions,
    keeping it as an argument, a ``reason`` or the exception's cause.
    """
    pending: list[object] = [exc]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if not isinstance(current, BaseException) or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, ssl.SSLCertVerificationError):
            return True
        pending.extend((current.__cause__, current.__context__, getattr(current, "reason", None), *current.args))
    return False


def _retryable_download_error(exc: requests.RequestException) -> bool:
    status = exc.response.status_code if exc.response is not None else None
    if status is not None:
        return status in _TRANSIENT_DOWNLOAD_STATUSES
    if isinstance(exc, requests.exceptions.SSLError):
        # A TLS record cut off mid-body also surfaces as SSLError and is worth
        # resuming; a certificate that fails verification never gets better.
        return not _certificate_error_in_chain(exc)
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
    when the download fails or is canceled, so a later call continues it,
    except when the disk or quota is full; the checksum still decides whether
    the assembled file is accepted. Without a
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
            except OSError as exc:
                if exc.errno in _DISK_FULL_ERRNOS:
                    partial.unlink(missing_ok=True)
                raise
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

