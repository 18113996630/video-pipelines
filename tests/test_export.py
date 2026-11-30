from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from app.assetlib.loader import import_library, load_library
from app.core.config import PathsConfig, Settings
from app.core.errors import NotFoundError, StorageError
from app.core.events import EventType
from app.services.export import ExportService
from app.stages.base import StageContext, StageResult
from app.stages.models import (
    AssetBundle,
    AudioMixSpec,
    Brief,
    ComposedVideo,
    ComposePlan,
    CreativeDirections,
    CreativeOption,
    Cta,
    ExportManifest,
    ExportVideoBundle,
    Hook,
    OverlaySpec,
    QCReport,
    Script,
    ScriptSegment,
    SegmentTiming,
    Shot,
    ShotSelection,
    SourceRef,
    Storyboard,
    TimelineItem,
    VideoSpecs,
    VoiceoverTrack,
)
from app.stages.s7_export import s7_export_runner
from app.storage.artifact_store import ArtifactStore, ParentRef
from app.storage.blob_store import BlobStore
from app.storage.db import Database
from app.storage.repositories import (
    AssetRepo,
    EventRepo,
    ModelCallRepo,
    ReviewRepo,
    RunRepo,
    StageRunRepo,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
MINIMAL_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        paths=PathsConfig(
            data_dir=tmp_path / "data",
            assets_dir=REPO_ROOT / "assets",
            prompts_dir=REPO_ROOT / "prompts",
            templates_dir=REPO_ROOT / "templates",
            schemas_dir=REPO_ROOT / "schemas",
        )
    )


def _patch_extract_frame(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Path, float, Path]]:
    calls: list[tuple[Path, float, Path]] = []

    def fake_extract_frame(
        video_path: Path, t_s: float, target: Path, ffmpeg_binary: str = "auto"
    ) -> Path:
        calls.append((video_path, t_s, target))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(MINIMAL_PNG)
        return target

    monkeypatch.setattr("app.services.export.extract_frame", fake_extract_frame)
    return calls


