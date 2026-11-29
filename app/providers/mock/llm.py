from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from app.core.prompts import PromptManager
from app.core.util import canonical_json_bytes
from app.providers.base import LLMResponse
from app.stages.models import Brief, CreativeDirections, CreativeOption, Script, Storyboard

JSON_BLOCK_PATTERN = re.compile(r"```json\s*\n(.*?)```", re.DOTALL)
RECORDING_KINDS = {"recording"}


class MockLLM:
    """Deterministic offline LLM: builds schema-valid JSON from the prompt context."""

    provider_name = "mock"
    model = "mock-llm"
    impl_version = "1"

    def __init__(self, prompts: PromptManager, inject_violations: bool = False) -> None:
        self._prompts = prompts
        self._inject_violations = inject_violations

    def complete(
        self,
        prompt: str,
        json_schema: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        context: Any = None,
    ) -> LLMResponse:
        seed = hashlib.sha256(
            canonical_json_bytes({"prompt": prompt, "schema": json_schema, "params": params})
        ).hexdigest()
        context = self._extract_context(prompt)
        title = (json_schema or {}).get("title")
        if title == "Brief":
            payload = self._build_brief(context)
        elif title == "CreativeDirections":
            payload = self._build_creative_directions(context)
        elif title == "Script":
            payload = self._build_script(context, prompt)
        elif title == "Storyboard":
            payload = self._build_storyboard(context)
        else:
            payload = self._fill_schema(json_schema, seed)
        text = canonical_json_bytes(payload).decode("utf-8")
        usage = {"input_tokens": len(prompt) // 4, "output_tokens": len(text) // 4}
        return LLMResponse(
            text=text,
            parsed=payload,
            usage=usage,
            cost_cny=0.0,
            model_version="mock-1",
            raw=None,
            raw_ref=None,
        )

    def _extract_context(self, prompt: str) -> dict[str, Any]:
        blocks = JSON_BLOCK_PATTERN.findall(prompt)
        if not blocks:
            return {}
        try:
            parsed = json.loads(blocks[-1])
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def _build_brief(self, context: dict[str, Any]) -> dict[str, Any]:
        user_brief = context.get("brief", {})
        points = context.get("selling_points", [])
        audiences = context.get("audiences", [])
        suggested: list[str] = list(user_brief.get("suggested_fields", []))

        goal = user_brief.get("goal")
        if not goal or goal not in {"awareness", "conversion", "retention", "event_promo"}:
            goal = "conversion"
            suggested.append("goal")

        aud_ref = user_brief.get("audience_ref")
        if not aud_ref:
            aud_ref = audiences[0]["id"] if audiences else "aud_pro"
            suggested.append("audience_ref")

        sp_refs = list(user_brief.get("primary_selling_point_refs", []))
        if not sp_refs:
            claimable_sp = [p["id"] for p in points if p.get("claimable", True)]
            sp_refs = claimable_sp[:2] if claimable_sp else (["sp_quick_capture"] if not points else [points[0]["id"]])
            suggested.append("primary_selling_point_refs")

        duration = float(user_brief.get("duration_target_s", 0))
        if duration <= 0:
            duration = 30.0
            suggested.append("duration_target_s")

        platform = user_brief.get("platform")
        if not platform:
            platform = "douyin"
            suggested.append("platform")

        tone = user_brief.get("tone")
        language = user_brief.get("language")
        if not language:
            language = "zh-CN"
            suggested.append("language")

        must_include = user_brief.get("must_include", [])
        must_avoid = user_brief.get("must_avoid", [])

        brief = Brief(
            goal=goal,
            audience_ref=aud_ref,
            primary_selling_point_refs=sp_refs,
            duration_target_s=duration,
            platform=platform,
            tone=tone,
            must_include=must_include,
            must_avoid=must_avoid,
            language=language,
            suggested_fields=sorted(set(suggested)),
        )
        return brief.model_dump(mode="json")

    def _build_creative_directions(self, context: dict[str, Any]) -> dict[str, Any]:
        brief = context.get("brief", {})
        sp_refs = brief.get("primary_selling_point_refs") or [
            p["id"] for p in context.get("selling_points", []) if p.get("claimable", True)
        ][:2] or ["sp_quick_capture"]

        options = [
            CreativeOption(
                id="opt_1",
                hook_type="pain_point",
                narrative_structure="痛点共鸣 -> 方案呈现 -> 价值证明 -> 促成行动",
                target_emotion="焦虑缓解与认同",
                risk_notes=["痛点描述需真实克制，避免过度焦虑"],
                selling_point_refs=sp_refs[:1],
                scene_ref=brief.get("audience_ref"),
                recommendation_reason="直击受众日常核心痛点，适合抖音信息流前3秒强停留与转化",
            ),
            CreativeOption(
                id="opt_2",
                hook_type="curiosity",
                narrative_structure="反常识现象 -> 工具揭秘 -> 功能实测 -> 行动号召",
                target_emotion="新奇好奇",
                risk_notes=["揭秘需紧凑，避免前置铺垫过长导致跳出"],
                selling_point_refs=sp_refs,
                scene_ref=brief.get("audience_ref"),
                recommendation_reason="以反直觉视角切入，具有极高完播率与算法推荐潜力",
            ),
            CreativeOption(
                id="opt_3",
                hook_type="contrast",
                narrative_structure="传统低效困境 vs 本品极致流畅 -> 效果震撼 -> 立即体验",
                target_emotion="爽快与掌控感",
                risk_notes=["对比需客观真实，不可贬低竞品"],
                selling_point_refs=sp_refs,
                scene_ref=brief.get("audience_ref"),
                recommendation_reason="前后对比视觉反差强烈，极易传递产品差异化价值",
            ),
        ]
        directions = CreativeDirections(options=options, selected_option_ids=[])
        return directions.model_dump(mode="json")

    def _build_script(self, context: dict[str, Any], prompt: str = "") -> dict[str, Any]:
        points = context.get("selling_points", [])
        claimable = [point for point in points if point.get("claimable", True)]
        non_claimable = [point for point in points if not point.get("claimable", True)]
        target = float(context.get("brief", {}).get("duration_target_s", 30.0))
        hook_duration = round(min(3.0, max(0.5, target * 0.1)), 3)
        cta_duration = round(min(3.0, max(0.5, target * 0.1)), 3)
        segment_points: list[dict[str, Any] | None] = list(claimable) if claimable else [None]
        per_segment = round(max(0.5, (target - hook_duration - cta_duration) / len(segment_points)), 3)
        segments: list[dict[str, Any]] = []
        for position, point in enumerate(segment_points):
            description = point["description"] if point else "模拟脚本段落"
            segments.append(
                {
                    "idx": position,
                    "lines": [description],
                    "subtitle": description,
                    "duration_s": per_segment,
                    "selling_point_ref": point["id"] if point else None,
                    "source_ref": [self._source_ref(point)] if point else [],
                    "visual_hint": f"展示：{description}",
                }
            )

        # Violation injection logic: if retry has feedback text, self-correct!
        has_feedback = "上一次生成" in prompt or "feedback_text" in context
        if self._inject_violations and not has_feedback:
            if non_claimable:
                segments[0]["selling_point_ref"] = non_claimable[0]["id"]
                segments[0]["source_ref"] = [self._source_ref(non_claimable[0])]
            banned_words = context.get("compliance", {}).get("banned_words", [])
            if banned_words:
                segments[0]["lines"] = list(segments[0]["lines"]) + [banned_words[0]]

        pains = context.get("audience", {}).get("pains", [])
        hook_line = pains[0] if pains else segments[0]["lines"][0]
        product_name = context.get("product", {}).get("name")
        cta_line = f"现在试试 {product_name}" if product_name else "立即体验"
        total = round(hook_duration + sum(segment["duration_s"] for segment in segments) + cta_duration, 3)
        script = Script.model_validate(
            {
                "hook": {
                    "lines": [hook_line],
                    "subtitle": hook_line,
                    "duration_s": hook_duration,
                    "source_ref": None,
                },
                "segments": segments,
                "cta": {
                    "lines": [cta_line],
                    "subtitle": cta_line,
                    "duration_s": cta_duration,
                    "style_ref": None,
                    "source_ref": None,
                },
                "total_duration_s": total,
            }
        )
        return script.model_dump(mode="json")

    def _source_ref(self, point: dict[str, Any]) -> dict[str, Any]:
        return {
            "asset_id": point.get("asset_id", "asset_demo_product"),
            "asset_version": point.get("asset_version", 1),
            "field": f"selling_points.{point['id']}",
        }

    def _build_storyboard(self, context: dict[str, Any]) -> dict[str, Any]:
        segments = context.get("script", {}).get("segments") or [
            {"idx": 0, "duration_s": 3.0, "subtitle": "模拟段落", "visual_hint": ""}
        ]
        media = context.get("media", [])
        usable = [
            item
            for item in media
            if item.get("license_status") != "unknown" and item.get("kind") in RECORDING_KINDS
        ]
        shot_min = float(context.get("shot_min_s", 2.0))
        shot_max = float(context.get("shot_max_s", 4.0))
        negative = self._prompts.render("s3.ui_negative", "v1", {}).text.strip()
        shots: list[dict[str, Any]] = []
        for position, segment in enumerate(segments):
            duration = round(min(max(float(segment.get("duration_s", 3.0)), shot_min), shot_max), 3)
            hint = segment.get("visual_hint") or segment.get("subtitle") or "画面"
            base = {
                "id": f"shot_{position + 1:02d}",
                "order": position,
                "duration_s": duration,
                "subtitle_segment_idx": segment.get("idx", position),
                "transition": "cut",
                "audio": {"voiceover": True, "sfx_ref": None},
            }
            if usable and position % 2 == 0:
                item = usable[(position // 2) % len(usable)]
                media_duration = float(item.get("duration_s") or duration)
                shots.append(
                    {
                        **base,
                        "description": f"真实录屏：{hint}",
                        "shot_type": "demo",
                        "source_type": "real_recording",
                        "ui_visible": True,
                        "asset_id": item.get("asset_id") or item.get("id"),
                        "source_span": {
                            "start_s": 0.0,
                            "end_s": round(min(duration, media_duration), 3),
                            "speed": 1.0,
                        },
                        "gen_prompt": None,
                    }
                )
            else:
                description = f"{hint}（抽象画面）"
                shots.append(
                    {
                        **base,
                        "description": description,
                        "shot_type": "broll",
                        "source_type": "ai_generated",
                        "ui_visible": False,
                        "asset_id": None,
                        "source_span": None,
                        "gen_prompt": f"{description} {negative}",
                    }
                )
        bgm_candidates = [
            item for item in media if item.get("kind") == "audio_bgm" and item.get("license_status") != "unknown"
        ]
        storyboard = Storyboard.model_validate(
            {"shots": shots, "bgm_ref": (bgm_candidates[0].get("asset_id") or bgm_candidates[0].get("id")) if bgm_candidates else None}
        )
        return storyboard.model_dump(mode="json")

    def _fill_schema(self, json_schema: dict[str, Any] | None, seed: str) -> dict[str, Any]:
        if not json_schema:
            return {"mock": seed[:8]}
        properties = json_schema.get("properties", {})
        required = json_schema.get("required", list(properties))
        payload: dict[str, Any] = {}
        for name in required:
            kind = properties.get(name, {}).get("type", "string")
            if kind == "string":
                payload[name] = f"mock-{seed[:8]}"
            elif kind in {"number", "integer"}:
                payload[name] = 0
            elif kind == "boolean":
                payload[name] = False
            elif kind == "array":
                payload[name] = []
            elif kind == "object":
                payload[name] = {}
            else:
                payload[name] = None
        return payload
