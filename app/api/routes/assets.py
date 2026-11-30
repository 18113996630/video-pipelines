from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Any

import yaml
from fastapi import APIRouter, File, Form, Query, Request, Response, UploadFile
from fastapi.responses import RedirectResponse

from app.api.deps import (
    ALLOWED_MEDIA_UPLOAD_EXTENSIONS,
    MEDIA_AUDIO_EXTENSIONS,
    MEDIA_IMAGE_EXTENSIONS,
    MEDIA_VIDEO_EXTENSIONS,
    UploadValidationError,
    build_media_url,
    get_blobs,
    get_db,
    get_lineage,
    get_settings,
    list_product_dirs,
    render_template,
    resolve_project_dir,
    save_upload_to_tempfile,
)
from app.assetlib.loader import import_library, load_library, validate_library
from app.core.errors import AssetValidationError, NotFoundError, PipelineError
from app.core.events import EventRecorder, EventType
from app.storage.repositories import AssetRepo, ProjectRepo

router = APIRouter()

_SAFE_ASSET_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_KIND_EXTENSIONS: dict[str, frozenset[str]] = {
    "recording": MEDIA_VIDEO_EXTENSIONS,
    "screenshot": MEDIA_IMAGE_EXTENSIONS,
    "image": MEDIA_IMAGE_EXTENSIONS,
    "frame_overlay": MEDIA_IMAGE_EXTENSIONS,
    "audio_bgm": MEDIA_AUDIO_EXTENSIONS,
    "audio_sfx": MEDIA_AUDIO_EXTENSIONS,
}
_MEDIA_KINDS = tuple(_KIND_EXTENSIONS.keys())
_LICENSE_STATUSES = ("owned", "licensed", "cc0", "unknown")


def _select_product_dir(request: Request, project_param: str | None) -> Path | None:
    settings = get_settings(request)
    db = get_db(request)
    if project_param is not None:
        target_name = project_param.strip()
        if not target_name:
            raise NotFoundError("project parameter must not be empty")
        proj_row = db.query_one(
            "SELECT * FROM project WHERE id = ? OR LOWER(name) = LOWER(?)",
            (target_name, target_name),
        )
        if proj_row is not None:
            return resolve_project_dir(settings, str(proj_row["name"]))
        return resolve_project_dir(settings, target_name)

    first_proj = db.query_one("SELECT name FROM project ORDER BY created_at DESC LIMIT 1")
    if first_proj is not None:
        try:
            return resolve_project_dir(settings, str(first_proj["name"]))
        except NotFoundError:
            pass
    return resolve_project_dir(settings, None)


def _build_assets_context(
    request: Request,
    project_param: str | None = None,
    *,
    error_message: str | None = None,
) -> dict[str, Any]:
    settings = get_settings(request)
    db = get_db(request)
    product_dirs = list_product_dirs(settings)
    product_dir: Path | None = None
    try:
        product_dir = _select_product_dir(request, project_param)
    except NotFoundError as exc:
        error_message = error_message or str(exc)

    library = None
    issues = []
    db_project = None
    media_items: list[dict[str, Any]] = []

    if product_dir is not None:
        try:
            library = load_library(product_dir)
            issues = validate_library(library, product_dir)
        except AssetValidationError as exc:
            error_message = error_message or str(exc)

    if library is not None:
        db_project = db.query_one(
            "SELECT * FROM project WHERE LOWER(name) = LOWER(?)",
            (library.product.name,),
        )
        version_by_key: dict[str, int] = {}
        if db_project is not None:
            rows = db.query(
                """SELECT a.key, MAX(av.version) AS latest_version
                   FROM asset a
                   JOIN asset_version av ON av.asset_id = a.id
                   WHERE a.project_id = ? AND a.kind = 'media'
                   GROUP BY a.key""",
                (db_project["id"],),
            )
            version_by_key = {str(r["key"]): int(r["latest_version"]) for r in rows}

        for item in library.media:
            disk_path = product_dir / item.file_ref
            media_items.append(
                {
                    "item": item,
                    "url": build_media_url(settings, str(disk_path)),
                    "exists": disk_path.is_file(),
                    "version": version_by_key.get(item.id),
                }
            )

    return {
        "product_dirs": product_dirs,
        "selected_product": product_dir.name if product_dir is not None else "",
        "product_dir": product_dir,
        "db_project": db_project,
        "library": library,
        "media_items": media_items,
        "issues": issues,
        "media_kinds": _MEDIA_KINDS,
        "license_statuses": _LICENSE_STATUSES,
        "error_message": error_message,
    }


