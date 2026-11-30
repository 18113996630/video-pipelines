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

    def _apply_stale_to_run_stages(
        self,
        *,
        run_id: str,
        candidate_keys: list[str],
        actor: str,
        event_extra: dict[str, object],
        sr_repo: StageRunRepo,
        event_recorder: EventRecorder,
    ) -> list[str]:
        stale_stage_keys: list[str] = []
        for stage_key in sorted(set(candidate_keys), key=lambda k: (self._stage_order(k), k)):
            latest = sr_repo.get_latest(run_id, stage_key)
            if latest is None:
                continue
            curr_status = latest["status"]
            if curr_status in (
                StageStatus.APPROVED.value,
                StageStatus.AWAITING_REVIEW.value,
                StageStatus.RUNNING.value,
            ):
                validate_transition(curr_status, StageStatus.STALE, "upstream_changed")
                sr_repo.update_status(latest["id"], StageStatus.STALE.value)
                event_recorder.record(
                    EventType.STALE_MARKED,
                    run_id=run_id,
                    stage_run_id=latest["id"],
                    trace_id=latest["trace_id"],
                    actor=actor,
                    payload={
                        **event_extra,
                        "stage_key": stage_key,
                        "previous_status": curr_status,
                    },
                )
                stale_stage_keys.append(stage_key)
        return stale_stage_keys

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

        sr_repo = StageRunRepo(self._db)
        event_recorder = EventRecorder(self._db, actor=actor)

        with self._db.transaction():
            for item in impacted:
                self._store.mark_stale(item.artifact_id, stale=True)

            return self._apply_stale_to_run_stages(
                run_id=run_id,
                candidate_keys=candidate_keys,
                actor=actor,
                event_extra={"source_stage_key": source_stage_key},
                sr_repo=sr_repo,
                event_recorder=event_recorder,
            )

    def cascade_stale_for_asset(
        self, asset_id: str, new_version: int, actor: str
    ) -> list[tuple[str, str]]:
        """Mark active artifacts & stages stale when a referenced asset receives a newer version."""
        direct_edges = self._db.query(
            """SELECT DISTINCT le.child_artifact_id, le.child_version, a.run_id, a.stage_key
               FROM lineage_edge le
               JOIN artifact a ON a.id = le.child_artifact_id
               WHERE le.parent_type = 'asset'
                 AND le.parent_id = ?
                 AND le.parent_version < ?
                 AND a.active_version = le.child_version
                 AND a.active_version > 0""",
            (asset_id, new_version),
        )
        if not direct_edges:
            return []

        impacted_artifact_ids: set[str] = set()
        run_stage_keys: dict[str, set[str]] = {}
        for edge in direct_edges:
            child_id = str(edge["child_artifact_id"])
            child_ver = int(edge["child_version"])
            run_id = str(edge["run_id"])
            stage_key = str(edge["stage_key"])

            impacted_artifact_ids.add(child_id)
            stages_for_run = run_stage_keys.setdefault(run_id, set())
            stages_for_run.add(stage_key)
            try:
                stages_for_run.update(StageRegistry.get_downstream_keys(stage_key))
            except Exception:
                pass

            for item in self.trace_downstream_artifacts(child_id, child_ver):
                impacted_artifact_ids.add(item.artifact_id)
                stages_for_run.add(item.stage_key)

        sr_repo = StageRunRepo(self._db)
        event_recorder = EventRecorder(self._db, actor=actor)
        marked: list[tuple[str, str]] = []

        with self._db.transaction():
            for art_id in sorted(impacted_artifact_ids):
                self._store.mark_stale(art_id, stale=True)

            for run_id, keys in sorted(run_stage_keys.items()):
                stale_keys = self._apply_stale_to_run_stages(
                    run_id=run_id,
                    candidate_keys=list(keys),
                    actor=actor,
                    event_extra={
                        "source_asset_id": asset_id,
                        "new_asset_version": new_version,
                    },
                    sr_repo=sr_repo,
                    event_recorder=event_recorder,
                )
                for sk in stale_keys:
                    marked.append((run_id, sk))

        return marked
