"""Commands typed into a case's terminal, each run as a one-off container run.

A command is not executed on the host or in the application. It becomes a
single-use workflow whose script is the command, and goes through the same path
as a catalog workflow: one active run per case, the runtime bridge, a tool
image chosen from the installed images, the case mounted read-write at /case
as the working directory, no network, and the normal run log, cancellation and
output pickup. Only users who may edit the case can run commands.
"""

from __future__ import annotations

import shlex
import subprocess
from functools import lru_cache
from uuid import uuid4

from fastapi import HTTPException
from neurocade_runtime_tools.bridge_client import RuntimeGpuUnavailableError, resolve_gpu_enabled
from neurocade_runtime_tools.container_request import RuntimeBind
from neurocade_runtime_tools.images import load_named_image_manifest
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from api_service.cases.serializers import serialize_run_summary
from api_service.cases.service import ensure_case_not_active, raise_case_conflict, require_mutations_enabled
from api_service.helpers import get_case_for_user, log_event
from api_service.policies import require_case_write
from api_service.runtime import settings, workflow_runs
from api_service.runtime.run_admission import serialize_submission
from api_service.runtime_tools.runtime_images import runtime_image_spec
from api_service.runtime_tools.workflow_catalog import NeuroimagingWorkflow
from api_service.runtime_tools.workflow_execution import prepare_workflow
from api_service.schemas import RunSummary, TerminalCommandRequest, TerminalImage
from backend_common.auth import AuthContext
from backend_common.db import Run, RunStatus
from backend_common.run_logs import initialize_run_logs
from backend_common.settings import ROOT_DIR

TERMINAL_RUN_TYPE = "terminal_command"
MAX_COMMAND_CHARS = 8000
# Shown in the audit log; the full command stays with the run.
_AUDITED_COMMAND_CHARS = 500


@lru_cache(maxsize=1)
def terminal_images() -> tuple[TerminalImage, ...]:
    """The installed tool images a command may run in, default first."""
    specs = load_named_image_manifest(ROOT_DIR / "config" / "tool_images.json")
    return tuple(TerminalImage(id=image_id, image=spec.oci_reference) for image_id, spec in specs.items())


def _image_for(image_id: str) -> str:
    for image in terminal_images():
        if image.id == image_id:
            return image.image
    raise HTTPException(status_code=422, detail=f"Unknown terminal image: {image_id}")


def terminal_script(command: str) -> str:
    """Wrap a typed command so it behaves like an interactive shell line.

    Workflow scripts run under ``bash -euo pipefail``; a terminal user expects
    neither. Error output is merged into the output so lines keep their order,
    the command is echoed first, and its exit status is printed last.
    """
    lines = command.splitlines() or [command]
    echo = " ".join(shlex.quote(("$ " if index == 0 else "> ") + line) for index, line in enumerate(lines))
    return "\n".join([
        "set +euo pipefail",
        "exec 2>&1",
        f"printf '%s\\n' {echo}",
        """trap 'printf "\\n[exit %s]\\n" "$?"' EXIT""",
        command,
    ])


def _check_syntax(command: str) -> None:
    """Report Bash syntax errors with line numbers as the user typed them."""
    checked = subprocess.run(["bash", "-n"], input=command, text=True, capture_output=True, check=False)
    if checked.returncode != 0:
        detail = checked.stderr.strip().replace("bash: ", "") or "invalid Bash syntax"
        raise HTTPException(status_code=422, detail=f"The command is not valid Bash: {detail}")


def terminal_workflow(image: str, command: str) -> NeuroimagingWorkflow:
    _check_syntax(command)
    try:
        return NeuroimagingWorkflow.model_validate({
            "id": TERMINAL_RUN_TYPE,
            "image": image,
            "description": "A command typed into the case terminal.",
            "details": "Runs once in the chosen tool image with the case mounted at /case.",
            "script": terminal_script(command),
            "execution": {
                "mode": "background",
                "gpu": True,
                "timeout_s": settings.terminal_command_timeout_s,
                "queue": "api",
            },
            "ui": {"label": "Terminal"},
        })
    except ValidationError as exc:
        messages = "; ".join(str(error.get("msg", "")) for error in exc.errors())
        raise HTTPException(status_code=422, detail=f"The command cannot run: {messages}") from exc


async def start_terminal_command(
    db: Session, context: AuthContext, *, case_id: str, request: TerminalCommandRequest
) -> RunSummary:
    return _start_terminal_command(db, context, case_id=case_id, request=request)


@serialize_submission
def _start_terminal_command(
    db: Session, context: AuthContext, *, case_id: str, request: TerminalCommandRequest
) -> RunSummary:
    """Queue one terminal command for a case with no active run."""
    require_mutations_enabled()
    command = request.command.strip("\n")
    if not command.strip():
        raise HTTPException(status_code=422, detail="Enter a command to run")
    if len(command) > MAX_COMMAND_CHARS:
        raise HTTPException(status_code=422, detail=f"Commands are limited to {MAX_COMMAND_CHARS} characters")
    case, workspace, role, case_dir = get_case_for_user(db, case_id, context.user.id)
    require_case_write(role, detail="Case not found")
    ensure_case_not_active(db, case)
    workflow = terminal_workflow(_image_for(request.image_id), command)
    try:
        gpu_enabled = resolve_gpu_enabled(workflow.execution.gpu, image=runtime_image_spec(workflow.neurodesk_image))
    except RuntimeGpuUnavailableError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    case_dir = case_dir.resolve()

    job_id = str(uuid4())
    run = Run(
        case_id=case.id,
        workspace_id=workspace.id,
        created_by_user_id=context.user.id,
        status=RunStatus.queued,
        run_type=TERMINAL_RUN_TYPE,
        input_json={
            "tool_id": TERMINAL_RUN_TYPE,
            "command": command,
            "image_id": request.image_id,
            "input_files": [],
            **workflow_runs.workflow_run_snapshot(workflow, gpu_enabled=gpu_enabled),
        },
        result_json={"status": "queued", "tool_id": TERMINAL_RUN_TYPE},
        job_id=job_id,
    )
    db.add(run)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise_case_conflict(exc, "Case already has an active run")
    db.refresh(run)

    try:
        prepare_workflow(
            workflow.id,
            [],
            RuntimeBind(case_dir, "/case", "rw"),
            workflow=workflow,
            run_id=run.id,
            gpu_enabled=gpu_enabled,
            db=db,
        )
        initialize_run_logs(case_dir, run.id)
        db.commit()
        workflow_runs.submit_workflow_run(
            run,
            workflow,
            [],
            bind_host_path=case_dir,
            bind_container_path="/case",
            job_id=job_id,
            gpu_enabled=gpu_enabled,
        )
    except Exception as exc:
        workflow_runs.mark_workflow_run_failed(db, run.id, workflow.id, exc)
        raise

    log_event(
        db,
        context,
        "terminal.command",
        case_id=case.id,
        details={"run_id": run.id, "image_id": request.image_id, "command": command[:_AUDITED_COMMAND_CHARS]},
    )
    db.commit()
    return serialize_run_summary(run)
