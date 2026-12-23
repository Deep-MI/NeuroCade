"""Resumable verified downloads and transfer-rate estimates for runtime images."""

from __future__ import annotations

import errno
import hashlib
import io
import os
import ssl
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest
import requests
import urllib3
from neurocade_runtime_tools.bridge_cli import _CliImageProgress
from neurocade_runtime_tools.downloads import _TransferRate, download_verified_file
from neurocade_runtime_tools.pull_progress import _ApptainerPullProgress, _DockerPullProgress, _pull_apptainer_image

URL = "https://example.test/tool.sif"
PAYLOAD = bytes(range(256)) * 64  # 16 KiB
CHUNK = 4096


class _Dropped(Exception):
    """Marker for a body that should stop partway, like a dropped connection."""


class _FakeResponse:
    def __init__(self, status: int, body: bytes, headers: dict[str, str], *, drop_after: int | None) -> None:
        self.status_code = status
        self.headers = headers
        self._body = body
        self._drop_after = drop_after
        self.response = None

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            error = requests.HTTPError(f"{self.status_code}")
            error.response = self  # type: ignore[assignment]
            raise error

    def iter_content(self, _size: int) -> Iterator[bytes]:
        for index, start in enumerate(range(0, len(self._body), CHUNK)):
            if self._drop_after is not None and index >= self._drop_after:
                raise requests.exceptions.ChunkedEncodingError("connection dropped")
            yield self._body[start:start + CHUNK]


class _FakeServer:
    """Serve ``payload`` like an HTTP server, optionally honouring Range requests."""

    def __init__(self, payload: bytes = PAYLOAD, *, ranges: bool = True, drops: Sequence[int | None] = ()) -> None:
        self.payload = payload
        self.ranges = ranges
        self.drops = list(drops or [])
        self.range_headers: list[str | None] = []

    def get(self, url: str, *, headers: dict[str, str] | None = None, **_kwargs: Any) -> _FakeResponse:
        assert url == URL
        requested = (headers or {}).get("Range")
        self.range_headers.append(requested)
        drop_after = self.drops.pop(0) if self.drops else None
        size = len(self.payload)
        if requested and self.ranges:
            start = int(requested.removeprefix("bytes=").removesuffix("-"))
            if start >= size:
                return _FakeResponse(416, b"", {"Content-Range": f"bytes */{size}"}, drop_after=None)
            body = self.payload[start:]
            return _FakeResponse(
                206,
                body,
                {"Content-Length": str(len(body)), "Content-Range": f"bytes {start}-{size - 1}/{size}"},
                drop_after=drop_after,
            )
        return _FakeResponse(200, self.payload, {"Content-Length": str(size)}, drop_after=drop_after)


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    recorded: list[float] = []
    monkeypatch.setattr("neurocade_runtime_tools.downloads.time.sleep", recorded.append)
    return recorded


def _serve(monkeypatch: pytest.MonkeyPatch, server: _FakeServer) -> None:
    monkeypatch.setattr("neurocade_runtime_tools.downloads.requests.get", server.get)


def _checksum(payload: bytes = PAYLOAD) -> str:
    return hashlib.sha256(payload).hexdigest()


def test_dropped_connection_continues_from_received_bytes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sleeps: list[float]
) -> None:
    server = _FakeServer(drops=[2])
    _serve(monkeypatch, server)
    progress: list[dict[str, Any]] = []
    target = tmp_path / "tool.sif"

    download_verified_file(URL, target, expected_sha256=_checksum(), progress_observer=progress.append)

    assert target.read_bytes() == PAYLOAD
    assert server.range_headers == [None, f"bytes={2 * CHUNK}-"]
    assert not target.with_suffix(".sif.partial").exists()
    downloads = [update for update in progress if update["phase"] == "downloading"]
    # Progress counts the resumed bytes, so it never goes backwards.
    assert [update["current_bytes"] for update in downloads] == [CHUNK * n for n in (1, 2, 2 + 1, 2 + 2)]
    assert downloads[-1]["total_bytes"] == len(PAYLOAD)
    assert any(update["phase"] == "retrying" and update["current_bytes"] == 2 * CHUNK for update in progress)


