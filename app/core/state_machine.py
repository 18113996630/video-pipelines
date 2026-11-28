from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Callable

from app.core.errors import IllegalTransitionError


class StageStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    AWAITING_REVIEW = "awaiting_review"
    APPROVED = "approved"
    REJECTED = "rejected"
    STALE = "stale"
    SKIPPED = "skipped"
    FAILED = "failed"


class RunStatus(str, Enum):
    ACTIVE = "active"
    COMPLETED = "completed"
    ABORTED = "aborted"


class RejectReasonCode(str, Enum):
    FACT_ERROR = "fact_error"
    BRAND_VIOLATION = "brand_violation"
    CREATIVE_WEAK = "creative_weak"
    SCRIPT_QUALITY = "script_quality"
    VISUAL_QUALITY = "visual_quality"
    AUDIO_QUALITY = "audio_quality"
    COMPLIANCE_RISK = "compliance_risk"
    TECHNICAL_FAILURE = "technical_failure"
    REGENERATE_REQUESTED = "regenerate_requested"
    OTHER = "other"


@dataclass
class TransitionContext:
    has_active_version: bool = False
    upstream_all_approved: bool = True
    upstream_has_stale: bool = False
    rollback_to: str | None = None
    reason_code: RejectReasonCode | str | None = None
    is_optional: bool = False


@dataclass(frozen=True)
class TransitionRule:
    rule_id: int
    from_status: StageStatus
    to_status: StageStatus
    triggers: tuple[str, ...]
    guard: Callable[[TransitionContext], str | None] | None = None
    description: str = ""


def _guard_rule_1(ctx: TransitionContext) -> str | None:
    if not ctx.upstream_all_approved:
        return "upstream stages must all be approved"
    if ctx.upstream_has_stale:
        return "cannot start when upstream has stale artifacts"
    return None


def _guard_rule_6(ctx: TransitionContext) -> str | None:
    if not ctx.has_active_version:
        return "cannot approve stage without an active version"
    return None


def _guard_rule_7(ctx: TransitionContext) -> str | None:
    if not ctx.rollback_to:
        return "rejection requires rollback_to target stage"
    if not ctx.reason_code:
        return "rejection requires reason_code"
    return None


def _guard_rule_8(ctx: TransitionContext) -> str | None:
    code = (
        ctx.reason_code.value
        if isinstance(ctx.reason_code, RejectReasonCode)
        else ctx.reason_code
    )
    if not code:
        return "regenerate_requested trigger requires reason_code"
    if code != RejectReasonCode.REGENERATE_REQUESTED.value:
        return (
            f"reason_code must be '{RejectReasonCode.REGENERATE_REQUESTED.value}', got '{code}'"
        )
    return None


def _guard_rule_15(ctx: TransitionContext) -> str | None:
    if not ctx.upstream_all_approved:
        return "cannot reuse stale stage when upstream stages are not all approved"
    if ctx.upstream_has_stale:
        return "cannot reuse stale stage when upstream has stale artifacts"
    return None


def _guard_rule_18(ctx: TransitionContext) -> str | None:
    if not ctx.is_optional:
        return "cannot skip a non-optional stage"
    return None


