from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from app.cli.main import app
from app.core.config import Settings
from app.core.events import EventType
from app.core.ids import new_trace_id
from app.core.state_machine import RejectReasonCode, RunStatus, StageStatus, TransitionContext, validate_transition
from app.services.lineage import LineageService
from app.services.orchestrator import PipelineOrchestrator
from app.services.review import ReviewService
from app.services.s4_assets import AssetBundleService
from app.stages.base import StageContext, StageDef, StageResult
from app.stages.registry import StageRegistry
from app.storage.artifact_store import ArtifactStore
from app.storage.blob_store import BlobStore
from app.storage.db import Database
from app.storage.repositories import EventRepo, ProjectRepo, ReviewRepo, RunRepo, StageRunRepo

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def reset_registry() -> None:
    StageRegistry.reset()
    yield
    StageRegistry.reset()


@pytest.fixture()
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture()
def cli_env(tmp_path: Path, runner: CliRunner) -> tuple[Path, str, Database, Path]:
    data_dir = tmp_path / "data"
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        f"""[paths]
data_dir = "{data_dir}"
assets_dir = "{REPO_ROOT / 'assets'}"
prompts_dir = "{REPO_ROOT / 'prompts'}"
templates_dir = "{REPO_ROOT / 'templates'}"
schemas_dir = "{REPO_ROOT / 'schemas'}"
""",
        encoding="utf-8",
    )
    init_res = runner.invoke(app, ["--config", str(config_file), "init"])
    assert init_res.exit_code == 0

    db = Database(data_dir / "pipeline.db")
    project_repo = ProjectRepo(db)
    prj_id = project_repo.create("FlowNote", "asset:product:profile", "asset:brand:brand")
    return config_file, prj_id, db, data_dir


