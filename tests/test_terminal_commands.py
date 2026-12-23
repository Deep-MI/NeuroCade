"""Commands typed into a case terminal run as one-off container runs.

A command never runs in the application or on the host: it becomes a
single-use workflow submitted like any catalog run, in an installed tool image
with the case mounted, and only while the case has no active run.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "api-service"))

from api_service.cases import operations as cases_module  # noqa: E402
from api_service.cases import terminal as terminal_module  # noqa: E402
from api_service.routers.cases import list_terminal_images, run_terminal_command  # noqa: E402
from api_service.runtime import workflow_runs as workflow_runs_module  # noqa: E402
from api_service.schemas import TerminalCommandRequest  # noqa: E402

from backend_common.auth import AuthContext  # noqa: E402
from backend_common.case_storage import ensure_case_storage_layout, ensure_workspace_storage_layout  # noqa: E402
from backend_common.db import AuditEvent, Base, Case, Run, RunStatus, User  # noqa: E402
from tests.factories import seed_workspace_context  # noqa: E402


@pytest.fixture()
def terminal_case(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    engine = create_engine(
        "sqlite+pysqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool, future=True
    )
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)()
    context, workspace, _cases = seed_workspace_context(db, workspace_id="workspace-terminal")
    monkeypatch.setattr(cases_module.settings, "fs_data_root", tmp_path / "neurocade-data")
    ensure_workspace_storage_layout(cases_module.settings, workspace)
    case = Case(id="terminal-case", workspace_id=workspace.id, owner_user_id=context.user.id, title="terminal-case")
    db.add(case)
    db.commit()
    ensure_case_storage_layout(cases_module.settings, case, workspace).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(terminal_module, "resolve_gpu_enabled", lambda preferred, **_kwargs: False)
    submitted: list[dict] = []

    def fake_submit(**kwargs):  # noqa: ANN003, ANN202
        submitted.append(kwargs)
        return kwargs["job_id"]

    monkeypatch.setattr(workflow_runs_module, "submit_neuroimaging_workflow", fake_submit)
    try:
        yield db, context, case, submitted
    finally:
        db.close()


def _run(db, context, case_id: str, command: str, image_id: str = "fastsurfer"):  # noqa: ANN001, ANN202
    return asyncio.run(
        run_terminal_command(case_id, TerminalCommandRequest(image_id=image_id, command=command), db=db, context=context)
    )


def test_installed_images_are_offered_with_fastsurfer_first() -> None:
    images = list_terminal_images(context=None).images  # type: ignore[arg-type]
    assert [image.id for image in images][:2] == ["fastsurfer", "dcm2niix"]
    assert images[0].image.startswith("vnmd/fastsurfer_")


def test_a_command_is_queued_as_a_terminal_run_in_the_chosen_image(terminal_case) -> None:
    db, context, case, submitted = terminal_case

    summary = _run(db, context, case.id, "mri_info orig.mgz", image_id="dcm2niix")

    run = db.get(Run, summary.id)
    assert run is not None and run.status == RunStatus.queued
    assert run.run_type == "terminal_command"
    assert run.input_json["command"] == "mri_info orig.mgz"
    assert run.input_json["image_id"] == "dcm2niix"
    workflow = submitted[0]["workflow"]
    assert workflow.image.startswith("vnmd/dcm2niix_")
    assert workflow.execution.mode == "background"
    assert workflow.inputs == [] and workflow.outputs == []
    assert workflow.script.endswith("\nmri_info orig.mgz")
    assert submitted[0]["bind_container_path"] == "/case"
    audit = db.query(AuditEvent).filter(AuditEvent.action == "terminal.command").one()
    assert audit.details_json["command"] == "mri_info orig.mgz"


def test_no_command_starts_while_the_case_has_an_active_run(terminal_case) -> None:
    db, context, case, submitted = terminal_case
    _run(db, context, case.id, "sleep 60")

    with pytest.raises(HTTPException) as refused:
        _run(db, context, case.id, "ls")

    assert refused.value.status_code == 409
    assert len(submitted) == 1


@pytest.mark.parametrize(
    ("command", "image_id", "message"),
    [
        ("   \n", "fastsurfer", "Enter a command"),
        ("ls", "not-installed", "Unknown terminal image"),
        ('echo "unterminated', "fastsurfer", "not valid Bash: line 1"),
        ("x" * 8001, "fastsurfer", "limited to 8000 characters"),
    ],
)
def test_unusable_commands_are_refused_before_a_run_exists(terminal_case, command, image_id, message) -> None:
    db, context, case, submitted = terminal_case

    with pytest.raises(HTTPException) as refused:
        _run(db, context, case.id, command, image_id=image_id)

    assert refused.value.status_code == 422
    assert message in str(refused.value.detail)
    assert db.query(Run).count() == 0 and submitted == []


def test_people_outside_the_workspace_cannot_run_commands(terminal_case) -> None:
    db, _context, case, submitted = terminal_case
    stranger = User(id="stranger", external_auth_id="stranger", email="s@example.com", full_name="S")
    db.add(stranger)
    db.commit()

    with pytest.raises(HTTPException) as refused:
        _run(db, AuthContext(user=stranger, role=None, auth_mode="local"), case.id, "ls")  # type: ignore[arg-type]

    assert refused.value.status_code == 404
    assert submitted == []


def test_the_wrapped_command_behaves_like_an_interactive_shell() -> None:
    # Workflow scripts run under bash -euo pipefail; a terminal line must not.
    script = terminal_module.terminal_script('false\necho "after a failure"; echo oops >&2\nexit 3')

    result = subprocess.run(["bash", "-euo", "pipefail", "-c", script], capture_output=True, text=True)

    assert result.returncode == 3
    assert result.stderr == ""
    assert result.stdout.splitlines() == [
        "$ false",
        '> echo "after a failure"; echo oops >&2',
        "> exit 3",
        "after a failure",
        "oops",
        "",
        "[exit 3]",
    ]


def test_a_terminal_command_does_not_change_the_case_analysis_status(terminal_case) -> None:
    from datetime import UTC, datetime, timedelta

    from api_service.cases.queries import list_visible_cases

    db, context, case, _submitted = terminal_case
    started = datetime.now(UTC)
    db.add(Run(case_id=case.id, workspace_id=case.workspace_id, created_by_user_id=context.user.id,
               status=RunStatus.completed, run_type="fastsurfer_full", created_at=started))
    db.add(Run(case_id=case.id, workspace_id=case.workspace_id, created_by_user_id=context.user.id,
               status=RunStatus.failed, run_type="terminal_command", created_at=started + timedelta(minutes=1)))
    db.commit()

    summary = next(item for item in list_visible_cases(db, context) if item.id == case.id)

    assert summary.latest_run_status == "completed"


def test_commands_use_their_own_queue_with_caps_and_no_gpu_unless_asked(terminal_case) -> None:
    db, context, case, submitted = terminal_case

    _run(db, context, case.id, "ls")
    execution = submitted[0]["workflow"].execution

    assert execution.queue == "terminal"
    assert execution.gpu is False
    assert (execution.memory_mb, execution.cpus, execution.pids) == (8192, 2, 512)
    assert terminal_module.terminal_workflow("vnmd/dcm2niix_v1.0.20240202:20260512", "ls", gpu=True).execution.gpu
