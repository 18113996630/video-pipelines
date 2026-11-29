from __future__ import annotations

import math
import shutil
import sqlite3
import zlib
from pathlib import Path
from typing import Any

from app.assetlib.models import AssetLibrary, MediaAsset
from app.core.config import Settings
from app.core.errors import IllegalTransitionError, NotFoundError, ProviderOutputError, StorageError
from app.core.events import EventRecorder, EventType
from app.core.ffmpeg import resolve_ffmpeg
from app.core.media import probe_media, run_media_tool
from app.core.state_machine import StageStatus, validate_transition
from app.providers.registry import ProviderRegistry
from app.providers.runtime import CallContext
from app.services.lineage import LineageService
from app.stages.base import StageContext
from app.stages.models import (
    AssetBundle,
    RecordingClip,
    Script,
    SegmentTiming,
    Shot,
    ShotCandidate,
    ShotSelection,
    SourceSpan,
    Storyboard,
    VoiceoverTrack,
)
from app.storage.artifact_store import ArtifactStore, ParentRef
from app.storage.blob_store import BlobStore
from app.storage.db import Database
from app.storage.repositories import JobRepo, ReviewRepo, StageRunRepo

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}


class AssetBundleService:
    """Service for S4 media preparation, sub-job tracking, selection, upload, and targeted regeneration."""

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
        self._sr_repo = StageRunRepo(db)
        self._job_repo = JobRepo(db)
        self._review_repo = ReviewRepo(db)
        self._events = EventRecorder(db, actor=actor)
        self._lineage = LineageService(db, artifact_store)

    def _media_dir(self, run_id: str) -> Path:
        media_dir = self._settings.data_path("media", run_id, "s4")
        media_dir.mkdir(parents=True, exist_ok=True)
        return media_dir

    def _get_provider(self, capability: str, ctx: StageContext | None = None) -> Any:
        if ctx is not None:
            return ctx.get_provider(capability)
        registry = ProviderRegistry(
            settings=self._settings,
            db=self._db,
            blobs=self._blobs,
            work_dir=self._settings.paths.data_dir / "work",
        )
        return registry.get(capability, stage_key="S4")

    def _read_active_artifact(self, run_id: str, stage_key: str, slot: str) -> tuple[str, int, dict[str, Any]]:
        row = self._db.query_one(
            "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = ? AND slot = ?",
            (run_id, stage_key, slot),
        )
        if row is None or int(row["active_version"]) <= 0:
            raise NotFoundError(f"Active artifact not found for run={run_id}, stage={stage_key}, slot={slot}")
        ver = int(row["active_version"])
        payload = self._store.read_json(row["id"], ver)
        if not isinstance(payload, dict):
            raise StorageError(f"Artifact {row['id']} v{ver} is not a JSON object")
        return row["id"], ver, payload

    def _require_editable_s4(self, run_id: str) -> sqlite3.Row:
        sr = self._sr_repo.get_latest(run_id, "S4")
        if sr is None:
            raise NotFoundError(f"S4 stage_run not found for run {run_id}")
        validate_transition(sr["status"], StageStatus.AWAITING_REVIEW, "edit")
        return sr

    def _build_stage_ctx(self, sr: sqlite3.Row) -> StageContext:
        return StageContext(
            run_id=sr["run_id"],
            stage_run_id=sr["id"],
            stage_key="S4",
            attempt=int(sr["attempt"]),
            settings=self._settings,
            db=self._db,
            artifact_store=self._store,
            blobs=self._blobs,
            feedback_text=sr["feedback_text"],
        )

    def _find_media_asset(self, library: AssetLibrary, shot: Shot) -> MediaAsset:
        if not shot.asset_id:
            raise NotFoundError(f"Shot '{shot.id}' ({shot.source_type}) is missing asset_id")
        for item in library.media:
            if item.id == shot.asset_id:
                return item
        raise NotFoundError(f"Media asset '{shot.asset_id}' not found in asset library for shot '{shot.id}'")

    def _clip_recording(
        self,
        shot: Shot,
        src_path: Path,
        target_path: Path,
        media_asset: MediaAsset,
    ) -> tuple[RecordingClip, str]:
        width = self._settings.output.width
        height = self._settings.output.height
        fps = self._settings.output.fps

        is_image = media_asset.kind in {"image", "screenshot", "frame_overlay"} or (
            src_path.suffix.lower() in IMAGE_EXTENSIONS
        )
        if is_image:
            span = shot.source_span
            target_dur = shot.duration_s
            vf = (
                f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black,"
                f"fps={fps},format=yuv420p"
            )
            argv = [
                resolve_ffmpeg(self._settings.ffmpeg.binary),
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-loop",
                "1",
                "-t",
                f"{target_dur:.3f}",
                "-i",
                str(src_path),
                "-vf",
                vf,
                "-an",
                "-c:v",
                self._settings.output.video_codec,
                "-movflags",
                "+faststart",
                str(target_path),
            ]
        else:
            if shot.source_span is not None:
                span = shot.source_span
            else:
                src_info = probe_media(src_path, ffprobe_binary=self._settings.ffmpeg.probe_binary)
                media_duration = src_info.duration_s if src_info.duration_s > 0 else (media_asset.duration_s or shot.duration_s)
                end_s = max(0.1, min(shot.duration_s, media_duration))
                span = SourceSpan(start_s=0.0, end_s=end_s, speed=1.0)
            span_dur = max(0.05, span.end_s - span.start_s)
            vf = (
                f"setpts=PTS/{span.speed},"
                f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black,"
                f"fps={fps},format=yuv420p"
            )
            argv = [
                resolve_ffmpeg(self._settings.ffmpeg.binary),
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-ss",
                f"{span.start_s:.3f}",
                "-t",
                f"{span_dur:.3f}",
                "-i",
                str(src_path),
                "-vf",
                vf,
                "-an",
                "-c:v",
                self._settings.output.video_codec,
                "-movflags",
                "+faststart",
                str(target_path),
            ]
            target_dur = span_dur / span.speed

        run_media_tool(argv, timeout_s=self._settings.retry.video_timeout_s)
        info = probe_media(target_path, ffprobe_binary=self._settings.ffmpeg.probe_binary)
        actual_dur = info.duration_s if info.duration_s > 0 else target_dur
        actual_res = (
            (info.width, info.height)
            if info.width and info.height
            else (width, height)
        )
        blob_sha = self._blobs.put_file(target_path)
        clip = RecordingClip(
            shot_id=shot.id,
            source_type=shot.source_type,
            asset_id=shot.asset_id,
            span=span,
            blob_sha=blob_sha,
            preview_path=str(target_path),
            duration_s=actual_dur,
            resolution=actual_res,
        )
        return clip, blob_sha

    def _process_shot(
        self,
        *,
        shot: Shot,
        library: AssetLibrary,
        product_dir: Path,
        media_dir: Path,
        run_id: str,
        stage_run_id: str,
        seed_offset: int,
        feedback_text: str = "",
        ctx: StageContext | None = None,
    ) -> tuple[list[ShotCandidate] | None, RecordingClip | None, ShotSelection | None, str | None]:
        sub_key = f"shot:{shot.id}"
        job_id = self._job_repo.enqueue(stage_run_id, sub_key=sub_key)
        self._job_repo.lease(job_id)
        job_tag = job_id[-6:]

        try:
            if shot.source_type == "ai_generated":
                video_gen = self._get_provider("video_gen", ctx=ctx)
                base_prompt = (shot.gen_prompt or shot.description).strip()
                prompt = f"{base_prompt} {feedback_text.strip()}".strip() if feedback_text.strip() else base_prompt
                resolution = (self._settings.output.width, self._settings.output.height)
                base_seed = (zlib.crc32(shot.id.encode("utf-8")) % 100000) + seed_offset
                count = self._settings.generation.candidates_k
                call_ctx = CallContext(stage_key="S4", run_id=run_id, stage_run_id=stage_run_id)
                raw_candidates = video_gen.generate(
                    prompt=prompt,
                    duration_s=shot.duration_s,
                    resolution=resolution,
                    seed=base_seed,
                    count=count,
                    context=call_ctx,
                )
                if not raw_candidates:
                    raise ProviderOutputError(f"video_gen returned 0 candidates for shot '{shot.id}'")

                candidates: list[ShotCandidate] = []
                for idx, cand in enumerate(raw_candidates):
                    suffix = cand.path.suffix or ".mp4"
                    target = media_dir / f"{shot.id}_cand_{idx}_{job_tag}{suffix}"
                    shutil.copy2(cand.path, target)
                    blob_sha = self._blobs.put_file(target)
                    candidates.append(
                        ShotCandidate(
                            candidate_idx=idx,
                            provider=video_gen.provider_name,
                            model=video_gen.model,
                            params={
                                "prompt": prompt,
                                "duration_s": shot.duration_s,
                                "resolution": list(resolution),
                                "seed": cand.seed,
                                "count": count,
                            },
                            seed=cand.seed,
                            blob_sha=blob_sha,
                            video_path=str(target),
                            duration_s=cand.duration_s,
                            resolution=cand.resolution,
                            cost_cny=0.0,
                        )
                    )
                self._job_repo.mark_done(job_id)
                return candidates, None, None, None

            # real_recording / stock / template
            media_asset = self._find_media_asset(library, shot)
            src_path = product_dir / media_asset.file_ref
            if not src_path.is_file():
                raise NotFoundError(f"Media file not found for shot '{shot.id}': {src_path}")
            target = media_dir / f"{shot.id}_clip_{job_tag}.mp4"
            clip, blob_sha = self._clip_recording(shot, src_path, target, media_asset)
            selection = ShotSelection(
                shot_id=shot.id,
                resolved_source_type=shot.source_type,
                candidate_idx=None,
                asset_ref=shot.asset_id,
                blob_sha=blob_sha,
                media_path=str(target),
                duration_s=clip.duration_s,
                is_manual_upload=False,
            )
            self._job_repo.mark_done(job_id)
            return None, clip, selection, None

        except Exception as exc:
            err_msg = str(exc)
            self._job_repo.mark_failed(job_id)
            self._events.record(
                EventType.SUBJOB_FAILED,
                run_id=run_id,
                stage_run_id=stage_run_id,
                payload={"sub_key": sub_key, "shot_id": shot.id, "job_id": job_id, "error": err_msg},
            )
            return None, None, None, err_msg

    def _build_voiceover(
        self,
        *,
        script: Script,
        script_version: int,
        media_dir: Path,
        run_id: str,
        stage_run_id: str,
        vo_version: int,
        voice: str | None = None,
        speed: float | None = None,
        ctx: StageContext | None = None,
    ) -> tuple[VoiceoverTrack | None, str | None]:
        sub_key = "voiceover"
        job_id = self._job_repo.enqueue(stage_run_id, sub_key=sub_key)
        self._job_repo.lease(job_id)
        job_tag = job_id[-6:]

        try:
            tts = self._get_provider("tts", ctx=ctx)
            effective_voice = voice or self._settings.providers.edge_tts.voice
            effective_speed = speed if speed is not None else 1.0
            call_ctx = CallContext(stage_key="S4", run_id=run_id, stage_run_id=stage_run_id)

            timings: list[SegmentTiming] = []
            seg_paths: list[Path] = []
            cursor_s = 0.0

            for seg in script.segments:
                text = " ".join(line.strip() for line in seg.lines if line.strip()).strip()
                if not text:
                    text = seg.subtitle.strip()
                audio_res = tts.synthesize(
                    text=text,
                    voice=effective_voice,
                    speed=effective_speed,
                    context=call_ctx,
                )
                suffix = audio_res.path.suffix or ".wav"
                seg_path = media_dir / f"vo_seg_{seg.idx}_v{vo_version}_{job_tag}{suffix}"
                shutil.copy2(audio_res.path, seg_path)

                seg_info = probe_media(seg_path, ffprobe_binary=self._settings.ffmpeg.probe_binary)
                raw_dur = seg_info.duration_s if seg_info.duration_s > 0 else audio_res.duration_s
                seg_dur = max(0.05, round(raw_dur, 6))
                start_s = cursor_s
                end_s = round(start_s + seg_dur, 6)
                actual_seg_dur = round(end_s - start_s, 6)
                cursor_s = end_s

                timings.append(
                    SegmentTiming(
                        segment_idx=seg.idx,
                        text=text,
                        start_s=start_s,
                        end_s=end_s,
                        duration_s=actual_seg_dur,
                        audio_path=str(seg_path),
                    )
                )
                seg_paths.append(seg_path)

            concat_list = media_dir / f"vo_concat_v{vo_version}_{job_tag}.txt"
            concat_lines = [
                "file '{}'\n".format(str(p.resolve()).replace("'", "'\\''"))
                for p in seg_paths
            ]
            concat_list.write_text("".join(concat_lines), encoding="utf-8")

            vo_path = media_dir / f"voiceover_v{vo_version}_{job_tag}.wav"
            run_media_tool(
                [
                    resolve_ffmpeg(self._settings.ffmpeg.binary),
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-f",
                    "concat",
                    "-safe",
                    "0",
                    "-i",
                    str(concat_list),
                    "-ar",
                    "44100",
                    "-ac",
                    "1",
                    "-c:a",
                    "pcm_s16le",
                    "-map_metadata",
                    "-1",
                    str(vo_path),
                ],
                timeout_s=self._settings.retry.tts_timeout_s,
            )

            vo_info = probe_media(vo_path, ffprobe_binary=self._settings.ffmpeg.probe_binary)
            total_dur = vo_info.duration_s if vo_info.duration_s > 0 else cursor_s
            vo_sha = self._blobs.put_file(vo_path)
            track = VoiceoverTrack(
                script_version_ref=script_version,
                voice=effective_voice,
                speed=effective_speed,
                provider=tts.provider_name,
                blob_sha=vo_sha,
                audio_path=str(vo_path),
                duration_s=total_dur,
                segment_timings=timings,
            )
            self._job_repo.mark_done(job_id)
            return track, None

        except Exception as exc:
            err_msg = str(exc)
            self._job_repo.mark_failed(job_id)
            self._events.record(
                EventType.SUBJOB_FAILED,
                run_id=run_id,
                stage_run_id=stage_run_id,
                payload={"sub_key": sub_key, "job_id": job_id, "error": err_msg},
            )
            return None, err_msg

    def _save_bundle_version(
        self,
        *,
        run_id: str,
        sr: sqlite3.Row,
        artifact_id: str,
        old_version: int,
        bundle: AssetBundle,
        created_by_type: str,
        review_action: str,
        event_type: str,
        event_payload: dict[str, Any],
        note: str = "",
    ) -> int:
        parent_rows = self._db.query(
            "SELECT parent_type, parent_id, parent_version FROM lineage_edge WHERE child_artifact_id = ? AND child_version = ?",
            (artifact_id, old_version),
        )
        direct_parents = [
            ParentRef(
                parent_type=p["parent_type"],
                parent_id=p["parent_id"],
                parent_version=int(p["parent_version"]),
            )
            for p in parent_rows
        ]
        version_ref = self._store.add_json_version(
            artifact_id=artifact_id,
            payload=bundle.model_dump(mode="json"),
            created_by_type=created_by_type,
            created_by=self._actor,
            stage_run_id=sr["id"],
            parents=direct_parents,
        )
        new_version = version_ref.version

        self._lineage.cascade_stale(run_id, source_stage_key="S4", actor=self._actor)
        self._sr_repo.update_status(sr["id"], StageStatus.AWAITING_REVIEW.value)
        self._review_repo.create(
            stage_run_id=sr["id"],
            actor=self._actor,
            action=review_action,
            artifact_id=artifact_id,
            artifact_version=new_version,
            before_ref=f"v{old_version}",
            after_ref=f"v{new_version}",
            note=note or None,
        )
        self._events.record(
            event_type,
            run_id=run_id,
            stage_run_id=sr["id"],
            artifact_id=artifact_id,
            trace_id=sr["trace_id"],
            actor=self._actor,
            payload={
                "before_version": old_version,
                "after_version": new_version,
                **event_payload,
            },
        )
        return new_version

    def run_full(
        self,
        ctx: StageContext,
        storyboard: Storyboard,
        script: Script,
        library: AssetLibrary,
        product_dir: Path,
    ) -> AssetBundle:
        media_dir = self._media_dir(ctx.run_id)
        script_row = self._db.query_one(
            "SELECT active_version FROM artifact WHERE run_id = ? AND stage_key = 'S2' AND slot = 'script'",
            (ctx.run_id,),
        )
        script_version = int(script_row["active_version"]) if script_row and int(script_row["active_version"]) > 0 else 1

        existing_bundle_row = self._db.query_one(
            "SELECT active_version FROM artifact WHERE run_id = ? AND stage_key = 'S4' AND slot = 'asset_bundle'",
            (ctx.run_id,),
        )
        vo_version = (int(existing_bundle_row["active_version"]) + 1) if existing_bundle_row else 1

        candidates: dict[str, list[ShotCandidate]] = {}
        clips: dict[str, RecordingClip] = {}
        selections: dict[str, ShotSelection] = {}
        shot_errors: dict[str, str] = {}

        seed_offset = ctx.attempt * 1000
        for shot in storyboard.shots:
            shot_cands, clip, selection, err = self._process_shot(
                shot=shot,
                library=library,
                product_dir=product_dir,
                media_dir=media_dir,
                run_id=ctx.run_id,
                stage_run_id=ctx.stage_run_id,
                seed_offset=seed_offset,
                feedback_text=ctx.feedback_text or "",
                ctx=ctx,
            )
            if err is not None:
                shot_errors[shot.id] = err
                continue
            if shot_cands is not None:
                candidates[shot.id] = shot_cands
            if clip is not None:
                clips[shot.id] = clip
            if selection is not None:
                selections[shot.id] = selection

        voiceover, vo_err = self._build_voiceover(
            script=script,
            script_version=script_version,
            media_dir=media_dir,
            run_id=ctx.run_id,
            stage_run_id=ctx.stage_run_id,
            vo_version=vo_version,
            ctx=ctx,
        )

        return AssetBundle(
            candidates=candidates,
            clips=clips,
            voiceover=voiceover,
            selections=selections,
            shot_errors=shot_errors,
            voiceover_error=vo_err,
        )

    def regen_shot(self, run_id: str, shot_id: str, feedback_text: str = "") -> AssetBundle:
        sr = self._require_editable_s4(run_id)
        _, _, sb_data = self._read_active_artifact(run_id, "S3", "storyboard")
        storyboard = Storyboard.model_validate(sb_data)
        target_shot = next((s for s in storyboard.shots if s.id == shot_id), None)
        if target_shot is None:
            raise NotFoundError(f"Shot '{shot_id}' not found in S3 storyboard")
        self._read_active_artifact(run_id, "S4", "asset_bundle")

        ctx = self._build_stage_ctx(sr)
        product_dir = ctx.get_project_asset_dir()
        library = ctx.get_project_asset_library()
        media_dir = self._media_dir(run_id)

        existing_jobs = [
            j for j in self._job_repo.list_for_stage_run(sr["id"]) if j["sub_key"] == f"shot:{shot_id}"
        ]
        seed_offset = (int(sr["attempt"]) + len(existing_jobs) + 1) * 1000

        shot_cands, clip, selection, err = self._process_shot(
            shot=target_shot,
            library=library,
            product_dir=product_dir,
            media_dir=media_dir,
            run_id=run_id,
            stage_run_id=sr["id"],
            seed_offset=seed_offset,
            feedback_text=feedback_text,
        )

        with self._db.transaction():
            sr_fresh = self._require_editable_s4(run_id)
            art_id, old_ver, bundle_data = self._read_active_artifact(run_id, "S4", "asset_bundle")
            bundle = AssetBundle.model_validate(bundle_data)

            if err is not None:
                bundle.shot_errors[shot_id] = err
                if target_shot.source_type == "ai_generated":
                    bundle.selections.pop(shot_id, None)
            else:
                bundle.shot_errors.pop(shot_id, None)
                if shot_cands is not None:
                    bundle.candidates[shot_id] = shot_cands
                    bundle.selections.pop(shot_id, None)
                if clip is not None:
                    bundle.clips[shot_id] = clip
                if selection is not None:
                    bundle.selections[shot_id] = selection

            self._save_bundle_version(
                run_id=run_id,
                sr=sr_fresh,
                artifact_id=art_id,
                old_version=old_ver,
                bundle=bundle,
                created_by_type="agent",
                review_action="regen_shot",
                event_type=EventType.STAGE_EDITED,
                event_payload={"shot_id": shot_id, "feedback_text": feedback_text, "error": err},
                note=feedback_text or f"Regenerated shot {shot_id}",
            )
            return bundle

    def regen_voiceover(
        self, run_id: str, voice: str | None = None, speed: float | None = None
    ) -> AssetBundle:
        sr = self._require_editable_s4(run_id)
        _, script_ver, script_data = self._read_active_artifact(run_id, "S2", "script")
        script = Script.model_validate(script_data)
        _, old_ver_preview, current_bundle_data = self._read_active_artifact(run_id, "S4", "asset_bundle")
        current_bundle = AssetBundle.model_validate(current_bundle_data)

        effective_voice = voice or (current_bundle.voiceover.voice if current_bundle.voiceover else None)
        effective_speed = speed if speed is not None else (current_bundle.voiceover.speed if current_bundle.voiceover else None)
        if effective_speed is not None and (not math.isfinite(effective_speed) or effective_speed <= 0):
            raise ValueError(f"Voiceover speed must be > 0, got {effective_speed}")
        media_dir = self._media_dir(run_id)

        vo_track, vo_err = self._build_voiceover(
            script=script,
            script_version=script_ver,
            media_dir=media_dir,
            run_id=run_id,
            stage_run_id=sr["id"],
            vo_version=old_ver_preview + 1,
            voice=effective_voice,
            speed=effective_speed,
        )

        with self._db.transaction():
            sr_fresh = self._require_editable_s4(run_id)
            art_id, old_ver, bundle_data = self._read_active_artifact(run_id, "S4", "asset_bundle")
            bundle = AssetBundle.model_validate(bundle_data)

            if vo_err is not None:
                bundle.voiceover_error = vo_err
            else:
                bundle.voiceover_error = None
                bundle.voiceover = vo_track

            self._save_bundle_version(
                run_id=run_id,
                sr=sr_fresh,
                artifact_id=art_id,
                old_version=old_ver,
                bundle=bundle,
                created_by_type="agent",
                review_action="regen_voiceover",
                event_type=EventType.STAGE_EDITED,
                event_payload={"voice": effective_voice, "speed": effective_speed, "error": vo_err},
                note=f"Regenerated voiceover (voice={effective_voice}, speed={effective_speed})",
            )
            return bundle

    def select_shot(self, run_id: str, shot_id: str, candidate_idx: int) -> AssetBundle:
        with self._db.transaction():
            sr = self._require_editable_s4(run_id)
            art_id, old_ver, bundle_data = self._read_active_artifact(run_id, "S4", "asset_bundle")
            bundle = AssetBundle.model_validate(bundle_data)

            cand_list = bundle.candidates.get(shot_id)
            if not cand_list:
                raise NotFoundError(f"No candidates found for shot '{shot_id}'")
            chosen = next((c for c in cand_list if c.candidate_idx == candidate_idx), None)
            if chosen is None:
                raise ValueError(
                    f"Candidate index {candidate_idx} not found for shot '{shot_id}' (available: {[c.candidate_idx for c in cand_list]})"
                )
            if not Path(chosen.video_path).is_file():
                raise NotFoundError(f"Candidate video file missing: {chosen.video_path}")

            bundle.selections[shot_id] = ShotSelection(
                shot_id=shot_id,
                resolved_source_type="ai_generated",
                candidate_idx=chosen.candidate_idx,
                asset_ref=None,
                blob_sha=chosen.blob_sha,
                media_path=chosen.video_path,
                duration_s=chosen.duration_s,
                is_manual_upload=False,
            )
            bundle.shot_errors.pop(shot_id, None)

            self._save_bundle_version(
                run_id=run_id,
                sr=sr,
                artifact_id=art_id,
                old_version=old_ver,
                bundle=bundle,
                created_by_type="human",
                review_action="select_shot",
                event_type=EventType.SHOT_SELECTED,
                event_payload={"shot_id": shot_id, "candidate_idx": candidate_idx},
                note=f"Selected candidate {candidate_idx} for {shot_id}",
            )
            return bundle

    def upload_shot(
        self, run_id: str, shot_id: str, file_path: Path, note: str = ""
    ) -> AssetBundle:
        if not file_path.is_file():
            raise NotFoundError(f"Upload file not found: {file_path}")

        info = probe_media(file_path, ffprobe_binary=self._settings.ffmpeg.probe_binary)
        is_image = file_path.suffix.lower() in IMAGE_EXTENSIONS
        if info.width is None or info.height is None or info.width <= 0 or info.height <= 0:
            raise StorageError(f"Uploaded media file has no valid video/image stream: {file_path}")
        if not is_image and info.duration_s <= 0:
            raise StorageError(f"Uploaded media file has invalid duration ({info.duration_s}): {file_path}")

        with self._db.transaction():
            sr = self._require_editable_s4(run_id)
            _, _, sb_data = self._read_active_artifact(run_id, "S3", "storyboard")
            storyboard = Storyboard.model_validate(sb_data)
            target_shot = next((s for s in storyboard.shots if s.id == shot_id), None)
            if target_shot is None:
                raise NotFoundError(f"Shot '{shot_id}' not found in S3 storyboard")

            art_id, old_ver, bundle_data = self._read_active_artifact(run_id, "S4", "asset_bundle")
            bundle = AssetBundle.model_validate(bundle_data)

            media_dir = self._media_dir(run_id)
            suffix = file_path.suffix or ".mp4"
            target = media_dir / f"{shot_id}_upload_v{old_ver + 1}{suffix}"
            shutil.copy2(file_path, target)
            blob_sha = self._blobs.put_file(target)

            effective_duration_s = info.duration_s if info.duration_s > 0 else target_shot.duration_s
            bundle.selections[shot_id] = ShotSelection(
                shot_id=shot_id,
                resolved_source_type="manual_upload",
                candidate_idx=None,
                asset_ref=None,
                blob_sha=blob_sha,
                media_path=str(target),
                duration_s=effective_duration_s,
                is_manual_upload=True,
            )
            bundle.shot_errors.pop(shot_id, None)

            self._save_bundle_version(
                run_id=run_id,
                sr=sr,
                artifact_id=art_id,
                old_version=old_ver,
                bundle=bundle,
                created_by_type="human",
                review_action="upload_shot",
                event_type=EventType.ASSET_UPLOADED,
                event_payload={
                    "shot_id": shot_id,
                    "media_path": str(target),
                    "blob_sha": blob_sha,
                    "note": note,
                },
                note=note or f"Uploaded manual replacement for {shot_id}",
            )
            return bundle
