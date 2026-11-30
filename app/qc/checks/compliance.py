from __future__ import annotations

from typing import Any

from app.qc.base import QCContext
from app.qc.checks._common import aggregate_status, closest_frame_str
from app.qc.registry import register_check
from app.stages.models import OverlaySpec, QCCheckResult, QCEvidence


def _is_ai_visible_overlay(ov: OverlaySpec) -> bool:
    if ov.style.get("ai_label") is True:
        return True
    text = (ov.text or "").strip().lower()
    if not text:
        return False
    return "ai" in text or "人工智能" in text or "合成" in text


@register_check(
    check_id="compliance",
    category="compliance",
    description="校验台词与画面合规词、卖点禁语、素材授权状态及平台 AI 标注",
)
def check_compliance(ctx: QCContext) -> QCCheckResult:
    """Validate script + OCR wording, asset licenses, and platform AI label declarations."""
    compliance = ctx.library.compliance
    sp_map = {sp.id: sp for sp in ctx.library.product.selling_points}
    media_map = {m.id: m for m in ctx.library.media}

    timing_by_idx = (
        {st.segment_idx: st.start_s for st in ctx.bundle.voiceover.segment_timings}
        if ctx.bundle.voiceover
        else {}
    )

    evidence: list[QCEvidence] = []
    has_fail = False
    has_warn = False

    def _add(severity: str, t_s: float | None, detail: dict[str, Any]) -> None:
        nonlocal has_fail, has_warn
        if severity == "fail":
            has_fail = True
        else:
            has_warn = True
        frame_path = closest_frame_str(ctx, t_s) if t_s is not None else None
        evidence.append(QCEvidence(t_s=t_s, frame_path=frame_path, detail={"severity": severity, **detail}))

    # 1. Build text entries from Script & OCR
    claimed_sp_ids: set[str] = set(ctx.brief.primary_selling_point_refs)
    for seg in ctx.script.segments:
        if seg.selling_point_ref:
            claimed_sp_ids.add(seg.selling_point_ref)

    text_entries: list[tuple[str, float | None, str, str | None]] = [
        ("script.hook", 0.0, " ".join([*ctx.script.hook.lines, ctx.script.hook.subtitle]), None),
    ]
    cursor_s = ctx.script.hook.duration_s
    for seg in ctx.script.segments:
        seg_t = timing_by_idx.get(seg.idx, cursor_s)
        text_entries.append(
            (
                f"script.segment[{seg.idx}]",
                seg_t,
                " ".join([*seg.lines, seg.subtitle]),
                seg.selling_point_ref,
            )
        )
        cursor_s += seg.duration_s
    cta_t = max(0.0, ctx.script.total_duration_s - ctx.script.cta.duration_s)
    text_entries.append(
        ("script.cta", cta_t, " ".join([*ctx.script.cta.lines, ctx.script.cta.subtitle]), None)
    )

    for ft in ctx.get_ocr_texts():
        t_s = max(0.0, float(ft.t_s))
        for text in ft.texts:
            text_entries.append(("frame_ocr", t_s, text, None))

    for source, t_s, text, seg_sp_ref in text_entries:
        for banned in compliance.banned_words:
            if banned and banned in text:
                _add("fail", t_s, {"rule": "banned_word", "word": banned, "source": source, "text": text})
        for exag in compliance.exaggeration_words:
            if exag and exag in text:
                _add("warn", t_s, {"rule": "exaggeration_word", "word": exag, "source": source, "text": text})

        sp_ids_to_check = {seg_sp_ref} if seg_sp_ref else claimed_sp_ids
        for sp_id in sp_ids_to_check:
            sp = sp_map.get(sp_id)
            if sp is None:
                continue
            for phrase in sp.forbidden_phrases:
                if phrase and phrase in text:
                    _add(
                        "fail",
                        t_s,
                        {
                            "rule": "selling_point_forbidden_phrase",
                            "selling_point_id": sp_id,
                            "phrase": phrase,
                            "source": source,
                            "text": text,
                        },
                    )

    # 2. Asset license checks (selections & BGM)
    shot_map = {shot.id: shot for shot in ctx.storyboard.shots}
    for shot_id, selection in ctx.bundle.selections.items():
        asset_id = selection.asset_ref or (shot_map[shot_id].asset_id if shot_id in shot_map else None)
        if asset_id and asset_id in media_map:
            media_item = media_map[asset_id]
            if media_item.license_status == "unknown":
                _add(
                    "fail",
                    None,
                    {
                        "rule": "unknown_license",
                        "target": "shot_selection",
                        "shot_id": shot_id,
                        "asset_id": asset_id,
                        "license_status": media_item.license_status,
                    },
                )

    if ctx.storyboard.bgm_ref and ctx.storyboard.bgm_ref in media_map:
        bgm_item = media_map[ctx.storyboard.bgm_ref]
        if bgm_item.license_status == "unknown":
            _add(
                "fail",
                None,
                {
                    "rule": "unknown_license",
                    "target": "bgm_ref",
                    "asset_id": bgm_item.id,
                    "license_status": bgm_item.license_status,
                },
            )

    # 3. Platform AI label requirements
    profile = compliance.platform_profiles.get(ctx.brief.platform)
    require_meta = profile.ai_label_metadata if profile is not None else True
    require_visible = profile.ai_label_visible if profile is not None else False

    if require_meta and ctx.composed.compose_plan.ai_label_declared is not True:
        _add(
            "fail",
            None,
            {
                "rule": "ai_label_metadata_missing",
                "platform": ctx.brief.platform,
                "ai_label_declared": ctx.composed.compose_plan.ai_label_declared,
            },
        )

    if require_visible and not any(_is_ai_visible_overlay(ov) for ov in ctx.composed.compose_plan.overlays):
        _add(
            "fail",
            None,
            {
                "rule": "ai_label_visible_missing",
                "platform": ctx.brief.platform,
            },
        )

    status, score = aggregate_status(has_fail, has_warn)
    if status == "pass":
        message = "合规性、素材授权及 AI 标注检查通过"
    elif status == "warn":
        message = f"检测到 {len(evidence)} 处夸大用语合规告警"
    else:
        message = f"检测到 {len(evidence)} 处合规/授权/AI标注违规"

    return QCCheckResult(
        check_id="compliance",
        category="compliance",
        status=status,
        score=score,
        message=message,
        evidence=evidence,
    )
