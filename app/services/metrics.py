from __future__ import annotations

import csv
import datetime as dt
import io
import json
import math
import re
import sqlite3
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from app.core.errors import NotFoundError, PipelineError
from app.core.events import EventRecorder, EventType
from app.core.ids import new_id, new_trace_id
from app.stages.models import MetricEntry, MetricsBatch
from app.storage.artifact_store import ArtifactStore, ParentRef
from app.storage.db import Database
from app.storage.repositories import RunRepo

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_REQUIRED_COLUMNS = ("run_id", "platform", "date")
_RATE_COLUMNS = ("play_3s_rate", "completion_rate", "ctr")


@dataclass(frozen=True)
class CsvRowError:
    """Single cell-level validation error reported from CSV metric ingestion."""

    row_number: int
    column: str
    message: str


class CsvValidationError(PipelineError):
    """Raised when one or more CSV rows fail validation before any DB writes."""

    def __init__(self, errors: list[CsvRowError], message: str | None = None) -> None:
        self.errors = list(errors)
        if message is None:
            summary = "; ".join(
                f"row {err.row_number} [{err.column}]: {err.message}"
                for err in self.errors
            )
            message = f"CSV validation failed with {len(self.errors)} error(s): {summary}"
        super().__init__(message)


def _parse_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def _validate_iso_date(value: str) -> str | None:
    if not _DATE_RE.match(value):
        return f"invalid date format '{value}', expected YYYY-MM-DD"
    try:
        dt.date.fromisoformat(value)
    except ValueError:
        return f"invalid calendar date '{value}'"
    return None