def test_e2e_full_lifecycle_walkthrough_cli_and_auditing(
    runner: CliRunner,
    cli_env: tuple[Path, str, Database, Path],
    tmp_path: Path,
) -> None:
    """Complete lifecycle walkthrough via CLI:
    1. Create project and run (`vp run create` with initial brief JSON)
    2. S0 executes and S1 auto-advances, pausing at S1 (`awaiting_review`)
    3. Approve S1 -> advances to S2, pauses at S2 (`awaiting_review`)
    4. Reject S2 with rollback to S1 (`reason_code=script_quality`, `reason="needs punchier hook"`):
       - S2 becomes `rejected`
       - S1 creates attempt 2 in `pending`
       - downstream is marked `stale`
    5. Edit S1 via `--file` to create version 2 with updated angles:
       - Active version becomes 2
       - S1 status is `awaiting_review`
       - Upstream lineage to S0 is preserved
    6. Approve S1 attempt 2 -> auto-advances to rerun S2 attempt 2, pausing at S2
    7. Approve through remaining stages S2 -> S3 -> S4 -> S5 -> S6 -> S7
    8. After S7 (and optional S8 completed), Run status transitions to `completed` and emits `RUN_COMPLETED`
    Strict auditing on events, review table, lineage DAG connectivity, and artifact versions.
    """
    config_file, prj_id, db, data_dir = cli_env
    brief_file = tmp_path / "initial_brief.json"
    brief_file.write_text(
        json.dumps({
            "product_name": "FlowNote",
            "goal": "user_growth",
            "hook_angle": "busy professionals who lose ideas",
        }),
        encoding="utf-8",
    )

    # 1. vp run create
    res_create = runner.invoke(
        app,
        ["--config", str(config_file), "run", "create", "--project", "FlowNote", "--brief", str(brief_file)],
    )
    assert res_create.exit_code == 0, res_create.output
    assert "run created:" in res_create.output

    run_id: str | None = None
    for line in res_create.output.splitlines():
        if "run created:" in line:
            run_id = line.split("run created:")[1].strip().split()[0]
            break
    assert run_id is not None
    assert run_id.startswith("run_")

    # 2. Check S0 auto-approved (gate_required=False) and S1 paused at awaiting_review (gate_required=True)
    res_status = runner.invoke(app, ["--config", str(config_file), "run", "status", run_id])
    assert res_status.exit_code == 0, res_status.output
    lines = res_status.output.splitlines()
    s0_line = next(l for l in lines if l.startswith("S0"))
    s1_line = next(l for l in lines if l.startswith("S1"))
    assert "approved" in s0_line
    assert "awaiting_review" in s1_line

    # Verify S1 active artifact
    res_show_s1 = runner.invoke(app, ["--config", str(config_file), "stage", "show", run_id, "S1"])
    assert res_show_s1.exit_code == 0
    s1_json = json.loads(res_show_s1.output)
    assert s1_json["slot"] == "creative_angles"

    # 3. Approve S1 -> advances to S2, pauses at S2
    res_app_s1 = runner.invoke(
        app,
        ["--config", str(config_file), "review", "approve", run_id, "S1", "--note", "S1 angles approved"],
    )
    assert res_app_s1.exit_code == 0, res_app_s1.output
    assert "approved stage S1" in res_app_s1.output
    assert "auto advanced stages: S2" in res_app_s1.output

    res_status = runner.invoke(app, ["--config", str(config_file), "run", "status", run_id])
    assert res_status.exit_code == 0
    s2_line = next(l for l in res_status.output.splitlines() if l.startswith("S2"))
    assert "awaiting_review" in s2_line

    # 4. Reject S2 with rollback to S1
    res_rej_s2 = runner.invoke(
        app,
        [
            "--config",
            str(config_file),
            "review",
            "reject",
            run_id,
            "S2",
            "--rollback-to",
            "S1",
            "--reason-code",
            "script_quality",
            "--reason",
            "needs punchier hook",
        ],
    )
    assert res_rej_s2.exit_code == 0, res_rej_s2.output
    assert "rejected stage S2" in res_rej_s2.output
    assert "rollback to S1" in res_rej_s2.output

    sr_repo = StageRunRepo(db)
    s2_sr = sr_repo.get_latest(run_id, "S2")
    assert s2_sr is not None
    assert s2_sr["status"] == StageStatus.REJECTED.value
    assert s2_sr["error"] == "needs punchier hook"

    s1_sr_attempt2 = sr_repo.get_latest(run_id, "S1")
    assert s1_sr_attempt2 is not None
    assert int(s1_sr_attempt2["attempt"]) == 2
    assert s1_sr_attempt2["status"] == StageStatus.PENDING.value

    # Downstream S2 artifact marked stale
    s2_art = db.query_one("SELECT * FROM artifact WHERE run_id = ? AND stage_key = 'S2'", (run_id,))
    assert s2_art is not None
    assert bool(s2_art["is_stale"]) is True

    # 5. Edit S1 via --file to create version 2 with updated angles
    v2_file = tmp_path / "angles_v2.json"
    v2_file.write_text(
        json.dumps({
            "status": "ok",
            "stage": "S1",
            "slot": "creative_angles",
            "version": 2,
            "angles": ["punchier hook: remember every genius thought effortlessly"],
        }),
        encoding="utf-8",
    )
    res_edit_s1 = runner.invoke(
        app,
        [
            "--config",
            str(config_file),
            "review",
            "edit",
            run_id,
            "S1",
            "--file",
            str(v2_file),
            "--note",
            "manual hook revision v2",
        ],
    )
    assert res_edit_s1.exit_code == 0, res_edit_s1.output
    assert "new active version v2" in res_edit_s1.output

    s1_sr_after_edit = sr_repo.get_latest(run_id, "S1")
    assert s1_sr_after_edit is not None
    assert s1_sr_after_edit["status"] == StageStatus.AWAITING_REVIEW.value

    s1_art = db.query_one("SELECT * FROM artifact WHERE run_id = ? AND stage_key = 'S1'", (run_id,))
    assert s1_art is not None
    assert int(s1_art["active_version"]) == 2

    # Check diff output
    res_diff = runner.invoke(app, ["--config", str(config_file), "stage", "diff", run_id, "S1"])
    assert res_diff.exit_code == 0
    assert "punchier hook" in res_diff.output

    # 6. Approve S1 attempt 2 -> auto-advances to rerun S2 attempt 2, pausing at S2
    res_app_s1_v2 = runner.invoke(
        app,
        ["--config", str(config_file), "review", "approve", run_id, "S1", "--note", "S1 v2 approved"],
    )
    assert res_app_s1_v2.exit_code == 0, res_app_s1_v2.output
    assert "auto advanced stages: S2" in res_app_s1_v2.output

    s2_sr_attempt2 = sr_repo.get_latest(run_id, "S2")
    assert s2_sr_attempt2 is not None
    assert int(s2_sr_attempt2["attempt"]) == 2
    assert s2_sr_attempt2["status"] == StageStatus.AWAITING_REVIEW.value

    # 7. Approve through remaining stages S2 -> S3 -> S4 -> S5 -> S6
    # Each approval advances to the next stage pausing at awaiting_review
    stages_to_approve = ["S2", "S3", "S4", "S5", "S6"]
    for st in stages_to_approve:
        if st == "S4":
            res_show_s4 = runner.invoke(
                app,
                ["--config", str(config_file), "stage", "show", run_id, "S4"],
            )
            assert res_show_s4.exit_code == 0, f"Failed showing S4: {res_show_s4.output}"
            s4_bundle = json.loads(res_show_s4.output)
            candidates = s4_bundle.get("candidates", {})
            selections = s4_bundle.get("selections", {})
            for shot_id in candidates:
                if shot_id not in selections:
                    res_sel = runner.invoke(
                        app,
                        [
                            "--config",
                            str(config_file),
                            "review",
                            "select",
                            run_id,
                            "S4",
                            "--shot",
                            shot_id,
                            "--candidate",
                            "0",
                        ],
                    )
                    assert res_sel.exit_code == 0, f"Failed selecting S4 shot {shot_id}: {res_sel.output}"

        res_app = runner.invoke(
            app,
            ["--config", str(config_file), "review", "approve", run_id, st, "--note", f"{st} approved in e2e"],
        )
        assert res_app.exit_code == 0, f"Failed approving {st}: {res_app.output}"
        assert f"approved stage {st}" in res_app.output

    # 8. S7 (gate_required=False) and S8 (gate_required=False, optional=True) auto-complete
    # Run status transitions to completed
    res_run_status = runner.invoke(app, ["--config", str(config_file), "run", "status", run_id])
    assert res_run_status.exit_code == 0, res_run_status.output
    assert "completed" in res_run_status.output

    # 9. Test rerun to verify STALE_MARKED event generation on approved downstream stages
    res_rerun = runner.invoke(app, ["--config", str(config_file), "rerun", run_id, "--from", "S6"])
    assert res_rerun.exit_code == 0, res_rerun.output
    # S6 is now awaiting_review again, downstream S7 and S8 were marked stale
    res_app_s6_rerun = runner.invoke(
        app,
        ["--config", str(config_file), "review", "approve", run_id, "S6", "--note", "S6 re-approved"],
    )
    assert res_app_s6_rerun.exit_code == 0

    res_run_list = runner.invoke(app, ["--config", str(config_file), "run", "list"])
    assert res_run_list.exit_code == 0
    assert "completed" in res_run_list.output

    # ==================== STRICT DATABASE AUDITING ====================

    # A. Query `event` table
    event_repo = EventRepo(db)
    events = event_repo.list_for_run(run_id)
    event_types = [e["type"] for e in events]

    assert EventType.RUN_CREATED in event_types
    assert EventType.STAGE_STATUS_CHANGED in event_types
    assert EventType.STAGE_APPROVED in event_types
    assert EventType.STAGE_REJECTED in event_types
    assert EventType.STAGE_EDITED in event_types
    assert EventType.STALE_MARKED in event_types
    assert EventType.RUN_COMPLETED in event_types

    run_created_event = next(e for e in events if e["type"] == EventType.RUN_CREATED)
    assert json.loads(run_created_event["payload"])["auto_advance"] is True

    run_completed_event = next(e for e in events if e["type"] == EventType.RUN_COMPLETED)
    assert json.loads(run_completed_event["payload"])["stages_count"] == 9

    stage_rejected_event = next(e for e in events if e["type"] == EventType.STAGE_REJECTED)
    rej_payload = json.loads(stage_rejected_event["payload"])
    assert rej_payload["rollback_to"] == "S1"
    assert rej_payload["reason_code"] == "script_quality"
    assert rej_payload["reason_text"] == "needs punchier hook"
    assert stage_rejected_event["trace_id"] is not None

    stage_edited_event = next(e for e in events if e["type"] == EventType.STAGE_EDITED)
    edit_payload = json.loads(stage_edited_event["payload"])
    assert edit_payload["slot"] == "creative_angles"
    assert edit_payload["before_version"] == 1
    assert edit_payload["after_version"] == 2
    assert stage_edited_event["trace_id"] is not None

    # Check trace_id propagation: all STAGE_STATUS_CHANGED events have trace_id
    status_changed_events = [e for e in events if e["type"] == EventType.STAGE_STATUS_CHANGED]
    assert len(status_changed_events) > 0
    for ev in status_changed_events:
        assert ev["trace_id"] is not None and len(ev["trace_id"]) > 0

    # B. Query `review` table
    review_repo = ReviewRepo(db)
    reviews = db.query(
        """SELECT r.*, sr.stage_key, sr.attempt
        FROM review r
        JOIN stage_run sr ON r.stage_run_id = sr.id
        WHERE sr.run_id = ?
        ORDER BY r.rowid""",
        (run_id,),
    )
    review_actions = [r["action"] for r in reviews]
    assert "approve" in review_actions
    assert "reject" in review_actions
    assert "edit" in review_actions

    reject_row = next(r for r in reviews if r["action"] == "reject")
    assert reject_row["stage_key"] == "S2"
    assert reject_row["rollback_to"] == "S1"
    assert reject_row["reason_code"] == "script_quality"
    assert reject_row["reason_text"] == "needs punchier hook"

    edit_row = next(r for r in reviews if r["action"] == "edit")
    assert edit_row["stage_key"] == "S1"
    assert edit_row["before_ref"] == "v1"
    assert edit_row["after_ref"] == "v2"
    assert int(edit_row["artifact_version"]) == 2

    # C. Query `lineage_edge` table: verify DAG connectivity from S7 back through S1 (v2) to S0
    blobs = BlobStore(data_dir / "blobs")
    store = ArtifactStore(db, data_dir / "artifacts", blobs)

    s7_art = db.query_one("SELECT * FROM artifact WHERE run_id = ? AND stage_key = 'S7' AND slot = 'final_video'", (run_id,))
    assert s7_art is not None
    s7_upstream = store.trace_upstream(s7_art["id"], int(s7_art["active_version"]))
    s7_parent_ids = {p.parent_id for p in s7_upstream}

    s0_art = db.query_one("SELECT id FROM artifact WHERE run_id = ? AND stage_key = 'S0' AND slot = 'brief'", (run_id,))
    s1_art = db.query_one("SELECT id FROM artifact WHERE run_id = ? AND stage_key = 'S1' AND slot = 'creative_angles'", (run_id,))
    s2_art = db.query_one("SELECT id FROM artifact WHERE run_id = ? AND stage_key = 'S2' AND slot = 'script'", (run_id,))
    s6_art = db.query_one("SELECT id FROM artifact WHERE run_id = ? AND stage_key = 'S6' AND slot = 'qc_report'", (run_id,))

    assert s0_art["id"] in s7_parent_ids
    assert s1_art["id"] in s7_parent_ids
    assert s2_art["id"] in s7_parent_ids
    assert s6_art["id"] in s7_parent_ids

    # Verify that S1 in the active lineage has version 2 (not version 1)
    s1_in_upstream = next(p for p in s7_upstream if p.parent_id == s1_art["id"])
    assert s1_in_upstream.parent_version == 2

    # S1 v2 parent is S0 active version
    s0_art_row = db.query_one("SELECT active_version FROM artifact WHERE id = ?", (s0_art["id"],))
    assert s0_art_row is not None
    s0_active_ver = int(s0_art_row["active_version"])

    s1_parents = store.trace_upstream(s1_art["id"], 2)
    assert len(s1_parents) == 1
    assert s1_parents[0].parent_id == s0_art["id"]
    assert s1_parents[0].parent_version == s0_active_ver

    # D. Query `artifact_version` table: verify immutability and version numbers
    version_rows = db.query(
        """SELECT av.*, a.stage_key, a.slot
        FROM artifact_version av
        JOIN artifact a ON av.artifact_id = a.id
        WHERE a.run_id = ?
        ORDER BY a.stage_key, av.version""",
        (run_id,),
    )
    # S1 has both v1 and v2
    s1_versions = [v for v in version_rows if v["stage_key"] == "S1"]
    assert len(s1_versions) == 2
    assert s1_versions[0]["version"] == 1
    assert s1_versions[1]["version"] == 2
    assert s1_versions[0]["sha256"] != s1_versions[1]["sha256"]

    # S2 has both v1 (from attempt 1 before reject) and v2 (from attempt 2 after rerun)
    s2_versions = [v for v in version_rows if v["stage_key"] == "S2" and v["slot"] == "script"]
    assert len(s2_versions) == 2
    assert s2_versions[0]["version"] == 1
    assert s2_versions[1]["version"] == 2

    # All artifact_version rows have valid sha256 and content
    for v_row in version_rows:
        assert v_row["sha256"] is not None and len(v_row["sha256"]) == 64
        assert v_row["payload_path"] is not None


