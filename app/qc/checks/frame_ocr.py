from __future__ import annotations

from app.qc.base import QCContext
from app.qc.checks._common import closest_frame_str, find_garbled_marker
from app.qc.registry import register_check
from app.stages.models import QCCheckResult, QCEvidence


@register_check(
    check_id="frame_ocr",
    category="visual",
    description="对抽样帧执行 OCR 识别并检测乱码与异常替换字符",
)
def check_frame_ocr(ctx: QCContext) -> QCCheckResult:
    """Scan sampled frame OCR texts for garbled markers and attach frame evidence."""
    frame_texts = ctx.get_ocr_texts()
    evidence: list[QCEvidence] = []

    for ft in frame_texts:
        t_s = max(0.0, float(ft.t_s))
        frame_path = closest_frame_str(ctx, t_s)
        for text in ft.texts:
            marker = find_garbled_marker(text)
            if marker is not None:
                evidence.append(
                    QCEvidence(
                        t_s=t_s,
                        frame_path=frame_path,
                        detail={"marker": marker, "text": text},
                    )
                )

    if evidence:
        return QCCheckResult(
            check_id="frame_ocr",
            category="visual",
            status="fail",
            score=0.0,
            message=f"帧画面 OCR 检测到 {len(evidence)} 处乱码",
            evidence=evidence,
        )

    return QCCheckResult(
        check_id="frame_ocr",
        category="visual",
        status="pass",
        score=1.0,
        message=f"已扫描 {len(frame_texts)} 帧 OCR 文本，未发现乱码",
    )
