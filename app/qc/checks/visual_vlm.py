from __future__ import annotations

from app.core.media import frame_timestamp
from app.qc.base import QCContext
from app.qc.checks._common import closest_frame_str
from app.qc.registry import register_check
from app.stages.models import QCCheckResult, QCEvidence


@register_check(
    check_id="visual_vlm",
    category="visual",
    description="使用 VLM 审查抽样关键帧的画面畸变与视觉一致性",
)
def check_visual_vlm(ctx: QCContext) -> QCCheckResult:
    """Inspect sampled frames via VLMProvider using prompts/common/vlm_question/v1.md."""
    rendered = ctx.prompts.render("common.vlm_question", "v1", {})
    vlm_result = ctx.inspect_vlm(rendered)

    evidence: list[QCEvidence] = []
    for issue in vlm_result.issues:
        t_s = max(0.0, float(issue.t_s))
        evidence.append(
            QCEvidence(
                t_s=t_s,
                frame_path=closest_frame_str(ctx, t_s),
                detail={"desc": issue.desc, "score": vlm_result.score},
            )
        )

    fail_score = ctx.settings.qc.vlm_fail_score
    warn_score = ctx.settings.qc.vlm_warn_score

    if not evidence and vlm_result.score < warn_score and ctx.frames:
        first_frame = ctx.frames[0]
        ts = frame_timestamp(first_frame)
        evidence.append(
            QCEvidence(
                t_s=ts if ts is not None else 0.0,
                frame_path=str(first_frame),
                detail={"desc": "VLM 视觉评分低于告警阈值", "score": vlm_result.score},
            )
        )

    if vlm_result.score < fail_score:
        status = "fail"
        message = f"VLM 视觉评分过低 ({vlm_result.score:.2f} < {fail_score:.2f})"
    elif vlm_result.score < warn_score or len(vlm_result.issues) > 0:
        status = "warn"
        message = f"VLM 发现 {len(vlm_result.issues)} 处视觉告警 (score={vlm_result.score:.2f})"
    else:
        status = "pass"
        message = f"VLM 视觉质量检查通过 (score={vlm_result.score:.2f})"

    return QCCheckResult(
        check_id="visual_vlm",
        category="visual",
        status=status,
        score=vlm_result.score,
        message=message,
        evidence=evidence,
    )
