from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from pathlib import Path
from typing import Any

from app.assetlib.loader import load_library
from app.assetlib.models import AssetLibrary, MediaAsset
from app.core.config import Settings
from app.core.errors import AssetValidationError, NotFoundError, StorageError
from app.core.events import EventRecorder, EventType
from app.core.ids import new_trace_id
from app.core.media import extract_frame
from app.core.util import utc_now_iso
from app.stages.models import (
    AssetBundle,
    ComposedVideo,
    ExportManifest,
    ExportVideoBundle,
    Storyboard,
)
from app.storage.artifact_store import ArtifactStore
from app.storage.blob_store import BlobStore
from app.storage.db import Database
from app.storage.repositories import ProjectRepo, RunRepo, StageRunRepo


def _parse_json(raw: Any, default: Any) -> Any:
    if raw is None:
        return default
    if isinstance(raw, (dict, list)):
        return raw
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return default
    return default


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


class ExportService:
    """Materializes final S7 video package, cover candidates, and full-lineage manifest."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        artifact_store: ArtifactStore,
        blobs: BlobStore,
        actor: str = "owner",
    ) -> None:
        self._settings = settings
        self._db = db
        self._store = artifact_store
        self._blobs = blobs
        self._actor = actor

    def _get_active_artifact_row(self, run_id: str, stage_key: str, slot: str) -> sqlite3.Row:
        row = self._db.query_one(
            "SELECT * FROM artifact WHERE run_id = ? AND stage_key = ? AND slot = ?",
            (run_id, stage_key, slot),
        )
        if row is None or int(row["active_version"]) <= 0:
            raise NotFoundError(f"missing active artifact for {run_id} {stage_key}/{slot}")
        return row

    def _read_optional_active_json(self, run_id: str, stage_key: str, slot: str) -> dict[str, Any] | None:
        row = self._db.query_one(
            "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = ? AND slot = ?",
            (run_id, stage_key, slot),
        )
        if row is None or int(row["active_version"]) <= 0:
            return None
        payload = self._store.read_json(row["id"], int(row["active_version"]))
        return payload if isinstance(payload, dict) else None

    def _load_project_library(self, project_name: str) -> AssetLibrary | None:
        assets_dir = Path(self._settings.paths.assets_dir)
        candidates = [
            assets_dir / project_name.lower(),
            assets_dir / project_name,
            assets_dir / "products" / project_name.lower(),
            assets_dir / "products" / project_name,
        ]
        for candidate in candidates:
            if candidate.exists() and (candidate / "profile.yaml").exists():
                try:
                    return load_library(candidate)
                except (OSError, AssetValidationError):
                    return None
        return None

    def _artifact_node_info(self, artifact_id: str, version: int) -> dict[str, Any]:
        art = self._db.query_one("SELECT * FROM artifact WHERE id = ?", (artifact_id,))
        ver = self._db.query_one(
            "SELECT * FROM artifact_version WHERE artifact_id = ? AND version = ?",
            (artifact_id, version),
        )
        node: dict[str, Any] = {
            "type": "artifact",
            "id": artifact_id,
            "version": version,
        }
        if art is not None:
            node["stage_key"] = art["stage_key"]
            node["slot"] = art["slot"]
            node["kind"] = art["kind"]
        if ver is not None:
            node["sha256"] = ver["sha256"]
            node["created_by_type"] = ver["created_by_type"]
            node["created_by"] = ver["created_by"]
            node["stage_run_id"] = ver["stage_run_id"]
            node["created_at"] = ver["created_at"]
        return node

    def _asset_node_info(self, asset_id: str, version: int) -> dict[str, Any]:
        asset = self._db.query_one("SELECT * FROM asset WHERE id = ?", (asset_id,))
        ver = self._db.query_one(
            "SELECT * FROM asset_version WHERE asset_id = ? AND version = ?",
            (asset_id, version),
        )
        node: dict[str, Any] = {
            "type": "asset",
            "id": asset_id,
            "version": version,
        }
        if asset is not None:
            node["kind"] = asset["kind"]
            node["key"] = asset["key"]
        if ver is not None:
            payload = _parse_json(ver["payload"], {})
            node["content_hash"] = ver["content_hash"]
            node["blob_sha"] = ver["blob_sha"]
            node["file_ref"] = ver["file_ref"]
            if isinstance(payload, dict):
                if "license_status" in payload:
                    node["license_status"] = payload["license_status"]
                if "authorization_status" in payload:
                    node["authorization_status"] = payload["authorization_status"]
                if "kind" in payload:
                    node["media_kind"] = payload["kind"]
        return node

    def build_lineage_tree(self, artifact_id: str, version: int) -> dict[str, Any]:
        """Trace upstream lineage edges upward using a recursive SQLite CTE and enrich nodes."""
        self._store.get_artifact(artifact_id)
        ver_exists = self._db.query_one(
            "SELECT 1 FROM artifact_version WHERE artifact_id = ? AND version = ?",
            (artifact_id, version),
        )
        if ver_exists is None:
            raise NotFoundError(f"version not found: {artifact_id} v{version}")

        edge_rows = self._db.query(
            """WITH RECURSIVE upstream(node_type, node_id, node_version) AS (
                SELECT 'artifact', ?, ?
                UNION
                SELECT le.parent_type, le.parent_id, le.parent_version
                FROM lineage_edge le
                JOIN upstream up
                  ON le.child_artifact_id = up.node_id
                 AND le.child_version = up.node_version
                WHERE up.node_type = 'artifact'
            )
            SELECT DISTINCT
                le.parent_type,
                le.parent_id,
                le.parent_version,
                le.child_artifact_id,
                le.child_version
            FROM lineage_edge le
            JOIN upstream up
              ON le.child_artifact_id = up.node_id
             AND le.child_version = up.node_version
            WHERE up.node_type = 'artifact'
            ORDER BY le.child_artifact_id, le.child_version, le.parent_type, le.parent_id, le.parent_version""",
            (artifact_id, version),
        )

        parents_by_child: dict[tuple[str, int], list[tuple[str, str, int]]] = {}
        for row in edge_rows:
            child_key = (row["child_artifact_id"], int(row["child_version"]))
            parents_by_child.setdefault(child_key, []).append(
                (row["parent_type"], row["parent_id"], int(row["parent_version"]))
            )

        node_cache: dict[tuple[str, str, int], dict[str, Any]] = {}

        def _get_node_meta(node_type: str, node_id: str, node_version: int) -> dict[str, Any]:
            cache_key = (node_type, node_id, node_version)
            if cache_key not in node_cache:
                if node_type == "artifact":
                    node_cache[cache_key] = self._artifact_node_info(node_id, node_version)
                elif node_type == "asset":
                    node_cache[cache_key] = self._asset_node_info(node_id, node_version)
                else:
                    node_cache[cache_key] = {
                        "type": node_type,
                        "id": node_id,
                        "version": node_version,
                    }
            return dict(node_cache[cache_key])

        def _expand(
            node_type: str,
            node_id: str,
            node_version: int,
            path: frozenset[tuple[str, str, int]],
        ) -> dict[str, Any]:
            key = (node_type, node_id, node_version)
            node = _get_node_meta(node_type, node_id, node_version)
            if key in path:
                node["cycle"] = True
                node["parents"] = []
                return node
            if node_type != "artifact":
                node["parents"] = []
                return node
            next_path = path | {key}
            parent_refs = parents_by_child.get((node_id, node_version), [])
            node["parents"] = [
                _expand(parent_type, parent_id, parent_version, next_path)
                for parent_type, parent_id, parent_version in parent_refs
            ]
            return node

        return _expand("artifact", artifact_id, version, frozenset())

    def _collect_asset_sources(
        self,
        *,
        project_id: str,
        project_name: str,
        lineage_tree: dict[str, Any],
        storyboard: Storyboard,
        bundle: AssetBundle | None,
    ) -> list[dict[str, Any]]:
        library = self._load_project_library(project_name)
        media_by_key: dict[str, MediaAsset] = (
            {item.id: item for item in library.media} if library is not None else {}
        )

        sources_by_key: dict[tuple[str, int | None], dict[str, Any]] = {}
        seen_keys: set[str] = set()

        def _record_entry(
            *,
            asset_id: str | None,
            key: str,
            kind: str | None,
            version: int | None,
            content_hash: str | None,
            blob_sha: str | None,
            file_ref: str | None,
            license_status: str | None,
            authorization_note: str | None,
        ) -> None:
            media_item = media_by_key.get(key)
            eff_license = license_status or (media_item.license_status if media_item else None)
            eff_note = authorization_note or (media_item.authorization_note if media_item else None)
            eff_file_ref = file_ref or (media_item.file_ref if media_item else None)
            eff_kind = kind or (media_item.kind if media_item else None)
            entry_id = asset_id or key
            dedup_key = (entry_id, version)
            sources_by_key[dedup_key] = {
                "asset_id": entry_id,
                "key": key,
                "kind": eff_kind,
                "version": version,
                "content_hash": content_hash,
                "blob_sha": blob_sha,
                "file_ref": eff_file_ref,
                "license_status": eff_license,
                "authorization_note": eff_note,
            }
            seen_keys.add(key)

        def _record_from_db_rows(
            asset_row: sqlite3.Row | None,
            ver_row: sqlite3.Row | None,
            *,
            fallback_id: str,
            fallback_version: int | None,
        ) -> None:
            payload = _parse_json(ver_row["payload"], {}) if ver_row is not None else {}
            if not isinstance(payload, dict):
                payload = {}
            key = str(asset_row["key"]) if asset_row is not None else fallback_id
            kind = payload.get("kind") or (asset_row["kind"] if asset_row is not None else None)
            _record_entry(
                asset_id=str(asset_row["id"]) if asset_row is not None else fallback_id,
                key=key,
                kind=kind,
                version=int(ver_row["version"]) if ver_row is not None else fallback_version,
                content_hash=ver_row["content_hash"] if ver_row is not None else None,
                blob_sha=ver_row["blob_sha"] if ver_row is not None else None,
                file_ref=ver_row["file_ref"] if ver_row is not None else None,
                license_status=payload.get("license_status"),
                authorization_note=payload.get("authorization_note"),
            )

        def _walk_tree(node: dict[str, Any]) -> None:
            if node.get("type") == "asset":
                asset_id = str(node["id"])
                version = int(node["version"])
                asset_row = self._db.query_one("SELECT * FROM asset WHERE id = ?", (asset_id,))
                ver_row = self._db.query_one(
                    "SELECT * FROM asset_version WHERE asset_id = ? AND version = ?",
                    (asset_id, version),
                )
                _record_from_db_rows(
                    asset_row,
                    ver_row,
                    fallback_id=asset_id,
                    fallback_version=version,
                )
            for parent in node.get("parents", []):
                _walk_tree(parent)

        _walk_tree(lineage_tree)

        referenced_keys: list[str] = []
        for shot in storyboard.shots:
            if shot.asset_id:
                referenced_keys.append(shot.asset_id)
        if storyboard.bgm_ref:
            referenced_keys.append(storyboard.bgm_ref)
        if bundle is not None:
            for sel in bundle.selections.values():
                if sel.asset_ref:
                    referenced_keys.append(sel.asset_ref)
            for clip in bundle.clips.values():
                if clip.asset_id:
                    referenced_keys.append(clip.asset_id)

        for ref_key in referenced_keys:
            if ref_key in seen_keys:
                continue
            asset_row = self._db.query_one(
                "SELECT * FROM asset WHERE project_id = ? AND key = ? ORDER BY created_at DESC LIMIT 1",
                (project_id, ref_key),
            )
            if asset_row is not None:
                ver_row = self._db.query_one(
                    "SELECT * FROM asset_version WHERE asset_id = ? ORDER BY version DESC LIMIT 1",
                    (asset_row["id"],),
                )
                _record_from_db_rows(
                    asset_row,
                    ver_row,
                    fallback_id=str(asset_row["id"]),
                    fallback_version=None,
                )
            elif ref_key in media_by_key:
                _record_entry(
                    asset_id=None,
                    key=ref_key,
                    kind=None,
                    version=None,
                    content_hash=None,
                    blob_sha=None,
                    file_ref=None,
                    license_status=None,
                    authorization_note=None,
                )

        return sorted(sources_by_key.values(), key=lambda item: (str(item["key"]), str(item["asset_id"])))

    def _collect_model_calls(self, run_id: str) -> list[dict[str, Any]]:
        rows = self._db.query(
            """SELECT DISTINCT mc.*, sr.stage_key AS stage_key, sr.attempt AS attempt
            FROM model_call mc
            LEFT JOIN stage_run sr ON sr.id = mc.stage_run_id
            LEFT JOIN artifact a ON a.id = mc.artifact_id
            WHERE sr.run_id = ? OR a.run_id = ?
            ORDER BY mc.created_at, mc.rowid""",
            (run_id, run_id),
        )
        calls: list[dict[str, Any]] = []
        for row in rows:
            calls.append(
                {
                    "id": row["id"],
                    "stage_run_id": row["stage_run_id"],
                    "stage_key": row["stage_key"],
                    "attempt": int(row["attempt"]) if row["attempt"] is not None else None,
                    "artifact_id": row["artifact_id"],
                    "provider": row["provider"],
                    "model": row["model"],
                    "model_version": row["model_version"],
                    "params": _parse_json(row["params"], {}),
                    "prompt_template_id": row["prompt_template_id"],
                    "prompt_template_version": row["prompt_template_version"],
                    "prompt_template_hash": row["prompt_template_hash"],
                    "rendered_prompt_blob": row["rendered_prompt_blob"],
                    "input_digest": row["input_digest"],
                    "output_digest": row["output_digest"],
                    "usage": _parse_json(row["usage"], None),
                    "cost_cny": float(row["cost_cny"] or 0.0),
                    "duration_ms": row["duration_ms"],
                    "cache_hit": bool(row["cache_hit"]),
                    "error": _parse_json(row["error"], None),
                    "created_at": row["created_at"],
                }
            )
        return calls

    def _collect_reviews(self, run_id: str) -> list[dict[str, Any]]:
        rows = self._db.query(
            """SELECT r.*, sr.stage_key AS stage_key, sr.attempt AS attempt
            FROM review r
            JOIN stage_run sr ON sr.id = r.stage_run_id
            WHERE sr.run_id = ?
            ORDER BY r.created_at, r.rowid""",
            (run_id,),
        )
        reviews: list[dict[str, Any]] = []
        for row in rows:
            reviews.append(
                {
                    "id": row["id"],
                    "stage_run_id": row["stage_run_id"],
                    "stage_key": row["stage_key"],
                    "attempt": int(row["attempt"]),
                    "artifact_id": row["artifact_id"],
                    "artifact_version": (
                        int(row["artifact_version"]) if row["artifact_version"] is not None else None
                    ),
                    "actor": row["actor"],
                    "action": row["action"],
                    "reason_code": row["reason_code"],
                    "reason_text": row["reason_text"],
                    "rollback_to": row["rollback_to"],
                    "before_ref": row["before_ref"],
                    "after_ref": row["after_ref"],
                    "note": row["note"],
                    "created_at": row["created_at"],
                }
            )
        return reviews

    def export_run(
        self,
        run_id: str,
        out_dir: Path | None = None,
    ) -> tuple[ExportVideoBundle, ExportManifest]:
        """Materialize final.mp4, cover frames, and full-lineage manifest.json for a run."""
        run_row = RunRepo(self._db).get(run_id)
        project_id = str(run_row["project_id"])
        project_row = ProjectRepo(self._db).get(project_id)
        project_name = str(project_row["name"])

        composed_art = self._get_active_artifact_row(run_id, "S5", "composed_video")
        composed_version = int(composed_art["active_version"])
        composed = ComposedVideo.model_validate(
            self._store.read_json(composed_art["id"], composed_version)
        )

        script_art = self._get_active_artifact_row(run_id, "S2", "script")
        script_version = int(script_art["active_version"])

        storyboard_art = self._get_active_artifact_row(run_id, "S3", "storyboard")
        storyboard_version = int(storyboard_art["active_version"])
        storyboard = Storyboard.model_validate(
            self._store.read_json(storyboard_art["id"], storyboard_version)
        )

        brief_payload = self._read_optional_active_json(run_id, "S0", "brief")
        platform = str((brief_payload or {}).get("platform") or "douyin")

        bundle_payload = self._read_optional_active_json(run_id, "S4", "asset_bundle")
        asset_bundle = AssetBundle.model_validate(bundle_payload) if bundle_payload is not None else None

        source_video = Path(composed.final_path)
        if not source_video.is_file():
            raise NotFoundError(f"composed final video not found: {source_video}")

        export_dir = Path(out_dir) if out_dir is not None else self._settings.data_path("exports", run_id)
        export_dir.mkdir(parents=True, exist_ok=True)
        target_video = export_dir / "final.mp4"
        if source_video.resolve() != target_video.resolve():
            shutil.copy2(source_video, target_video)

        copied_sha = _sha256_file(target_video)
        if copied_sha != composed.final_blob_sha:
            raise StorageError(
                f"exported video sha256 mismatch: expected {composed.final_blob_sha}, got {copied_sha}"
            )

        covers_dir = export_dir / "covers"
        covers_dir.mkdir(parents=True, exist_ok=True)
        duration_s = float(composed.specs.duration_s)
        cover_candidates: list[str] = []
        for idx, fraction in enumerate(self._settings.qc.cover_fractions, start=1):
            t_s = max(0.0, min(duration_s, float(fraction) * duration_s))
            cover_path = covers_dir / f"cover_{idx}.png"
            extract_frame(
                target_video,
                t_s,
                cover_path,
                ffmpeg_binary=self._settings.ffmpeg.binary,
            )
            cover_candidates.append(str(cover_path))

        lineage_tree = self.build_lineage_tree(composed_art["id"], composed_version)
        asset_sources = self._collect_asset_sources(
            project_id=project_id,
            project_name=project_name,
            lineage_tree=lineage_tree,
            storyboard=storyboard,
            bundle=asset_bundle,
        )
        model_calls = self._collect_model_calls(run_id)
        reviews = self._collect_reviews(run_id)
        total_cost_cny = max(0.0, round(sum(float(mc["cost_cny"]) for mc in model_calls), 6))

        manifest_path = export_dir / "manifest.json"
        manifest = ExportManifest(
            run_id=run_id,
            project_id=project_id,
            project_name=project_name,
            exported_at=utc_now_iso(),
            ai_label_declared=composed.compose_plan.ai_label_declared,
            platform=platform,
            video_path=str(target_video),
            video_blob_sha=composed.final_blob_sha,
            cover_candidates=cover_candidates,
            script_version=script_version,
            storyboard_version=storyboard_version,
            asset_sources=asset_sources,
            model_calls=model_calls,
            reviews=reviews,
            lineage_tree=lineage_tree,
            total_cost_cny=total_cost_cny,
        )
        manifest_path.write_text(
            json.dumps(manifest.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        export_bundle = ExportVideoBundle(
            export_dir=str(export_dir),
            video_path=str(target_video),
            video_blob_sha=composed.final_blob_sha,
            cover_candidates=cover_candidates,
            manifest_path=str(manifest_path),
            specs=composed.specs,
        )

        s7_sr = StageRunRepo(self._db).get_latest(run_id, "S7")
        EventRecorder(self._db, actor=self._actor).record(
            EventType.EXPORT,
            run_id=run_id,
            stage_run_id=s7_sr["id"] if s7_sr is not None else None,
            trace_id=s7_sr["trace_id"] if s7_sr is not None else new_trace_id(),
            payload={
                "export_dir": str(export_dir),
                "video_path": str(target_video),
                "video_blob_sha": composed.final_blob_sha,
                "manifest_path": str(manifest_path),
                "cover_candidates": cover_candidates,
                "total_cost_cny": total_cost_cny,
                "ai_label_declared": composed.compose_plan.ai_label_declared,
            },
        )

        return export_bundle, manifest
