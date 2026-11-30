from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from fastapi import Request, UploadFile
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from app.assetlib.loader import load_library
from app.assetlib.models import AssetLibrary
from app.core.config import Settings
from app.core.errors import AssetValidationError, NotFoundError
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

MEDIA_VIDEO_EXTENSIONS = frozenset({".mp4", ".mov", ".webm", ".mkv"})
MEDIA_IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp"})
MEDIA_AUDIO_EXTENSIONS = frozenset({".wav", ".mp3", ".m4a"})
S4_ALLOWED_UPLOAD_EXTENSIONS = MEDIA_VIDEO_EXTENSIONS | MEDIA_IMAGE_EXTENSIONS
ALLOWED_MEDIA_UPLOAD_EXTENSIONS = (
    MEDIA_VIDEO_EXTENSIONS | MEDIA_IMAGE_EXTENSIONS | MEDIA_AUDIO_EXTENSIONS
)
UPLOAD_CHUNK_BYTES = 1024 * 1024

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


class UploadValidationError(ValueError):
    """Raised when an uploaded file fails extension allowlist or size bounds."""

    def __init__(self, message: str, *, status_code: int = 422) -> None:
        super().__init__(message)
        self.status_code = status_code


async def save_upload_to_tempfile(
    file: UploadFile,
    *,
    allowed_extensions: frozenset[str],
    max_bytes: int,
    max_file_mb: float | None = None,
    chunk_bytes: int = UPLOAD_CHUNK_BYTES,
) -> Path:
    """Validate extension, stream uploaded bytes into a bounded temp file, and return its path."""
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in allowed_extensions:
        await file.close()
        allowed = ", ".join(sorted(allowed_extensions))
        raise UploadValidationError(
            f"Unsupported file extension {suffix!r}; allowed: {allowed}",
            status_code=422,
        )

    tmp_path: Path | None = None
    try:
        fd, raw_tmp = tempfile.mkstemp(suffix=suffix)
        tmp_path = Path(raw_tmp)
        total_bytes = 0
        with os.fdopen(fd, "wb") as handle:
            while True:
                chunk = await file.read(chunk_bytes)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > max_bytes:
                    limit_label = (
                        f"{max_file_mb} MB" if max_file_mb is not None else f"{max_bytes} bytes"
                    )
                    raise UploadValidationError(
                        f"Uploaded file exceeds max size ({limit_label})",
                        status_code=413,
                    )
                handle.write(chunk)
        return tmp_path
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise
    finally:
        await file.close()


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


def _is_contained_product_dir(candidate: Path, assets_root: Path, products_root: Path) -> bool:
    try:
        resolved = candidate.resolve()
    except OSError:
        return False
    return (
        resolved.is_relative_to(assets_root)
        and resolved != assets_root
        and resolved != products_root
    )


def list_product_dirs(settings: Settings) -> list[Path]:
    """List available product asset directories containing profile.yaml."""
    assets_dir = Path(settings.paths.assets_dir)
    if not assets_dir.exists():
        return []
    assets_root = assets_dir.resolve()
    products_root = (assets_root / "products").resolve()
    dirs: list[Path] = []
    for base in (assets_dir, assets_dir / "products"):
        if not base.exists():
            continue
        for child in sorted(base.iterdir()):
            if (
                child.is_dir()
                and _is_contained_product_dir(child, assets_root, products_root)
                and (child / "profile.yaml").exists()
                and child not in dirs
            ):
                dirs.append(child)
    return dirs


def resolve_project_dir(settings: Settings, project_name: str | None = None) -> Path | None:
    """Resolve a contained product directory; raise NotFoundError if an explicit name is missing or invalid."""
    assets_dir = Path(settings.paths.assets_dir)
    assets_root = assets_dir.resolve()
    products_root = (assets_root / "products").resolve()

    cleaned = (project_name or "").strip()
    if cleaned:
        if "/" in cleaned or "\\" in cleaned or ".." in cleaned:
            raise NotFoundError(f"project asset directory not found: {project_name}")
        candidates = [
            assets_dir / cleaned.lower(),
            assets_dir / cleaned,
            assets_dir / "products" / cleaned.lower(),
            assets_dir / "products" / cleaned,
        ]
        for candidate in candidates:
            if (
                _is_contained_product_dir(candidate, assets_root, products_root)
                and candidate.is_dir()
                and (candidate / "profile.yaml").exists()
            ):
                return candidate.resolve()
        raise NotFoundError(f"project asset directory not found: {project_name}")

    for candidate in list_product_dirs(settings):
        if _is_contained_product_dir(candidate, assets_root, products_root):
            return candidate.resolve()
    return None


def load_project_library(settings: Settings, project_name: str | None = None) -> AssetLibrary | None:
    """Locate and load an AssetLibrary for a project name or first available product folder."""
    try:
        product_dir = resolve_project_dir(settings, project_name)
    except NotFoundError:
        return None
    if product_dir is None:
        return None
    try:
        return load_library(product_dir)
    except (OSError, AssetValidationError):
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
