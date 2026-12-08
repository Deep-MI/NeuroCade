"""Resolve case workflow log paths."""

from __future__ import annotations

import os
import re
import stat
from contextlib import suppress
from pathlib import Path
from typing import BinaryIO

# Tool output is terminal output: it carries colour codes, cursor movement, and
# backspaces that a terminal consumes but a browser renders as stray glyphs.
_ANSI_CSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_ANSI_OSC = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_ANSI_SHORT = re.compile(r"\x1b[@-_]")
_RESIDUAL_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def run_log_paths(case_dir: Path, run_id: str) -> tuple[Path, Path]:
    """Return the isolated stdout and stderr paths for one workflow run."""
    normalized = str(run_id).strip()
    if not normalized or Path(normalized).name != normalized or normalized in {".", ".."}:
        raise ValueError("run_id must be a single safe path component")
    run_dir = case_dir / "scripts" / "runs" / normalized
    return run_dir / "stdout.log", run_dir / "stderr.log"


class UnsafeRunLogPathError(ValueError):
    """The run log folder was replaced by a link or points outside its case."""


def _refuse_links(paths: tuple[Path, ...]) -> None:
    for candidate in paths:
        if candidate.is_symlink():
            raise UnsafeRunLogPathError(f"Run log path is a symbolic link: {candidate}")


def initialize_run_logs(case_dir: Path, run_id: str) -> tuple[Path, Path]:
    """Create empty isolated logs so a queued run never exposes older output.

    Commands run inside the case can plant links at ``scripts``,
    ``scripts/runs`` or the run folder; following them would make this and
    later runs write their logs into another case. Such paths are refused with
    :class:`UnsafeRunLogPathError`.
    """
    stdout_path, stderr_path = run_log_paths(case_dir, run_id)
    run_dir = stdout_path.parent
    guarded = (case_dir / "scripts", run_dir.parent, run_dir, stdout_path, stderr_path)
    _refuse_links(guarded)
    run_dir.mkdir(parents=True, exist_ok=True)
    _refuse_links(guarded)
    if not run_dir.resolve(strict=True).is_relative_to(case_dir.resolve(strict=True)):
        raise UnsafeRunLogPathError("Run log folder escapes its case")
    stdout_path.touch()
    stderr_path.touch()
    return stdout_path, stderr_path


def _refresh_run_dir(run_dir: Path) -> None:
    """Make a log appended by another process readable to its current end.

    The bridge appends run logs on the host. With Docker Desktop on macOS the
    application container reads them through a shared-folder mount that can
    keep serving a file's earlier size: reads stop at that size, so a running
    workflow's output appears frozen, sometimes for hours. Listing the file's
    directory makes the mount look the file up again. On native Linux mounts
    this is only a cheap directory read.
    """
    with suppress(OSError):
        os.listdir(run_dir)


def _relative_parts(path: Path, root: Path) -> tuple[str, ...] | None:
    """Return ``path``'s components below ``root`` without following links."""
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        return None
    return parts if parts and ".." not in parts else None


def open_contained_log(path: Path, root: Path) -> BinaryIO | None:
    """Open a run log for reading only if it really lies inside ``root``.

    Run folders sit inside the case, which workflow and terminal commands can
    write to. A command could replace its log, or any folder on the way to it,
    with a symbolic link to a file the application can read (its environment,
    another case); the log view would then show that file. The path is opened
    one component at a time from ``root``, refusing a link at every step, so a
    link swapped in at any moment is never followed. Returns ``None`` when the
    log is missing, is not a regular file, or the path is refused.
    """
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    directory = getattr(os, "O_DIRECTORY", 0)
    try:
        base = root.resolve(strict=True)
    except OSError:
        return None
    parts = _relative_parts(path, root)
    if parts is None:
        return None
    try:
        current = os.open(base, os.O_RDONLY | directory)
    except OSError:
        return None
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | directory | nofollow, dir_fd=current)
            os.close(current)
            current = child
        # Non-blocking so a planted FIFO cannot hang the request on open.
        descriptor = os.open(parts[-1], os.O_RDONLY | nofollow | os.O_NONBLOCK, dir_fd=current)
    except OSError:
        os.close(current)
        return None
    os.close(current)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            os.close(descriptor)
            return None
        os.set_blocking(descriptor, True)
        return os.fdopen(descriptor, "rb")
    except OSError:
        os.close(descriptor)
        return None


