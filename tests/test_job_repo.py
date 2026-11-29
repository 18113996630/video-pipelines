import pytest

from app.core.errors import NotFoundError
from app.storage.db import Database
from app.storage.repositories import JobRepo, StageRunRepo


def test_job_repo_lifecycle_and_queries(db: Database, run_id: str) -> None:
    stage_run_id = StageRunRepo(db).create(run_id, "S4")
    repo = JobRepo(db)

    first_job_id = repo.enqueue(stage_run_id, sub_key="shot:shot_01")
    assert first_job_id.startswith("job_")
    queued = repo.get(first_job_id)
    assert queued["stage_run_id"] == stage_run_id
    assert queued["sub_key"] == "shot:shot_01"
    assert queued["state"] == "queued"
    assert queued["attempts"] == 0
    assert queued["available_at"]

    leased = repo.lease(first_job_id)
    assert leased["state"] == "leased"
    assert leased["attempts"] == 1

    repo.mark_done(first_job_id)
    assert repo.get(first_job_id)["state"] == "done"

    second_job_id = repo.enqueue(stage_run_id, sub_key="shot:shot_01")
    repo.lease(second_job_id)
    repo.mark_failed(second_job_id, available_at="2099-01-01T00:00:00+00:00")
    failed = repo.get(second_job_id)
    assert failed["state"] == "failed"
    assert failed["available_at"] == "2099-01-01T00:00:00+00:00"

    third_job_id = repo.enqueue(stage_run_id, sub_key="shot:shot_02")

    jobs = repo.list_for_stage_run(stage_run_id)
    assert [row["id"] for row in jobs] == [first_job_id, second_job_id, third_job_id]

    latest_shot_01 = repo.get_latest_by_sub_key(stage_run_id, "shot:shot_01")
    assert latest_shot_01 is not None
    assert latest_shot_01["id"] == second_job_id
    assert repo.get_latest_by_sub_key(stage_run_id, "shot:missing") is None


def test_job_repo_missing_job_raises_not_found(db: Database) -> None:
    repo = JobRepo(db)
    with pytest.raises(NotFoundError):
        repo.get("job_missing")
    with pytest.raises(NotFoundError):
        repo.lease("job_missing")
    with pytest.raises(NotFoundError):
        repo.mark_done("job_missing")
    with pytest.raises(NotFoundError):
        repo.mark_failed("job_missing")
