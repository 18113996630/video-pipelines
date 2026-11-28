from __future__ import annotations

import pytest

from app.core.errors import IllegalTransitionError
from app.core.events import EventType
from app.core.state_machine import (
    RejectReasonCode,
    RunStatus,
    StageStatus,
    TransitionContext,
    can_transition,
    validate_transition,
)


def test_stage_status_enum_values() -> None:
    expected = {
        "pending",
        "running",
        "awaiting_review",
        "approved",
        "rejected",
        "stale",
        "skipped",
        "failed",
    }
    actual = {status.value for status in StageStatus}
    assert actual == expected


def test_run_status_enum_values() -> None:
    expected = {"active", "completed", "aborted"}
    actual = {status.value for status in RunStatus}
    assert actual == expected


def test_reject_reason_code_values() -> None:
    expected = {
        "fact_error",
        "brand_violation",
        "creative_weak",
        "script_quality",
        "visual_quality",
        "audio_quality",
        "compliance_risk",
        "technical_failure",
        "regenerate_requested",
        "other",
    }
    actual = {code.value for code in RejectReasonCode}
    assert actual == expected


def test_event_types_present() -> None:
    assert EventType.STAGE_STATUS_CHANGED == "stage_status_changed"
    assert EventType.STAGE_APPROVED == "stage_approved"
    assert EventType.STAGE_REJECTED == "stage_rejected"
    assert EventType.STAGE_EDITED == "stage_edited"
    assert EventType.STAGE_REGENERATE_REQUESTED == "stage_regenerate_requested"
    assert EventType.ILLEGAL_TRANSITION == "illegal_transition"
    assert EventType.STALE_MARKED == "stale_marked"


@pytest.mark.parametrize(
    ("rule_num", "from_status", "to_status", "trigger", "ctx"),
    [
        # 1. pending -> running (start / worker_claim)
        (1, StageStatus.PENDING, StageStatus.RUNNING, "start", TransitionContext(upstream_all_approved=True, upstream_has_stale=False)),
        (1, StageStatus.PENDING, StageStatus.RUNNING, "worker_claim", TransitionContext(upstream_all_approved=True, upstream_has_stale=False)),
        # 2. running -> awaiting_review (succeed)
        (2, StageStatus.RUNNING, StageStatus.AWAITING_REVIEW, "succeed", None),
        # 3. running -> failed (fail)
        (3, StageStatus.RUNNING, StageStatus.FAILED, "fail", None),
        # 4. running -> stale (upstream_changed)
        (4, StageStatus.RUNNING, StageStatus.STALE, "upstream_changed", None),
        # 5. running -> pending (recover / lease_expired)
        (5, StageStatus.RUNNING, StageStatus.PENDING, "recover", None),
        (5, StageStatus.RUNNING, StageStatus.PENDING, "lease_expired", None),
        # 6. awaiting_review -> approved (approve)
        (6, StageStatus.AWAITING_REVIEW, StageStatus.APPROVED, "approve", TransitionContext(has_active_version=True)),
        # 7. awaiting_review -> rejected (reject)
        (7, StageStatus.AWAITING_REVIEW, StageStatus.REJECTED, "reject", TransitionContext(rollback_to="S1", reason_code=RejectReasonCode.FACT_ERROR)),
        # 8. awaiting_review -> rejected (regenerate_requested)
        (8, StageStatus.AWAITING_REVIEW, StageStatus.REJECTED, "regenerate_requested", TransitionContext(reason_code=RejectReasonCode.REGENERATE_REQUESTED)),
        # 9. awaiting_review -> awaiting_review (edit / rollback_version)
        (9, StageStatus.AWAITING_REVIEW, StageStatus.AWAITING_REVIEW, "edit", None),
        (9, StageStatus.AWAITING_REVIEW, StageStatus.AWAITING_REVIEW, "rollback_version", None),
        # 10. approved -> awaiting_review (edit / reopen)
        (10, StageStatus.APPROVED, StageStatus.AWAITING_REVIEW, "edit", None),
        (10, StageStatus.APPROVED, StageStatus.AWAITING_REVIEW, "reopen", None),
        # 11. failed -> pending (retry)
        (11, StageStatus.FAILED, StageStatus.PENDING, "retry", None),
        # 12. approved -> stale (upstream_changed)
        (12, StageStatus.APPROVED, StageStatus.STALE, "upstream_changed", None),
        # 13. awaiting_review -> stale (upstream_changed)
        (13, StageStatus.AWAITING_REVIEW, StageStatus.STALE, "upstream_changed", None),
        # 14. stale -> pending (rerun / auto_advance)
        (14, StageStatus.STALE, StageStatus.PENDING, "rerun", None),
        (14, StageStatus.STALE, StageStatus.PENDING, "auto_advance", None),
        # 15. stale -> approved (reuse)
        (15, StageStatus.STALE, StageStatus.APPROVED, "reuse", TransitionContext(upstream_all_approved=True, upstream_has_stale=False)),
        # 16. rejected -> pending (rerun_rollback)
        (16, StageStatus.REJECTED, StageStatus.PENDING, "rerun_rollback", None),
        # 17. approved -> pending (rerun_explicit)
        (17, StageStatus.APPROVED, StageStatus.PENDING, "rerun_explicit", None),
        # 18. pending -> skipped (skip)
        (18, StageStatus.PENDING, StageStatus.SKIPPED, "skip", TransitionContext(is_optional=True)),
        # 19. skipped -> pending (unskip)
        (19, StageStatus.SKIPPED, StageStatus.PENDING, "unskip", None),
    ],
)
def test_all_19_valid_transitions(
    rule_num: int,
    from_status: StageStatus,
    to_status: StageStatus,
    trigger: str,
    ctx: TransitionContext | None,
) -> None:
    validate_transition(from_status, to_status, trigger, ctx)
    assert can_transition(from_status, to_status, trigger, ctx) is True