class MetricsService:
    """Ingests post-publish S8 metrics via form entries or atomic CSV batches."""

    def __init__(self, db: Database, artifact_store: ArtifactStore, actor: str = "owner") -> None:
        self._db = db
        self._store = artifact_store
        self._actor = actor
        self._run_repo = RunRepo(db)
        self._event_recorder = EventRecorder(db, actor=actor)

    def _read_active_artifact_json(
        self, run_id: str, stage_key: str, slot: str
    ) -> dict[str, Any] | None:
        row = self._db.query_one(
            "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = ? AND slot = ?",
            (run_id, stage_key, slot),
        )
        if row is None or int(row["active_version"]) <= 0:
            return None
        payload = self._store.read_json(row["id"], int(row["active_version"]))
        return payload if isinstance(payload, dict) else None

    def _resolve_video_ref(
        self,
        run_id: str,
        video_artifact_id: str | None,
        video_version: int | None,
    ) -> tuple[str, int]:
        if video_artifact_id is not None:
            if video_version is not None:
                return video_artifact_id, int(video_version)
            art = self._db.query_one(
                "SELECT active_version FROM artifact WHERE id = ?",
                (video_artifact_id,),
            )
            if art is None or int(art["active_version"]) <= 0:
                raise NotFoundError(
                    f"video artifact not found or has no active version: {video_artifact_id}"
                )
            return video_artifact_id, int(art["active_version"])

        for stage_key, slot in (("S7", "final_video"), ("S5", "composed_video")):
            row = self._db.query_one(
                """SELECT id, active_version FROM artifact
                   WHERE run_id = ? AND stage_key = ? AND slot = ? AND active_version > 0""",
                (run_id, stage_key, slot),
            )
            if row is not None:
                return str(row["id"]), int(row["active_version"])

        raise NotFoundError(f"no active S7 final_video or S5 composed_video found for run: {run_id}")

    def _extract_variables_snapshot(
        self,
        run_row: sqlite3.Row,
        fallback_platform: str,
    ) -> dict[str, Any]:
        run_id = str(run_row["id"])
        snapshot = _parse_json_dict(run_row["variables_snapshot"])

        brief = self._read_active_artifact_json(run_id, "S0", "brief") or {}
        creative = self._read_active_artifact_json(run_id, "S1", "creative_angles") or {}
        script = self._read_active_artifact_json(run_id, "S2", "script") or {}

        options = creative.get("options") if isinstance(creative.get("options"), list) else []
        selected_ids = (
            creative.get("selected_option_ids")
            if isinstance(creative.get("selected_option_ids"), list)
            else []
        )
        chosen_option: dict[str, Any] = {}
        for opt in options:
            if isinstance(opt, dict) and opt.get("id") in selected_ids:
                chosen_option = opt
                break
        if not chosen_option and options and isinstance(options[0], dict):
            chosen_option = options[0]

        script_sp_refs: list[str] = []
        for seg in script.get("segments") or []:
            if isinstance(seg, dict):
                ref = seg.get("selling_point_ref")
                if isinstance(ref, str) and ref and ref not in script_sp_refs:
                    script_sp_refs.append(ref)

        sp_refs = chosen_option.get("selling_point_refs")
        if not isinstance(sp_refs, list) or not sp_refs:
            sp_refs = script_sp_refs or brief.get("primary_selling_point_refs") or []

        snapshot.update(
            {
                "hook_type": chosen_option.get("hook_type"),
                "audience_ref": brief.get("audience_ref"),
                "scene_ref": chosen_option.get("scene_ref"),
                "selling_point_refs": list(sp_refs),
                "platform": brief.get("platform") or fallback_platform,
                "goal": brief.get("goal"),
            }
        )
        return snapshot

    def _build_metrics_batch(self, run_id: str) -> MetricsBatch:
        rows = self._db.query(
            """SELECT id, run_id, video_artifact_id, video_version, platform, date,
                      impressions, play_3s_rate, completion_rate, ctr, conversions,
                      spend_cny, variables_snapshot
               FROM metric_record
               WHERE run_id = ?
               ORDER BY date ASC, rowid ASC""",
            (run_id,),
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
                variables_snapshot=_parse_json_dict(row["variables_snapshot"]),
            )
            for row in rows
        ]
        return MetricsBatch(total_records=len(records), records=records)

    def _append_s8_metrics_version(
        self,
        run_id: str,
        *,
        event_payload: dict[str, Any],
    ) -> tuple[str, int]:
        art_row = self._db.query_one(
            "SELECT id FROM artifact WHERE run_id = ? AND stage_key = 'S8' AND slot = 'metrics_data'",
            (run_id,),
        )
        if art_row is not None:
            artifact_id = str(art_row["id"])
        else:
            artifact_id = self._store.create_artifact(
                run_id=run_id,
                stage_key="S8",
                slot="metrics_data",
                kind="metrics_data",
            )

        s8_sr = self._db.query_one(
            "SELECT id, trace_id FROM stage_run WHERE run_id = ? AND stage_key = 'S8' ORDER BY attempt DESC LIMIT 1",
            (run_id,),
        )
        s8_sr_id = str(s8_sr["id"]) if s8_sr is not None else None
        trace_id = str(s8_sr["trace_id"]) if s8_sr is not None else new_trace_id()

        s7_parents = self._db.query(
            """SELECT id, active_version FROM artifact
               WHERE run_id = ? AND stage_key = 'S7' AND slot IN ('final_video', 'manifest')
                 AND active_version > 0
               ORDER BY slot""",
            (run_id,),
        )
        parents = [
            ParentRef(
                parent_type="artifact",
                parent_id=str(row["id"]),
                parent_version=int(row["active_version"]),
            )
            for row in s7_parents
        ]

        batch = self._build_metrics_batch(run_id)
        ver_ref = self._store.add_json_version(
            artifact_id=artifact_id,
            payload=batch.model_dump(mode="json"),
            created_by_type="human",
            created_by=self._actor,
            stage_run_id=s8_sr_id,
            parents=parents,
        )

        self._event_recorder.record(
            EventType.METRIC_INGEST,
            run_id=run_id,
            stage_run_id=s8_sr_id,
            artifact_id=artifact_id,
            trace_id=trace_id,
            actor=self._actor,
            payload={
                **event_payload,
                "artifact_version": ver_ref.version,
                "total_records": batch.total_records,
            },
        )
        return artifact_id, ver_ref.version

    def _insert_metric_record(self, entry: MetricEntry, variables_snapshot: dict[str, Any]) -> str:
        record_id = entry.id or new_id("met")
        self._db.execute(
            """INSERT INTO metric_record(
                id, run_id, video_artifact_id, video_version, platform, date,
                impressions, play_3s_rate, completion_rate, ctr, conversions,
                spend_cny, variables_snapshot
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                record_id,
                entry.run_id,
                entry.video_artifact_id,
                int(entry.video_version),  # type: ignore[arg-type]
                entry.platform,
                entry.date,
                entry.impressions,
                entry.play_3s_rate,
                entry.completion_rate,
                entry.ctr,
                entry.conversions,
                entry.spend_cny,
                json.dumps(variables_snapshot, ensure_ascii=False),
            ),
        )
        return record_id

    def ingest_entry(self, entry: MetricEntry) -> str:
        """Validate, enrich, persist one metric record, and update S8 metrics_data."""
        date_err = _validate_iso_date(entry.date)
        if date_err is not None:
            raise ValueError(date_err)

        run_row = self._run_repo.get(entry.run_id)
        video_artifact_id, video_version = self._resolve_video_ref(
            entry.run_id, entry.video_artifact_id, entry.video_version
        )
        variables_snapshot = (
            dict(entry.variables_snapshot)
            if entry.variables_snapshot
            else self._extract_variables_snapshot(run_row, entry.platform)
        )
        resolved = entry.model_copy(
            update={
                "video_artifact_id": video_artifact_id,
                "video_version": video_version,
                "variables_snapshot": variables_snapshot,
            }
        )

        with self._db.transaction():
            record_id = self._insert_metric_record(resolved, variables_snapshot)
            self._append_s8_metrics_version(
                entry.run_id,
                event_payload={
                    "source": "form",
                    "metric_record_id": record_id,
                    "platform": resolved.platform,
                    "date": resolved.date,
                },
            )
        return record_id

    @staticmethod
    def _parse_optional_int(
        raw: str, row_number: int, column: str, *, min_value: int, errors: list[CsvRowError]
    ) -> int | None:
        if raw == "":
            return None
        try:
            value = int(raw)
        except ValueError:
            errors.append(CsvRowError(row_number, column, f"invalid integer '{raw}'"))
            return None
        if value < min_value:
            errors.append(CsvRowError(row_number, column, f"must be >= {min_value}, got {value}"))
            return None
        return value

    @staticmethod
    def _parse_optional_float(
        raw: str, row_number: int, column: str, *, min_value: float, errors: list[CsvRowError]
    ) -> float | None:
        if raw == "":
            return None
        try:
            value = float(raw)
        except ValueError:
            errors.append(CsvRowError(row_number, column, f"invalid number '{raw}'"))
            return None
        if not math.isfinite(value) or value < min_value:
            errors.append(CsvRowError(row_number, column, f"must be >= {min_value}, got '{raw}'"))
            return None
        return value

    @staticmethod
    def _parse_optional_rate(
        raw: str, row_number: int, column: str, errors: list[CsvRowError]
    ) -> float | None:
        if raw == "":
            return None
        is_percent = raw.endswith("%")
        num_str = raw[:-1].strip() if is_percent else raw
        try:
            value = float(num_str)
        except ValueError:
            errors.append(CsvRowError(row_number, column, f"invalid rate '{raw}'"))
            return None
        if not math.isfinite(value):
            errors.append(CsvRowError(row_number, column, f"rate must be finite, got '{raw}'"))
            return None
        if is_percent:
            value = round(value / 100.0, 10)
        if value < 0.0 or value > 1.0:
            errors.append(
                CsvRowError(row_number, column, f"rate must be between 0.0 and 1.0, got {value}")
            )
            return None
        return value

    def import_csv(self, csv_text: str) -> MetricsBatch:
        """Validate all CSV rows first, then atomically insert records and update S8 artifacts."""
        cleaned = csv_text.lstrip("\ufeff")
        if not cleaned.strip():
            raise CsvValidationError([CsvRowError(1, "<header>", "CSV text is empty")])

        reader = csv.DictReader(io.StringIO(cleaned, newline=""))
        if reader.fieldnames is None:
            raise CsvValidationError([CsvRowError(1, "<header>", "CSV header is missing")])

        normalized_fields = [name.strip() if name is not None else "" for name in reader.fieldnames]
        reader.fieldnames = normalized_fields

        header_errors = [
            CsvRowError(1, col, f"missing required column '{col}'")
            for col in _REQUIRED_COLUMNS
            if col not in normalized_fields
        ]
        if header_errors:
            raise CsvValidationError(header_errors)

        errors: list[CsvRowError] = []
        pending_entries: list[MetricEntry] = []
        run_cache: dict[str, sqlite3.Row | None] = {}

        for raw_row in reader:
            row_number = reader.line_num
            row = {
                k: (v.strip() if isinstance(v, str) else "")
                for k, v in raw_row.items()
                if k is not None and k != ""
            }
            if not any(row.values()):
                continue

            row_errors: list[CsvRowError] = []

            run_id = row.get("run_id", "")
            run_row: sqlite3.Row | None = None
            if not run_id:
                row_errors.append(CsvRowError(row_number, "run_id", "run_id is required"))
            else:
                if run_id not in run_cache:
                    run_cache[run_id] = self._db.query_one(
                        "SELECT * FROM run WHERE id = ?", (run_id,)
                    )
                run_row = run_cache[run_id]
                if run_row is None:
                    row_errors.append(CsvRowError(row_number, "run_id", f"run not found: {run_id}"))

            platform = row.get("platform", "")
            if not platform:
                row_errors.append(CsvRowError(row_number, "platform", "platform is required"))

            date_val = row.get("date", "")
            if not date_val:
                row_errors.append(CsvRowError(row_number, "date", "date is required"))
            else:
                date_err = _validate_iso_date(date_val)
                if date_err is not None:
                    row_errors.append(CsvRowError(row_number, "date", date_err))

            impressions = self._parse_optional_int(
                row.get("impressions", ""), row_number, "impressions", min_value=0, errors=row_errors
            )
            conversions = self._parse_optional_int(
                row.get("conversions", ""), row_number, "conversions", min_value=0, errors=row_errors
            )
            spend_cny = self._parse_optional_float(
                row.get("spend_cny", ""), row_number, "spend_cny", min_value=0.0, errors=row_errors
            )
            rates = {
                col: self._parse_optional_rate(row.get(col, ""), row_number, col, row_errors)
                for col in _RATE_COLUMNS
            }

            raw_video_id = row.get("video_artifact_id", "") or None
            raw_video_ver = self._parse_optional_int(
                row.get("video_version", ""),
                row_number,
                "video_version",
                min_value=1,
                errors=row_errors,
            )

            resolved_video_id = raw_video_id
            resolved_video_ver = raw_video_ver
            if run_row is not None and not any(
                err.column in {"video_artifact_id", "video_version"} for err in row_errors
            ):
                try:
                    resolved_video_id, resolved_video_ver = self._resolve_video_ref(
                        run_id, raw_video_id, raw_video_ver
                    )
                except NotFoundError as exc:
                    row_errors.append(CsvRowError(row_number, "video_artifact_id", str(exc)))

            if row_errors:
                errors.extend(row_errors)
                continue

            try:
                entry = MetricEntry(
                    run_id=run_id,
                    video_artifact_id=resolved_video_id,
                    video_version=resolved_video_ver,
                    platform=platform,
                    date=date_val,
                    impressions=impressions,
                    play_3s_rate=rates["play_3s_rate"],
                    completion_rate=rates["completion_rate"],
                    ctr=rates["ctr"],
                    conversions=conversions,
                    spend_cny=spend_cny,
                )
            except ValidationError as exc:
                for err in exc.errors():
                    col = str(err["loc"][0]) if err.get("loc") else "<row>"
                    errors.append(CsvRowError(row_number, col, str(err["msg"])))
                continue

            pending_entries.append(entry)

        if errors:
            raise CsvValidationError(errors)

        if not pending_entries:
            return MetricsBatch(total_records=0, records=[])

        snapshot_cache: dict[str, dict[str, Any]] = {}
        inserted_entries: list[MetricEntry] = []
        run_record_ids: dict[str, list[str]] = {}

        with self._db.transaction():
            for entry in pending_entries:
                if entry.run_id not in snapshot_cache:
                    run_row = run_cache[entry.run_id]
                    assert run_row is not None
                    snapshot_cache[entry.run_id] = self._extract_variables_snapshot(
                        run_row, entry.platform
                    )
                snapshot = dict(snapshot_cache[entry.run_id])
                record_id = new_id("met")
                enriched = entry.model_copy(
                    update={"id": record_id, "variables_snapshot": snapshot}
                )
                self._insert_metric_record(enriched, snapshot)
                inserted_entries.append(enriched)
                run_record_ids.setdefault(entry.run_id, []).append(record_id)

            for run_id, record_ids in run_record_ids.items():
                self._append_s8_metrics_version(
                    run_id,
                    event_payload={
                        "source": "csv",
                        "count": len(record_ids),
                        "metric_record_ids": record_ids,
                    },
                )

        return MetricsBatch(total_records=len(inserted_entries), records=inserted_entries)

    def list_records(self, run_id: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        """List stored metric_record rows ordered newest-first."""
        if run_id is not None:
            rows = self._db.query(
                """SELECT id, run_id, video_artifact_id, video_version, platform, date,
                          impressions, play_3s_rate, completion_rate, ctr, conversions,
                          spend_cny, variables_snapshot
                   FROM metric_record
                   WHERE run_id = ?
                   ORDER BY date DESC, rowid DESC
                   LIMIT ?""",
                (run_id, limit),
            )
        else:
            rows = self._db.query(
                """SELECT id, run_id, video_artifact_id, video_version, platform, date,
                          impressions, play_3s_rate, completion_rate, ctr, conversions,
                          spend_cny, variables_snapshot
                   FROM metric_record
                   ORDER BY date DESC, rowid DESC
                   LIMIT ?""",
                (limit,),
            )

        return [
            {
                "id": row["id"],
                "run_id": row["run_id"],
                "video_artifact_id": row["video_artifact_id"],
                "video_version": int(row["video_version"]),
                "platform": row["platform"],
                "date": row["date"],
                "impressions": row["impressions"],
                "play_3s_rate": row["play_3s_rate"],
                "completion_rate": row["completion_rate"],
                "ctr": row["ctr"],
                "conversions": row["conversions"],
                "spend_cny": row["spend_cny"],
                "variables_snapshot": _parse_json_dict(row["variables_snapshot"]),
            }
            for row in rows
        ]