TRANSITION_RULES: tuple[TransitionRule, ...] = (
    # 1. pending -> running
    TransitionRule(
        rule_id=1,
        from_status=StageStatus.PENDING,
        to_status=StageStatus.RUNNING,
        triggers=("start", "worker_claim"),
        guard=_guard_rule_1,
        description="Worker claim pending stage when all upstream approved and none stale",
    ),
    # 2. running -> awaiting_review
    TransitionRule(
        rule_id=2,
        from_status=StageStatus.RUNNING,
        to_status=StageStatus.AWAITING_REVIEW,
        triggers=("succeed",),
        description="Stage execution succeeded and produced artifact version",
    ),
    # 3. running -> failed
    TransitionRule(
        rule_id=3,
        from_status=StageStatus.RUNNING,
        to_status=StageStatus.FAILED,
        triggers=("fail",),
        description="Stage execution encountered unrecoverable error or retries exhausted",
    ),
    # 4. running -> stale
    TransitionRule(
        rule_id=4,
        from_status=StageStatus.RUNNING,
        to_status=StageStatus.STALE,
        triggers=("upstream_changed",),
        description="Upstream changed while stage was running",
    ),
    # 5. running -> pending
    TransitionRule(
        rule_id=5,
        from_status=StageStatus.RUNNING,
        to_status=StageStatus.PENDING,
        triggers=("recover", "lease_expired"),
        description="Worker crash recovery or lease expired",
    ),
    # 6. awaiting_review -> approved
    TransitionRule(
        rule_id=6,
        from_status=StageStatus.AWAITING_REVIEW,
        to_status=StageStatus.APPROVED,
        triggers=("approve",),
        guard=_guard_rule_6,
        description="Human reviewer approves active version",
    ),
    # 7. awaiting_review -> rejected
    TransitionRule(
        rule_id=7,
        from_status=StageStatus.AWAITING_REVIEW,
        to_status=StageStatus.REJECTED,
        triggers=("reject",),
        guard=_guard_rule_7,
        description="Human reviewer rejects stage, rolling back to target stage with reason",
    ),
    # 8. awaiting_review -> rejected (regenerate_requested)
    TransitionRule(
        rule_id=8,
        from_status=StageStatus.AWAITING_REVIEW,
        to_status=StageStatus.REJECTED,
        triggers=("regenerate_requested",),
        guard=_guard_rule_8,
        description="Reviewer requests regeneration of current stage",
    ),
    # 9. awaiting_review -> awaiting_review
    TransitionRule(
        rule_id=9,
        from_status=StageStatus.AWAITING_REVIEW,
        to_status=StageStatus.AWAITING_REVIEW,
        triggers=("edit", "rollback_version"),
        description="Artifact edited or active version rolled back",
    ),
    # 9b. pending -> awaiting_review
    TransitionRule(
        rule_id=9,
        from_status=StageStatus.PENDING,
        to_status=StageStatus.AWAITING_REVIEW,
        triggers=("edit",),
        description="Pending stage artifact directly edited by reviewer",
    ),
    # 10. approved -> awaiting_review
    TransitionRule(
        rule_id=10,
        from_status=StageStatus.APPROVED,
        to_status=StageStatus.AWAITING_REVIEW,
        triggers=("edit", "reopen"),
        description="Approved artifact edited or reopened for review",
    ),
    # 11. failed -> pending
    TransitionRule(
        rule_id=11,
        from_status=StageStatus.FAILED,
        to_status=StageStatus.PENDING,
        triggers=("retry",),
        description="Manual retry of failed stage",
    ),
    # 12. approved -> stale
    TransitionRule(
        rule_id=12,
        from_status=StageStatus.APPROVED,
        to_status=StageStatus.STALE,
        triggers=("upstream_changed",),
        description="Upstream dependency changed, marking approved stage stale",
    ),
    # 13. awaiting_review -> stale
    TransitionRule(
        rule_id=13,
        from_status=StageStatus.AWAITING_REVIEW,
        to_status=StageStatus.STALE,
        triggers=("upstream_changed",),
        description="Upstream dependency changed while awaiting review",
    ),
    # 14. stale -> pending
    TransitionRule(
        rule_id=14,
        from_status=StageStatus.STALE,
        to_status=StageStatus.PENDING,
        triggers=("rerun", "auto_advance"),
        description="Manual rerun or auto advance queued for stale stage",
    ),
    # 15. stale -> approved
    TransitionRule(
        rule_id=15,
        from_status=StageStatus.STALE,
        to_status=StageStatus.APPROVED,
        triggers=("reuse",),
        guard=_guard_rule_15,
        description="Manual confirmation to reuse stale output once upstream is approved",
    ),
    # 16. rejected -> pending
    TransitionRule(
        rule_id=16,
        from_status=StageStatus.REJECTED,
        to_status=StageStatus.PENDING,
        triggers=("rerun_rollback",),
        description="New attempt started after rejection rollback",
    ),
    # 17. approved -> pending
    TransitionRule(
        rule_id=17,
        from_status=StageStatus.APPROVED,
        to_status=StageStatus.PENDING,
        triggers=("rerun_explicit",),
        description="Explicit rerun requested for approved stage",
    ),
    # 18. pending -> skipped
    TransitionRule(
        rule_id=18,
        from_status=StageStatus.PENDING,
        to_status=StageStatus.SKIPPED,
        triggers=("skip",),
        guard=_guard_rule_18,
        description="Optional stage skipped by human reviewer",
    ),
    # 19. skipped -> pending
    TransitionRule(
        rule_id=19,
        from_status=StageStatus.SKIPPED,
        to_status=StageStatus.PENDING,
        triggers=("unskip",),
        description="Unskip previously skipped stage",
    ),
)


def _coerce_stage_status(status: StageStatus | str) -> StageStatus:
    if isinstance(status, StageStatus):
        return status
    try:
        return StageStatus(status)
    except ValueError as err:
        raise IllegalTransitionError(
            f"Invalid stage status: '{status}'",
            current=str(status),
        ) from err


def validate_transition(
    current: StageStatus | str,
    target: StageStatus | str,
    trigger: str,
    ctx: TransitionContext | None = None,
) -> None:
    curr_status = _coerce_stage_status(current)
    target_status = _coerce_stage_status(target)
    normalized_trigger = trigger.strip().lower()
    effective_ctx = ctx or TransitionContext()

    matching_rules = [
        rule
        for rule in TRANSITION_RULES
        if rule.from_status == curr_status and rule.to_status == target_status
    ]

    if not matching_rules:
        raise IllegalTransitionError(
            f"Undefined transition from '{curr_status.value}' to '{target_status.value}'",
            current=curr_status.value,
            target=target_status.value,
            trigger=normalized_trigger,
        )

    matched_rule: TransitionRule | None = None
    for rule in matching_rules:
        if normalized_trigger in rule.triggers:
            matched_rule = rule
            break

    if matched_rule is None:
        valid_triggers = [t for r in matching_rules for t in r.triggers]
        raise IllegalTransitionError(
            f"Invalid trigger '{trigger}' for transition from '{curr_status.value}' to '{target_status.value}'. "
            f"Valid triggers: {valid_triggers}",
            current=curr_status.value,
            target=target_status.value,
            trigger=normalized_trigger,
        )

    if matched_rule.guard is not None:
        guard_err = matched_rule.guard(effective_ctx)
        if guard_err is not None:
            raise IllegalTransitionError(
                f"Transition guard failed for '{curr_status.value}' -> '{target_status.value}' "
                f"on trigger '{trigger}': {guard_err}",
                current=curr_status.value,
                target=target_status.value,
                trigger=normalized_trigger,
            )


def can_transition(
    current: StageStatus | str,
    target: StageStatus | str,
    trigger: str,
    ctx: TransitionContext | None = None,
) -> bool:
    try:
        validate_transition(current, target, trigger, ctx)
        return True
    except IllegalTransitionError:
        return False