def _read_log_lines(path: Path, root: Path) -> list[str]:
    """Read a UTF-8 log file without allowing malformed output to fail a request."""
    handle = open_contained_log(path, root)
    if handle is None:
        return []
    try:
        with handle:
            raw = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    return [line + "\n" for line in raw.split("\n") if line]


def _apply_backspaces(value: str) -> str:
    """Resolve backspaces the way a terminal would, by erasing what precedes."""
    if "\b" not in value:
        return value
    rendered: list[str] = []
    for character in value:
        if character == "\b":
            if rendered and rendered[-1] != "\n":
                rendered.pop()
            continue
        rendered.append(character)
    return "".join(rendered)


def _sanitize(value: str) -> str:
    """Render one log line as printable text without terminal control codes."""
    value = _ANSI_OSC.sub("", value)
    value = _ANSI_CSI.sub("", value)
    value = _ANSI_SHORT.sub("", value)
    value = _apply_backspaces(value)
    return _RESIDUAL_CONTROL.sub("", value)


# PyTorch prints this for every batch on CPUs without NNPACK support (all
# Apple Silicon and many servers) and then falls back to its normal kernels.
# It is harmless, and FastSurfer's CPU runs would otherwise be mostly this line.
# tqdm writes its progress bar without a newline, so the warning can share a
# line with progress that must stay visible.
_NNPACK_WARNING = re.compile(r"\[W\d{4} [\d:.]+ NNPACK\.cpp:\d+\] Could not initialize NNPACK! Reason: [^\r\n]*")


def _drop_nnpack_warnings(line: str) -> str:
    if "NNPACK" not in line:
        return line
    cleaned = _NNPACK_WARNING.sub("", line)
    return cleaned if cleaned.endswith("\n") else cleaned + "\n"


def render_run_logs(case_dir: Path, run_id: str, *, max_lines: int = 1000) -> str:
    """Render one run's stdout and stderr for terminal display."""
    stdout_path, stderr_path = run_log_paths(case_dir, run_id)
    _refresh_run_dir(stdout_path.parent)
    combined = _read_log_lines(stdout_path, case_dir)
    stderr_lines = _read_log_lines(stderr_path, case_dir)
    if stderr_lines:
        combined.extend(["--- STDERR ---\n", *stderr_lines])

    processed: list[str] = []
    for line in combined:
        if "WARNING: Found" in line and "files in subject directory" in line:
            continue
        if "Potentially Overwriting:" in line:
            continue
        line = _drop_nnpack_warnings(line)
        if not line.strip():
            continue
        if "\r" not in line:
            processed.append(_sanitize(line))
            continue
        for segment in reversed(line.split("\r")):
            stripped = _sanitize(segment).strip()
            if stripped:
                processed.append(stripped + "\n")
                break
    return "".join(processed[-max_lines:])


def read_run_log_page(root: Path, run_id: str, *, stream: str = "stdout", offset: int = 0, max_bytes: int = 20000) -> dict:
    """Read one bounded byte page from a fixed run stream within its authorized root."""
    if stream not in {"stdout", "stderr"} or offset < 0 or not 1 <= max_bytes <= 20000:
        raise ValueError("Invalid log pagination")
    paths = run_log_paths(root, run_id)
    path = paths[0 if stream == "stdout" else 1]
    _refresh_run_dir(path.parent)
    handle = open_contained_log(path, root)
    if handle is None:
        return {
            "stream": stream,
            "text": "",
            "offset": offset,
            "next_offset": offset,
            "size_bytes": 0,
            "available": False,
            "has_more": False,
        }
    with handle:
        handle.seek(offset)
        data = handle.read(max_bytes)
        size = handle.seek(0, 2)
    return {
        "stream": stream,
        "text": data.decode("utf-8", errors="replace"),
        "offset": offset,
        "next_offset": offset + len(data),
        "size_bytes": size,
        "available": True,
        "has_more": offset + len(data) < size,
    }
