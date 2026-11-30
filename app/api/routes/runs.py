from __future__ import annotations

import difflib
import json
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ValidationError

from app.api.deps import (
    get_asset_bundle_service,
    get_blobs,
    get_db,
    get_executor,
    get_lineage,
    get_orchestrator,
    get_review,
    get_settings,
    get_store,
    load_project_library,
    render_template,
    safe_redirect_target,
)
from app.core.errors import NotFoundError, PipelineError
from app.core.state_machine import RejectReasonCode, StageStatus
from app.stages.fact_check import check_script_facts
from app.stages.models import (
    AssetBundle,
    Brief,
    ComposedVideo,
    CreativeDirections,
    ExportManifest,
    ExportVideoBundle,
    FactCheckReport,
    QCReport,
    Script,
    SourceSpan,
    Storyboard,
)
from app.stages.registry import StageRegistry
from app.storage.repositories import ModelCallRepo, ProjectRepo, RunRepo, StageRunRepo

router = APIRouter()

_ALLOWED_UPLOAD_EXTENSIONS = frozenset(
    {".mp4", ".mov", ".webm", ".mkv", ".png", ".jpg", ".jpeg", ".webp"}
)
_UPLOAD_CHUNK_BYTES = 1024 * 1024

_SLOT_MODELS: dict[str, type[BaseModel]] = {
    "brief": Brief,
    "creative_angles": CreativeDirections,
    "script": Script,
    "fact_check_report": FactCheckReport,
    "storyboard": Storyboard,
    "asset_bundle": AssetBundle,
    "composed_video": ComposedVideo,
    "qc_report": QCReport,
    "final_video": ExportVideoBundle,
    "manifest": ExportManifest,
}


