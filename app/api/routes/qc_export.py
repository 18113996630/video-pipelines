from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response

from app.api.deps import get_db, get_store, render_template
from app.core.errors import NotFoundError
from app.core.state_machine import RejectReasonCode, StageStatus
from app.stages.registry import StageRegistry
from app.storage.repositories import ProjectRepo, RunRepo, StageRunRepo

router = APIRouter()


def _read_active_slot(db: Any, store: Any, run_id: str, stage_key: str, slot: str) -> dict[str, Any] | None:
    row = db.query_one(
        "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = ? AND slot = ?",
        (run_id, stage_key, slot),
    )
    if row is None or int(row["active_version"]) <= 0:
        return None
    payload = store.read_json(row["id"], int(row["active_version"]))
    return payload if isinstance(payload, dict) else None


def build_qc_context(
    request: Request,
    run_id: str,
    *,
    error_message: str | None = None,
) -> dict[str, Any]:
    db = get_db(request)
    store = get_store(request)
    try:
        run = RunRepo(db).get(run_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    project = ProjectRepo(db).get(run["project_id"])
    sr_repo = StageRunRepo(db)
    s6_sr = sr_repo.get_latest(run_id, "S6")
    qc_report = _read_active_slot(db, store, run_id, "S6", "qc_report")

    video_path = qc_report.get("video_path") if qc_report else None
    if not video_path:
        composed = _read_active_slot(db, store, run_id, "S5", "composed_video")
        if composed:
            video_path = composed.get("final_path") or composed.get("preview_path")

    s6_def = StageRegistry.get("S6")
    rollback_targets = [s for s in StageRegistry.list_pipeline() if s.order < s6_def.order]

    return {
        "run": run,
        "project": project,
        "stage_run": s6_sr,
        "status": s6_sr["status"] if s6_sr else StageStatus.PENDING.value,
        "qc_report": qc_report,
        "video_path": video_path,
        "rollback_targets": rollback_targets,
        "reason_codes": [c.value for c in RejectReasonCode],
        "error_message": error_message,
    }


@router.get("/runs/{run_id}/qc")
def qc_report_view(request: Request, run_id: str) -> Response:
    ctx = build_qc_context(request, run_id)
    return render_template(request, "qc_report.html", ctx)


@router.get("/runs/{run_id}/export")
def export_view(request: Request, run_id: str) -> Response:
    db = get_db(request)
    store = get_store(request)
    try:
        run = RunRepo(db).get(run_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    project = ProjectRepo(db).get(run["project_id"])
    s7_sr = StageRunRepo(db).get_latest(run_id, "S7")
    final_video = _read_active_slot(db, store, run_id, "S7", "final_video")
    manifest = _read_active_slot(db, store, run_id, "S7", "manifest")
    manifest_json = json.dumps(manifest, ensure_ascii=False, indent=2) if manifest is not None else ""

    return render_template(
        request,
        "export_view.html",
        {
            "run": run,
            "project": project,
            "stage_run": s7_sr,
            "status": s7_sr["status"] if s7_sr else StageStatus.PENDING.value,
            "bundle": final_video,
            "manifest": manifest,
            "manifest_json": manifest_json,
        },
    )
