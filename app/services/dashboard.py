from __future__ import annotations

from typing import Any

from app.storage.artifact_store import ArtifactStore
from app.storage.db import Database


class DashboardService:
    """Read-only SQL aggregation service powering the quality, cost, and metrics dashboard."""

    def __init__(self, db: Database, artifact_store: ArtifactStore) -> None:
        self._db = db
        self._store = artifact_store

    def _query_stage_costs(self) -> list[dict[str, Any]]:
        rows = self._db.query(
            """SELECT
                   sr.stage_key AS stage_key,
                   ROUND(COALESCE(SUM(mc.cost_cny), 0.0), 6) AS total_cost_cny,
                   COUNT(mc.id) AS call_count,
                   COALESCE(SUM(CASE WHEN mc.cache_hit = 1 THEN 1 ELSE 0 END), 0) AS cache_hits
               FROM model_call mc
               JOIN stage_run sr ON sr.id = mc.stage_run_id
               GROUP BY sr.stage_key
               ORDER BY total_cost_cny DESC, sr.stage_key ASC"""
        )
        return [
            {
                "stage_key": row["stage_key"],
                "total_cost_cny": float(row["total_cost_cny"] or 0.0),
                "call_count": int(row["call_count"]),
                "cache_hits": int(row["cache_hits"] or 0),
            }
            for row in rows
        ]

    def _query_stage_durations(self) -> list[dict[str, Any]]:
        rows = self._db.query(
            """SELECT
                   stage_key,
                   COUNT(*) AS run_count,
                   ROUND(AVG(MAX(0.0, (julianday(finished_at) - julianday(started_at)) * 86400.0)), 4) AS avg_duration_s,
                   ROUND(MAX(MAX(0.0, (julianday(finished_at) - julianday(started_at)) * 86400.0)), 4) AS max_duration_s,
                   ROUND(SUM(MAX(0.0, (julianday(finished_at) - julianday(started_at)) * 86400.0)), 4) AS total_duration_s
               FROM stage_run
               WHERE started_at IS NOT NULL AND finished_at IS NOT NULL
               GROUP BY stage_key
               ORDER BY avg_duration_s DESC, total_duration_s DESC, stage_key ASC"""
        )
        return [
            {
                "stage_key": row["stage_key"],
                "run_count": int(row["run_count"]),
                "avg_duration_s": float(row["avg_duration_s"] or 0.0),
                "max_duration_s": float(row["max_duration_s"] or 0.0),
                "total_duration_s": float(row["total_duration_s"] or 0.0),
            }
            for row in rows
        ]

    def _query_stage_quality(self) -> list[dict[str, Any]]:
        rows = self._db.query(
            """SELECT
                   sr.stage_key AS stage_key,
                   COUNT(DISTINCT sr.run_id) AS runs_reached,
                   COUNT(DISTINCT sr.id) AS total_attempts,
                   COUNT(DISTINCT CASE
                       WHEN sr.attempt = 1 AND (
                           sr.status = 'approved'
                           OR EXISTS (
                               SELECT 1 FROM review r_app
                               WHERE r_app.stage_run_id = sr.id AND r_app.action = 'approve'
                           )
                       ) THEN sr.run_id
                   END) AS first_pass_count,
                   COUNT(DISTINCT CASE WHEN r.action = 'reject' THEN r.id END) AS reject_count,
                   COUNT(DISTINCT CASE WHEN sr.attempt > 1 THEN sr.id END) AS rerun_count
               FROM stage_run sr
               LEFT JOIN review r ON r.stage_run_id = sr.id
               GROUP BY sr.stage_key
               ORDER BY sr.stage_key ASC"""
        )
        result: list[dict[str, Any]] = []
        for row in rows:
            runs_reached = int(row["runs_reached"])
            total_attempts = int(row["total_attempts"])
            first_pass_count = int(row["first_pass_count"])
            reject_count = int(row["reject_count"])
            rerun_count = int(row["rerun_count"])
            result.append(
                {
                    "stage_key": row["stage_key"],
                    "runs_reached": runs_reached,
                    "total_attempts": total_attempts,
                    "first_pass_count": first_pass_count,
                    "first_pass_rate": (
                        round(first_pass_count / runs_reached, 4) if runs_reached > 0 else 0.0
                    ),
                    "reject_count": reject_count,
                    "reject_rate": (
                        round(reject_count / total_attempts, 4) if total_attempts > 0 else 0.0
                    ),
                    "rerun_count": rerun_count,
                }
            )
        return result

    def _query_rejection_reasons(self) -> list[dict[str, Any]]:
        rows = self._db.query(
            """SELECT
                   COALESCE(reason_code, 'unknown') AS reason_code,
                   COUNT(*) AS count
               FROM review
               WHERE action = 'reject'
               GROUP BY COALESCE(reason_code, 'unknown')
               ORDER BY count DESC, reason_code ASC"""
        )
        return [
            {
                "reason_code": row["reason_code"],
                "count": int(row["count"]),
            }
            for row in rows
        ]

    def _query_qc_checks(self) -> list[dict[str, Any]]:
        rows = self._db.query(
            """SELECT id, active_version
               FROM artifact
               WHERE stage_key = 'S6' AND slot = 'qc_report' AND active_version > 0"""
        )
        agg: dict[str, dict[str, Any]] = {}
        for row in rows:
            payload = self._store.read_json(str(row["id"]), int(row["active_version"]))
            checks = payload.get("checks") if isinstance(payload, dict) else None
            if not isinstance(checks, list):
                continue
            for chk in checks:
                if not isinstance(chk, dict):
                    continue
                check_id = str(chk.get("check_id") or "")
                status = str(chk.get("status") or "")
                if not check_id or status not in {"pass", "warn", "fail"}:
                    continue
                entry = agg.setdefault(
                    check_id,
                    {
                        "check_id": check_id,
                        "category": str(chk.get("category") or ""),
                        "pass_count": 0,
                        "warn_count": 0,
                        "fail_count": 0,
                        "total": 0,
                    },
                )
                entry[f"{status}_count"] += 1
                entry["total"] += 1

        qc_list: list[dict[str, Any]] = []
        for entry in agg.values():
            total = entry["total"]
            entry["fail_rate"] = round(entry["fail_count"] / total, 4) if total > 0 else 0.0
            qc_list.append(entry)

        qc_list.sort(key=lambda item: (-item["fail_rate"], -item["fail_count"], item["check_id"]))
        return qc_list

    def _query_runs(self) -> list[dict[str, Any]]:
        rows = self._db.query(
            """SELECT
                   r.id AS run_id,
                   p.name AS project_name,
                   r.status AS status,
                   r.created_at AS created_at,
                   ROUND(COALESCE((
                       SELECT SUM(mc.cost_cny)
                       FROM model_call mc
                       JOIN stage_run sr ON sr.id = mc.stage_run_id
                       WHERE sr.run_id = r.id
                   ), 0.0), 6) AS total_cost_cny,
                   ROUND(COALESCE((
                       SELECT SUM(MAX(0.0, (julianday(sr.finished_at) - julianday(sr.started_at)) * 86400.0))
                       FROM stage_run sr
                       WHERE sr.run_id = r.id AND sr.started_at IS NOT NULL AND sr.finished_at IS NOT NULL
                   ), 0.0), 4) AS total_duration_s,
                   CASE
                       WHEN EXISTS (
                           SELECT 1 FROM artifact a
                           WHERE a.run_id = r.id AND a.stage_key = 'S7' AND a.slot = 'final_video' AND a.active_version > 0
                       ) OR EXISTS (
                           SELECT 1 FROM event e
                           WHERE e.run_id = r.id AND e.type = 'export'
                       ) THEN 1 ELSE 0
                   END AS exported
               FROM run r
               JOIN project p ON p.id = r.project_id
               ORDER BY r.created_at DESC, r.rowid DESC"""
        )
        return [
            {
                "run_id": row["run_id"],
                "project_name": row["project_name"],
                "status": row["status"],
                "created_at": row["created_at"],
                "total_cost_cny": float(row["total_cost_cny"] or 0.0),
                "total_duration_s": float(row["total_duration_s"] or 0.0),
                "exported": bool(row["exported"]),
            }
            for row in rows
        ]

    def _query_metrics_summary(self) -> list[dict[str, Any]]:
        rows = self._db.query(
            """SELECT
                   run_id,
                   platform,
                   COUNT(*) AS record_count,
                   COALESCE(SUM(COALESCE(impressions, 0)), 0) AS impressions,
                   COALESCE(SUM(COALESCE(conversions, 0)), 0) AS conversions,
                   ROUND(COALESCE(SUM(COALESCE(spend_cny, 0.0)), 0.0), 6) AS spend_cny,
                   ROUND(AVG(ctr), 6) AS avg_ctr,
                   ROUND(AVG(completion_rate), 6) AS avg_completion_rate,
                   ROUND(AVG(play_3s_rate), 6) AS avg_play_3s_rate
               FROM metric_record
               GROUP BY run_id, platform
               ORDER BY run_id ASC, platform ASC"""
        )
        return [
            {
                "run_id": row["run_id"],
                "platform": row["platform"],
                "record_count": int(row["record_count"]),
                "impressions": int(row["impressions"]),
                "conversions": int(row["conversions"]),
                "spend_cny": float(row["spend_cny"] or 0.0),
                "avg_ctr": float(row["avg_ctr"]) if row["avg_ctr"] is not None else None,
                "avg_completion_rate": (
                    float(row["avg_completion_rate"])
                    if row["avg_completion_rate"] is not None
                    else None
                ),
                "avg_play_3s_rate": (
                    float(row["avg_play_3s_rate"])
                    if row["avg_play_3s_rate"] is not None
                    else None
                ),
            }
            for row in rows
        ]

    def get_summary(self) -> dict[str, Any]:
        """Compute dashboard headline answers, stage breakdowns, QC fail rates, runs, and metrics."""
        stage_costs = self._query_stage_costs()
        stage_durations = self._query_stage_durations()
        stage_quality = self._query_stage_quality()
        rejection_reasons = self._query_rejection_reasons()
        qc_checks = self._query_qc_checks()
        runs = self._query_runs()
        metrics_summary = self._query_metrics_summary()

        most_expensive_stage = stage_costs[0] if stage_costs else None
        slowest_stage = stage_durations[0] if stage_durations else None

        rejected_stages = [s for s in stage_quality if s["reject_count"] > 0]
        rejected_stages.sort(
            key=lambda s: (-s["reject_count"], -s["reject_rate"], s["stage_key"])
        )
        most_rejected_stage = rejected_stages[0] if rejected_stages else None
        top_rejection_reason = rejection_reasons[0] if rejection_reasons else None

        return {
            "most_expensive_stage": most_expensive_stage,
            "slowest_stage": slowest_stage,
            "most_rejected_stage": most_rejected_stage,
            "top_rejection_reason": top_rejection_reason,
            "stage_costs": stage_costs,
            "stage_durations": stage_durations,
            "stage_quality": stage_quality,
            "rejection_reasons": rejection_reasons,
            "qc_checks": qc_checks,
            "runs": runs,
            "metrics_summary": metrics_summary,
        }