def _seed_full_run_chain(
    tmp_path: Path,
    db: Database,
    store: ArtifactStore,
    blobs: BlobStore,
    project_id: str,
    run_id: str,
    *,
    ai_label_declared: bool = True,
) -> dict[str, Any]:
    product_dir = REPO_ROOT / "assets" / "flownote"
    lib = load_library(product_dir)
    import_library(db, project_id, lib, product_dir, blobs)

    asset_repo = AssetRepo(db)
    rec_asset_row = asset_repo.get_by_key(project_id, "media", "rec_quick_capture")
    bgm_asset_row = asset_repo.get_by_key(project_id, "media", "bgm_upbeat")
    assert rec_asset_row is not None
    assert bgm_asset_row is not None

    video_bytes = b"fake-final-mp4-binary-payload-for-s7-export"
    final_video_path = tmp_path / "s5_final_a1.mp4"
    final_video_path.write_bytes(video_bytes)
    final_sha = blobs.put_file(final_video_path)

    preview_path = tmp_path / "s5_preview_a1.mp4"
    preview_path.write_bytes(b"fake-preview-bytes")
    preview_sha = blobs.put_file(preview_path)

    vo_path = tmp_path / "vo_a1.wav"
    vo_path.write_bytes(b"fake-voiceover-bytes")
    vo_sha = blobs.put_file(vo_path)

    sr_repo = StageRunRepo(db)
    s0_sr = sr_repo.create(run_id, "S0", attempt=1, trace_id="tr_s0")
    s1_sr = sr_repo.create(run_id, "S1", attempt=1, trace_id="tr_s1")
    s2_sr = sr_repo.create(run_id, "S2", attempt=1, trace_id="tr_s2")
    s3_sr = sr_repo.create(run_id, "S3", attempt=1, trace_id="tr_s3")
    s4_sr = sr_repo.create(run_id, "S4", attempt=1, trace_id="tr_s4")
    s5_sr = sr_repo.create(run_id, "S5", attempt=1, trace_id="tr_s5")
    s6_sr = sr_repo.create(run_id, "S6", attempt=1, trace_id="tr_s6")
    s7_sr = sr_repo.create(run_id, "S7", attempt=1, trace_id="tr_s7")
    for sr_id in (s0_sr, s1_sr, s2_sr, s3_sr, s4_sr, s5_sr, s6_sr):
        sr_repo.update_status(sr_id, "approved", finished=True)

    sp = lib.product.selling_points[0]
    brief = Brief(
        goal="conversion",
        audience_ref=lib.audiences[0].id,
        primary_selling_point_refs=[sp.id],
        duration_target_s=15.0,
        platform="douyin",
    )
    directions = CreativeDirections(
        options=[
            CreativeOption(
                id="opt_1",
                hook_type="pain_point",
                narrative_structure="hook-demo-cta",
                target_emotion="relief",
                selling_point_refs=[sp.id],
                scene_ref=lib.audiences[0].scenes[0].id,
            )
        ],
        selected_option_ids=["opt_1"],
    )
    script_v1 = Script(
        hook=Hook(lines=["初始钩子"], subtitle="初始钩子", duration_s=2.0),
        segments=[
            ScriptSegment(
                idx=0,
                lines=["快速记录每一个灵感"],
                subtitle="快速记录每一个灵感",
                duration_s=10.0,
                selling_point_ref=sp.id,
                source_ref=[SourceRef(asset_id="product", asset_version=1, field=f"selling_points.{sp.id}")],
            )
        ],
        cta=Cta(lines=["立即下载体验"], subtitle="立即下载体验", duration_s=3.0),
        total_duration_s=15.0,
    )
    script_v2 = Script(
        hook=Hook(lines=["开会灵感转瞬即逝？"], subtitle="开会灵感转瞬即逝？", duration_s=2.0),
        segments=[
            ScriptSegment(
                idx=0,
                lines=["FlowNote 三秒语音速记"],
                subtitle="FlowNote 三秒语音速记",
                duration_s=10.0,
                selling_point_ref=sp.id,
                source_ref=[SourceRef(asset_id="product", asset_version=1, field=f"selling_points.{sp.id}")],
            )
        ],
        cta=Cta(lines=["点击立即试用"], subtitle="点击立即试用", duration_s=3.0),
        total_duration_s=15.0,
    )
    storyboard = Storyboard(
        shots=[
            Shot(
                id="shot_1",
                order=0,
                duration_s=15.0,
                description="真人手势语音速记演示",
                shot_type="screen_demo",
                source_type="real_recording",
                ui_visible=True,
                asset_id="rec_quick_capture",
                subtitle_segment_idx=0,
            )
        ],
        bgm_ref="bgm_upbeat",
    )
    bundle = AssetBundle(
        voiceover=VoiceoverTrack(
            script_version_ref=2,
            voice="zh-CN-XiaoxiaoNeural",
            speed=1.0,
            provider="mock",
            blob_sha=vo_sha,
            audio_path=str(vo_path),
            duration_s=15.0,
            segment_timings=[
                SegmentTiming(
                    segment_idx=0,
                    text="FlowNote 三秒语音速记",
                    start_s=0.0,
                    end_s=15.0,
                    duration_s=15.0,
                    audio_path=str(vo_path),
                )
            ],
        ),
        selections={
            "shot_1": ShotSelection(
                shot_id="shot_1",
                resolved_source_type="real_recording",
                asset_ref="rec_quick_capture",
                blob_sha=final_sha,
                media_path=str(final_video_path),
                duration_s=15.0,
            )
        },
    )
    plan = ComposePlan(
        template_id="vertical_9x16",
        template_version="v1",
        width=1080,
        height=1920,
        fps=30,
        total_duration_s=15.0,
        timeline=[
            TimelineItem(
                shot_id="shot_1",
                segment_idx=0,
                source_path=str(final_video_path),
                resolved_source_type="real_recording",
                ui_visible=True,
                source_duration_s=15.0,
                target_duration_s=15.0,
                fit_mode="trim",
                transition="cut",
                start_s=0.0,
                end_s=15.0,
            )
        ],
        subtitle_ass_path=str(tmp_path / "subs.ass"),
        overlays=[
            OverlaySpec(
                kind="cta",
                text="点击立即试用",
                x=60,
                y=1472,
                width=960,
                height=128,
                start_s=12.0,
                end_s=15.0,
            )
        ],
        audio_mix=AudioMixSpec(voiceover_path=str(vo_path)),
        ai_label_declared=ai_label_declared,
    )
    composed = ComposedVideo(
        compose_plan=plan,
        preview_path=str(preview_path),
        preview_blob_sha=preview_sha,
        final_path=str(final_video_path),
        final_blob_sha=final_sha,
        specs=VideoSpecs(
            width=1080,
            height=1920,
            fps=30.0,
            duration_s=15.0,
            bitrate_kbps=4200.0,
            size_bytes=len(video_bytes),
            video_codec="h264",
            audio_codec="aac",
        ),
    )
    qc_report = QCReport(
        video_path=str(final_video_path),
        video_blob_sha=final_sha,
        extracted_frames=[],
        checks=[],
    )

    art_s0 = store.create_artifact(run_id, "S0", "brief", "brief")
    ref_s0 = store.add_json_version(art_s0, brief.model_dump(mode="json"), "human", "owner", s0_sr)

    art_s1 = store.create_artifact(run_id, "S1", "creative_angles", "creative_angles")
    ref_s1 = store.add_json_version(
        art_s1,
        directions.model_dump(mode="json"),
        "agent",
        "S1",
        s1_sr,
        parents=[ParentRef("artifact", art_s0, ref_s0.version)],
    )

    art_s2 = store.create_artifact(run_id, "S2", "script", "script")
    store.add_json_version(
        art_s2,
        script_v1.model_dump(mode="json"),
        "agent",
        "S2",
        s2_sr,
        parents=[ParentRef("artifact", art_s1, ref_s1.version)],
    )
    ref_s2_v2 = store.add_json_version(
        art_s2,
        script_v2.model_dump(mode="json"),
        "human",
        "owner",
        s2_sr,
        parents=[ParentRef("artifact", art_s1, ref_s1.version)],
    )

    art_s3 = store.create_artifact(run_id, "S3", "storyboard", "storyboard")
    ref_s3 = store.add_json_version(
        art_s3,
        storyboard.model_dump(mode="json"),
        "agent",
        "S3",
        s3_sr,
        parents=[
            ParentRef("artifact", art_s2, ref_s2_v2.version),
            ParentRef("asset", rec_asset_row["id"], 1),
            ParentRef("asset", bgm_asset_row["id"], 1),
        ],
    )

    art_s4 = store.create_artifact(run_id, "S4", "asset_bundle", "asset_bundle")
    ref_s4 = store.add_json_version(
        art_s4,
        bundle.model_dump(mode="json"),
        "agent",
        "S4",
        s4_sr,
        parents=[
            ParentRef("artifact", art_s3, ref_s3.version),
            ParentRef("asset", rec_asset_row["id"], 1),
        ],
    )

    art_s5 = store.create_artifact(run_id, "S5", "composed_video", "composed_video")
    ref_s5 = store.add_json_version(
        art_s5,
        composed.model_dump(mode="json"),
        "agent",
        "S5",
        s5_sr,
        parents=[ParentRef("artifact", art_s4, ref_s4.version)],
    )

    art_s6 = store.create_artifact(run_id, "S6", "qc_report", "qc_report")
    store.add_json_version(
        art_s6,
        qc_report.model_dump(mode="json"),
        "agent",
        "S6",
        s6_sr,
        parents=[ParentRef("artifact", art_s5, ref_s5.version)],
    )

    mc_repo = ModelCallRepo(db)
    mc1 = mc_repo.create(
        provider="mock",
        model="mock-llm",
        cost_cny=0.12,
        duration_ms=150,
        usage={"input_tokens": 500, "output_tokens": 200},
        stage_run_id=s1_sr,
        artifact_id=art_s1,
    )
    mc2 = mc_repo.create(
        provider="mock",
        model="mock-llm",
        cost_cny=0.25,
        duration_ms=210,
        usage={"input_tokens": 900, "output_tokens": 450},
        stage_run_id=s2_sr,
        artifact_id=art_s2,
    )
    mc3 = mc_repo.create(
        provider="mock",
        model="mock-tts",
        cost_cny=0.08,
        duration_ms=95,
        stage_run_id=s4_sr,
        artifact_id=art_s4,
    )

    # Seed an unrelated run's model_call to verify cost aggregation is scoped to run_id
    other_run_id = RunRepo(db).create(project_id)
    other_sr = sr_repo.create(other_run_id, "S1", attempt=1, trace_id="tr_other")
    mc_repo.create(
        provider="mock",
        model="mock-llm",
        cost_cny=99.99,
        stage_run_id=other_sr,
    )

    rev_repo = ReviewRepo(db)
    rev1 = rev_repo.create(
        stage_run_id=s2_sr,
        actor="owner",
        action="edit",
        artifact_id=art_s2,
        artifact_version=2,
        before_ref="v1",
        after_ref="v2",
        note="优化开场钩子",
    )
    rev2 = rev_repo.create(
        stage_run_id=s6_sr,
        actor="owner",
        action="approve",
        artifact_id=art_s6,
        artifact_version=1,
        note="S6 QC 通过",
    )

    return {
        "art_s0": art_s0,
        "art_s1": art_s1,
        "art_s2": art_s2,
        "art_s3": art_s3,
        "art_s4": art_s4,
        "art_s5": art_s5,
        "ref_s5": ref_s5,
        "s7_sr": s7_sr,
        "rec_asset_id": rec_asset_row["id"],
        "bgm_asset_id": bgm_asset_row["id"],
        "final_sha": final_sha,
        "model_call_ids": [mc1, mc2, mc3],
        "review_ids": [rev1, rev2],
    }