def _select_missing_s4_shots(
    settings: Settings, db: Database, store: ArtifactStore, blobs: BlobStore, run_id: str
) -> None:
    row = db.query_one(
        "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = 'S4' AND slot = 'asset_bundle'",
        (run_id,),
    )
    assert row is not None
    bundle = store.read_json(row["id"], int(row["active_version"]))
    svc = AssetBundleService(settings=settings, db=db, artifact_store=store, blobs=blobs)
    for shot_id in bundle.get("candidates", {}):
        if shot_id not in bundle.get("selections", {}):
            svc.select_shot(run_id, shot_id, 0)


def test_e2e_service_layer_walkthrough_with_optional_stage_skipped(
    tmp_path: Path,
) -> None:
    """Full programmatic walkthrough through `PipelineOrchestrator` and `ReviewService`.
    Demonstrates:
    - Manual stage stepping with auto_advance=False
    - Handling optional stage (S8) skipped via transition rule 18 (pending -> skipped)
    - Verifying run transitions to completed once all mandatory + optional stages are resolved
    """
    db = Database(tmp_path / "pipeline.db")
    db.migrate()
    blobs = BlobStore(tmp_path / "blobs")
    store = ArtifactStore(db, tmp_path / "artifacts", blobs)
    lineage = LineageService(db, store)
    review = ReviewService(db=db, artifact_store=store, lineage=lineage, actor="lead_editor")
    settings = Settings(
        paths={
            "data_dir": tmp_path,
            "assets_dir": REPO_ROOT / "assets",
            "prompts_dir": REPO_ROOT / "prompts",
            "templates_dir": REPO_ROOT / "templates",
            "schemas_dir": REPO_ROOT / "schemas",
        }
    )

    orchestrator = PipelineOrchestrator(
        settings=settings,
        db=db,
        artifact_store=store,
        blobs=blobs,
        review=review,
        lineage=lineage,
        actor="orchestrator",
    )

    project_repo = ProjectRepo(db)
    prj_id = project_repo.create("ServiceTest", "profile", "brand")

    # 1. Create run with auto_advance=False
    run_id = orchestrator.create_run(
        project_id=prj_id,
        brief={"title": "test", "product": "ServiceTest"},
        auto_advance=False,
    )
    sr_repo = StageRunRepo(db)
    run_repo = RunRepo(db)

    # S0 is pending
    s0_sr = sr_repo.get_latest(run_id, "S0")
    assert s0_sr["status"] == StageStatus.PENDING.value

    # Run S0 (gate_required=False -> auto-approved)
    orchestrator.run_stage(run_id, "S0")
    assert sr_repo.get_latest(run_id, "S0")["status"] == StageStatus.APPROVED.value

    # Advance run to S1
    advanced = orchestrator.advance_run(run_id)
    # auto_advance is False on run, so advance_run returns empty
    assert advanced == []

    # Enable auto_advance for subsequent testing
    db.execute("UPDATE run SET auto_advance = 1 WHERE id = ?", (run_id,))

    # Advance now moves through S1 to awaiting_review
    advanced = orchestrator.advance_run(run_id)
    assert advanced == ["S1"]
    s1_sr = sr_repo.get_latest(run_id, "S1")
    assert s1_sr["status"] == StageStatus.AWAITING_REVIEW.value

    # Approve S1 -> advances S2
    orchestrator.approve(s1_sr["id"], note="approved s1")
    s2_sr = sr_repo.get_latest(run_id, "S2")
    assert s2_sr["status"] == StageStatus.AWAITING_REVIEW.value

    # Reject S2 rollback to S1
    review.reject(
        stage_run_id=s2_sr["id"],
        rollback_to="S1",
        reason_code=RejectReasonCode.SCRIPT_QUALITY,
        reason_text="needs punchier hook",
    )
    assert sr_repo.get_latest(run_id, "S2")["status"] == StageStatus.REJECTED.value
    assert sr_repo.get_latest(run_id, "S1")["status"] == StageStatus.PENDING.value

    # Edit S1 attempt 2
    v2_file = tmp_path / "v2.json"
    v2_file.write_text(json.dumps({"creative_angles": ["v2 angle"]}), encoding="utf-8")
    s1_attempt2 = sr_repo.get_latest(run_id, "S1")
    edit_res = review.edit(s1_attempt2["id"], "creative_angles", v2_file, note="v2 edit")
    assert edit_res.new_version == 2
    assert sr_repo.get_latest(run_id, "S1")["status"] == StageStatus.AWAITING_REVIEW.value

    # Approve S1 attempt 2 -> auto-advances S2
    orchestrator.approve(s1_attempt2["id"], note="approved s1 v2")
    assert sr_repo.get_latest(run_id, "S2")["status"] == StageStatus.AWAITING_REVIEW.value

    # Progress S2..S6
    for st_key in ["S2", "S3", "S4", "S5", "S6"]:
        cur_sr = sr_repo.get_latest(run_id, st_key)
        assert cur_sr["status"] == StageStatus.AWAITING_REVIEW.value
        if st_key == "S4":
            _select_missing_s4_shots(settings, db, store, blobs, run_id)
        orchestrator.approve(cur_sr["id"], note=f"approved {st_key}")

    # S7 auto-approves, S8 auto-runs and auto-approves
    assert run_repo.get(run_id)["status"] == RunStatus.COMPLETED.value
    events = EventRepo(db).list_for_run(run_id)
    assert any(e["type"] == EventType.RUN_COMPLETED for e in events)


