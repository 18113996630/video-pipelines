from __future__ import annotations

from dataclasses import dataclass

from app.core.events import EventRecorder, EventType
from app.core.state_machine import StageStatus, validate_transition
from app.stages.registry import StageRegistry
from app.storage.artifact_store import ArtifactStore
from app.storage.db import Database
from app.storage.repositories import RunRepo, StageRunRepo


@dataclass(frozen=True)
class ImpactedItem:
    artifact_id: str
    stage_key: str
    slot: str
    current_version: int


class LineageService:
    def __init__(self, db: Database, artifact_store: ArtifactStore) -> None:
        self._db = db
        self._store = artifact_store

    def _stage_order(self, stage_key: str) -> int:
        try:
            return StageRegistry.get(stage_key).order
        except Exception:
            return 999

    def trace_downstream_artifacts(self, artifact_id: str, version: int) -> list[ImpactedItem]:
        self._store.get_artifact(artifact_id)
        rows = self._db.query(
            """WITH RECURSIVE downstream(child_artifact_id, child_version) AS (
                SELECT child_artifact_id, child_version
                FROM lineage_edge
                WHERE parent_type = 'artifact' AND parent_id = ? AND parent_version = ?
                UNION
                SELECT le.child_artifact_id, le.child_version
                FROM lineage_edge le
                JOIN downstream ds
                  ON le.parent_type = 'artifact'
                 AND le.parent_id = ds.child_artifact_id
                 AND le.parent_version = ds.child_version
            )
            SELECT DISTINCT d.child_artifact_id, a.stage_key, a.slot, a.active_version
            FROM downstream d
            JOIN artifact a ON a.id = d.child_artifact_id""",
            (artifact_id, version),
        )
        items = [
            ImpactedItem(
                artifact_id=row["child_artifact_id"],
                stage_key=row["stage_key"],
                slot=row["slot"],
                current_version=int(row["active_version"]),
            )
            for row in rows
        ]
        items.sort(
            key=lambda item: (
                self._stage_order(item.stage_key),
                item.stage_key,
                item.slot,
                item.artifact_id,
            )
        )
        return items

    def preview_stale_impact(self, run_id: str, source_stage_key: str) -> list[ImpactedItem]:
        RunRepo(self._db).get(run_id)
        artifacts = self._db.query(
            "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = ?",
            (run_id, source_stage_key),
        )
        seen_ids: set[str] = set()
        impacted: list[ImpactedItem] = []

        for art in artifacts:
            active_ver = int(art["active_version"])
            if active_ver <= 0:
                continue
            downstream = self.trace_downstream_artifacts(art["id"], active_ver)
            for item in downstream:
                if item.artifact_id not in seen_ids:
                    seen_ids.add(item.artifact_id)
                    impacted.append(item)

        impacted.sort(
            key=lambda item: (
                self._stage_order(item.stage_key),
                item.stage_key,
                item.slot,
                item.artifact_id,
            )
        )
        return impacted

    def cascade_stale(self, run_id: str, source_stage_key: str, actor: str) -> list[str]:
        impacted = self.preview_stale_impact(run_id, source_stage_key)

        candidate_keys: list[str] = []
        try:
            for k in StageRegistry.get_downstream_keys(source_stage_key):
                if k not in candidate_keys:
                    candidate_keys.append(k)
        except Exception:
            pass

        for item in impacted:
            if item.stage_key not in candidate_keys and item.stage_key != source_stage_key:
                candidate_keys.append(item.stage_key)

        candidate_keys.sort(key=lambda k: (self._stage_order(k), k))

        sr_repo = StageRunRepo(self._db)
        event_recorder = EventRecorder(self._db, actor=actor)
        stale_stage_keys: list[str] = []

        with self._db.transaction():
            for item in impacted:
                self._store.mark_stale(item.artifact_id, stale=True)

            for stage_key in candidate_keys:
                latest = sr_repo.get_latest(run_id, stage_key)
                if latest is None:
                    continue
                curr_status = latest["status"]
                if curr_status in (StageStatus.APPROVED.value, StageStatus.AWAITING_REVIEW.value):
                    validate_transition(curr_status, StageStatus.STALE, "upstream_changed")
                    sr_repo.update_status(latest["id"], StageStatus.STALE.value)
                    event_recorder.record(
                        EventType.STALE_MARKED,
                        run_id=run_id,
                        stage_run_id=latest["id"],
                        trace_id=latest["trace_id"],
                        actor=actor,
                        payload={
                            "source_stage_key": source_stage_key,
                            "stage_key": stage_key,
                            "previous_status": curr_status,
                        },
                    )
                    stale_stage_keys.append(stage_key)

        return stale_stage_keys
