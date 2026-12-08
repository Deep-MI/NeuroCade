"""Contracts for rendering tool output into the in-app terminal.

Workflow logs are terminal transcripts. The browser shows them as text, so
anything a terminal would have consumed rather than drawn has to be resolved
here or it reaches the reader as unexplained noise.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from backend_common import run_logs
from backend_common.run_logs import initialize_run_logs, read_run_log_page, render_run_logs

RUN_ID = "0f1c9d3a-0000-4000-8000-00000000abcd"


def _write_run(case_dir: Path, *, stdout: str = "", stderr: str = "") -> None:
    stdout_path, stderr_path = initialize_run_logs(case_dir, RUN_ID)
    stdout_path.write_bytes(stdout.encode("utf-8"))
    stderr_path.write_bytes(stderr.encode("utf-8"))


def test_colour_codes_do_not_reach_the_reader(tmp_path: Path) -> None:
    _write_run(tmp_path, stdout="\x1b[1;32mSegmentation complete\x1b[0m\n")

    rendered = render_run_logs(tmp_path, RUN_ID)

    assert rendered == "Segmentation complete\n"


def test_backspaces_erase_the_text_they_overwrite(tmp_path: Path) -> None:
    """Keras-style progress redraws with backspaces, not carriage returns."""
    _write_run(tmp_path, stdout="predicting 1/1 - ETA: 0s" + "\b" * 9 + "- 967s/step\n")

    rendered = render_run_logs(tmp_path, RUN_ID)

    assert rendered == "predicting 1/1 - 967s/step\n"
    assert "\b" not in rendered


def test_cursor_and_screen_control_sequences_are_removed(tmp_path: Path) -> None:
    _write_run(tmp_path, stdout="\x1b[?25l\x1b[2Kdownloading\x1b[?25h\n")

    rendered = render_run_logs(tmp_path, RUN_ID)

    assert rendered == "downloading\n"


def test_window_title_sequences_are_removed(tmp_path: Path) -> None:
    _write_run(tmp_path, stdout="\x1b]0;recon-surf\x07running stage 3\n")

    rendered = render_run_logs(tmp_path, RUN_ID)

    assert rendered == "running stage 3\n"


def test_no_control_characters_survive_rendering(tmp_path: Path) -> None:
    """Binary noise in a log must not become stray glyphs in the browser."""
    _write_run(tmp_path, stdout="start\x00\x07\x1f end\n", stderr="\x1b[31mboom\x1b[0m\n")

    rendered = render_run_logs(tmp_path, RUN_ID)

    assert not [character for character in rendered if ord(character) < 32 and character not in "\n\t"]
    assert "start end" in rendered
    assert "boom" in rendered


def test_progress_bar_still_collapses_to_its_final_state(tmp_path: Path) -> None:
    """Carriage-return redraws keep collapsing; sanitizing must not undo that."""
    bar = "\r  0%|\x1b[32m    \x1b[0m| 0/320\r 53%|\x1b[32m██  \x1b[0m| 170/320\n"
    _write_run(tmp_path, stdout=bar)

    rendered = render_run_logs(tmp_path, RUN_ID)

    assert rendered == "53%|██  | 170/320\n"


def test_plain_output_is_unchanged(tmp_path: Path) -> None:
    _write_run(tmp_path, stdout="line one\nline two\n", stderr="a warning\n")

    rendered = render_run_logs(tmp_path, RUN_ID)

    assert rendered == "line one\nline two\n--- STDERR ---\na warning\n"


def test_case_logs_identify_the_run_that_produced_the_transcript(monkeypatch, tmp_path):
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from typing import Any, cast

    from api_service.cases import queries

    from backend_common.db import RoleEnum, Run, RunStatus
    from backend_common.run_logs import initialize_run_logs

    run = Run(id="recorded-run", run_type="fastsurfer", status=RunStatus.completed,
              created_at=datetime(2026, 9, 22, tzinfo=UTC))
    stdout, _stderr = initialize_run_logs(tmp_path, run.id)
    stdout.write_text("finished\n")
    monkeypatch.setattr(queries, "get_case_for_user", lambda *_args: (SimpleNamespace(id="case"), None, RoleEnum.owner, tmp_path))
    monkeypatch.setattr(queries, "latest_case_run", lambda *_args: run)
    context = cast(Any, SimpleNamespace(user=SimpleNamespace(id="user")))
    response = queries.get_case_logs_for_user(cast(Any, None), context, case_id="case")
    assert response["logs"] == "finished\n"
    assert response["run"] == {"id": run.id, "tool_id": "fastsurfer", "status": "completed",
                               "created_at": "2026-09-22T00:00:00+00:00"}
    monkeypatch.setattr(queries, "latest_case_run", lambda *_args: None)
    assert queries.get_case_logs_for_user(cast(Any, None), context, case_id="case") == {"logs": "", "run": None}


def test_logs_are_read_after_listing_their_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A shared-folder mount can serve a stale file size until the folder is listed."""
    _write_run(tmp_path, stdout="segmentation 90/320\n")
    run_dir = tmp_path / "scripts" / "runs" / RUN_ID
    events: list[str] = []
    real_listdir = run_logs.os.listdir

    def listdir(path):  # noqa: ANN001, ANN202
        events.append(f"list {Path(path).name}")
        return real_listdir(path)

    monkeypatch.setattr(run_logs.os, "listdir", listdir)
    real_open = run_logs.open_contained_log

    def open_log(path, root):  # noqa: ANN001, ANN202
        events.append(f"read {Path(path).name}")
        return real_open(path, root)

    monkeypatch.setattr(run_logs, "open_contained_log", open_log)

    assert "90/320" in render_run_logs(tmp_path, RUN_ID)
    assert events[:2] == [f"list {run_dir.name}", "read stdout.log"]

    events.clear()
    assert read_run_log_page(tmp_path, RUN_ID)["text"] == "segmentation 90/320\n"
    assert events == [f"list {run_dir.name}", "read stdout.log"]


