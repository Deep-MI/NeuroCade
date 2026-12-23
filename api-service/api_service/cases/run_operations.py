"""Case workflow submission and cancellation transactions."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import HTTPException
from neurocade_runtime_tools.bridge_client import RuntimeGpuUnavailableError, resolve_gpu_enabled
from neurocade_runtime_tools.container_request import RuntimeBind
from neurocade_runtime_tools.execution import LinkedRuntimeBind
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from api_service.cases.serializers import serialize_run_summary
from api_service.cases.service import (
    ensure_case_not_active,
    latest_case_run,
    raise_case_conflict,
    require_mutations_enabled,
)
from api_service.cases.workflow_inputs import resolve_case_workflow_inputs
from api_service.helpers import get_case_for_user, log_event
from api_service.policies import require_case_write
from api_service.runtime import settings, workflow_runs
from api_service.runtime.run_admission import serialize_submission
from api_service.runtime_tools.errors import WorkflowInputError
from api_service.runtime_tools.runtime_images import runtime_image_spec
from api_service.runtime_tools.workflow_catalog import NeuroimagingWorkflow, resolve_workflow
from api_service.runtime_tools.workflow_execution import prepare_workflow
from api_service.schemas import RunSummary, StartRunRequest
from backend_common.auth import AuthContext
from backend_common.db import Case, Run, RunStatus, Workspace
from backend_common.run_logs import UnsafeRunLogPathError, initialize_run_logs
from backend_common.run_statuses import TERMINAL_RUN_STATUSES


def _validate_output_name_overrides(request: StartRunRequest, tool) -> dict[str, str]:
    """Validate sparse, display-only overrides for a manual workflow run."""
    declared_names = {output.name for output in tool.outputs}
    unknown_names = sorted(set(request.output_name_overrides) - declared_names)
    if unknown_names:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown workflow output name(s): {', '.join(unknown_names)}",
        )

    overrides: dict[str, str] = {}
    for output_name, value in request.output_name_overrides.items():
        display_name = value.strip()
        if not display_name:
            raise HTTPException(status_code=400, detail=f"Output name for {output_name!r} must not be empty")
        if len(display_name) > 255:
            raise HTTPException(status_code=400, detail=f"Output name for {output_name!r} is too long")
        if any(ord(character) < 32 or ord(character) == 127 for character in display_name):
            raise HTTPException(status_code=400, detail=f"Output name for {output_name!r} contains control characters")
        if display_name != output_name:
            overrides[output_name] = display_name
    return overrides


async def start_neuroimaging_run(db: Session, context: AuthContext, *, request: StartRunRequest) -> RunSummary:
    return _start_neuroimaging_run(db, context, request=request)


def queue_case_run(
    db: Session,
    *,
    case: Case,
    workspace: Workspace,
    user_id: str,
    workflow: NeuroimagingWorkflow,
    container_inputs: list[str],
    case_dir: Path,
    gpu_enabled: bool,
    input_json: dict[str, Any],
    linked_source_id: str | None = None,
    linked_source_relative: str = ".",
) -> Run:
    """Persist a queued run for ``workflow`` and hand it to the worker.

    The caller has checked access and that the case has no active run. The row
    is committed first, so a second submission meets the active-run conflict.
    A failure after that is recorded on the run before it is raised.
    """
    job_id = str(uuid4())
    run = Run(
        case_id=case.id,
        workspace_id=workspace.id,
        created_by_user_id=user_id,
        status=RunStatus.queued,
        run_type=workflow.id,
        input_json={**input_json, **workflow_runs.workflow_run_snapshot(workflow, gpu_enabled=gpu_enabled)},
        result_json={"status": "queued", "tool_id": workflow.id},
        job_id=job_id,
    )
    db.add(run)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise_case_conflict(exc, "Case already has an active run")
    db.refresh(run)

    linked_bind = (
        LinkedRuntimeBind(linked_source_id, linked_source_relative, "/linked-input", "ro") if linked_source_id else None
    )
    try:
        prepare_workflow(
            workflow.id,
            container_inputs,
            RuntimeBind(case_dir, "/case", "rw"),
            workflow=workflow,
            run_id=run.id,
            gpu_enabled=gpu_enabled,
            db=db,
            linked_bind=linked_bind,
        )
        initialize_run_logs(case_dir, run.id)
        # ``db.refresh(run)`` opened a read transaction. End that snapshot
        # before durable submission writes through a separate SessionLocal;
        # otherwise the later audit insert can fail to upgrade the stale
        # SQLite snapshot with ``database is locked``.
        db.commit()
        workflow_runs.submit_workflow_run(
            run,
            workflow,
            container_inputs,
            bind_host_path=case_dir,
            bind_container_path="/case",
            job_id=job_id,
            gpu_enabled=gpu_enabled,
            linked_source_id=linked_source_id,
            linked_source_relative=linked_source_relative,
        )
    except Exception as exc:
        workflow_runs.mark_workflow_run_failed(db, run.id, workflow.id, exc)
        if isinstance(exc, WorkflowInputError):
            raise HTTPException(422, detail={"code": exc.code, "message": str(exc)}) from exc
        if isinstance(exc, UnsafeRunLogPathError):
            raise HTTPException(409, detail=f"Cannot create run logs: {exc}") from exc
        raise
    return run


@serialize_submission
def _start_neuroimaging_run(db: Session, context: AuthContext, *, request: StartRunRequest) -> RunSummary:
    """Create and submit a catalog-defined background workflow for a case."""
    require_mutations_enabled()
    tool = resolve_workflow(request.tool_id, settings=settings, user_id=context.user.id)
    output_name_overrides = _validate_output_name_overrides(request, tool)
    try:
        gpu_enabled = resolve_gpu_enabled(tool.execution.gpu, image=runtime_image_spec(tool.neurodesk_image))
    except RuntimeGpuUnavailableError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if len(request.input_files) != len(tool.inputs):
        raise HTTPException(
            status_code=400,
            detail=f"{tool.label} requires exactly {len(tool.inputs)} ordered input(s)",
        )

    case, workspace, role, case_dir = get_case_for_user(db, request.case_id, context.user.id)
    require_case_write(role, detail="Case not found")
    ensure_case_not_active(db, case)
    case_dir = case_dir.resolve()
    try:
        resolved_inputs = resolve_case_workflow_inputs(db, case, case_dir, request.input_files, tool.inputs)
    except WorkflowInputError as exc:
        raise HTTPException(422, detail={"code": exc.code, "message": str(exc)}) from exc
    container_inputs = resolved_inputs.container_paths
    linked_source_id = resolved_inputs.linked_source_id
    linked_source_relative = resolved_inputs.linked_source_relative

    run = queue_case_run(
        db,
        case=case,
        workspace=workspace,
        user_id=context.user.id,
        workflow=tool,
        container_inputs=container_inputs,
        case_dir=case_dir,
        gpu_enabled=gpu_enabled,
        input_json={
            "tool_id": tool.id,
            "input_files": [item.model_dump() for item in request.input_files],
            "output_name_overrides": output_name_overrides,
        },
        linked_source_id=linked_source_id,
        linked_source_relative=linked_source_relative,
    )

    log_event(db, context, "run.started", case_id=case.id, details={"run_id": run.id, "tool_id": tool.id})
    db.commit()
    return serialize_run_summary(run)


def cancel_active_case_run(db: Session, context: AuthContext, *, case_id: str) -> dict:
    """Cancel the active workflow job for a case and mark its run canceled."""
    require_mutations_enabled()
    case, _workspace, role, _case_dir = get_case_for_user(db, case_id, context.user.id)
    require_case_write(role, detail="Case not found")
    latest_run = latest_case_run(db, case_id)
    if latest_run is None or latest_run.status in TERMINAL_RUN_STATUSES:
        raise HTTPException(status_code=409, detail="Case has no active run")
    workflow_runs.cancel_workflow_run(db, latest_run, cancel_job_first=True)
    log_event(db, context, "run.canceled", case_id=case_id)
    db.commit()
    return {**workflow_runs.cancellation_result(latest_run), "case_id": case_id}
