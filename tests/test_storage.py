import hashlib
import threading
from pathlib import Path

import pytest

from app.core.errors import NotFoundError, StorageError
from app.storage.artifact_store import ArtifactStore, ParentRef
from app.storage.blob_store import BlobStore
from app.storage.db import MIGRATIONS, Database
from app.storage.repositories import (
    AssetRepo,
    EventRepo,
    ProjectRepo,
    ReviewRepo,
    RunRepo,
    StageRunRepo,
)


def test_migrate_creates_tables_and_is_idempotent(db: Database) -> None:
    expected = {
        "project", "run", "stage_run", "artifact", "artifact_version", "lineage_edge",
        "review", "model_call", "event", "cache_entry", "asset", "asset_version",
        "metric_record", "job", "schema_version",
    }
    rows = db.query("SELECT name FROM sqlite_master WHERE type='table'")
    assert expected.issubset({row["name"] for row in rows})
    assert db.migrate() == 2
    assert db.query_one("PRAGMA foreign_keys")[0] == 1


def test_foreign_keys_enforced(db: Database) -> None:
    with pytest.raises(StorageError):
        db.execute(
            "INSERT INTO run(id, project_id, created_at) VALUES ('run_x', 'prj_missing', 'now')"
        )


def test_blob_dedup_and_missing(tmp_path: Path) -> None:
    blobs = BlobStore(tmp_path / "blobs")
    first = blobs.put(b"hello")
    second = blobs.put(b"hello")
    assert first == second
    assert blobs.exists(first)
    assert blobs.get_path(first).read_bytes() == b"hello"
    with pytest.raises(NotFoundError):
        blobs.get_path("0" * 64)


def test_artifact_versions_increment_and_active(store: ArtifactStore, run_id: str) -> None:
    artifact_id = store.create_artifact(run_id, "S2", "script", "script")
    first = store.add_json_version(artifact_id, {"台词": "你好"}, "model", "mock-llm")
    second = store.add_json_version(artifact_id, {"台词": "世界"}, "human", "owner")
    assert (first.version, second.version) == (1, 2)
    assert store.get_active_version(artifact_id).version == 2
    assert store.read_json(artifact_id, 1) == {"台词": "你好"}
    store.set_active_version(artifact_id, 1)
    assert store.get_active_version(artifact_id).version == 1
    assert len(store.list_versions(artifact_id)) == 2


def test_artifact_version_immutable(store: ArtifactStore, run_id: str, db: Database) -> None:
    artifact_id = store.create_artifact(run_id, "S2", "script", "script")
    store.add_json_version(artifact_id, {"a": 1}, "model", "mock-llm")
    with pytest.raises(StorageError):
        db.execute("UPDATE artifact_version SET sha256='x' WHERE artifact_id=?", (artifact_id,))
    with pytest.raises(StorageError):
        db.execute("DELETE FROM artifact_version WHERE artifact_id=?", (artifact_id,))


def test_event_append_only(db: Database, run_id: str) -> None:
    repo = EventRepo(db)
    event_id = repo.append("state_change", "owner", run_id=run_id, payload={"from": "pending"})
    with pytest.raises(StorageError):
        db.execute("DELETE FROM event WHERE id=?", (event_id,))
    with pytest.raises(StorageError):
        db.execute("UPDATE event SET type='x' WHERE id=?", (event_id,))
    assert len(repo.list_for_run(run_id)) == 1


def test_cjk_payload_roundtrip_and_hash_stable(store: ArtifactStore, run_id: str) -> None:
    artifact_id = store.create_artifact(run_id, "S2", "script", "script")
    payload = {"台词": "你好，世界", "卖点": "快速记录"}
    first = store.add_json_version(artifact_id, payload, "model", "mock-llm")
    second = store.add_json_version(artifact_id, payload, "model", "mock-llm")
    assert first.sha256 == second.sha256
    assert store.read_json(artifact_id, 2) == payload


def test_lineage_trace_upstream(store: ArtifactStore, run_id: str) -> None:
    brief = store.create_artifact(run_id, "S0", "brief", "brief")
    script = store.create_artifact(run_id, "S2", "script", "script")
    video = store.create_artifact(run_id, "S5", "video_final", "video")
    store.add_json_version(brief, {"goal": "conversion"}, "human", "owner")
    store.add_json_version(script, {"segments": []}, "model", "mock-llm", parents=[ParentRef("artifact", brief, 1)])
    store.add_json_version(
        video, {"path": "x.mp4"}, "system", "ffmpeg",
        parents=[ParentRef("artifact", script, 1), ParentRef("asset", "asset_media", 2)],
    )
    upstream = set(store.trace_upstream(video, 1))
    assert upstream == {
        ParentRef("artifact", script, 1),
        ParentRef("artifact", brief, 1),
        ParentRef("asset", "asset_media", 2),
    }