def _collect_tree_nodes(node: dict[str, Any]) -> list[dict[str, Any]]:
    nodes = [node]
    for parent in node.get("parents", []):
        nodes.extend(_collect_tree_nodes(parent))
    return nodes


def test_export_run_materializes_video_covers_manifest_and_full_lineage(
    tmp_path: Path,
    db: Database,
    project_id: str,
    run_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    extract_calls = _patch_extract_frame(monkeypatch)
    settings = _make_settings(tmp_path)
    blobs = BlobStore(tmp_path / "blobs")
    store = ArtifactStore(db, tmp_path / "artifacts", blobs)
    seeded = _seed_full_run_chain(tmp_path, db, store, blobs, project_id, run_id)

    service = ExportService(settings=settings, db=db, artifact_store=store, blobs=blobs)
    bundle, manifest = service.export_run(run_id)

    export_dir = settings.data_path("exports", run_id)
    exported_video = export_dir / "final.mp4"
    manifest_path = export_dir / "manifest.json"
    expected_covers = [
        export_dir / "covers" / "cover_1.png",
        export_dir / "covers" / "cover_2.png",
        export_dir / "covers" / "cover_3.png",
    ]

    assert exported_video.is_file()
    assert hashlib.sha256(exported_video.read_bytes()).hexdigest() == seeded["final_sha"]
    assert manifest_path.is_file()
    assert len(extract_calls) == 3
    assert [round(c[1], 3) for c in extract_calls] == [1.5, 7.5, 12.75]
    for cover_path in expected_covers:
        assert cover_path.is_file()
        assert cover_path.read_bytes().startswith(b"\x89PNG")

    assert isinstance(bundle, ExportVideoBundle)
    assert bundle.export_dir == str(export_dir)
    assert bundle.video_path == str(exported_video)
    assert bundle.video_blob_sha == seeded["final_sha"]
    assert bundle.cover_candidates == [str(p) for p in expected_covers]
    assert bundle.manifest_path == str(manifest_path)

    disk_manifest = ExportManifest.model_validate(json.loads(manifest_path.read_text(encoding="utf-8")))
    assert disk_manifest == manifest
    assert manifest.run_id == run_id
    assert manifest.project_id == project_id
    assert manifest.project_name == "FlowNote"
    assert manifest.ai_label_declared is True
    assert manifest.platform == "douyin"
    assert manifest.script_version == 2
    assert manifest.storyboard_version == 1
    assert manifest.total_cost_cny == pytest.approx(0.45)
    assert [mc["id"] for mc in manifest.model_calls] == seeded["model_call_ids"]
    assert [rev["id"] for rev in manifest.reviews] == seeded["review_ids"]

    by_key = {item["key"]: item for item in manifest.asset_sources}
    assert "rec_quick_capture" in by_key
    assert by_key["rec_quick_capture"]["license_status"] == "owned"
    assert "bgm_upbeat" in by_key
    assert by_key["bgm_upbeat"]["license_status"] == "cc0"

    all_nodes = _collect_tree_nodes(manifest.lineage_tree)
    artifact_ids = {n["id"] for n in all_nodes if n["type"] == "artifact"}
    assert {
        seeded["art_s0"],
        seeded["art_s1"],
        seeded["art_s2"],
        seeded["art_s3"],
        seeded["art_s4"],
        seeded["art_s5"],
    }.issubset(artifact_ids)

    asset_nodes = {n["id"]: n for n in all_nodes if n["type"] == "asset"}
    assert seeded["rec_asset_id"] in asset_nodes
    assert seeded["bgm_asset_id"] in asset_nodes
    assert asset_nodes[seeded["rec_asset_id"]]["license_status"] == "owned"
    assert asset_nodes[seeded["bgm_asset_id"]]["license_status"] == "cc0"

    export_events = [e for e in EventRepo(db).list_for_run(run_id) if e["type"] == EventType.EXPORT]
    assert len(export_events) == 1
    ev_payload = json.loads(export_events[0]["payload"])
    assert ev_payload["manifest_path"] == str(manifest_path)
    assert ev_payload["video_blob_sha"] == seeded["final_sha"]


def test_build_lineage_tree_stops_cleanly_on_cycles_and_validates_root(
    tmp_path: Path,
    db: Database,
    run_id: str,
) -> None:
    settings = _make_settings(tmp_path)
    blobs = BlobStore(tmp_path / "blobs")
    store = ArtifactStore(db, tmp_path / "artifacts", blobs)
    service = ExportService(settings=settings, db=db, artifact_store=store, blobs=blobs)

    with pytest.raises(NotFoundError):
        service.build_lineage_tree("art_missing", 1)

    art_a = store.create_artifact(run_id, "S0", "brief", "brief")
    ref_a = store.add_json_version(art_a, {"a": 1}, "system", "test")
    art_b = store.create_artifact(run_id, "S1", "creative_angles", "creative_angles")
    ref_b = store.add_json_version(
        art_b,
        {"b": 1},
        "system",
        "test",
        parents=[ParentRef("artifact", art_a, ref_a.version)],
    )
    # Inject synthetic cycle A -> B -> A
    db.execute(
        "INSERT INTO lineage_edge(parent_type, parent_id, parent_version, child_artifact_id, child_version) VALUES (?,?,?,?,?)",
        ("artifact", art_b, ref_b.version, art_a, ref_a.version),
    )

    tree = service.build_lineage_tree(art_b, ref_b.version)
    assert tree["id"] == art_b
    assert len(tree["parents"]) == 1
    node_a = tree["parents"][0]
    assert node_a["id"] == art_a
    assert len(node_a["parents"]) == 1
    assert node_a["parents"][0]["id"] == art_b
    assert node_a["parents"][0]["cycle"] is True
    assert node_a["parents"][0]["parents"] == []


def test_export_run_detects_sha256_mismatch_and_supports_custom_out_dir(
    tmp_path: Path,
    db: Database,
    project_id: str,
    run_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_extract_frame(monkeypatch)
    settings = _make_settings(tmp_path)
    blobs = BlobStore(tmp_path / "blobs")
    store = ArtifactStore(db, tmp_path / "artifacts", blobs)
    _seed_full_run_chain(tmp_path, db, store, blobs, project_id, run_id)

    service = ExportService(settings=settings, db=db, artifact_store=store, blobs=blobs)
    custom_dir = tmp_path / "custom_export"
    bundle, _ = service.export_run(run_id, out_dir=custom_dir)
    assert Path(bundle.video_path) == custom_dir / "final.mp4"
    assert (custom_dir / "manifest.json").is_file()

    # Corrupt source video so sha256 no longer matches composed.final_blob_sha
    (tmp_path / "s5_final_a1.mp4").write_bytes(b"corrupted-bytes")
    with pytest.raises(StorageError, match="sha256 mismatch"):
        service.export_run(run_id, out_dir=tmp_path / "corrupt_export")


def test_s7_export_runner_emits_final_video_and_manifest_slots(
    tmp_path: Path,
    db: Database,
    project_id: str,
    run_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_extract_frame(monkeypatch)
    settings = _make_settings(tmp_path)
    blobs = BlobStore(tmp_path / "blobs")
    store = ArtifactStore(db, tmp_path / "artifacts", blobs)
    seeded = _seed_full_run_chain(tmp_path, db, store, blobs, project_id, run_id)

    ctx = StageContext(
        run_id=run_id,
        stage_run_id=seeded["s7_sr"],
        stage_key="S7",
        attempt=1,
        settings=settings,
        db=db,
        artifact_store=store,
        blobs=blobs,
    )
    result = s7_export_runner(ctx)
    assert isinstance(result, StageResult)
    assert set(result.output_payloads.keys()) == {"final_video", "manifest"}

    bundle = ExportVideoBundle.model_validate(result.output_payloads["final_video"])
    manifest = ExportManifest.model_validate(result.output_payloads["manifest"])
    assert Path(bundle.video_path).is_file()
    assert Path(bundle.manifest_path).is_file()
    assert len(bundle.cover_candidates) == 3
    assert manifest.run_id == run_id
    assert manifest.lineage_tree["id"] == seeded["art_s5"]