def test_transition_with_string_status_and_reason_code() -> None:
    validate_transition(
        "awaiting_review",
        "rejected",
        "regenerate_requested",
        TransitionContext(reason_code="regenerate_requested"),
    )
    assert (
        can_transition(
            "awaiting_review",
            "rejected",
            "regenerate_requested",
            TransitionContext(reason_code="regenerate_requested"),
        )
        is True
    )


@pytest.mark.parametrize(
    ("from_status", "to_status", "trigger", "ctx", "error_keyword"),
    [
        # Rule 1 guard: upstream_all_approved must be True
        (
            StageStatus.PENDING,
            StageStatus.RUNNING,
            "start",
            TransitionContext(upstream_all_approved=False, upstream_has_stale=False),
            "upstream",
        ),
        # Rule 1 guard: upstream_has_stale must be False
        (
            StageStatus.PENDING,
            StageStatus.RUNNING,
            "start",
            TransitionContext(upstream_all_approved=True, upstream_has_stale=True),
            "stale",
        ),
        # Rule 6 guard: has_active_version must be True
        (
            StageStatus.AWAITING_REVIEW,
            StageStatus.APPROVED,
            "approve",
            TransitionContext(has_active_version=False),
            "active version",
        ),
        # Rule 7 guard: rollback_to is required
        (
            StageStatus.AWAITING_REVIEW,
            StageStatus.REJECTED,
            "reject",
            TransitionContext(rollback_to=None, reason_code=RejectReasonCode.BRAND_VIOLATION),
            "rollback_to",
        ),
        # Rule 7 guard: reason_code is required
        (
            StageStatus.AWAITING_REVIEW,
            StageStatus.REJECTED,
            "reject",
            TransitionContext(rollback_to="S0", reason_code=None),
            "reason_code",
        ),
        # Rule 8 guard: reason_code must be REGENERATE_REQUESTED
        (
            StageStatus.AWAITING_REVIEW,
            StageStatus.REJECTED,
            "regenerate_requested",
            TransitionContext(reason_code=RejectReasonCode.FACT_ERROR),
            "regenerate_requested",
        ),
        # Rule 8 guard: reason_code missing
        (
            StageStatus.AWAITING_REVIEW,
            StageStatus.REJECTED,
            "regenerate_requested",
            TransitionContext(reason_code=None),
            "reason_code",
        ),
        # Rule 15 guard: upstream_all_approved must be True
        (
            StageStatus.STALE,
            StageStatus.APPROVED,
            "reuse",
            TransitionContext(upstream_all_approved=False, upstream_has_stale=False),
            "upstream",
        ),
        # Rule 15 guard: upstream_has_stale must be False
        (
            StageStatus.STALE,
            StageStatus.APPROVED,
            "reuse",
            TransitionContext(upstream_all_approved=True, upstream_has_stale=True),
            "stale",
        ),
        # Rule 18 guard: is_optional must be True
        (
            StageStatus.PENDING,
            StageStatus.SKIPPED,
            "skip",
            TransitionContext(is_optional=False),
            "optional",
        ),
    ],
)
def test_guard_failures(
    from_status: StageStatus,
    to_status: StageStatus,
    trigger: str,
    ctx: TransitionContext,
    error_keyword: str,
) -> None:
    with pytest.raises(IllegalTransitionError) as exc_info:
        validate_transition(from_status, to_status, trigger, ctx)
    assert error_keyword.lower() in str(exc_info.value).lower()
    assert can_transition(from_status, to_status, trigger, ctx) is False


@pytest.mark.parametrize(
    ("from_status", "to_status", "trigger"),
    [
        (StageStatus.PENDING, StageStatus.RUNNING, "invalid_trigger"),
        (StageStatus.RUNNING, StageStatus.AWAITING_REVIEW, "approve"),
        (StageStatus.AWAITING_REVIEW, StageStatus.APPROVED, "finish"),
        (StageStatus.SKIPPED, StageStatus.PENDING, "restart"),
    ],
)
def test_invalid_trigger_on_existing_transition(
    from_status: StageStatus,
    to_status: StageStatus,
    trigger: str,
) -> None:
    with pytest.raises(IllegalTransitionError):
        validate_transition(from_status, to_status, trigger)
    assert can_transition(from_status, to_status, trigger) is False


@pytest.mark.parametrize(
    ("from_status", "to_status", "trigger"),
    [
        (StageStatus.PENDING, StageStatus.APPROVED, "approve"),
        (StageStatus.PENDING, StageStatus.FAILED, "fail"),
        (StageStatus.RUNNING, StageStatus.APPROVED, "succeed"),
        (StageStatus.APPROVED, StageStatus.FAILED, "fail"),
        (StageStatus.SKIPPED, StageStatus.RUNNING, "start"),
        (StageStatus.FAILED, StageStatus.APPROVED, "approve"),
        (StageStatus.FAILED, StageStatus.RUNNING, "start"),
        (StageStatus.REJECTED, StageStatus.APPROVED, "approve"),
    ],
)
def test_undefined_transitions(
    from_status: StageStatus,
    to_status: StageStatus,
    trigger: str,
) -> None:
    with pytest.raises(IllegalTransitionError):
        validate_transition(from_status, to_status, trigger)
    assert can_transition(from_status, to_status, trigger) is False


def test_illegal_transition_error_attributes() -> None:
    err = IllegalTransitionError(
        "Invalid transition",
        current="pending",
        target="approved",
        trigger="magic",
    )
    assert err.current == "pending"
    assert err.target == "approved"
    assert err.trigger == "magic"
    assert "Invalid transition" in str(err)