def test_asset_upsert_dedup_and_new_version(db: Database, project_id: str) -> None:
    repo = AssetRepo(db)
    asset_id, version, changed = repo.upsert(project_id, "media", "rec_1", {"id": "rec_1"}, "hash_a")
    assert (version, changed) == (1, True)
    same_id, same_version, same_changed = repo.upsert(project_id, "media", "rec_1", {"id": "rec_1"}, "hash_a")
    assert same_id == asset_id
    assert (same_version, same_changed) == (1, False)
    _, new_version, new_changed = repo.upsert(project_id, "media", "rec_1", {"id": "rec_1", "tags": ["x"]}, "hash_b")
    assert (new_version, new_changed) == (2, True)


def test_transaction_begin_immediate_locks_other_connection(db: Database) -> None:
    other = Database(db.path)
    other.execute("PRAGMA busy_timeout=0")
    try:
        with db.transaction():
            with pytest.raises(StorageError):
                other.execute("BEGIN IMMEDIATE")
    finally:
        other.close()


def test_transaction_wraps_sqlite_errors(db: Database) -> None:
    with pytest.raises(StorageError):
        with db.transaction() as conn:
            conn.execute("INSERT INTO nonexistent_table VALUES (1)")


def test_execute_inside_transaction_rolls_back(db: Database, project_id: str) -> None:
    with pytest.raises(RuntimeError):
        with db.transaction():
            db.execute(
                "INSERT INTO project(id, name, product_profile_ref, brand_kit_ref, created_at) VALUES ('prj_tmp', 'tmp', 'r', 'r', 'now')"
            )
            raise RuntimeError("boom")
    assert db.query_one("SELECT * FROM project WHERE id='prj_tmp'") is None


def test_nested_transaction_with_savepoints(db: Database) -> None:
    # 1. Successful nested transaction
    with db.transaction():
        db.execute(
            "INSERT INTO project(id, name, product_profile_ref, brand_kit_ref, created_at) VALUES ('p1', 'p1', 'r', 'r', 'now')"
        )
        with db.transaction():
            db.execute(
                "INSERT INTO project(id, name, product_profile_ref, brand_kit_ref, created_at) VALUES ('p2', 'p2', 'r', 'r', 'now')"
            )
    assert db.query_one("SELECT * FROM project WHERE id='p1'") is not None
    assert db.query_one("SELECT * FROM project WHERE id='p2'") is not None

    # 2. Inner transaction rollback rolls back only inner work when caught
    with db.transaction():
        db.execute(
            "INSERT INTO project(id, name, product_profile_ref, brand_kit_ref, created_at) VALUES ('p3', 'p3', 'r', 'r', 'now')"
        )
        try:
            with db.transaction():
                db.execute(
                    "INSERT INTO project(id, name, product_profile_ref, brand_kit_ref, created_at) VALUES ('p4', 'p4', 'r', 'r', 'now')"
                )
                raise RuntimeError("inner fail")
        except RuntimeError:
            pass
    assert db.query_one("SELECT * FROM project WHERE id='p3'") is not None
    assert db.query_one("SELECT * FROM project WHERE id='p4'") is None

    # 3. Outer transaction rollback rolls back everything
    try:
        with db.transaction():
            db.execute(
                "INSERT INTO project(id, name, product_profile_ref, brand_kit_ref, created_at) VALUES ('p5', 'p5', 'r', 'r', 'now')"
            )
            with db.transaction():
                db.execute(
                    "INSERT INTO project(id, name, product_profile_ref, brand_kit_ref, created_at) VALUES ('p6', 'p6', 'r', 'r', 'now')"
                )
            raise RuntimeError("outer fail")
    except RuntimeError:
        pass
    assert db.query_one("SELECT * FROM project WHERE id='p5'") is None
    assert db.query_one("SELECT * FROM project WHERE id='p6'") is None