def _restore_files(
    media_yaml_path: Path,
    media_yaml_backup: str,
    target_path: Path,
    target_backup: bytes | None,
) -> None:
    media_yaml_path.write_text(media_yaml_backup, encoding="utf-8")
    if target_backup is None:
        target_path.unlink(missing_ok=True)
    else:
        target_path.write_bytes(target_backup)


@router.get("/assets")
def assets_page(
    request: Request,
    project: str | None = Query(default=None),
) -> Response:
    ctx = _build_assets_context(request, project)
    status_code = 404 if project is not None and ctx["product_dir"] is None else 200
    return render_template(request, "assets.html", ctx, status_code=status_code)


@router.post("/assets/upload")
async def upload_asset(
    request: Request,
    project: str = Form(""),
    id: str = Form(...),
    kind: str = Form(...),
    license_status: str = Form(...),
    tags: str = Form(""),
    authorization_note: str = Form(""),
    file: UploadFile = File(...),
) -> Response:
    settings = get_settings(request)
    db = get_db(request)
    blobs = get_blobs(request)
    lineage = get_lineage(request)

    asset_key = id.strip()
    selected_project: str | None = project.strip() if project.strip() else None

    def _err(msg: str, status_code: int = 422) -> Response:
        ctx = _build_assets_context(request, selected_project, error_message=msg)
        return render_template(request, "assets.html", ctx, status_code=status_code)

    if not _SAFE_ASSET_ID_RE.match(asset_key):
        await file.close()
        return _err("Asset id must match ^[A-Za-z0-9_-]+$ (letters, digits, '_' or '-')")

    if kind not in _KIND_EXTENSIONS:
        await file.close()
        return _err(f"Unsupported media kind: {kind!r}")

    if license_status not in _LICENSE_STATUSES:
        await file.close()
        return _err(f"Unsupported license_status: {license_status!r}")

    try:
        product_dir = _select_product_dir(request, selected_project)
    except NotFoundError as exc:
        await file.close()
        return _err(str(exc), status_code=404)

    if product_dir is None:
        await file.close()
        return _err("No product asset directory found", status_code=404)

    max_bytes = int(settings.output.max_file_mb * 1024 * 1024)
    tmp_path: Path | None = None
    try:
        tmp_path = await save_upload_to_tempfile(
            file,
            allowed_extensions=ALLOWED_MEDIA_UPLOAD_EXTENSIONS,
            max_bytes=max_bytes,
            max_file_mb=settings.output.max_file_mb,
        )
        suffix = tmp_path.suffix.lower()
        allowed_for_kind = _KIND_EXTENSIONS[kind]
        if suffix not in allowed_for_kind:
            allowed_str = ", ".join(sorted(allowed_for_kind))
            return _err(f"File extension {suffix!r} does not match kind {kind!r}; expected: {allowed_str}")

        files_dir = product_dir / "files"
        files_dir.mkdir(parents=True, exist_ok=True)
        rel_file_ref = f"files/{asset_key}{suffix}"
        target_path = (product_dir / rel_file_ref).resolve()
        if not target_path.is_relative_to(product_dir.resolve()):
            return _err("Resolved file_ref escapes product directory")

        media_yaml_path = product_dir / "media.yaml"
        media_yaml_backup = media_yaml_path.read_text(encoding="utf-8")
        target_backup = target_path.read_bytes() if target_path.exists() else None

        raw_yaml = yaml.safe_load(media_yaml_backup)
        if not isinstance(raw_yaml, dict) or not isinstance(raw_yaml.get("media"), list):
            return _err("Invalid media.yaml structure")

        parsed_tags = [t.strip() for t in tags.replace("，", ",").split(",") if t.strip()]
        auth_note = authorization_note.strip() or None

        existing_entry: dict[str, Any] | None = None
        for entry in raw_yaml["media"]:
            if isinstance(entry, dict) and entry.get("id") == asset_key:
                existing_entry = entry
                break

        new_entry: dict[str, Any] = {
            "id": asset_key,
            "kind": kind,
            "file_ref": rel_file_ref,
            "tags": parsed_tags,
            "license_status": license_status,
        }
        if existing_entry is not None:
            for opt_key in ("duration_s", "resolution"):
                if existing_entry.get(opt_key) is not None:
                    new_entry[opt_key] = existing_entry[opt_key]
        if auth_note is not None:
            new_entry["authorization_note"] = auth_note

        if existing_entry is not None:
            idx = raw_yaml["media"].index(existing_entry)
            raw_yaml["media"][idx] = new_entry
        else:
            raw_yaml["media"].append(new_entry)

        shutil.copyfile(tmp_path, target_path)
        media_yaml_path.write_text(
            yaml.safe_dump(raw_yaml, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )

        try:
            library = load_library(product_dir)
            issues = validate_library(library, product_dir)
            errors = [i for i in issues if i.severity == "error"]
            if errors:
                raise AssetValidationError("; ".join(f"{e.code}: {e.message}" for e in errors))

            with db.transaction():
                projects = ProjectRepo(db)
                proj_row = db.query_one(
                    "SELECT * FROM project WHERE LOWER(name) = LOWER(?)",
                    (library.product.name,),
                )
                project_id = (
                    str(proj_row["id"])
                    if proj_row is not None
                    else projects.create(
                        library.product.name, "asset:product:profile", "asset:brand:brand"
                    )
                )
                result = import_library(db, project_id, library, product_dir, blobs)
                asset_row = AssetRepo(db).get_by_key(project_id, "media", asset_key)
                if asset_row is None:
                    raise NotFoundError(f"imported media asset not found: {asset_key}")
                asset_db_id = str(asset_row["id"])
                new_version = 1
                changed = False
                for e_kind, e_key, e_ver, e_changed in result.entries:
                    if e_kind == "media" and e_key == asset_key:
                        new_version = e_ver
                        changed = e_changed
                        break

                EventRecorder(db, actor=settings.actor).record(
                    EventType.ASSET_UPLOADED,
                    actor=settings.actor,
                    payload={
                        "project_id": project_id,
                        "asset_id": asset_db_id,
                        "asset_key": asset_key,
                        "kind": kind,
                        "version": new_version,
                        "changed": changed,
                        "file_ref": rel_file_ref,
                    },
                )
                if new_version > 1 and changed:
                    lineage.cascade_stale_for_asset(asset_db_id, new_version, actor=settings.actor)
        except Exception as exc:
            _restore_files(media_yaml_path, media_yaml_backup, target_path, target_backup)
            err_status = (
                422
                if isinstance(exc, (AssetValidationError, PipelineError, ValueError, yaml.YAMLError))
                else 500
            )
            return _err(f"Asset import failed: {exc}", status_code=err_status)

    except UploadValidationError as exc:
        return _err(str(exc), status_code=exc.status_code)
    except (PipelineError, ValueError, OSError, yaml.YAMLError) as exc:
        return _err(str(exc), status_code=422)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)

    return RedirectResponse(url=f"/assets?project={product_dir.name}", status_code=303)