def _parse_iso_dt(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except ValueError:
        return None


def _stage_duration_s(started_at: str | None, finished_at: str | None) -> float | None:
    start_dt = _parse_iso_dt(started_at)
    end_dt = _parse_iso_dt(finished_at)
    if start_dt is None or end_dt is None:
        return None
    return max(0.0, (end_dt - start_dt).total_seconds())


def _parse_list_field(values: list[str], raw_fallback: str = "") -> list[str]:
    items: list[str] = []
    for val in values:
        for part in val.replace("\n", ",").split(","):
            cleaned = part.strip()
            if cleaned and cleaned not in items:
                items.append(cleaned)
    if not items and raw_fallback:
        for part in raw_fallback.replace("\n", ",").split(","):
            cleaned = part.strip()
            if cleaned and cleaned not in items:
                items.append(cleaned)
    return items


def _build_runs_list_context(
    request: Request,
    *,
    error_message: str | None = None,
) -> dict[str, Any]:
    db = get_db(request)
    settings = get_settings(request)
    projects = db.query("SELECT * FROM project ORDER BY created_at DESC")
    project_map = {p["id"]: p for p in projects}

    runs_rows = RunRepo(db).list(limit=100)
    cost_rows = db.query(
        """SELECT sr.run_id, COALESCE(SUM(mc.cost_cny), 0.0) AS total_cost
           FROM stage_run sr
           LEFT JOIN model_call mc ON mc.stage_run_id = sr.id
           GROUP BY sr.run_id"""
    )
    cost_by_run = {r["run_id"]: float(r["total_cost"] or 0.0) for r in cost_rows}

    runs_data: list[dict[str, Any]] = []
    sr_repo = StageRunRepo(db)
    for r in runs_rows:
        proj = project_map.get(r["project_id"])
        srs = sr_repo.list_for_run(r["id"])
        latest_stage = srs[-1]["stage_key"] if srs else "-"
        latest_status = srs[-1]["status"] if srs else "-"
        runs_data.append(
            {
                "id": r["id"],
                "project_id": r["project_id"],
                "project_name": proj["name"] if proj else r["project_id"],
                "status": r["status"],
                "auto_advance": bool(r["auto_advance"]),
                "variant_of_run_id": r["variant_of_run_id"],
                "created_at": r["created_at"],
                "latest_stage": latest_stage,
                "latest_status": latest_status,
                "total_cost_cny": cost_by_run.get(r["id"], 0.0),
            }
        )

    default_proj_name = projects[0]["name"] if projects else None
    library = load_project_library(settings, default_proj_name)
    return {
        "projects": projects,
        "runs": runs_data,
        "library": library,
        "goals": ["conversion", "awareness", "retention", "event_promo"],
        "platforms": ["douyin", "xhs", "wechat_channels", "tiktok"],
        "error_message": error_message,
    }


def _build_run_pipeline_context(request: Request, run_id: str) -> dict[str, Any]:
    db = get_db(request)
    lineage = get_lineage(request)
    try:
        run = RunRepo(db).get(run_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    project = ProjectRepo(db).get(run["project_id"])
    sr_repo = StageRunRepo(db)

    cost_rows = db.query(
        """SELECT sr.stage_key, COALESCE(SUM(mc.cost_cny), 0.0) AS cost_cny
           FROM stage_run sr
           LEFT JOIN model_call mc ON mc.stage_run_id = sr.id
           WHERE sr.run_id = ?
           GROUP BY sr.stage_key""",
        (run_id,),
    )
    stage_cost_map = {r["stage_key"]: float(r["cost_cny"] or 0.0) for r in cost_rows}

    all_srs = sr_repo.list_for_run(run_id)
    stage_duration_map: dict[str, float] = {}
    for row in all_srs:
        dur = _stage_duration_s(row["started_at"], row["finished_at"])
        if dur is not None:
            stage_duration_map[row["stage_key"]] = stage_duration_map.get(row["stage_key"], 0.0) + dur

    stages_data: list[dict[str, Any]] = []
    for st in StageRegistry.list_pipeline():
        latest_sr = sr_repo.get_latest(run_id, st.key)
        status = latest_sr["status"] if latest_sr else StageStatus.PENDING.value
        attempt = int(latest_sr["attempt"]) if latest_sr else 0
        error = latest_sr["error"] if latest_sr else None
        art_row = db.query_one(
            "SELECT MAX(active_version) AS active_version, MAX(is_stale) AS is_stale FROM artifact WHERE run_id = ? AND stage_key = ?",
            (run_id, st.key),
        )
        active_ver = (
            int(art_row["active_version"])
            if art_row is not None and art_row["active_version"] is not None
            else 0
        )
        is_stale = bool(art_row["is_stale"]) if art_row is not None and art_row["is_stale"] else False
        impact = lineage.preview_stale_impact(run_id, st.key)
        stages_data.append(
            {
                "key": st.key,
                "name": st.name,
                "order": st.order,
                "gate_required": st.gate_required,
                "optional": st.optional,
                "status": status,
                "attempt": attempt,
                "active_version": active_ver,
                "is_stale": is_stale,
                "error": error,
                "cost_cny": stage_cost_map.get(st.key, 0.0),
                "duration_s": stage_duration_map.get(st.key, 0.0),
                "stale_impact": impact,
            }
        )

    total_cost_cny = sum(stage_cost_map.values())
    total_duration_s = sum(stage_duration_map.values())
    variant_runs = db.query(
        "SELECT id, status, created_at FROM run WHERE variant_of_run_id = ? ORDER BY created_at",
        (run_id,),
    )

    return {
        "run": run,
        "project": project,
        "stages": stages_data,
        "total_cost_cny": total_cost_cny,
        "total_duration_s": total_duration_s,
        "variant_runs": variant_runs,
    }


def _read_optional_json(store: Any, artifact_id: str, version: int) -> Any:
    try:
        return store.read_json(artifact_id, version)
    except Exception:
        return None


def _build_stage_detail_context(
    request: Request,
    run_id: str,
    stage_key: str,
    *,
    slot: str | None = None,
    v1: int | None = None,
    v2: int | None = None,
    variant_run_id: str | None = None,
    error_message: str | None = None,
) -> dict[str, Any]:
    db = get_db(request)
    store = get_store(request)
    blobs = get_blobs(request)
    lineage = get_lineage(request)
    settings = get_settings(request)

    try:
        run = RunRepo(db).get(run_id)
        stage_def = StageRegistry.get(stage_key)
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    project = ProjectRepo(db).get(run["project_id"])
    sr_repo = StageRunRepo(db)
    latest_sr = sr_repo.get_latest(run_id, stage_key)
    status = latest_sr["status"] if latest_sr else StageStatus.PENDING.value

    # Upstream input JSON payloads
    inputs_data: list[dict[str, Any]] = []
    for up_key in stage_def.input_keys:
        up_rows = db.query(
            "SELECT id, slot, active_version FROM artifact WHERE run_id = ? AND stage_key = ? ORDER BY slot",
            (run_id, up_key),
        )
        for up_art in up_rows:
            ver = int(up_art["active_version"])
            payload = _read_optional_json(store, up_art["id"], ver) if ver > 0 else None
            inputs_data.append(
                {
                    "stage_key": up_key,
                    "slot": up_art["slot"],
                    "version": ver,
                    "payload": payload,
                }
            )

    # Current stage artifacts & versions
    art_rows = db.query(
        "SELECT * FROM artifact WHERE run_id = ? AND stage_key = ? ORDER BY slot",
        (run_id, stage_key),
    )
    artifacts_data: list[dict[str, Any]] = []
    payloads_by_slot: dict[str, Any] = {}
    for art in art_rows:
        art_id = art["id"]
        active_ver = int(art["active_version"])
        payload = _read_optional_json(store, art_id, active_ver) if active_ver > 0 else None
        payloads_by_slot[art["slot"]] = payload
        ver_rows = db.query(
            "SELECT * FROM artifact_version WHERE artifact_id = ? ORDER BY version DESC",
            (art_id,),
        )
        artifacts_data.append(
            {
                "id": art_id,
                "slot": art["slot"],
                "kind": art["kind"],
                "active_version": active_ver,
                "is_stale": bool(art["is_stale"]),
                "payload": payload,
                "versions": ver_rows,
            }
        )

    # Selected slot for diff / raw edit
    selected_art = None
    if artifacts_data:
        if slot:
            selected_art = next((a for a in artifacts_data if a["slot"] == slot), None)
        if selected_art is None:
            for default_slot in stage_def.output_slots:
                selected_art = next((a for a in artifacts_data if a["slot"] == default_slot), None)
                if selected_art is not None:
                    break
        if selected_art is None:
            selected_art = artifacts_data[0]

    diff_text = ""
    diff_v1: int | None = None
    diff_v2: int | None = None
    if selected_art is not None and selected_art["active_version"] >= 2:
        max_ver = max(int(v["version"]) for v in selected_art["versions"]) if selected_art["versions"] else selected_art["active_version"]
        diff_v2 = v2 if v2 is not None and 1 <= v2 <= max_ver else selected_art["active_version"]
        diff_v1 = v1 if v1 is not None and 1 <= v1 <= max_ver else (diff_v2 - 1 if diff_v2 > 1 else 1)
        p1 = _read_optional_json(store, selected_art["id"], diff_v1)
        p2 = _read_optional_json(store, selected_art["id"], diff_v2)
        if p1 is not None and p2 is not None:
            lines1 = json.dumps(p1, ensure_ascii=False, indent=2).splitlines(keepends=True)
            lines2 = json.dumps(p2, ensure_ascii=False, indent=2).splitlines(keepends=True)
            diff_lines = list(
                difflib.unified_diff(lines1, lines2, fromfile=f"v{diff_v1}", tofile=f"v{diff_v2}")
            )
            diff_text = "".join(diff_lines) if diff_lines else f"v{diff_v1} and v{diff_v2} are identical"
    elif selected_art is not None and selected_art["active_version"] == 1:
        diff_v1 = 1
        diff_v2 = 1

    # Model calls & rendered prompts from BlobStore
    model_calls: list[dict[str, Any]] = []
    if latest_sr is not None:
        mc_rows = ModelCallRepo(db).list_for_stage(latest_sr["id"])
        for mc in mc_rows:
            prompt_text: str | None = None
            blob_sha = mc["rendered_prompt_blob"]
            if blob_sha:
                try:
                    prompt_text = blobs.get_path(blob_sha).read_text(encoding="utf-8")
                except (NotFoundError, OSError, UnicodeDecodeError):
                    prompt_text = None
            model_calls.append(
                {
                    "id": mc["id"],
                    "provider": mc["provider"],
                    "model": mc["model"],
                    "prompt_template_id": mc["prompt_template_id"],
                    "prompt_template_version": mc["prompt_template_version"],
                    "cost_cny": float(mc["cost_cny"] or 0.0),
                    "duration_ms": mc["duration_ms"],
                    "cache_hit": bool(mc["cache_hit"]),
                    "usage": mc["usage"],
                    "error": mc["error"],
                    "rendered_prompt_blob": blob_sha,
                    "prompt_text": prompt_text,
                }
            )

    rollback_targets = [s for s in StageRegistry.list_pipeline() if s.order < stage_def.order]
    stale_impact = lineage.preview_stale_impact(run_id, stage_key)
    variant_runs = db.query(
        "SELECT id, status, created_at FROM run WHERE variant_of_run_id = ? ORDER BY created_at",
        (run_id,),
    )
    library = load_project_library(settings, project["name"])

    # Stage-specific context helpers
    s3_storyboard = None
    if stage_key == "S4":
        sb_row = db.query_one(
            "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = 'S3' AND slot = 'storyboard'",
            (run_id,),
        )
        if sb_row is not None and int(sb_row["active_version"]) > 0:
            s3_storyboard = _read_optional_json(store, sb_row["id"], int(sb_row["active_version"]))

    s6_qc_fail = False
    if stage_key == "S6":
        qc_payload = payloads_by_slot.get("qc_report")
        if isinstance(qc_payload, dict) and qc_payload.get("overall") == "fail":
            s6_qc_fail = True

    return {
        "run": run,
        "project": project,
        "stage": stage_def,
        "stage_run": latest_sr,
        "status": status,
        "inputs": inputs_data,
        "artifacts": artifacts_data,
        "payloads_by_slot": payloads_by_slot,
        "selected_art": selected_art,
        "diff_text": diff_text,
        "diff_v1": diff_v1,
        "diff_v2": diff_v2,
        "model_calls": model_calls,
        "rollback_targets": rollback_targets,
        "reason_codes": [c.value for c in RejectReasonCode],
        "stale_impact": stale_impact,
        "variant_runs": variant_runs,
        "variant_run_id": variant_run_id,
        "library": library,
        "s3_storyboard": s3_storyboard,
        "s6_qc_fail": s6_qc_fail,
        "error_message": error_message,
    }


def _require_latest_stage_run(request: Request, run_id: str, stage_key: str) -> Any:
    db = get_db(request)
    try:
        RunRepo(db).get(run_id)
        StageRegistry.get(stage_key)
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    sr = StageRunRepo(db).get_latest(run_id, stage_key)
    if sr is None:
        raise HTTPException(status_code=404, detail=f"No stage_run found for {run_id}/{stage_key}")
    return sr


@router.get("/")
def root_redirect() -> RedirectResponse:
    return RedirectResponse(url="/runs", status_code=302)


@router.get("/runs")
def list_runs(request: Request) -> Response:
    ctx = _build_runs_list_context(request)
    return render_template(request, "runs_list.html", ctx)


@router.post("/runs")
async def create_run(
    request: Request,
    project_id: str = Form(...),
    goal: str = Form(...),
    audience_ref: str = Form(...),
    primary_selling_point_refs: list[str] = Form(default=[]),
    primary_selling_point_refs_text: str = Form(""),
    duration_target_s: float = Form(30.0),
    platform: str = Form("douyin"),
    tone: str = Form(""),
    auto_advance: bool = Form(False),
) -> Response:
    orchestrator = get_orchestrator(request)
    executor = get_executor(request)
    sp_refs = _parse_list_field(primary_selling_point_refs, primary_selling_point_refs_text)

    try:
        brief = Brief.model_validate(
            {
                "goal": goal.strip(),
                "audience_ref": audience_ref.strip(),
                "primary_selling_point_refs": sp_refs,
                "duration_target_s": duration_target_s,
                "platform": platform.strip() or "douyin",
                "tone": tone.strip() or None,
            }
        )
        run_id = orchestrator.create_run(
            project_id=project_id,
            brief=brief.model_dump(mode="json"),
            auto_advance=auto_advance,
            defer_advance=True,
        )
        if auto_advance:
            executor.submit_advance(run_id)
    except (ValidationError, PipelineError, ValueError) as exc:
        ctx = _build_runs_list_context(request, error_message=str(exc))
        return render_template(request, "runs_list.html", ctx, status_code=422)

    return RedirectResponse(url=f"/runs/{run_id}", status_code=303)


@router.get("/runs/{run_id}")
def run_detail(request: Request, run_id: str) -> Response:
    ctx = _build_run_pipeline_context(request, run_id)
    return render_template(request, "run_detail.html", ctx)


@router.get("/runs/{run_id}/partial")
def run_pipeline_partial(request: Request, run_id: str) -> Response:
    ctx = _build_run_pipeline_context(request, run_id)
    return render_template(request, "partials/run_pipeline.html", ctx)


@router.post("/runs/{run_id}/rerun")
def rerun_from_stage(
    request: Request,
    run_id: str,
    from_stage: str = Form(...),
) -> Response:
    executor = get_executor(request)
    try:
        executor.submit_rerun(run_id, from_stage)
    except (NotFoundError, PipelineError, ValueError) as exc:
        ctx = _build_run_pipeline_context(request, run_id)
        ctx["error_message"] = str(exc)
        return render_template(request, "run_detail.html", ctx, status_code=422)
    return RedirectResponse(url=f"/runs/{run_id}", status_code=303)


@router.get("/runs/{run_id}/stages/{stage_key}")
def stage_detail(
    request: Request,
    run_id: str,
    stage_key: str,
    slot: str | None = Query(default=None),
    v1: int | None = Query(default=None),
    v2: int | None = Query(default=None),
    variant_run_id: str | None = Query(default=None),
) -> Response:
    ctx = _build_stage_detail_context(
        request,
        run_id,
        stage_key,
        slot=slot,
        v1=v1,
        v2=v2,
        variant_run_id=variant_run_id,
    )
    return render_template(request, "stage_detail.html", ctx)


def _render_stage_error(
    request: Request,
    run_id: str,
    stage_key: str,
    exc: Exception,
    next_url: str | None = None,
    *,
    source: str | None = None,
    status_code: int = 422,
) -> Response:
    if source == "qc" or (next_url and next_url.endswith("/qc")):
        from app.api.routes.qc_export import build_qc_context

        ctx = build_qc_context(request, run_id, error_message=str(exc))
        return render_template(request, "qc_report.html", ctx, status_code=status_code)
    ctx = _build_stage_detail_context(request, run_id, stage_key, error_message=str(exc))
    return render_template(request, "stage_detail.html", ctx, status_code=status_code)


@router.post("/runs/{run_id}/stages/{stage_key}/approve")
def approve_stage(
    request: Request,
    run_id: str,
    stage_key: str,
    note: str = Form(""),
    force: bool = Form(False),
    next: str | None = Form(None),
    source: str | None = Form(None),
) -> Response:
    sr = _require_latest_stage_run(request, run_id, stage_key)
    review = get_review(request)
    executor = get_executor(request)
    try:
        review.approve(sr["id"], note=note, force=force)
        run = RunRepo(get_db(request)).get(run_id)
        if bool(run["auto_advance"]):
            executor.submit_advance(run_id)
    except (PipelineError, ValueError) as exc:
        return _render_stage_error(request, run_id, stage_key, exc, next_url=next, source=source)

    target = safe_redirect_target(next, f"/runs/{run_id}/stages/{stage_key}")
    return RedirectResponse(url=target, status_code=303)


@router.post("/runs/{run_id}/stages/{stage_key}/reject")
def reject_stage(
    request: Request,
    run_id: str,
    stage_key: str,
    rollback_to: str = Form(...),
    reason_code: str = Form(...),
    reason_text: str = Form(...),
    next: str | None = Form(None),
    source: str | None = Form(None),
) -> Response:
    sr = _require_latest_stage_run(request, run_id, stage_key)
    review = get_review(request)
    executor = get_executor(request)
    try:
        review.reject(
            stage_run_id=sr["id"],
            rollback_to=rollback_to,
            reason_code=reason_code,
            reason_text=reason_text.strip() or reason_code,
        )
        run = RunRepo(get_db(request)).get(run_id)
        if bool(run["auto_advance"]):
            executor.submit_advance(run_id)
    except (PipelineError, ValueError) as exc:
        return _render_stage_error(request, run_id, stage_key, exc, next_url=next, source=source)

    target = safe_redirect_target(next, f"/runs/{run_id}")
    return RedirectResponse(url=target, status_code=303)


@router.post("/runs/{run_id}/stages/{stage_key}/regenerate")
def regenerate_stage(
    request: Request,
    run_id: str,
    stage_key: str,
    feedback_text: str = Form(""),
) -> Response:
    sr = _require_latest_stage_run(request, run_id, stage_key)
    review = get_review(request)
    executor = get_executor(request)
    try:
        review.regenerate(sr["id"], feedback_text=feedback_text.strip())
        run = RunRepo(get_db(request)).get(run_id)
        if bool(run["auto_advance"]):
            executor.submit_advance(run_id)
    except (PipelineError, ValueError) as exc:
        return _render_stage_error(request, run_id, stage_key, exc)

    return RedirectResponse(url=f"/runs/{run_id}/stages/{stage_key}", status_code=303)


@router.post("/runs/{run_id}/stages/{stage_key}/confirm-reuse")
def confirm_reuse_stage(
    request: Request,
    run_id: str,
    stage_key: str,
    note: str = Form(""),
) -> Response:
    sr = _require_latest_stage_run(request, run_id, stage_key)
    review = get_review(request)
    executor = get_executor(request)
    try:
        review.confirm_reuse(sr["id"], note=note)
        run = RunRepo(get_db(request)).get(run_id)
        if bool(run["auto_advance"]):
            executor.submit_advance(run_id)
    except (PipelineError, ValueError) as exc:
        return _render_stage_error(request, run_id, stage_key, exc)

    return RedirectResponse(url=f"/runs/{run_id}/stages/{stage_key}", status_code=303)


@router.post("/runs/{run_id}/stages/{stage_key}/rollback")
def rollback_stage_version(
    request: Request,
    run_id: str,
    stage_key: str,
    slot: str = Form(...),
    target_version: int = Form(...),
    note: str = Form(""),
) -> Response:
    sr = _require_latest_stage_run(request, run_id, stage_key)
    review = get_review(request)
    try:
        review.rollback_version(sr["id"], slot=slot, target_version=target_version, note=note)
    except (PipelineError, ValueError) as exc:
        return _render_stage_error(request, run_id, stage_key, exc)

    return RedirectResponse(url=f"/runs/{run_id}/stages/{stage_key}?slot={slot}", status_code=303)


@router.post("/runs/{run_id}/stages/{stage_key}/edit")
def edit_stage_json(
    request: Request,
    run_id: str,
    stage_key: str,
    slot: str = Form(...),
    payload_json: str = Form(...),
    note: str = Form(""),
) -> Response:
    sr = _require_latest_stage_run(request, run_id, stage_key)
    review = get_review(request)
    try:
        parsed = json.loads(payload_json)
        if not isinstance(parsed, dict):
            raise ValueError("Payload JSON must be an object")
        model_cls = _SLOT_MODELS.get(slot)
        if model_cls is not None:
            parsed = model_cls.model_validate(parsed).model_dump(mode="json")
        review.edit_payload(sr["id"], slot=slot, payload=parsed, note=note)
    except (json.JSONDecodeError, ValidationError, PipelineError, ValueError) as exc:
        return _render_stage_error(request, run_id, stage_key, exc)

    return RedirectResponse(url=f"/runs/{run_id}/stages/{stage_key}?slot={slot}", status_code=303)


@router.post("/runs/{run_id}/stages/S0/edit-brief")
def edit_s0_brief(
    request: Request,
    run_id: str,
    goal: str = Form(...),
    audience_ref: str = Form(...),
    primary_selling_point_refs: list[str] = Form(default=[]),
    primary_selling_point_refs_text: str = Form(""),
    duration_target_s: float = Form(30.0),
    platform: str = Form("douyin"),
    tone: str = Form(""),
    must_include: str = Form(""),
    must_avoid: str = Form(""),
    language: str = Form("zh-CN"),
    note: str = Form(""),
) -> Response:
    sr = _require_latest_stage_run(request, run_id, "S0")
    review = get_review(request)
    sp_refs = _parse_list_field(primary_selling_point_refs, primary_selling_point_refs_text)
    inc_list = _parse_list_field([], must_include)
    avoid_list = _parse_list_field([], must_avoid)
    try:
        brief = Brief.model_validate(
            {
                "goal": goal.strip(),
                "audience_ref": audience_ref.strip(),
                "primary_selling_point_refs": sp_refs,
                "duration_target_s": duration_target_s,
                "platform": platform.strip() or "douyin",
                "tone": tone.strip() or None,
                "must_include": inc_list,
                "must_avoid": avoid_list,
                "language": language.strip() or "zh-CN",
            }
        )
        review.edit_payload(sr["id"], slot="brief", payload=brief.model_dump(mode="json"), note=note)
    except (ValidationError, PipelineError, ValueError) as exc:
        return _render_stage_error(request, run_id, "S0", exc)

    return RedirectResponse(url=f"/runs/{run_id}/stages/S0", status_code=303)


@router.post("/runs/{run_id}/s1/select")
def s1_select_directions(
    request: Request,
    run_id: str,
    option_ids: list[str] = Form(default=[]),
) -> Response:
    _require_latest_stage_run(request, run_id, "S1")
    review = get_review(request)
    executor = get_executor(request)
    db = get_db(request)
    try:
        run_ids = review.select_creative_option(run_id, option_ids)
        for rid in run_ids:
            run = RunRepo(db).get(rid)
            if bool(run["auto_advance"]):
                executor.submit_advance(rid)
    except (PipelineError, ValueError) as exc:
        return _render_stage_error(request, run_id, "S1", exc)

    if len(run_ids) > 1:
        return RedirectResponse(
            url=f"/runs/{run_id}/stages/S1?variant_run_id={run_ids[1]}",
            status_code=303,
        )
    return RedirectResponse(url=f"/runs/{run_id}/stages/S1", status_code=303)


@router.post("/runs/{run_id}/stages/S2/edit-script")
async def edit_s2_script(request: Request, run_id: str) -> Response:
    sr = _require_latest_stage_run(request, run_id, "S2")
    db = get_db(request)
    store = get_store(request)
    review = get_review(request)
    settings = get_settings(request)

    form = await request.form()
    note = str(form.get("note") or "")

    script_row = db.query_one(
        "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = 'S2' AND slot = 'script'",
        (run_id,),
    )
    if script_row is None or int(script_row["active_version"]) <= 0:
        raise HTTPException(status_code=404, detail="S2 script artifact not found")

    try:
        existing_script = Script.model_validate(
            store.read_json(script_row["id"], int(script_row["active_version"]))
        )
        hook_sub = str(form.get("hook_subtitle") or "").strip()
        hook_lines = [ln.strip() for ln in str(form.get("hook_lines") or "").splitlines() if ln.strip()]
        if not hook_lines and hook_sub:
            hook_lines = [hook_sub]
        hook_dur = float(form.get("hook_duration_s") or existing_script.hook.duration_s)

        new_segments: list[dict[str, Any]] = []
        for seg in existing_script.segments:
            sub = str(form.get(f"seg_{seg.idx}_subtitle") or "").strip()
            lines = [ln.strip() for ln in str(form.get(f"seg_{seg.idx}_lines") or "").splitlines() if ln.strip()]
            if not lines and sub:
                lines = [sub]
            dur = float(form.get(f"seg_{seg.idx}_duration_s") or seg.duration_s)
            sp_ref_raw = str(form.get(f"seg_{seg.idx}_selling_point_ref") or "").strip()
            visual_hint = str(form.get(f"seg_{seg.idx}_visual_hint") or "").strip()
            new_segments.append(
                {
                    "idx": seg.idx,
                    "lines": lines,
                    "subtitle": sub,
                    "duration_s": dur,
                    "selling_point_ref": sp_ref_raw or None,
                    "source_ref": [s.model_dump(mode="json") for s in seg.source_ref],
                    "visual_hint": visual_hint,
                }
            )

        cta_sub = str(form.get("cta_subtitle") or "").strip()
        cta_lines = [ln.strip() for ln in str(form.get("cta_lines") or "").splitlines() if ln.strip()]
        if not cta_lines and cta_sub:
            cta_lines = [cta_sub]
        cta_dur = float(form.get("cta_duration_s") or existing_script.cta.duration_s)

        total_dur = round(hook_dur + sum(s["duration_s"] for s in new_segments) + cta_dur, 3)
        new_script = Script.model_validate(
            {
                "hook": {
                    "lines": hook_lines,
                    "subtitle": hook_sub,
                    "duration_s": hook_dur,
                    "source_ref": existing_script.hook.source_ref.model_dump(mode="json")
                    if existing_script.hook.source_ref
                    else None,
                },
                "segments": new_segments,
                "cta": {
                    "lines": cta_lines,
                    "subtitle": cta_sub,
                    "duration_s": cta_dur,
                    "style_ref": existing_script.cta.style_ref,
                    "source_ref": existing_script.cta.source_ref.model_dump(mode="json")
                    if existing_script.cta.source_ref
                    else None,
                },
                "total_duration_s": total_dur,
            }
        )

        # Compute deterministic fact check BEFORE committing so both artifacts write atomically
        payloads_to_save: dict[str, dict[str, Any]] = {
            "script": new_script.model_dump(mode="json"),
        }
        s0_row = db.query_one(
            "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = 'S0' AND slot = 'brief'",
            (run_id,),
        )
        fc_row = db.query_one(
            "SELECT id FROM artifact WHERE run_id = ? AND stage_key = 'S2' AND slot = 'fact_check_report'",
            (run_id,),
        )
        if s0_row is not None and int(s0_row["active_version"]) > 0 and fc_row is not None:
            run = RunRepo(db).get(run_id)
            project = ProjectRepo(db).get(run["project_id"])
            lib = load_project_library(settings, project["name"])
            if lib is not None:
                brief = Brief.model_validate(store.read_json(s0_row["id"], int(s0_row["active_version"])))
                report = check_script_facts(new_script, brief, lib.product, lib.compliance)
                payloads_to_save["fact_check_report"] = report.model_dump(mode="json")

        review.edit_payloads(
            sr["id"],
            payloads_to_save,
            note=note or "Script edited via Web UI",
        )
    except (ValidationError, PipelineError, ValueError) as exc:
        return _render_stage_error(request, run_id, "S2", exc)

    return RedirectResponse(url=f"/runs/{run_id}/stages/S2", status_code=303)


@router.post("/runs/{run_id}/stages/S3/edit-storyboard")
async def edit_s3_storyboard(request: Request, run_id: str) -> Response:
    sr = _require_latest_stage_run(request, run_id, "S3")
    db = get_db(request)
    store = get_store(request)
    review = get_review(request)

    form = await request.form()
    note = str(form.get("note") or "")

    sb_row = db.query_one(
        "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = 'S3' AND slot = 'storyboard'",
        (run_id,),
    )
    if sb_row is None or int(sb_row["active_version"]) <= 0:
        raise HTTPException(status_code=404, detail="S3 storyboard artifact not found")

    try:
        existing_sb = Storyboard.model_validate(
            store.read_json(sb_row["id"], int(sb_row["active_version"]))
        )
        updated_shots: list[dict[str, Any]] = []
        for idx, shot in enumerate(existing_sb.shots):
            source_type = str(form.get(f"shot_{idx}_source_type") or shot.source_type).strip()
            asset_id = str(form.get(f"shot_{idx}_asset_id") or "").strip() or None
            gen_prompt = str(form.get(f"shot_{idx}_gen_prompt") or "").strip() or None
            description = str(form.get(f"shot_{idx}_description") or shot.description).strip()
            duration_s = float(form.get(f"shot_{idx}_duration_s") or shot.duration_s)
            transition = str(form.get(f"shot_{idx}_transition") or shot.transition).strip()
            ui_visible = str(form.get(f"shot_{idx}_ui_visible") or "").lower() in ("true", "on", "1", "yes")

            span_start_raw = str(form.get(f"shot_{idx}_span_start_s") or "").strip()
            span_end_raw = str(form.get(f"shot_{idx}_span_end_s") or "").strip()
            span_speed_raw = str(form.get(f"shot_{idx}_span_speed") or "").strip()
            span_dict: dict[str, Any] | None = None
            if span_start_raw or span_end_raw:
                span_dict = SourceSpan(
                    start_s=float(span_start_raw or 0.0),
                    end_s=float(span_end_raw),
                    speed=float(span_speed_raw or 1.0),
                ).model_dump(mode="json")

            updated_shots.append(
                {
                    "id": shot.id,
                    "order": shot.order,
                    "duration_s": duration_s,
                    "description": description,
                    "shot_type": shot.shot_type,
                    "source_type": source_type,
                    "ui_visible": ui_visible,
                    "asset_id": asset_id,
                    "source_span": span_dict,
                    "gen_prompt": gen_prompt,
                    "transition": transition,
                    "subtitle_segment_idx": shot.subtitle_segment_idx,
                    "audio": shot.audio.model_dump(mode="json"),
                }
            )

        bgm_ref = str(form.get("bgm_ref") or "").strip() or None
        new_sb = Storyboard.model_validate({"shots": updated_shots, "bgm_ref": bgm_ref})
        review.edit_payload(
            sr["id"],
            slot="storyboard",
            payload=new_sb.model_dump(mode="json"),
            note=note or "Storyboard edited via Web UI",
        )
    except (ValidationError, PipelineError, ValueError) as exc:
        return _render_stage_error(request, run_id, "S3", exc)

    return RedirectResponse(url=f"/runs/{run_id}/stages/S3", status_code=303)


@router.post("/runs/{run_id}/s4/select")
def s4_select_shot(
    request: Request,
    run_id: str,
    shot_id: str = Form(...),
    candidate_idx: int = Form(...),
) -> Response:
    _require_latest_stage_run(request, run_id, "S4")
    asset_svc = get_asset_bundle_service(request)
    try:
        asset_svc.select_shot(run_id, shot_id.strip(), candidate_idx)
    except (PipelineError, ValueError) as exc:
        return _render_stage_error(request, run_id, "S4", exc)
    return RedirectResponse(url=f"/runs/{run_id}/stages/S4", status_code=303)


@router.post("/runs/{run_id}/s4/upload")
async def s4_upload_shot(
    request: Request,
    run_id: str,
    shot_id: str = Form(...),
    file: UploadFile = File(...),
    note: str = Form(""),
) -> Response:
    _require_latest_stage_run(request, run_id, "S4")
    asset_svc = get_asset_bundle_service(request)
    settings = get_settings(request)
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in _ALLOWED_UPLOAD_EXTENSIONS:
        await file.close()
        allowed = ", ".join(sorted(_ALLOWED_UPLOAD_EXTENSIONS))
        return _render_stage_error(
            request,
            run_id,
            "S4",
            ValueError(f"Unsupported file extension {suffix!r}; allowed: {allowed}"),
            status_code=422,
        )

    max_bytes = int(settings.output.max_file_mb * 1024 * 1024)
    tmp_path: Path | None = None
    try:
        fd, raw_tmp = tempfile.mkstemp(suffix=suffix)
        tmp_path = Path(raw_tmp)
        total_bytes = 0
        with os.fdopen(fd, "wb") as handle:
            while True:
                chunk = await file.read(_UPLOAD_CHUNK_BYTES)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > max_bytes:
                    return _render_stage_error(
                        request,
                        run_id,
                        "S4",
                        ValueError(f"Uploaded file exceeds max size ({settings.output.max_file_mb} MB)"),
                        status_code=413,
                    )
                handle.write(chunk)
        asset_svc.upload_shot(run_id, shot_id.strip(), tmp_path, note=note)
    except (PipelineError, ValueError, OSError) as exc:
        return _render_stage_error(request, run_id, "S4", exc)
    finally:
        await file.close()
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
    return RedirectResponse(url=f"/runs/{run_id}/stages/S4", status_code=303)


@router.post("/runs/{run_id}/s4/regen-shot")
def s4_regen_shot(
    request: Request,
    run_id: str,
    shot_id: str = Form(...),
    feedback_text: str = Form(""),
) -> Response:
    _require_latest_stage_run(request, run_id, "S4")
    asset_svc = get_asset_bundle_service(request)
    try:
        asset_svc.regen_shot(run_id, shot_id.strip(), feedback_text=feedback_text)
    except (PipelineError, ValueError) as exc:
        return _render_stage_error(request, run_id, "S4", exc)
    return RedirectResponse(url=f"/runs/{run_id}/stages/S4", status_code=303)


@router.post("/runs/{run_id}/s4/regen-voiceover")
def s4_regen_voiceover(
    request: Request,
    run_id: str,
    voice: str = Form(""),
    speed: str = Form(""),
) -> Response:
    _require_latest_stage_run(request, run_id, "S4")
    asset_svc = get_asset_bundle_service(request)
    try:
        parsed_speed = float(speed) if speed.strip() else None
        asset_svc.regen_voiceover(
            run_id,
            voice=voice.strip() or None,
            speed=parsed_speed,
        )
    except (PipelineError, ValueError) as exc:
        return _render_stage_error(request, run_id, "S4", exc)
    return RedirectResponse(url=f"/runs/{run_id}/stages/S4", status_code=303)