def test_concurrent_add_version_across_connections(
    tmp_path: Path, db: Database, store: ArtifactStore, run_id: str
) -> None:
    artifact_id = store.create_artifact(run_id, "S2", "script", "script")
    errors: list[BaseException] = []
    barrier = threading.Barrier(2)

    def writer(index: int) -> None:
        local_db = Database(db.path)
        local_store = ArtifactStore(local_db, tmp_path / "artifacts", BlobStore(tmp_path / "blobs"))
        try:
            barrier.wait(timeout=10)
            for step in range(5):
                local_store.add_json_version(
                    artifact_id, {"writer": index, "step": step}, "model", f"writer_{index}"
                )
        except BaseException as exc:
            errors.append(exc)
        finally:
            local_db.close()

    threads = [threading.Thread(target=writer, args=(index,)) for index in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert errors == []
    versions = store.list_versions(artifact_id)
    assert len(versions) == 10
    for ref in versions:
        assert hashlib.sha256(ref.payload_path.read_bytes()).hexdigest() == ref.sha256


def test_payload_path_stored_relative(store: ArtifactStore, run_id: str, db: Database) -> None:
    artifact_id = store.create_artifact(run_id, "S2", "script", "script")
    store.add_json_version(artifact_id, {"a": 1}, "model", "mock-llm")
    row = db.query_one(
        "SELECT payload_path FROM artifact_version WHERE artifact_id=?", (artifact_id,)
    )
    assert not row["payload_path"].startswith("/")


def test_project_name_unique(db: Database, project_id: str) -> None:
    with pytest.raises(StorageError):
        ProjectRepo(db).create("FlowNote", "r", "r")


def test_add_version_rejects_unsafe_filename(store: ArtifactStore, run_id: str, tmp_path: Path) -> None:
    artifact_id = store.create_artifact(run_id, "S2", "script", "script")
    for bad in ("../evil.json", "a/b.json", "/tmp/evil.json", "", ".."):
        with pytest.raises(StorageError):
            store.add_version(artifact_id, b"x", bad, "model", "mock-llm")
    assert store.list_versions(artifact_id) == []
    assert not (tmp_path / "evil.json").exists()


def test_read_payload_missing_file(store: ArtifactStore, run_id: str) -> None:
    artifact_id = store.create_artifact(run_id, "S2", "script", "script")
    ref = store.add_json_version(artifact_id, {"a": 1}, "model", "mock-llm")
    ref.payload_path.unlink()
    with pytest.raises(NotFoundError):
        store.read_payload(artifact_id, 1)


def test_reopen_keeps_pragmas(db: Database) -> None:
    other = Database(db.path)
    try:
        assert other.query_one("PRAGMA journal_mode")[0] == "wal"
        assert other.query_one("PRAGMA foreign_keys")[0] == 1
    finally:
        other.close()


def test_migration_v1_to_v2_upgrade(tmp_path: Path) -> None:
    path = tmp_path / "upgrade.db"
    first = Database(path)
    with first.transaction() as conn:
        conn.execute("CREATE TABLE schema_version(version INTEGER NOT NULL)")
        for statement in MIGRATIONS[1]:
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (1)")
        conn.execute(
            "INSERT INTO project(id, name, product_profile_ref, brand_kit_ref, created_at) VALUES ('prj_u', 'u', 'r', 'r', 'now')"
        )
        conn.execute(
            "INSERT INTO asset(id, project_id, kind, key, created_at) VALUES ('asset_u', 'prj_u', 'media', 'm', 'now')"
        )
        conn.execute(
            "INSERT INTO asset_version(asset_id, version, content_hash, payload, file_ref, created_at) VALUES ('asset_u', 1, 'h', '{}', 'f', 'now')"
        )
    first.close()
    second = Database(path)
    assert second.migrate() == 2
    columns = {row["name"] for row in second.query("PRAGMA table_info(asset_version)")}
    assert "blob_sha" in columns
    row = second.query_one("SELECT * FROM asset_version WHERE asset_id='asset_u'")
    assert row["content_hash"] == "h"
    assert row["blob_sha"] is None
    second.close()


def test_stage_run_create_and_lifecycle(db: Database, run_id: str) -> None:
    repo = StageRunRepo(db)
    sr_id = repo.create(run_id, "S0", attempt=1, input_refs=["asset:x:1"])
    row = repo.get(sr_id)
    assert row["id"] == sr_id
    assert row["run_id"] == run_id
    assert row["stage_key"] == "S0"
    assert row["attempt"] == 1
    assert row["status"] == "pending"
    assert row["input_refs"] == '["asset:x:1"]'
    assert row["started_at"] is None
    assert row["finished_at"] is None
    assert row["error"] is None

    latest = repo.get_latest(run_id, "S0")
    assert latest is not None
    assert latest["id"] == sr_id

    repo.update_status(sr_id, "running")
    running_row = repo.get(sr_id)
    assert running_row["status"] == "running"
    assert running_row["started_at"] is not None
    assert running_row["finished_at"] is None

    repo.update_status(sr_id, "approved", finished=True)
    finished_row = repo.get(sr_id)
    assert finished_row["status"] == "approved"
    assert finished_row["finished_at"] is not None


def test_stage_run_attempts_and_feedback(db: Database, run_id: str) -> None:
    repo = StageRunRepo(db)
    sr_id_1 = repo.create(run_id, "S1", attempt=1, input_refs=["ref:a"])
    repo.update_status(sr_id_1, "rejected", error="script rejected", finished=True)

    sr_id_2, attempt_2 = repo.create_next_attempt(
        run_id, "S1", trace_id="trace_retry", feedback_text="improve hook"
    )
    assert attempt_2 == 2
    row_2 = repo.get(sr_id_2)
    assert row_2["attempt"] == 2
    assert row_2["status"] == "pending"
    assert row_2["feedback_text"] == "improve hook"
    assert row_2["trace_id"] == "trace_retry"
    assert row_2["input_refs"] == '["ref:a"]'

    latest = repo.get_latest(run_id, "S1")
    assert latest is not None
    assert latest["id"] == sr_id_2
    assert latest["attempt"] == 2

    runs = repo.list_for_run(run_id)
    assert len(runs) == 2
    assert [r["id"] for r in runs] == [sr_id_1, sr_id_2]

    sr_fresh_id, fresh_attempt = repo.create_next_attempt(run_id, "S2", trace_id="trace_s2")
    assert fresh_attempt == 1
    assert repo.get(sr_fresh_id)["attempt"] == 1


def test_stage_run_errors_and_not_found(db: Database, run_id: str) -> None:
    repo = StageRunRepo(db)
    with pytest.raises(NotFoundError):
        repo.get("sr_nonexistent")
    with pytest.raises(NotFoundError):
        repo.update_status("sr_nonexistent", "running")


def test_review_repo_crud_and_ordering(db: Database, run_id: str) -> None:
    sr_repo = StageRunRepo(db)
    sr_id = sr_repo.create(run_id, "S1")

    rev_repo = ReviewRepo(db)
    rev_id_1 = rev_repo.create(
        stage_run_id=sr_id,
        actor="lead_editor",
        action="reject",
        reason_code="SCRIPT_QUALITY",
        reason_text="Pacing too slow",
        rollback_to="S0",
        note="revise script",
        artifact_id="art_1",
        artifact_version=1,
    )
    rev_row_1 = rev_repo.get(rev_id_1)
    assert rev_row_1["stage_run_id"] == sr_id
    assert rev_row_1["actor"] == "lead_editor"
    assert rev_row_1["action"] == "reject"
    assert rev_row_1["reason_code"] == "SCRIPT_QUALITY"
    assert rev_row_1["reason_text"] == "Pacing too slow"
    assert rev_row_1["rollback_to"] == "S0"
    assert rev_row_1["artifact_id"] == "art_1"
    assert rev_row_1["artifact_version"] == 1

    rev_id_2 = rev_repo.create(
        stage_run_id=sr_id,
        actor="producer",
        action="approve",
        note="looks good now",
    )
    reviews = rev_repo.list_for_stage_run(sr_id)
    assert len(reviews) == 2
    assert reviews[0]["id"] == rev_id_1
    assert reviews[1]["id"] == rev_id_2

    assert rev_repo.list_for_stage_run("sr_other") == []
    with pytest.raises(NotFoundError):
        rev_repo.get("rev_nonexistent")


def test_run_repo_get_list_update(db: Database, project_id: str, run_id: str) -> None:
    repo = RunRepo(db)
    row = repo.get(run_id)
    assert row["id"] == run_id
    assert row["status"] == "active"

    repo.update_status(run_id, "completed")
    updated_row = repo.get(run_id)
    assert updated_row["status"] == "completed"

    run_id_2 = repo.create(project_id)
    runs = repo.list(limit=10)
    assert len(runs) >= 2
    assert runs[0]["id"] == run_id_2

    limited = repo.list(limit=1)
    assert len(limited) == 1

    with pytest.raises(NotFoundError):
        repo.get("run_nonexistent")
    with pytest.raises(NotFoundError):
        repo.update_status("run_nonexistent", "aborted")