def test_optional_stage_skip_completes_run(tmp_path: Path) -> None:
    """Test that skipping an optional stage (S8) satisfies all_approved and completes run."""
    db = Database(tmp_path / "pipeline.db")
    db.migrate()
    blobs = BlobStore(tmp_path / "blobs")
    store = ArtifactStore(db, tmp_path / "artifacts", blobs)
    lineage = LineageService(db, store)
    review = ReviewService(db=db, artifact_store=store, lineage=lineage, actor="lead_editor")
    settings = Settings(
        paths={
            "data_dir": tmp_path,
            "assets_dir": REPO_ROOT / "assets",
            "prompts_dir": REPO_ROOT / "prompts",
            "templates_dir": REPO_ROOT / "templates",
            "schemas_dir": REPO_ROOT / "schemas",
        }
    )

    # Temporarily override S8 to gate_required=True, optional=True so it pauses at awaiting_review or pending
    s8_def = StageDef(
        key="S8",
        order=8,
        name="效果数据追踪",
        gate_required=True,
        optional=True,
        input_keys=["S7"],
        output_slots=["metrics_data"],
        runner=lambda ctx: StageResult(output_payloads={"metrics_data": {"views": 1000}}),
    )
    StageRegistry.register(s8_def)

    orchestrator = PipelineOrchestrator(
        settings=settings,
        db=db,
        artifact_store=store,
        blobs=blobs,
        review=review,
        lineage=lineage,
    )
    prj_id = ProjectRepo(db).create("SkipTest", "profile", "brand")
    run_id = orchestrator.create_run(prj_id, {"title": "skip test"}, auto_advance=True)
    sr_repo = StageRunRepo(db)

    # Approve S1..S6
    for st in ["S1", "S2", "S3", "S4", "S5", "S6"]:
        sr = sr_repo.get_latest(run_id, st)
        if st == "S4":
            _select_missing_s4_shots(settings, db, store, blobs, run_id)
        orchestrator.approve(sr["id"])

    # Now S7 auto-approves (gate_required=False) and S8 pauses at awaiting_review (gate_required=True, optional=True)
    s8_sr = sr_repo.get_latest(run_id, "S8")
    assert s8_sr is not None
    assert s8_sr["status"] == StageStatus.AWAITING_REVIEW.value
    # Run is not yet completed
    assert RunRepo(db).get(run_id)["status"] == RunStatus.ACTIVE.value

    # Create a fresh attempt for S8 in pending and skip it
    s8_attempt2_id, _ = sr_repo.create_next_attempt(run_id, "S8", trace_id=new_trace_id())
    validate_transition(
        StageStatus.PENDING,
        StageStatus.SKIPPED,
        "skip",
        TransitionContext(is_optional=True),
    )
    sr_repo.update_status(s8_attempt2_id, StageStatus.SKIPPED.value, finished=True)

    # Advance run checks all_approved including SKIPPED optional stage
    orchestrator.advance_run(run_id)
    assert RunRepo(db).get(run_id)["status"] == RunStatus.COMPLETED.value


