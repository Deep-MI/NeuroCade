"""Reconcile application run rows with durable background-job recovery."""

from __future__ import annotations

import logging
from collections.abc import Callable

from sqlalchemy.orm import Session

from backend_common.db import Run, RunStatus
from backend_common.run_statuses import ACTIVE_RUN_STATUSES

logger = logging.getLogger(__name__)

INTERRUPTED_RUN_MESSAGE = "Stopped when NeuroCade was stopped or restarted."


def reconcile_interrupted_runs(
    session_factory: Callable[[], Session],
    *,
    recovered_job_ids: set[str] | None = None,
) -> int:
    """Close active runs without a recovered queued job and return the count.

    Such a run was cut off by NeuroCade stopping or restarting, not by its own
    error, so it is recorded as canceled with that reason.
    """
    recovered = recovered_job_ids or set()
    with session_factory() as db:
        active_runs = db.query(Run).filter(Run.status.in_(ACTIVE_RUN_STATUSES)).all()
        stuck = [
            run
            for run in active_runs
            if run.job_id not in recovered
        ]
        for run in stuck:
            # The row is released here on purpose. Whether a container survived
            # the restart is answered by the runtime at the next submission, not
            # by a flag this process would have no way to ever clear.
            run.status = RunStatus.canceled
            run.result_json = {**(run.result_json or {}), "status": "canceled", "cancellation": "stopped"}
            if not run.error_message:
                run.error_message = INTERRUPTED_RUN_MESSAGE
        if stuck:
            db.commit()
            logger.warning("jobs.reconcile marked %d interrupted run(s) as canceled", len(stuck))
        return len(stuck)