def test_canceled_download_keeps_verified_partial_for_the_next_call(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sleeps: list[float]
) -> None:
    server = _FakeServer()
    _serve(monkeypatch, server)
    target = tmp_path / "tool.sif"
    partial = target.with_suffix(".sif.partial")
    received: list[int] = []

    def cancel_after_first_chunk() -> bool:
        received.append(partial.stat().st_size if partial.exists() else 0)
        return len(received) > 1

    with pytest.raises(InterruptedError):
        download_verified_file(URL, target, expected_sha256=_checksum(), is_cancelled=cancel_after_first_chunk)
    assert partial.read_bytes() == PAYLOAD[:CHUNK]

    download_verified_file(URL, target, expected_sha256=_checksum())

    assert target.read_bytes() == PAYLOAD
    assert server.range_headers == [None, f"bytes={CHUNK}-"]


def test_server_without_range_support_sends_the_whole_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sleeps: list[float]
) -> None:
    server = _FakeServer(ranges=False, drops=[1])
    _serve(monkeypatch, server)
    target = tmp_path / "tool.sif"

    download_verified_file(URL, target, expected_sha256=_checksum())

    assert target.read_bytes() == PAYLOAD
    assert server.range_headers == [None, f"bytes={CHUNK}-"]


def test_stale_partial_from_another_file_is_replaced_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sleeps: list[float]
) -> None:
    server = _FakeServer()
    _serve(monkeypatch, server)
    target = tmp_path / "tool.sif"
    target.with_suffix(".sif.partial").write_bytes(b"not the same file")

    download_verified_file(URL, target, expected_sha256=_checksum())

    assert target.read_bytes() == PAYLOAD
    assert server.range_headers == ["bytes=17-", None]


def test_complete_partial_is_accepted_when_the_server_has_nothing_left(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sleeps: list[float]
) -> None:
    server = _FakeServer()
    _serve(monkeypatch, server)
    target = tmp_path / "tool.sif"
    target.with_suffix(".sif.partial").write_bytes(PAYLOAD)

    download_verified_file(URL, target, expected_sha256=_checksum())

    assert target.read_bytes() == PAYLOAD
    assert server.range_headers == [f"bytes={len(PAYLOAD)}-"]


def test_checksum_mismatch_of_a_fresh_download_is_not_retried(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sleeps: list[float]
) -> None:
    server = _FakeServer()
    _serve(monkeypatch, server)
    target = tmp_path / "tool.sif"

    with pytest.raises(RuntimeError, match="checksum mismatch"):
        download_verified_file(URL, target, expected_sha256="0" * 64)

    assert server.range_headers == [None]
    assert not target.exists()
    assert not target.with_suffix(".sif.partial").exists()


def test_unverified_download_does_not_keep_or_reuse_partial_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sleeps: list[float]
) -> None:
    target = tmp_path / "tool.sif"
    partial = target.with_suffix(".sif.partial")
    partial.write_bytes(b"left over")
    server = _FakeServer(drops=[1, 0, 0, 0, 0])
    _serve(monkeypatch, server)

    with pytest.raises(requests.exceptions.ChunkedEncodingError):
        download_verified_file(URL, target)

    # The leftover was discarded, the first attempt then resumed its own bytes.
    assert server.range_headers[0] is None
    assert not partial.exists()


def test_attempts_that_make_progress_do_not_exhaust_retries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sleeps: list[float]
) -> None:
    chunks = len(PAYLOAD) // CHUNK
    server = _FakeServer(drops=[1] * (chunks - 1))
    _serve(monkeypatch, server)
    target = tmp_path / "tool.sif"

    download_verified_file(URL, target, expected_sha256=_checksum())

    assert target.read_bytes() == PAYLOAD
    assert len(server.range_headers) == chunks
    assert sleeps == [2] * (chunks - 1)


def test_repeated_failures_without_progress_stop_after_the_attempt_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sleeps: list[float]
) -> None:
    server = _FakeServer(drops=[0, 0, 0, 0, 0])
    _serve(monkeypatch, server)

    with pytest.raises(requests.exceptions.ChunkedEncodingError):
        download_verified_file(URL, tmp_path / "tool.sif", expected_sha256=_checksum())

    assert len(server.range_headers) == 4
    assert sleeps == [2, 4, 6]


def test_transfer_rate_averages_recent_speed_and_estimates_time_left() -> None:
    now = [0.0]
    rate = _TransferRate(clock=lambda: now[0])

    assert rate.update(0, 1000) == {}
    now[0] = 0.5
    assert rate.update(50, 1000) == {}, "needs at least a second of samples"
    now[0] = 2.0
    assert rate.update(200, 1000) == {"bytes_per_second": 100, "eta_seconds": 8}
    now[0] = 3.0
    assert rate.update(300, None) == {"bytes_per_second": 100}


