from __future__ import annotations

import pytest

from app.core.errors import NotFoundError
from app.services.lineage import ImpactedItem, LineageService
from app.storage.artifact_store import ArtifactStore, ParentRef
from app.storage.db import Database


def test_trace_downstream_direct_child(db: Database, run_id: str, store: ArtifactStore) -> None:
    svc = LineageService(db, store)

    art0 = store.create_artifact(run_id, "S0", "brief", "brief")
    ref0 = store.add_json_version(art0, {"title": "brief v1"}, "system", "test")

    art1 = store.create_artifact(run_id, "S1", "creative_angles", "creative")
    ref1 = store.add_json_version(
        art1,
        {"angles": ["A", "B"]},
        "system",
        "test",
        parents=[ParentRef(parent_type="artifact", parent_id=art0, parent_version=ref0.version)],
    )

    impacted = svc.trace_downstream_artifacts(art0, ref0.version)
    assert len(impacted) == 1
    assert impacted[0] == ImpactedItem(
        artifact_id=art1,
        stage_key="S1",
        slot="creative_angles",
        current_version=ref1.version,
    )


def test_trace_downstream_transitive_grandchild(
    db: Database, run_id: str, store: ArtifactStore
) -> None:
    svc = LineageService(db, store)

    art0 = store.create_artifact(run_id, "S0", "brief", "brief")
    ref0 = store.add_json_version(art0, {"step": 0}, "system", "test")

    art1 = store.create_artifact(run_id, "S1", "creative_angles", "creative")
    ref1 = store.add_json_version(
        art1,
        {"step": 1},
        "system",
        "test",
        parents=[ParentRef("artifact", art0, ref0.version)],
    )

    art2 = store.create_artifact(run_id, "S2", "script", "script")
    ref2 = store.add_json_version(
        art2,
        {"step": 2},
        "system",
        "test",
        parents=[ParentRef("artifact", art1, ref1.version)],
    )

    art3 = store.create_artifact(run_id, "S3", "storyboard", "storyboard")
    ref3 = store.add_json_version(
        art3,
        {"step": 3},
        "system",
        "test",
        parents=[ParentRef("artifact", art2, ref2.version)],
    )

    impacted_from_0 = svc.trace_downstream_artifacts(art0, ref0.version)
    assert [item.artifact_id for item in impacted_from_0] == [art1, art2, art3]

    impacted_from_1 = svc.trace_downstream_artifacts(art1, ref1.version)
    assert [item.artifact_id for item in impacted_from_1] == [art2, art3]

    impacted_from_2 = svc.trace_downstream_artifacts(art2, ref2.version)
    assert [item.artifact_id for item in impacted_from_2] == [art3]

    impacted_from_3 = svc.trace_downstream_artifacts(art3, ref3.version)
    assert impacted_from_3 == []


def test_trace_downstream_branching(db: Database, run_id: str, store: ArtifactStore) -> None:
    svc = LineageService(db, store)

    art0 = store.create_artifact(run_id, "S0", "brief", "brief")
    ref0 = store.add_json_version(art0, {"root": True}, "system", "test")

    art_b1 = store.create_artifact(run_id, "S1", "branch_1", "kind1")
    ref_b1 = store.add_json_version(
        art_b1,
        {"branch": 1},
        "system",
        "test",
        parents=[ParentRef("artifact", art0, ref0.version)],
    )

    art_b2 = store.create_artifact(run_id, "S1", "branch_2", "kind2")
    ref_b2 = store.add_json_version(
        art_b2,
        {"branch": 2},
        "system",
        "test",
        parents=[ParentRef("artifact", art0, ref0.version)],
    )

    art_c1 = store.create_artifact(run_id, "S2", "leaf_1", "kind3")
    store.add_json_version(
        art_c1,
        {"leaf": 1},
        "system",
        "test",
        parents=[ParentRef("artifact", art_b1, ref_b1.version)],
    )

    art_c2 = store.create_artifact(run_id, "S2", "leaf_2", "kind4")
    store.add_json_version(
        art_c2,
        {"leaf": 2},
        "system",
        "test",
        parents=[ParentRef("artifact", art_b2, ref_b2.version)],
    )

    impacted = svc.trace_downstream_artifacts(art0, ref0.version)
    impacted_ids = {item.artifact_id for item in impacted}
    assert impacted_ids == {art_b1, art_b2, art_c1, art_c2}
    assert len(impacted) == 4


def test_trace_downstream_diamond(db: Database, run_id: str, store: ArtifactStore) -> None:
    svc = LineageService(db, store)

    art0 = store.create_artifact(run_id, "S0", "brief", "brief")
    ref0 = store.add_json_version(art0, {"val": 0}, "system", "test")

    art_left = store.create_artifact(run_id, "S1", "left", "kind")
    ref_left = store.add_json_version(
        art_left,
        {"val": "left"},
        "system",
        "test",
        parents=[ParentRef("artifact", art0, ref0.version)],
    )

    art_right = store.create_artifact(run_id, "S1", "right", "kind")
    ref_right = store.add_json_version(
        art_right,
        {"val": "right"},
        "system",
        "test",
        parents=[ParentRef("artifact", art0, ref0.version)],
    )

    # Diamond merge into art_bottom
    art_bottom = store.create_artifact(run_id, "S2", "merged", "kind")
    ref_bottom = store.add_json_version(
        art_bottom,
        {"val": "merged"},
        "system",
        "test",
        parents=[
            ParentRef("artifact", art_left, ref_left.version),
            ParentRef("artifact", art_right, ref_right.version),
        ],
    )

    impacted = svc.trace_downstream_artifacts(art0, ref0.version)
    impacted_ids = [item.artifact_id for item in impacted]
    assert len(impacted_ids) == 3
    assert set(impacted_ids) == {art_left, art_right, art_bottom}
    # Ensure art_bottom is deduplicated
    assert impacted_ids.count(art_bottom) == 1
    bottom_item = next(item for item in impacted if item.artifact_id == art_bottom)
    assert bottom_item.current_version == ref_bottom.version


def test_trace_downstream_not_found_or_no_children(
    db: Database, run_id: str, store: ArtifactStore
) -> None:
    svc = LineageService(db, store)

    with pytest.raises(NotFoundError):
        svc.trace_downstream_artifacts("nonexistent_art", 1)

    art0 = store.create_artifact(run_id, "S0", "brief", "brief")
    ref0 = store.add_json_version(art0, {"val": 0}, "system", "test")

    assert svc.trace_downstream_artifacts(art0, ref0.version) == []
