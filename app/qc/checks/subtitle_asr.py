from __future__ import annotations

import difflib
import re

from app.providers.base import TranscriptSegment
from app.qc.base import QCContext
from app.qc.checks._common import closest_frame_str
from app.qc.registry import register_check
from app.stages.models import QCCheckResult, QCEvidence

_MOCK_SYNTHETIC_TEXTS = {"模拟转写段落一", "模拟转写段落二"}
_PUNCT_RE = re.compile(r"[\s\u3000，。！？、；：“”‘’（）【】《》,.!?;:'\"()\[\]\-—…]+")


def _normalize_text(text: str) -> str:
    cleaned = _PUNCT_RE.sub("", text).lower()
    return cleaned if cleaned else text.strip().lower()


def _effective_asr_provider(ctx: QCContext) -> str:
    return ctx.settings.providers.overrides.get("S6", {}).get("asr", ctx.settings.providers.asr)


def _segments_overlapping(
    asr_segments: list[TranscriptSegment],
    start_s: float,
    end_s: float,
) -> list[TranscriptSegment]:
    matches: list[TranscriptSegment] = []
    for seg in asr_segments:
        if seg.end_s > start_s and seg.start_s < end_s:
            matches.append(seg)
    return matches


@register_check(
    check_id="subtitle_asr",
    category="subtitle",
    description="使用 ASR 校验成片口播与台词/字幕文本对齐度",
)
def check_subtitle_asr(ctx: QCContext) -> QCCheckResult:
    """Compare ASR transcript against script lines (handling MockASR placeholder mode)."""
    transcript = ctx.get_transcript()
    if not transcript.segments:
        return QCCheckResult(
            check_id="subtitle_asr",
            category="subtitle",
            status="fail",
            score=0.0,
            message="ASR 转写结果为空",
            evidence=[QCEvidence(t_s=0.0, frame_path=closest_frame_str(ctx, 0.0), detail={"reason": "empty_transcript"})],
        )

    provider_name = _effective_asr_provider(ctx)
    if provider_name == "mock" and all(seg.text.strip() in _MOCK_SYNTHETIC_TEXTS for seg in transcript.segments):
        valid_spans = all(bool(seg.text.strip()) and seg.end_s > seg.start_s for seg in transcript.segments)
        covered_end = max(seg.end_s for seg in transcript.segments)
        if not valid_spans or covered_end <= 0:
            return QCCheckResult(
                check_id="subtitle_asr",
                category="subtitle",
                status="fail",
                score=0.0,
                message="Mock ASR 占位段落未有效覆盖音频时长",
                evidence=[
                    QCEvidence(
                        t_s=0.0,
                        frame_path=closest_frame_str(ctx, 0.0),
                        detail={"covered_end_s": covered_end, "segment_count": len(transcript.segments)},
                    )
                ],
            )
        return QCCheckResult(
            check_id="subtitle_asr",
            category="subtitle",
            status="pass",
            score=1.0,
            message=f"Mock ASR 占位转写覆盖音频时长通过 ({covered_end:.2f}s)",
        )

    fail_sim = ctx.settings.qc.asr_fail_similarity
    warn_sim = ctx.settings.qc.asr_warn_similarity

    asr_full = "".join(_normalize_text(seg.text) for seg in transcript.segments)
    timings = ctx.bundle.voiceover.segment_timings if ctx.bundle.voiceover else []
    evidence: list[QCEvidence] = []

    if timings:
        expected_texts = [st.text for st in timings]
        expected_full = "".join(_normalize_text(t) for t in expected_texts)
        overall_sim = difflib.SequenceMatcher(None, expected_full, asr_full).ratio()
        for st in timings:
            overlapping = _segments_overlapping(transcript.segments, st.start_s, st.end_s)
            actual_text = "".join(seg.text for seg in overlapping)
            seg_sim = difflib.SequenceMatcher(
                None,
                _normalize_text(st.text),
                _normalize_text(actual_text),
            ).ratio()
            if seg_sim < warn_sim:
                evidence.append(
                    QCEvidence(
                        t_s=st.start_s,
                        frame_path=closest_frame_str(ctx, st.start_s),
                        detail={
                            "segment_idx": st.segment_idx,
                            "expected": st.text,
                            "actual": actual_text,
                            "similarity": round(seg_sim, 4),
                        },
                    )
                )
    else:
        seg_texts = [" ".join(seg.lines).strip() or seg.subtitle.strip() for seg in ctx.script.segments]
        hook_text = " ".join(ctx.script.hook.lines).strip() or ctx.script.hook.subtitle.strip()
        cta_text = " ".join(ctx.script.cta.lines).strip() or ctx.script.cta.subtitle.strip()
        segments_full = "".join(_normalize_text(t) for t in seg_texts)
        full_with_wrappers = "".join(_normalize_text(t) for t in [hook_text, *seg_texts, cta_text])
        overall_sim = max(
            difflib.SequenceMatcher(None, segments_full, asr_full).ratio(),
            difflib.SequenceMatcher(None, full_with_wrappers, asr_full).ratio(),
        )
        cursor_s = 0.0
        for idx, exp_text in enumerate(seg_texts):
            seg_dur = ctx.script.segments[idx].duration_s
            actual_text = transcript.segments[idx].text if idx < len(transcript.segments) else ""
            t_s = transcript.segments[idx].start_s if idx < len(transcript.segments) else cursor_s
            seg_sim = difflib.SequenceMatcher(
                None,
                _normalize_text(exp_text),
                _normalize_text(actual_text),
            ).ratio()
            if seg_sim < warn_sim:
                evidence.append(
                    QCEvidence(
                        t_s=max(0.0, t_s),
                        frame_path=closest_frame_str(ctx, max(0.0, t_s)),
                        detail={
                            "segment_idx": idx,
                            "expected": exp_text,
                            "actual": actual_text,
                            "similarity": round(seg_sim, 4),
                        },
                    )
                )
            cursor_s += seg_dur

    score = round(max(0.0, min(1.0, overall_sim)), 4)
    if overall_sim < fail_sim:
        status = "fail"
        message = f"ASR 与脚本文本相似度过低 ({overall_sim:.2%} < {fail_sim:.0%})"
    elif overall_sim < warn_sim or evidence:
        status = "warn"
        message = f"ASR 与脚本文本存在差异 (整体相似度 {overall_sim:.2%})"
    else:
        status = "pass"
        message = f"ASR 与脚本文本对齐通过 (相似度 {overall_sim:.2%})"

    return QCCheckResult(
        check_id="subtitle_asr",
        category="subtitle",
        status=status,
        score=score,
        message=message,
        evidence=evidence,
    )
