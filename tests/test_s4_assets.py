from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from app.core.config import Settings
from app.core.errors import IllegalTransitionError, NotFoundError, StorageError
from app.core.events import EventType
from app.core.media import MediaInfo
from app.core.state_machine import StageStatus
from app.services.lineage import LineageService
from app.services.orchestrator import PipelineOrchestrator
from app.services.review import ReviewService
from app.services.s4_assets import AssetBundleService
from app.stages.builtins import BUILTIN_STAGES
from app.stages.models import AssetBundle, Script, Storyboard
from app.stages.registry import StageRegistry
from app.storage.artifact_store import ArtifactStore
from app.storage.blob_store import BlobStore
from app.storage.db import Database
from app.storage.repositories import EventRepo, JobRepo, ProjectRepo, StageRunRepo

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def setup_builtin_stages() -> None:
    StageRegistry.reset()
    for stage_def in BUILTIN_STAGES:
        StageRegistry.register(stage_def)
    yield
    StageRegistry.reset()


@pytest.fixture()
def fake_media_tools(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Fake ffmpeg/ffprobe calls so S4 tests run deterministically without host ffmpeg."""
    calls: list[list[str]] = []

    def fake_resolve_ffmpeg(configured: str = "auto") -> str:
        return "ffmpeg"

    def fake_resolve_ffprobe(configured: str = "auto") -> str:
        return "ffprobe"

    def fake_run_media_tool(argv: list[str], timeout_s: float) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        target = Path(argv[-1])
        target.parent.mkdir(parents=True, exist_ok=True)
        # Write deterministic non-empty payload encoding command arguments
        sig = "|".join(str(x) for x in argv[:-1]).encode("utf-8")
        target.write_bytes(b"FAKE_MEDIA:" + sig)
        return subprocess.CompletedProcess(args=argv, returncode=0, stdout="", stderr="")

    def fake_probe_media(path: Path, ffprobe_binary: str = "auto") -> MediaInfo:
        if path.suffix.lower() in {".wav", ".mp3", ".m4a"}:
            return MediaInfo(duration_s=2.5, width=None, height=None, codec="pcm_s16le")
        return MediaInfo(duration_s=3.0, width=1080, height=1920, codec="h264")

    monkeypatch.setattr("app.core.ffmpeg.resolve_ffmpeg", fake_resolve_ffmpeg)
    monkeypatch.setattr("app.core.ffmpeg.resolve_ffprobe", fake_resolve_ffprobe)
    monkeypatch.setattr("app.core.media.run_media_tool", fake_run_media_tool)
    monkeypatch.setattr("app.core.media.probe_media", fake_probe_media)
    monkeypatch.setattr("app.providers.mock.video.resolve_ffmpeg", fake_resolve_ffmpeg)
    monkeypatch.setattr("app.providers.mock.video.run_media_tool", fake_run_media_tool)
    monkeypatch.setattr("app.providers.mock.tts.resolve_ffmpeg", fake_resolve_ffmpeg)
    monkeypatch.setattr("app.providers.mock.tts.run_media_tool", fake_run_media_tool)
    monkeypatch.setattr("app.services.s4_assets.resolve_ffmpeg", fake_resolve_ffmpeg)
    monkeypatch.setattr("app.services.s4_assets.run_media_tool", fake_run_media_tool)
    monkeypatch.setattr("app.services.s4_assets.probe_media", fake_probe_media)

    return {"calls": calls}


@pytest.fixture()
def s4_env(tmp_path: Path, fake_media_tools: dict[str, Any]) -> dict[str, Any]:
    data_dir = tmp_path / "data"
    blobs_dir = data_dir / "blobs"
    artifacts_dir = data_dir / "artifacts"
    data_dir.mkdir(parents=True)
    db = Database(data_dir / "pipeline.db")
    db.migrate()
    blobs = BlobStore(blobs_dir)
    store = ArtifactStore(db, artifacts_dir, blobs)
    settings = Settings(
        paths={
            "data_dir": data_dir,
            "assets_dir": REPO_ROOT / "assets",
            "prompts_dir": REPO_ROOT / "prompts",
            "templates_dir": REPO_ROOT / "templates",
            "schemas_dir": REPO_ROOT / "schemas",
        }
    )
    lineage = LineageService(db, store)
    review = ReviewService(db=db, artifact_store=store, lineage=lineage, actor="reviewer")
    orch = PipelineOrchestrator(
        settings=settings,
        db=db,
        artifact_store=store,
        blobs=blobs,
        review=review,
        lineage=lineage,
    )
    prj_id = ProjectRepo(db).create("FlowNote", "asset:product:profile", "asset:brand:brand")
    return {
        "orch": orch,
        "db": db,
        "blobs": blobs,
        "store": store,
        "settings": settings,
        "review": review,
        "lineage": lineage,
        "project_id": prj_id,
        "tmp_path": tmp_path,
        "media_calls": fake_media_tools["calls"],
    }


def _advance_to_s3_approved(env: dict[str, Any], *, auto_advance_s4: bool = True) -> str:
    orch: PipelineOrchestrator = env["orch"]
    db: Database = env["db"]
    review: ReviewService = env["review"]
    prj_id: str = env["project_id"]

    user_brief = {
        "goal": "conversion",
        "audience_ref": "aud_pro",
        "primary_selling_point_refs": ["sp_quick_capture", "sp_ai_organize"],
        "duration_target_s": 30.0,
    }
    run_id = orch.create_run(prj_id, brief=user_brief, auto_advance=True)
    sr_repo = StageRunRepo(db)

    for stage_key in ("S1", "S2"):
        sr = sr_repo.get_latest(run_id, stage_key)
        assert sr is not None
        orch.approve(sr["id"])

    s3_sr = sr_repo.get_latest(run_id, "S3")
    assert s3_sr is not None
    if auto_advance_s4:
        orch.approve(s3_sr["id"])
    else:
        review.approve(s3_sr["id"])
    return run_id


def _load_s4_bundle(db: Database, store: ArtifactStore, run_id: str) -> tuple[AssetBundle, int]:
    row = db.query_one(
        "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = 'S4' AND slot = 'asset_bundle'",
        (run_id,),
    )
    assert row is not None
    ver = int(row["active_version"])
    assert ver >= 1
    data = store.read_json(row["id"], ver)
    return AssetBundle.model_validate(data), ver


def _load_s3_storyboard(db: Database, store: ArtifactStore, run_id: str) -> tuple[Storyboard, str, int]:
    row = db.query_one(
        "SELECT id, active_version, is_stale FROM artifact WHERE run_id = ? AND stage_key = 'S3' AND slot = 'storyboard'",
        (run_id,),
    )
    assert row is not None
    ver = int(row["active_version"])
    return Storyboard.model_validate(store.read_json(row["id"], ver)), row["id"], ver


def _load_s2_script(db: Database, store: ArtifactStore, run_id: str) -> Script:
    row = db.query_one(
        "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = 'S2' AND slot = 'script'",
        (run_id,),
    )
    assert row is not None
    return Script.model_validate(store.read_json(row["id"], int(row["active_version"])))


def test_s4_full_execution_candidates_clips_voiceover_and_jobs(s4_env: dict[str, Any]) -> None:
    db: Database = s4_env["db"]
    store: ArtifactStore = s4_env["store"]
    blobs: BlobStore = s4_env["blobs"]

    run_id = _advance_to_s3_approved(s4_env, auto_advance_s4=True)
    sr_repo = StageRunRepo(db)
    s4_sr = sr_repo.get_latest(run_id, "S4")
    assert s4_sr is not None
    assert s4_sr["status"] == StageStatus.AWAITING_REVIEW.value

    bundle, ver = _load_s4_bundle(db, store, run_id)
    assert ver == 1
    assert bundle.shot_errors == {}
    assert bundle.voiceover_error is None

    storyboard, _, _ = _load_s3_storyboard(db, store, run_id)
    script = _load_s2_script(db, store, run_id)

    ai_shots = [s for s in storyboard.shots if s.source_type == "ai_generated"]
    rec_shots = [s for s in storyboard.shots if s.source_type == "real_recording"]
    assert len(ai_shots) >= 1
    assert len(rec_shots) >= 1

    # ai_generated: K=2 candidates with different seeds, NO auto-selection
    for shot in ai_shots:
        assert shot.id not in bundle.selections
        cands = bundle.candidates[shot.id]
        assert len(cands) == 2
        assert len({c.seed for c in cands}) == 2
        for cand in cands:
            assert Path(cand.video_path).is_file()
            assert blobs.exists(cand.blob_sha)

    # real_recording: clipped preview + auto-populated selection
    for shot in rec_shots:
        assert shot.id in bundle.clips
        clip = bundle.clips[shot.id]
        assert Path(clip.preview_path).is_file()
        assert blobs.exists(clip.blob_sha)
        assert shot.id in bundle.selections
        sel = bundle.selections[shot.id]
        assert sel.resolved_source_type == "real_recording"
        assert sel.is_manual_upload is False
        assert sel.blob_sha == clip.blob_sha

    # voiceover: per-segment synthesis + concat + contiguous timings
    assert bundle.voiceover is not None
    vo = bundle.voiceover
    assert Path(vo.audio_path).is_file()
    assert blobs.exists(vo.blob_sha)
    assert len(vo.segment_timings) == len(script.segments)
    assert vo.segment_timings[0].start_s == 0.0
    for idx, timing in enumerate(vo.segment_timings):
        assert timing.segment_idx == idx
        assert Path(timing.audio_path).is_file()
        if idx > 0:
            assert timing.start_s == pytest.approx(vo.segment_timings[idx - 1].end_s)

    # SQLite job table has one record per shot + voiceover, all done
    jobs = JobRepo(db).list_for_stage_run(s4_sr["id"])
    expected_sub_keys = {f"shot:{s.id}" for s in storyboard.shots} | {"voiceover"}
    assert {j["sub_key"] for j in jobs} == expected_sub_keys
    assert all(j["state"] == "done" for j in jobs)


def test_s4_single_shot_failure_isolation_and_approve_guard(
    s4_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    db: Database = s4_env["db"]
    store: ArtifactStore = s4_env["store"]
    review: ReviewService = s4_env["review"]

    run_id = _advance_to_s3_approved(s4_env, auto_advance_s4=False)
    storyboard, _, _ = _load_s3_storyboard(db, store, run_id)
    ai_shots = [s for s in storyboard.shots if s.source_type == "ai_generated"]
    assert ai_shots
    failing_shot = ai_shots[0]

    from app.providers.mock.video import MockVideoGen

    orig_generate = MockVideoGen.generate

    def fail_on_target_shot(
        self: MockVideoGen,
        prompt: str,
        duration_s: float,
        resolution: tuple[int, int],
        seed: int,
        count: int,
    ) -> list[Any]:
        if failing_shot.description in prompt:
            raise RuntimeError("simulated video provider outage")
        return orig_generate(self, prompt, duration_s, resolution, seed, count)

    monkeypatch.setattr(MockVideoGen, "generate", fail_on_target_shot)

    s4_sr_id = s4_env["orch"].run_stage(run_id, "S4")
    s4_sr = StageRunRepo(db).get(s4_sr_id)
    assert s4_sr["status"] == StageStatus.AWAITING_REVIEW.value

    bundle, _ = _load_s4_bundle(db, store, run_id)
    assert failing_shot.id in bundle.shot_errors
    assert "simulated video provider outage" in bundle.shot_errors[failing_shot.id]
    assert bundle.voiceover is not None
    assert bundle.voiceover_error is None

    rec_shots = [s for s in storyboard.shots if s.source_type == "real_recording"]
    for shot in rec_shots:
        assert shot.id in bundle.selections

    job_repo = JobRepo(db)
    failed_job = job_repo.get_latest_by_sub_key(s4_sr_id, f"shot:{failing_shot.id}")
    assert failed_job is not None
    assert failed_job["state"] == "failed"

    vo_job = job_repo.get_latest_by_sub_key(s4_sr_id, "voiceover")
    assert vo_job is not None
    assert vo_job["state"] == "done"

    events = EventRepo(db).list_for_run(run_id)
    assert any(e["type"] == EventType.SUBJOB_FAILED for e in events)

    with pytest.raises(IllegalTransitionError):
        review.approve(s4_sr_id)

    events_after = EventRepo(db).list_for_run(run_id)
    assert any(e["type"] == EventType.ILLEGAL_TRANSITION for e in events_after)


def test_s4_regen_shot_preserves_other_selections_and_attempt(
    s4_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    db: Database = s4_env["db"]
    store: ArtifactStore = s4_env["store"]
    blobs: BlobStore = s4_env["blobs"]
    settings: Settings = s4_env["settings"]

    run_id = _advance_to_s3_approved(s4_env, auto_advance_s4=False)

    # Inject a second ai_generated shot into S3 storyboard so we have two AI shots (A and B)
    storyboard, sb_art_id, _ = _load_s3_storyboard(db, store, run_id)
    extra_shot = storyboard.shots[-1].model_copy(
        update={
            "id": "shot_extra_ai",
            "order": len(storyboard.shots),
            "source_type": "ai_generated",
            "ui_visible": False,
            "asset_id": None,
            "source_span": None,
            "description": "补充抽象氛围镜头",
            "gen_prompt": "补充抽象氛围镜头",
        }
    )
    sb_updated = storyboard.model_copy(update={"shots": [*storyboard.shots, extra_shot]})
    store.add_json_version(sb_art_id, sb_updated.model_dump(mode="json"), "system", "test")

    ai_shots = [s for s in sb_updated.shots if s.source_type == "ai_generated"]
    assert len(ai_shots) >= 2
    shot_a, shot_b = ai_shots[0], ai_shots[1]

    # Fail shot_b during initial run_stage
    from app.providers.mock.video import MockVideoGen

    orig_generate = MockVideoGen.generate
    should_fail = True

    def conditional_fail(
        self: MockVideoGen,
        prompt: str,
        duration_s: float,
        resolution: tuple[int, int],
        seed: int,
        count: int,
    ) -> list[Any]:
        if should_fail and shot_b.description in prompt:
            raise RuntimeError("transient shot_b error")
        return orig_generate(self, prompt, duration_s, resolution, seed, count)

    monkeypatch.setattr(MockVideoGen, "generate", conditional_fail)

    s4_sr_id = s4_env["orch"].run_stage(run_id, "S4")
    bundle_v1, ver1 = _load_s4_bundle(db, store, run_id)
    assert ver1 == 1
    assert shot_b.id in bundle_v1.shot_errors

    svc = AssetBundleService(settings=settings, db=db, artifact_store=store, blobs=blobs, actor="editor")
    # Select candidate 0 for shot_a first
    bundle_v2 = svc.select_shot(run_id, shot_a.id, candidate_idx=0)
    assert shot_a.id in bundle_v2.selections
    sel_a_before = bundle_v2.selections[shot_a.id]

    # Now recover video_gen and regenerate only shot_b
    should_fail = False
    bundle_v3 = svc.regen_shot(run_id, shot_b.id, feedback_text="more warm sunlight")

    # StageRun attempt must NOT change
    s4_sr_after = StageRunRepo(db).get(s4_sr_id)
    assert int(s4_sr_after["attempt"]) == 1

    # shot_a selection and real_recording selections preserved verbatim
    assert bundle_v3.selections[shot_a.id] == sel_a_before
    for s in sb_updated.shots:
        if s.source_type == "real_recording":
            assert s.id in bundle_v3.selections

    # shot_b error cleared, new candidates produced, new job created and done, new artifact version
    assert shot_b.id not in bundle_v3.shot_errors
    assert len(bundle_v3.candidates[shot_b.id]) == 2
    _, ver3 = _load_s4_bundle(db, store, run_id)
    assert ver3 == 3

    shot_b_jobs = [
        j for j in JobRepo(db).list_for_stage_run(s4_sr_id) if j["sub_key"] == f"shot:{shot_b.id}"
    ]
    assert len(shot_b_jobs) == 2
    assert shot_b_jobs[0]["state"] == "failed"
    assert shot_b_jobs[1]["state"] == "done"


def test_s4_select_upload_and_approve_flow(s4_env: dict[str, Any]) -> None:
    db: Database = s4_env["db"]
    store: ArtifactStore = s4_env["store"]
    blobs: BlobStore = s4_env["blobs"]
    settings: Settings = s4_env["settings"]
    review: ReviewService = s4_env["review"]

    run_id = _advance_to_s3_approved(s4_env, auto_advance_s4=False)

    # Ensure at least two ai_generated shots for testing both select_shot and upload_shot
    storyboard, sb_art_id, _ = _load_s3_storyboard(db, store, run_id)
    if sum(1 for s in storyboard.shots if s.source_type == "ai_generated") < 2:
        extra_shot = storyboard.shots[-1].model_copy(
            update={
                "id": "shot_upload_target",
                "order": len(storyboard.shots),
                "source_type": "ai_generated",
                "ui_visible": False,
                "asset_id": None,
                "source_span": None,
                "description": "待人工替换镜头",
                "gen_prompt": "待人工替换镜头",
            }
        )
        storyboard = storyboard.model_copy(update={"shots": [*storyboard.shots, extra_shot]})
        store.add_json_version(sb_art_id, storyboard.model_dump(mode="json"), "system", "test")

    _, sb_art_id, sb_ver_before = _load_s3_storyboard(db, store, run_id)
    s3_sr_before = StageRunRepo(db).get_latest(run_id, "S3")

    s4_sr_id = s4_env["orch"].run_stage(run_id, "S4")

    # 1. Approve before selecting ai_generated shots must fail and emit ILLEGAL_TRANSITION
    with pytest.raises(IllegalTransitionError, match="unselected"):
        review.approve(s4_sr_id)
    assert any(e["type"] == EventType.ILLEGAL_TRANSITION for e in EventRepo(db).list_for_run(run_id))

    svc = AssetBundleService(settings=settings, db=db, artifact_store=store, blobs=blobs, actor="editor")
    ai_shots = [s for s in storyboard.shots if s.source_type == "ai_generated"]
    first_ai, second_ai = ai_shots[0], ai_shots[1]

    # 2. select_shot candidate 1
    bundle_after_sel = svc.select_shot(run_id, first_ai.id, candidate_idx=1)
    assert bundle_after_sel.selections[first_ai.id].candidate_idx == 1
    assert bundle_after_sel.selections[first_ai.id].resolved_source_type == "ai_generated"
    assert bundle_after_sel.selections[first_ai.id].is_manual_upload is False
    _, ver_after_sel = _load_s4_bundle(db, store, run_id)
    assert ver_after_sel == 2

    # 3. upload_shot for remaining ai_generated shots without mutating S3
    local_mp4 = s4_env["tmp_path"] / "manual_shot.mp4"
    local_mp4.write_bytes(b"FAKE_MANUAL_MP4_DATA")

    for target_shot in ai_shots[1:]:
        bundle_after_upload = svc.upload_shot(run_id, target_shot.id, local_mp4, note="uploaded shot")
        sel = bundle_after_upload.selections[target_shot.id]
        assert sel.resolved_source_type == "manual_upload"
        assert sel.is_manual_upload is True
        assert Path(sel.media_path).is_file()
        assert blobs.exists(sel.blob_sha)

    # S3 storyboard version, stale flag, and stage_run untouched
    sb_art_row = store.get_artifact(sb_art_id)
    assert int(sb_art_row["active_version"]) == sb_ver_before
    assert int(sb_art_row["is_stale"]) == 0
    s3_sr_after = StageRunRepo(db).get_latest(run_id, "S3")
    assert s3_sr_after["status"] == s3_sr_before["status"]
    assert s3_sr_after["attempt"] == s3_sr_before["attempt"]

    # 4. Also test regen_voiceover keeps selections intact
    bundle_after_vo = svc.regen_voiceover(run_id, voice="zh-CN-YunxiNeural", speed=1.1)
    assert bundle_after_vo.voiceover is not None
    assert bundle_after_vo.voiceover.voice == "zh-CN-YunxiNeural"
    assert bundle_after_vo.voiceover.speed == 1.1
    assert first_ai.id in bundle_after_vo.selections
    assert second_ai.id in bundle_after_vo.selections

    # 5. Now approve succeeds
    res = review.approve(s4_sr_id, note="all shots ready")
    assert res.success is True
    assert res.new_status == StageStatus.APPROVED
    assert StageRunRepo(db).get(s4_sr_id)["status"] == StageStatus.APPROVED.value


def test_s4_run_full_passes_feedback_text_to_video_gen(
    s4_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.stages.base import StageContext

    db: Database = s4_env["db"]
    store: ArtifactStore = s4_env["store"]
    blobs: BlobStore = s4_env["blobs"]
    settings: Settings = s4_env["settings"]

    run_id = _advance_to_s3_approved(s4_env, auto_advance_s4=False)
    storyboard, _, _ = _load_s3_storyboard(db, store, run_id)
    script = _load_s2_script(db, store, run_id)
    ai_shots = [s for s in storyboard.shots if s.source_type == "ai_generated"]
    assert ai_shots

    captured_prompts: list[str] = []
    from app.providers.mock.video import MockVideoGen

    orig_generate = MockVideoGen.generate

    def spy_generate(
        self: MockVideoGen,
        prompt: str,
        duration_s: float,
        resolution: tuple[int, int],
        seed: int,
        count: int,
        **kwargs: Any,
    ) -> list[Any]:
        captured_prompts.append(prompt)
        return orig_generate(self, prompt, duration_s, resolution, seed, count, **kwargs)

    monkeypatch.setattr(MockVideoGen, "generate", spy_generate)

    sr_id = StageRunRepo(db).create(run_id=run_id, stage_key="S4", attempt=2)
    ctx = StageContext(
        run_id=run_id,
        stage_run_id=sr_id,
        stage_key="S4",
        attempt=2,
        settings=settings,
        db=db,
        artifact_store=store,
        blobs=blobs,
        feedback_text="warm golden hour neon",
    )
    svc = AssetBundleService(settings=settings, db=db, artifact_store=store, blobs=blobs, actor="agent")
    bundle = svc.run_full(
        ctx=ctx,
        storyboard=storyboard,
        script=script,
        library=ctx.get_project_asset_library(),
        product_dir=ctx.get_project_asset_dir(),
    )

    assert captured_prompts
    assert all("warm golden hour neon" in p for p in captured_prompts)
    for shot in ai_shots:
        assert "warm golden hour neon" in bundle.candidates[shot.id][0].params["prompt"]


def test_s4_regen_shot_pending_without_bundle_raises_before_provider(
    s4_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    db: Database = s4_env["db"]
    store: ArtifactStore = s4_env["store"]
    blobs: BlobStore = s4_env["blobs"]
    settings: Settings = s4_env["settings"]

    run_id = _advance_to_s3_approved(s4_env, auto_advance_s4=False)
    storyboard, _, _ = _load_s3_storyboard(db, store, run_id)
    ai_shot = next(s for s in storyboard.shots if s.source_type == "ai_generated")
    s4_sr_id = StageRunRepo(db).create(run_id=run_id, stage_key="S4", attempt=1)

    called = False
    from app.providers.mock.video import MockVideoGen

    def fail_if_called(self: MockVideoGen, *args: Any, **kwargs: Any) -> list[Any]:
        nonlocal called
        called = True
        raise AssertionError("MockVideoGen.generate should not be called without active asset_bundle")

    monkeypatch.setattr(MockVideoGen, "generate", fail_if_called)

    svc = AssetBundleService(settings=settings, db=db, artifact_store=store, blobs=blobs, actor="editor")
    with pytest.raises(NotFoundError, match="asset_bundle"):
        svc.regen_shot(run_id, ai_shot.id, feedback_text="should fail early")

    assert called is False
    assert JobRepo(db).list_for_stage_run(s4_sr_id) == []


def test_s4_upload_shot_rejects_audio_only_file(
    s4_env: dict[str, Any], tmp_path: Path
) -> None:
    run_id = _advance_to_s3_approved(s4_env)
    db: Database = s4_env["db"]
    store: ArtifactStore = s4_env["store"]
    blobs: BlobStore = s4_env["blobs"]
    settings: Settings = s4_env["settings"]

    storyboard, _, _ = _load_s3_storyboard(db, store, run_id)
    target_shot = storyboard.shots[0]
    audio_file = tmp_path / "audio_only.wav"
    audio_file.write_bytes(b"RIFF_AUDIO_ONLY")

    svc = AssetBundleService(settings=settings, db=db, artifact_store=store, blobs=blobs, actor="editor")
    with pytest.raises(StorageError, match="video|image|stream"):
        svc.upload_shot(run_id, target_shot.id, audio_file)


def test_s4_upload_shot_accepts_still_image(
    s4_env: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = _advance_to_s3_approved(s4_env)
    db: Database = s4_env["db"]
    store: ArtifactStore = s4_env["store"]
    blobs: BlobStore = s4_env["blobs"]
    settings: Settings = s4_env["settings"]

    storyboard, _, _ = _load_s3_storyboard(db, store, run_id)
    target_shot = next(s for s in storyboard.shots if s.source_type == "ai_generated")
    png_file = tmp_path / "still_frame.png"
    png_file.write_bytes(b"\x89PNG\r\n\x1a\nFAKE_PNG")

    monkeypatch.setattr(
        "app.services.s4_assets.probe_media",
        lambda path, ffprobe_binary="auto": MediaInfo(
            duration_s=0.0, width=1080, height=1920, codec="png"
        ),
    )

    svc = AssetBundleService(settings=settings, db=db, artifact_store=store, blobs=blobs, actor="editor")
    bundle = svc.upload_shot(run_id, target_shot.id, png_file, note="still upload")

    selection = bundle.selections[target_shot.id]
    assert selection.resolved_source_type == "manual_upload"
    assert selection.is_manual_upload is True
    assert selection.duration_s == target_shot.duration_s
    assert Path(selection.media_path).suffix == ".png"


def test_s4_voiceover_filename_includes_job_tag(s4_env: dict[str, Any]) -> None:
    run_id = _advance_to_s3_approved(s4_env)
    db: Database = s4_env["db"]
    store: ArtifactStore = s4_env["store"]
    blobs: BlobStore = s4_env["blobs"]
    settings: Settings = s4_env["settings"]

    bundle_v1, _ = _load_s4_bundle(db, store, run_id)
    assert bundle_v1.voiceover is not None
    vo_name_v1 = Path(bundle_v1.voiceover.audio_path).name
    assert vo_name_v1 != "voiceover_v1.wav"
    assert vo_name_v1.startswith("voiceover_v1_") and vo_name_v1.endswith(".wav")

    svc = AssetBundleService(settings=settings, db=db, artifact_store=store, blobs=blobs, actor="editor")
    bundle_v2 = svc.regen_voiceover(run_id, voice="zh-CN-YunxiNeural", speed=1.1)
    assert bundle_v2.voiceover is not None
    vo_name_v2 = Path(bundle_v2.voiceover.audio_path).name
    assert vo_name_v2 != "voiceover_v2.wav"
    assert vo_name_v2.startswith("voiceover_v2_") and vo_name_v2.endswith(".wav")


def test_s4_regen_voiceover_rejects_non_positive_speed(s4_env: dict[str, Any]) -> None:
    run_id = _advance_to_s3_approved(s4_env)
    svc = AssetBundleService(
        settings=s4_env["settings"],
        db=s4_env["db"],
        artifact_store=s4_env["store"],
        blobs=s4_env["blobs"],
        actor="editor",
    )
    with pytest.raises(ValueError, match="speed"):
        svc.regen_voiceover(run_id, speed=0.0)
    with pytest.raises(ValueError, match="speed"):
        svc.regen_voiceover(run_id, speed=-1.0)