def test_transfer_rate_uses_a_sliding_window_and_restarts_when_bytes_go_back() -> None:
    now = [0.0]
    rate = _TransferRate(clock=lambda: now[0])
    rate.update(0, None)
    for second in range(1, 21):
        now[0] = float(second)
        # Slow for 10 seconds, then fast; the estimate follows recent speed.
        estimate = rate.update(second * 10 if second <= 10 else 100 + (second - 10) * 100, None)
    assert estimate["bytes_per_second"] >= 90

    now[0] = 21.0
    assert rate.update(10, None) == {}


def test_docker_progress_estimates_time_left_only_once_every_layer_size_is_known() -> None:
    now = [0.0]
    updates: list[dict[str, Any]] = []
    tracker = _DockerPullProgress("example/tool:1.0", updates.append)
    tracker.download_rate = _TransferRate(clock=lambda: now[0])
    tracker.feed("aaaa: Pulling fs layer")
    tracker.feed("bbbb: Pulling fs layer")
    tracker.feed("aaaa: Downloading [>] 0MiB/10MiB")
    now[0] = 2.0
    tracker.feed("aaaa: Downloading [=>] 2MiB/10MiB")
    assert updates[-1]["bytes_per_second"] == 1024**2
    assert "eta_seconds" not in updates[-1]

    now[0] = 3.0
    tracker.feed("bbbb: Downloading [>] 1MiB/10MiB")
    assert updates[-1]["bytes_per_second"] == 1024**2
    assert updates[-1]["eta_seconds"] == 17


def test_cli_progress_shows_speed_time_left_and_retries() -> None:
    stream = io.StringIO()
    progress = _CliImageProgress(stream)
    progress({
        "image": "tool.sif",
        "phase": "downloading",
        "progress": 0.25,
        "current_bytes": 256 * 1024**2,
        "total_bytes": 1024**3,
        "bytes_per_second": 8 * 1024**2,
        "eta_seconds": 96,
    })
    progress({"image": "tool.sif", "phase": "retrying", "current_bytes": 256 * 1024**2, "attempt": 2, "attempts": 4})

    assert stream.getvalue().splitlines() == [
        "Downloading tool.sif (256.0 MiB / 1.0 GiB, 8.0 MiB/s, 25%, 2 min left)",
        "Retrying tool.sif (256.0 MiB, attempt 2 of 4)",
    ]


def test_apptainer_pull_progress_reports_layer_bytes_then_conversion() -> None:
    now = [0.0]
    updates: list[dict[str, object]] = []
    tracker = _ApptainerPullProgress(updates.append)
    tracker.rate = _TransferRate(clock=lambda: now[0])

    tracker.feed("INFO:    Converting OCI blobs to SIF format")
    assert updates == [], "Apptainer announces conversion before downloading"
    tracker.feed("Getting image source signatures")
    tracker.feed("\x1b[2KCopying blob 3f4ca61aafcd [====>-----] 0.0b / 30.0MiB")
    now[0] = 2.0
    tracker.feed("\x1b[2KCopying blob 3f4ca61aafcd [=========>] 20.0MiB / 30.0MiB | 10.0 MiB/s")
    tracker.feed("Copying blob sha256:9d19ee268e0d done")
    assert updates[-2] == {
        "phase": "downloading",
        "completed_layers": 0,
        "current_bytes": 20 * 1024**2,
        "bytes_per_second": 10 * 1024**2,
    }
    assert updates[-1]["completed_layers"] == 1

    tracker.feed("INFO:    Creating SIF file...")
    tracker.feed("INFO:    Creating SIF file...")
    assert [update["phase"] for update in updates].count("converting") == 1
    tracker.feed("Copying blob 3f4ca61aafcd done")
    assert updates[-1] == {"phase": "converting"}


