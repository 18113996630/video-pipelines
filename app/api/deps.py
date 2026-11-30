from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from app.assetlib.loader import load_library
from app.assetlib.models import AssetLibrary
from app.core.config import Settings
from app.core.errors import AssetValidationError
from app.orchestrator.executor import Executor
from app.services.export import ExportService
from app.services.lineage import LineageService
from app.services.orchestrator import PipelineOrchestrator
from app.services.review import ReviewService
from app.services.s4_assets import AssetBundleService
from app.storage.artifact_store import ArtifactStore
from app.storage.blob_store import BlobStore
from app.storage.db import Database

API_DIR = Path(__file__).resolve().parent
STATIC_DIR = API_DIR / "static"
TEMPLATES_DIR = API_DIR / "templates"

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_db(request: Request) -> Database:
    return request.app.state.db


def get_store(request: Request) -> ArtifactStore:
    return request.app.state.store


def get_blobs(request: Request) -> BlobStore:
    return request.app.state.blobs


def get_review(request: Request) -> ReviewService:
    return request.app.state.review


def get_lineage(request: Request) -> LineageService:
    return request.app.state.lineage


def get_orchestrator(request: Request) -> PipelineOrchestrator:
    return request.app.state.orchestrator


def get_executor(request: Request) -> Executor:
    return request.app.state.executor


def get_asset_bundle_service(request: Request) -> AssetBundleService:
    settings = get_settings(request)
    return AssetBundleService(
        settings=settings,
        db=get_db(request),
        artifact_store=get_store(request),
        blobs=get_blobs(request),
        actor=settings.actor,
    )


def get_export_service(request: Request) -> ExportService:
    settings = get_settings(request)
    return ExportService(
        settings=settings,
        db=get_db(request),
        artifact_store=get_store(request),
        blobs=get_blobs(request),
        actor=settings.actor,
    )


def get_scope_roots(settings: Settings) -> dict[str, Path]:
    """Return the allowlisted media scope roots mapped to configured directories."""
    return {
        "artifacts": settings.data_path("artifacts"),
        "media": settings.data_path("media"),
        "exports": settings.data_path("exports"),
        "assets": settings.paths.assets_dir,
    }


def build_media_url(settings: Settings, path_str: str | None) -> str:
    """Map an on-disk path under an allowlisted root to a /media/{scope}/{relpath} URL."""
    if not path_str:
        return ""
    raw_path = Path(path_str)
    roots = get_scope_roots(settings)

    candidates = [raw_path.resolve()]
    if not raw_path.is_absolute():
        candidates.append((settings.paths.data_dir / raw_path).resolve())
        candidates.append((settings.paths.assets_dir / raw_path).resolve())

    for candidate in candidates:
        for scope, root in roots.items():
            root_resolved = root.resolve()
            if candidate.is_relative_to(root_resolved) and candidate != root_resolved:
                rel = candidate.relative_to(root_resolved).as_posix()
                return f"/media/{scope}/{rel}"
    return ""


def load_project_library(settings: Settings, project_name: str | None = None) -> AssetLibrary | None:
    """Locate and load an AssetLibrary for a project name or first available product folder."""
    assets_dir = Path(settings.paths.assets_dir)
    candidates: list[Path] = []
    if project_name:
        candidates.extend(
            [
                assets_dir / project_name.lower(),
                assets_dir / project_name,
                assets_dir / "products" / project_name.lower(),
                assets_dir / "products" / project_name,
            ]
        )
    if assets_dir.exists():
        for child in sorted(assets_dir.iterdir()):
            if child.is_dir() and (child / "profile.yaml").exists():
                candidates.append(child)
    for candidate in candidates:
        if candidate.exists() and (candidate / "profile.yaml").exists():
            try:
                return load_library(candidate)
            except (OSError, AssetValidationError):
                continue
    return None


def safe_redirect_target(target: str | None, fallback: str) -> str:
    """Restrict post-action redirects to local relative paths."""
    if (
        target
        and target.startswith("/")
        and not target.startswith(("//", "/\\"))
        and "\\" not in target
    ):
        return target
    return fallback


def format_json_pretty(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)


def render_template(
    request: Request,
    template_name: str,
    context: dict[str, Any],
    *,
    status_code: int = 200,
) -> HTMLResponse:
    """Render a Jinja2 template with common helpers injected into context."""
    settings = get_settings(request)
    ctx = {
        "request": request,
        "settings": settings,
        "media_url": lambda p: build_media_url(settings, p),
        "to_json": format_json_pretty,
        **context,
    }
    return templates.TemplateResponse(request, template_name, ctx, status_code=status_code)
