from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from app.core.prompts import PromptManager
from app.core.util import canonical_json_bytes
from app.providers.base import LLMResponse
from app.stages.models import Script, Storyboard

JSON_BLOCK_PATTERN = re.compile(r"```json\s*\n(.*?)```", re.DOTALL)
RECORDING_KINDS = {"recording"}


class MockLLM:
    """Deterministic offline LLM: builds schema-valid Script/Storyboard JSON from the prompt context."""

    provider_name = "mock"
    model = "mock-llm"
    impl_version = "1"

    def __init__(self, prompts: PromptManager, inject_violations: bool = False) -> None:
        self._prompts = prompts
        self._inject_violations = inject_violations

    def complete(
        self, prompt: str, json_schema: dict[str, Any] | None = None, params: dict[str, Any] | None = None
    ) -> LLMResponse:
        seed = hashlib.sha256(
            canonical_json_bytes({"prompt": prompt, "schema": json_schema, "params": params})
        ).hexdigest()
        context = self._extract_context(prompt)
        title = (json_schema or {}).get("title")
        if title == "Script":
            payload = self._build_script(context)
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

    def _build_script(self, context: dict[str, Any]) -> dict[str, Any]:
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
        if self._inject_violations:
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
            "asset_id": point["asset_id"],
            "asset_version": point["asset_version"],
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
                        "asset_id": item["asset_id"],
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
            {"shots": shots, "bgm_ref": bgm_candidates[0]["asset_id"] if bgm_candidates else None}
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