def test_an_unreadable_run_folder_does_not_fail_the_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_run(tmp_path, stdout="done\n")

    def refuse(_path):  # noqa: ANN001, ANN202
        raise PermissionError("listing not allowed")

    monkeypatch.setattr(run_logs.os, "listdir", refuse)
    assert render_run_logs(tmp_path, RUN_ID) == "done\n"


def test_nnpack_warnings_are_dropped_but_progress_stays(tmp_path: Path) -> None:
    warning = "[W1207 14:06:02.267581697 NNPACK.cpp:57] Could not initialize NNPACK! Reason: Unsupported hardware."
    _write_run(
        tmp_path,
        stderr=(
            f"{warning}\n"
            f"\r 39%|###       | 125/320 [18:10<28:29,  8.77s/batch]{warning}\n"
            f"{warning}\n"
            "Axial inference finished\n"
        ),
    )

    rendered = render_run_logs(tmp_path, RUN_ID)

    assert "NNPACK" not in rendered
    assert rendered.splitlines() == [
        "--- STDERR ---",
        "39%|###       | 125/320 [18:10<28:29,  8.77s/batch]",
        "Axial inference finished",
    ]


def test_a_log_replaced_by_a_link_outside_the_case_is_not_read(tmp_path: Path) -> None:
    """A command could swap its log for a link to any file the app can read."""
    case_dir = tmp_path / "case"
    secret = tmp_path / "environ"
    secret.write_text("CLERK_SECRET_KEY=hunter2\n", encoding="utf-8")
    stdout_path, stderr_path = initialize_run_logs(case_dir, RUN_ID)
    stdout_path.unlink()
    stdout_path.symlink_to(secret)
    stderr_path.write_text("visible error\n", encoding="utf-8")

    rendered = render_run_logs(case_dir, RUN_ID)

    assert "hunter2" not in rendered
    assert "visible error" in rendered
    page = read_run_log_page(case_dir, RUN_ID, stream="stdout")
    assert page["available"] is False and page["text"] == ""


def test_a_run_folder_replaced_by_a_link_to_another_case_is_not_read(tmp_path: Path) -> None:
    other_case = tmp_path / "other-case"
    other_stdout, _ = initialize_run_logs(other_case, RUN_ID)
    other_stdout.write_text("someone else's output\n", encoding="utf-8")
    case_dir = tmp_path / "case"
    run_dir = case_dir / "scripts" / "runs" / RUN_ID
    run_dir.parent.mkdir(parents=True)
    run_dir.symlink_to(other_stdout.parent, target_is_directory=True)

    assert render_run_logs(case_dir, RUN_ID) == ""