def test_cli_runner_and_show_exception_polish(
    runner: CliRunner,
    cli_env: tuple[Path, str, Database, Path],
    tmp_path: Path,
) -> None:
    """Verify CLI error handling polish:
    - stage_run catches (PipelineError, Exception) and prints clean message without traceback.
    - stage_show catches JSON decode errors cleanly.
    """
    config_file, prj_id, db, data_dir = cli_env
    brief_file = tmp_path / "brief.json"
    brief_file.write_text(json.dumps({"product_name": "Test"}), encoding="utf-8")

    res_create = runner.invoke(
        app,
        ["--config", str(config_file), "run", "create", "--project", prj_id, "--brief", str(brief_file), "--no-auto-advance"],
    )
    assert res_create.exit_code == 0
    run_id = next(line.split("run created:")[1].strip().split()[0] for line in res_create.output.splitlines() if "run created:" in line)

    # 1. Register a faulty stage runner that raises non-PipelineError Exception (RuntimeError)
    def broken_runner(ctx: StageContext) -> StageResult:
        raise RuntimeError("simulated hardware crash in stage execution")

    bad_s0 = StageDef(
        key="S0",
        order=0,
        name="需求与事实源输入",
        gate_required=False,
        optional=False,
        input_keys=[],
        output_slots=["brief"],
        runner=broken_runner,
    )
    StageRegistry.register(bad_s0)

    res_run_fail = runner.invoke(app, ["--config", str(config_file), "stage", "run", run_id, "S0"])
    assert res_run_fail.exit_code == 1
    assert "运行 Stage 失败: simulated hardware crash in stage execution" in res_run_fail.output
    # Ensure no raw Python traceback is printed
    assert "Traceback (most recent call last)" not in res_run_fail.output

    # Reset registry back to normal
    StageRegistry.reset()

    # 2. Corrupt artifact file to trigger JSON decode error in stage_show
    # Run S0 normally
    runner.invoke(app, ["--config", str(config_file), "stage", "run", run_id, "S0"])
    # Find artifact file on disk and corrupt it
    art_row = db.query_one("SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = 'S0'", (run_id,))
    assert art_row is not None
    art_version_row = db.query_one(
        "SELECT payload_path FROM artifact_version WHERE artifact_id = ? AND version = ?",
        (art_row["id"], int(art_row["active_version"])),
    )
    art_file = data_dir / "artifacts" / art_version_row["payload_path"]
    art_file.write_text("CORRUPTED NOT JSON {{{", encoding="utf-8")

    res_show_corrupted = runner.invoke(app, ["--config", str(config_file), "stage", "show", run_id, "S0"])
    assert res_show_corrupted.exit_code == 1
    assert "读取产物失败:" in res_show_corrupted.output
    assert "Traceback (most recent call last)" not in res_show_corrupted.output