def test_apptainer_pull_failure_keeps_the_diagnostic(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def fake_run(command: list[str], *, on_frame, **_kwargs):  # noqa: ANN001, ANN202
        on_frame("Copying blob 3f4ca61aafcd [=>] 1MiB / 30MiB")
        return 255, "FATAL:   While making image from oci registry: manifest unknown\r\n"

    monkeypatch.setattr("neurocade_runtime_tools.pull_progress._run_pty_command", fake_run)
    updates: list[dict[str, object]] = []

    with pytest.raises(RuntimeError, match="manifest unknown"):
        _pull_apptainer_image(
            "vnmd/fastsurfer_2.5.4@sha256:" + "a" * 64,
            tmp_path / "tool.sif.partial",
            process_observer=None,
            progress_observer=updates.append,
        )
    assert updates[0] == {"phase": "downloading"}
    assert updates[-1]["current_bytes"] == 1024**2


class _FailingWrites:
    """A partial file whose writes fail with ``code`` once ``allowed`` writes succeed."""

    def __init__(self, handle: Any, code: int, allowed: int) -> None:
        self._handle = handle
        self._code = code
        self._allowed = allowed

    def __enter__(self) -> _FailingWrites:
        return self

    def __exit__(self, *exc: object) -> None:
        self._handle.close()

    def write(self, data: bytes) -> int:
        if self._allowed <= 0:
            raise OSError(self._code, os.strerror(self._code))
        self._allowed -= 1
        return self._handle.write(data)


@pytest.mark.parametrize(
    ("code", "kept"),
    [(errno.ENOSPC, False), (errno.EDQUOT, False), (errno.EIO, True)],
)
def test_a_full_disk_removes_the_verified_partial(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sleeps: list[float], code: int, kept: bool
) -> None:
    """A kept multi-GB partial would leave the disk full; other write errors keep it."""
    _serve(monkeypatch, _FakeServer())
    target = tmp_path / "tool.sif"
    partial = target.with_suffix(".sif.partial")
    real_open = Path.open

    def open_partial(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        handle = real_open(self, mode, *args, **kwargs)
        return _FailingWrites(handle, code, allowed=1) if self == partial else handle

    monkeypatch.setattr(Path, "open", open_partial)

    with pytest.raises(OSError) as error:
        download_verified_file(URL, target, expected_sha256=_checksum())

    assert error.value.errno == code
    assert partial.exists() is kept
    assert not target.exists()


class _TlsFailingServer(_FakeServer):
    """Fail the first request with ``error``, then serve normally."""

    def __init__(self, error: Exception, *, mid_body: bool) -> None:
        super().__init__()
        self.error = error
        self.mid_body = mid_body

    def get(self, url: str, *, headers: dict[str, str] | None = None, **kwargs: Any) -> _FakeResponse:
        response = super().get(url, headers=headers, **kwargs)
        if len(self.range_headers) > 1:
            return response
        if not self.mid_body:
            raise self.error
        error = self.error
        body = response._body

        def iter_content(_size: int) -> Iterator[bytes]:
            yield body[:CHUNK]
            raise error

        response.iter_content = iter_content  # type: ignore[method-assign]
        return response


def test_a_tls_record_cut_off_mid_body_is_resumed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sleeps: list[float]
) -> None:
    """urllib3 reports a TLS EOF or bad record during the body as SSLError."""
    cut_off = requests.exceptions.SSLError(urllib3.exceptions.SSLError(ssl.SSLEOFError(8, "EOF occurred in violation of protocol")))
    server = _TlsFailingServer(cut_off, mid_body=True)
    _serve(monkeypatch, server)
    target = tmp_path / "tool.sif"

    download_verified_file(URL, target, expected_sha256=_checksum())

    assert target.read_bytes() == PAYLOAD
    assert server.range_headers == [None, f"bytes={CHUNK}-"]


def test_a_certificate_that_fails_verification_is_not_retried(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sleeps: list[float]
) -> None:
    verification = ssl.SSLCertVerificationError(1, "certificate verify failed: self-signed certificate")
    try:
        try:
            raise urllib3.exceptions.SSLError(verification) from verification
        except urllib3.exceptions.SSLError as reason:
            raise urllib3.exceptions.MaxRetryError(None, URL, reason) from reason  # type: ignore[arg-type]
    except urllib3.exceptions.MaxRetryError as wrapped:
        certificate_error = requests.exceptions.SSLError(wrapped)
    server = _TlsFailingServer(certificate_error, mid_body=False)
    _serve(monkeypatch, server)

    with pytest.raises(requests.exceptions.SSLError):
        download_verified_file(URL, tmp_path / "tool.sif", expected_sha256=_checksum())

    assert len(server.range_headers) == 1
    assert sleeps == []