def test_links_are_refused_even_inside_the_case(tmp_path: Path) -> None:
    """The bridge writes logs as regular files; any link is someone else's doing."""
    case_dir = tmp_path / "case"
    stdout_path, _ = initialize_run_logs(case_dir, RUN_ID)
    kept = case_dir / "kept.log"
    kept.write_text("inside the case\n", encoding="utf-8")
    stdout_path.unlink()
    stdout_path.symlink_to(kept)

    assert render_run_logs(case_dir, RUN_ID) == ""


@pytest.mark.parametrize("swapped", ["scripts", "scripts/runs", f"scripts/runs/{RUN_ID}"])
def test_a_linked_folder_on_the_way_to_the_log_is_never_followed(tmp_path: Path, swapped: str) -> None:
    """Each folder is opened without following links, so a swap at any level is refused."""
    other_case = tmp_path / "other-case"
    other_stdout, _ = initialize_run_logs(other_case, RUN_ID)
    other_stdout.write_text("someone else's output\n", encoding="utf-8")
    case_dir = tmp_path / "case"
    initialize_run_logs(case_dir, RUN_ID)
    link = case_dir / swapped
    target = other_case / swapped
    shutil.rmtree(case_dir / "scripts")
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target, target_is_directory=True)
    assert run_logs.open_contained_log(case_dir / "scripts" / "runs" / RUN_ID / "stdout.log", case_dir) is None
    assert read_run_log_page(case_dir, RUN_ID)["available"] is False
    assert render_run_logs(case_dir, RUN_ID) == ""


def test_a_run_folder_swapped_for_a_link_during_the_open_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The swap can land between any check and the open; the open itself must refuse it."""
    other_case = tmp_path / "other-case"
    other_stdout, _ = initialize_run_logs(other_case, RUN_ID)
    other_stdout.write_text("someone else's output\n", encoding="utf-8")
    case_dir = tmp_path / "case"
    stdout_path, _ = initialize_run_logs(case_dir, RUN_ID)
    stdout_path.write_text("own output\n", encoding="utf-8")
    run_dir = stdout_path.parent
    real_open = os.open
    swapped: list[bool] = []

    def open_after_swap(path, flags, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        if not swapped:
            swapped.append(True)
            shutil.rmtree(run_dir)
            run_dir.symlink_to(other_stdout.parent, target_is_directory=True)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(run_logs.os, "open", open_after_swap)

    assert run_logs.open_contained_log(stdout_path, case_dir) is None
    assert swapped


def test_a_fifo_in_place_of_the_log_does_not_block(tmp_path: Path) -> None:
    case_dir = tmp_path / "case"
    stdout_path, _ = initialize_run_logs(case_dir, RUN_ID)
    stdout_path.unlink()
    os.mkfifo(stdout_path)

    assert read_run_log_page(case_dir, RUN_ID)["available"] is False


def test_logs_are_read_through_an_unresolved_case_path(tmp_path: Path) -> None:
    real = tmp_path / "real-case"
    _write_run(real, stdout="hello\n")
    alias = tmp_path / "alias"
    alias.symlink_to(real, target_is_directory=True)

    assert render_run_logs(alias, RUN_ID) == "hello\n"
    assert read_run_log_page(real.resolve(), RUN_ID)["text"] == "hello\n"


@pytest.mark.parametrize("planted", ["scripts", "scripts/runs", f"scripts/runs/{RUN_ID}"])
def test_initializing_logs_refuses_a_planted_link(tmp_path: Path, planted: str) -> None:
    """A later run must not write its logs through a link into another case."""
    other = tmp_path / "other-case" / planted
    other.mkdir(parents=True)
    case_dir = tmp_path / "case"
    link = case_dir / planted
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(other, target_is_directory=True)

    with pytest.raises(run_logs.UnsafeRunLogPathError):
        initialize_run_logs(case_dir, RUN_ID)
    assert not any(path.is_file() for path in (tmp_path / "other-case").rglob("*"))


def test_initializing_logs_refuses_a_planted_log_link(tmp_path: Path) -> None:
    case_dir = tmp_path / "case"
    stdout_path, _ = initialize_run_logs(case_dir, RUN_ID)
    stdout_path.unlink()
    stdout_path.symlink_to(tmp_path / "elsewhere.log")

    with pytest.raises(run_logs.UnsafeRunLogPathError):
        initialize_run_logs(case_dir, RUN_ID)
    assert not (tmp_path / "elsewhere.log").exists()
