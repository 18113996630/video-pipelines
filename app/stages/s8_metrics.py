from __future__ import annotations

import json
from typing import Any

from app.stages.base import StageContext, StageResult
from app.stages.models import MetricEntry, MetricsBatch


def _parse_snapshot(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def s8_metrics_runner(ctx: StageContext) -> StageResult:
    """Read existing S8 metric_record rows for the run and emit a MetricsBatch payload."""
    rows = ctx.db.query(
        """SELECT id, run_id, video_artifact_id, video_version, platform, date,
                  impressions, play_3s_rate, completion_rate, ctr, conversions,
                  spend_cny, variables_snapshot
           FROM metric_record
           WHERE run_id = ?
           ORDER BY date ASC, rowid ASC""",
        (ctx.run_id,),
    )
    records = [
        MetricEntry(
            id=row["id"],
            run_id=row["run_id"],
            video_artifact_id=row["video_artifact_id"],
            video_version=int(row["video_version"]),
            platform=row["platform"],
            date=row["date"],
            impressions=row["impressions"],
            play_3s_rate=row["play_3s_rate"],
            completion_rate=row["completion_rate"],
            ctr=row["ctr"],
            conversions=row["conversions"],
            spend_cny=row["spend_cny"],
            variables_snapshot=_parse_snapshot(row["variables_snapshot"]),
        )
        for row in rows
    ]
    batch = MetricsBatch(total_records=len(records), records=records)
    return StageResult(output_payloads={"metrics_data": batch.model_dump(mode="json")})
