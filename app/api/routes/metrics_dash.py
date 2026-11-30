from __future__ import annotations

import datetime as dt
import math
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Form, Request, Response, UploadFile
from fastapi.responses import RedirectResponse
from pydantic import ValidationError

from app.api.deps import (
    UploadValidationError,
    get_db,
    get_settings,
    get_store,
    render_template,
    save_upload_to_tempfile,
)
from app.core.errors import PipelineError
from app.services.dashboard import DashboardService
from app.services.metrics import CsvRowError, CsvValidationError, MetricsService
from app.stages.models import MetricEntry
from app.stages.registry import StageRegistry
from app.storage.repositories import RunRepo

router = APIRouter()

_CSV_EXTENSIONS = frozenset({".csv"})
_PLATFORMS = ("douyin", "xhs", "wechat_channels", "tiktok")


def _parse_optional_int(raw: str, field_name: str) -> int | None:
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        return int(cleaned)
    except ValueError as exc:
        raise ValueError(f"{field_name} must be an integer, got {raw!r}") from exc


def _parse_optional_float(raw: str, field_name: str) -> float | None:
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        value = float(cleaned)
    except ValueError as exc:
        raise ValueError(f"{field_name} must be a number, got {raw!r}") from exc
    if not math.isfinite(value):
        raise ValueError(f"{field_name} must be a finite number, got {raw!r}")
    return value


def _build_metrics_context(
    request: Request,
    *,
    error_message: str | None = None,
    csv_errors: list[CsvRowError] | None = None,
    form_values: dict[str, str] | None = None,
) -> dict[str, Any]:
    db = get_db(request)
    store = get_store(request)
    settings = get_settings(request)

    projects = db.query("SELECT id, name FROM project")
    project_map = {str(p["id"]): str(p["name"]) for p in projects}
    video_rows = db.query(
        """SELECT DISTINCT run_id FROM artifact
           WHERE active_version > 0
             AND ((stage_key = 'S7' AND slot = 'final_video')
               OR (stage_key = 'S5' AND slot = 'composed_video'))"""
    )
    runs_with_video = {str(r["run_id"]) for r in video_rows}

    runs_list = []
    for r in RunRepo(db).list(limit=100):
        rid = str(r["id"])
        runs_list.append(
            {
                "id": rid,
                "project_name": project_map.get(str(r["project_id"]), str(r["project_id"])),
                "status": str(r["status"]),
                "has_video": rid in runs_with_video,
            }
        )

    records = MetricsService(db, store, actor=settings.actor).list_records(limit=200)
    return {
        "runs": runs_list,
        "platforms": _PLATFORMS,
        "records": records,
        "today": dt.date.today().isoformat(),
        "form_values": form_values or {},
        "csv_errors": csv_errors or [],
        "error_message": error_message,
    }


@router.get("/metrics")
def metrics_page(request: Request) -> Response:
    ctx = _build_metrics_context(request)
    return render_template(request, "metrics.html", ctx)


@router.post("/metrics")
def create_metric_entry(
    request: Request,
    run_id: str = Form(...),
    platform: str = Form(...),
    date: str = Form(...),
    impressions: str = Form(""),
    play_3s_rate: str = Form(""),
    completion_rate: str = Form(""),
    ctr: str = Form(""),
    conversions: str = Form(""),
    spend_cny: str = Form(""),
) -> Response:
    db = get_db(request)
    store = get_store(request)
    settings = get_settings(request)
    form_values = {
        "run_id": run_id,
        "platform": platform,
        "date": date,
        "impressions": impressions,
        "play_3s_rate": play_3s_rate,
        "completion_rate": completion_rate,
        "ctr": ctr,
        "conversions": conversions,
        "spend_cny": spend_cny,
    }
    try:
        entry = MetricEntry(
            run_id=run_id.strip(),
            platform=platform.strip(),
            date=date.strip(),
            impressions=_parse_optional_int(impressions, "impressions"),
            play_3s_rate=_parse_optional_float(play_3s_rate, "play_3s_rate"),
            completion_rate=_parse_optional_float(completion_rate, "completion_rate"),
            ctr=_parse_optional_float(ctr, "ctr"),
            conversions=_parse_optional_int(conversions, "conversions"),
            spend_cny=_parse_optional_float(spend_cny, "spend_cny"),
        )
        MetricsService(db, store, actor=settings.actor).ingest_entry(entry)
    except (ValidationError, PipelineError, ValueError) as exc:
        ctx = _build_metrics_context(
            request,
            error_message=str(exc),
            form_values=form_values,
        )
        return render_template(request, "metrics.html", ctx, status_code=422)

    return RedirectResponse(url="/metrics", status_code=303)


@router.post("/metrics/csv")
async def import_metrics_csv(
    request: Request,
    file: UploadFile = File(...),
) -> Response:
    db = get_db(request)
    store = get_store(request)
    settings = get_settings(request)
    max_bytes = int(settings.output.max_file_mb * 1024 * 1024)
    tmp_path: Path | None = None
    try:
        tmp_path = await save_upload_to_tempfile(
            file,
            allowed_extensions=_CSV_EXTENSIONS,
            max_bytes=max_bytes,
            max_file_mb=settings.output.max_file_mb,
        )
        csv_text = tmp_path.read_text(encoding="utf-8")
        MetricsService(db, store, actor=settings.actor).import_csv(csv_text)
    except UploadValidationError as exc:
        ctx = _build_metrics_context(request, error_message=str(exc))
        return render_template(request, "metrics.html", ctx, status_code=exc.status_code)
    except CsvValidationError as exc:
        ctx = _build_metrics_context(
            request,
            error_message=str(exc),
            csv_errors=exc.errors,
        )
        return render_template(request, "metrics.html", ctx, status_code=422)
    except (UnicodeDecodeError, PipelineError, ValueError, OSError) as exc:
        ctx = _build_metrics_context(request, error_message=str(exc))
        return render_template(request, "metrics.html", ctx, status_code=422)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)

    return RedirectResponse(url="/metrics", status_code=303)


@router.get("/dashboard")
def dashboard_page(request: Request) -> Response:
    db = get_db(request)
    store = get_store(request)
    summary = DashboardService(db, store).get_summary()
    stage_names = {s.key: s.name for s in StageRegistry.list_pipeline()}
    return render_template(
        request,
        "dashboard.html",
        {
            "summary": summary,
            "stage_names": stage_names,
        },
    )
