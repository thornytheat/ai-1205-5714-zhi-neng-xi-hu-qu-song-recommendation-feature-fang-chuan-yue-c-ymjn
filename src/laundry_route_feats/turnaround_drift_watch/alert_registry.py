"""SQLite WAL alert registry: run records, alert lifecycle rows, append-only events.

Rerunning the same ``batch_id`` reconciles the logical alert set against the latest
adjudication inside one ``BEGIN IMMEDIATE`` transaction:

* new evidence -> insert alert + RAISED/MARKED_PENDING event;
* surviving alert -> refresh evidence/baseline pin + REAFFIRMED event;
* overturned ACTIVE alert -> ``WITHDRAWN`` + WITHDRAWN event (corrected rerun);
* resolved PENDING mark -> ``CLEARED`` + CLEARED event (reporting restored).

The alert rows themselves remain readable forever (status transitions are auditable
via ``duty_alert_events``), which is what the acceptance readback verifies.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Sequence

from laundry_route_feats.core import LaundrySQLiteStore, stable_config_hash
from laundry_route_feats.turnaround_drift_watch.duty_contracts import (
    ALERT_ACTIVE,
    ALERT_CLEARED,
    ALERT_PENDING,
    ALERT_WITHDRAWN,
    CLOSURE_CORRECTED,
    CLOSURE_RESTORED,
    CLOSURE_RERUN,
    EVENT_CLEARED,
    EVENT_MARKED_PENDING,
    EVENT_RAISED,
    EVENT_REAFFIRMED,
    EVENT_STATUS_CHANGED,
    EVENT_WITHDRAWN,
    DutyAlertItem,
    DutyAlertRecord,
    DutyRunRecord,
)


def alert_logical_id(batch_id: str, alert_code: str, scope_type: str, scope_id: str) -> str:
    """Deterministic stable alert id so reruns reconcile the same logical alert."""
    digest = stable_config_hash(
        {
            "batch_id": batch_id,
            "alert_code": alert_code,
            "scope_type": scope_type,
            "scope_id": scope_id,
        }
    )
    return f"alt_{digest}"


def run_logical_id(batch_id: str, revision: int, input_digest: str, baseline_hash: str) -> str:
    return f"run_{stable_config_hash({'batch_id': batch_id, 'revision': revision, 'input_digest': input_digest, 'baseline_hash': baseline_hash})[:16]}"


def _row_to_alert(row: sqlite3.Row) -> DutyAlertRecord:
    return DutyAlertRecord(
        alert_id=str(row["alert_id"]),
        batch_id=str(row["batch_id"]),
        alert_code=str(row["alert_code"]),
        scope_type=str(row["scope_type"]),
        scope_id=str(row["scope_id"]),
        zone_id=str(row["zone_id"]) if row["zone_id"] is not None else None,
        plant_id=str(row["plant_id"]) if row["plant_id"] is not None else None,
        severity=str(row["severity"]),
        status=str(row["status"]),
        message=str(row["message"]),
        evidence=dict(json.loads(str(row["evidence_json"]))),
        baseline_id=str(row["baseline_id"]),
        baseline_version=int(row["baseline_version"]),
        baseline_config_hash=str(row["baseline_config_hash"]),
        generation_id=str(row["generation_id"]) if row["generation_id"] is not None else None,
        first_run_id=str(row["first_run_id"]),
        first_seen_revision=int(row["first_seen_revision"]),
        last_run_id=str(row["last_run_id"]),
        last_seen_revision=int(row["last_seen_revision"]),
        created_at=int(row["created_at"]),
        updated_at=int(row["updated_at"]),
        withdrawn_run_id=str(row["withdrawn_run_id"]) if row["withdrawn_run_id"] is not None else None,
        withdrawn_at=int(row["withdrawn_at"]) if row["withdrawn_at"] is not None else None,
        closure_reason=str(row["closure_reason"]) if row["closure_reason"] is not None else None,
    )


def _row_to_run(row: sqlite3.Row) -> DutyRunRecord:
    return DutyRunRecord(
        run_id=str(row["run_id"]),
        batch_id=str(row["batch_id"]),
        revision=int(row["revision"]),
        snapshot_id=str(row["snapshot_id"]) if row["snapshot_id"] is not None else None,
        obs_ts=int(row["obs_ts"]),
        baseline_id=str(row["baseline_id"]),
        baseline_version=int(row["baseline_version"]),
        baseline_config_hash=str(row["baseline_config_hash"]),
        generation_id=str(row["generation_id"]) if row["generation_id"] is not None else None,
        input_digest=str(row["input_digest"]),
        verdict=str(row["verdict"]),
        coverage=dict(json.loads(str(row["coverage_json"]))),
        summary=dict(json.loads(str(row["summary_json"]))),
        correction_digest=str(row["correction_digest"]) if row["correction_digest"] is not None else None,
        created_at=int(row["created_at"]),
    )


class DutyAlertRegistry:
    """Transactional persistence and reconciliation for duty alert lifecycles."""

    def __init__(self, store: LaundrySQLiteStore) -> None:
        self.store = store
        self._ensure_tables()

    def _ensure_tables(self) -> None:
        conn = self.store._connect()  # noqa: SLF001
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS duty_evaluation_runs (
                    run_id TEXT PRIMARY KEY,
                    batch_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    snapshot_id TEXT,
                    obs_ts INTEGER NOT NULL,
                    baseline_id TEXT NOT NULL,
                    baseline_version INTEGER NOT NULL,
                    baseline_config_hash TEXT NOT NULL,
                    generation_id TEXT,
                    input_digest TEXT NOT NULL,
                    verdict TEXT NOT NULL,
                    coverage_json TEXT NOT NULL,
                    summary_json TEXT NOT NULL,
                    correction_digest TEXT,
                    created_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_duty_runs_batch
                    ON duty_evaluation_runs(batch_id, revision, created_at);

                CREATE TABLE IF NOT EXISTS duty_alert_records (
                    alert_id TEXT PRIMARY KEY,
                    batch_id TEXT NOT NULL,
                    alert_code TEXT NOT NULL,
                    scope_type TEXT NOT NULL,
                    scope_id TEXT NOT NULL,
                    zone_id TEXT,
                    plant_id TEXT,
                    severity TEXT NOT NULL,
                    status TEXT NOT NULL,
                    message TEXT NOT NULL,
                    evidence_json TEXT NOT NULL,
                    baseline_id TEXT NOT NULL,
                    baseline_version INTEGER NOT NULL,
                    baseline_config_hash TEXT NOT NULL,
                    generation_id TEXT,
                    first_run_id TEXT NOT NULL,
                    first_seen_revision INTEGER NOT NULL,
                    last_run_id TEXT NOT NULL,
                    last_seen_revision INTEGER NOT NULL,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    withdrawn_run_id TEXT,
                    withdrawn_at INTEGER,
                    closure_reason TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_duty_alerts_batch_status
                    ON duty_alert_records(batch_id, status);

                CREATE TABLE IF NOT EXISTS duty_alert_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    alert_id TEXT NOT NULL,
                    batch_id TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    from_status TEXT,
                    to_status TEXT NOT NULL,
                    reason TEXT,
                    payload_json TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_duty_events_alert ON duty_alert_events(alert_id);
                CREATE INDEX IF NOT EXISTS idx_duty_events_batch ON duty_alert_events(batch_id);
                """
            )
        finally:
            conn.close()

    def _insert_event(
        self,
        conn: sqlite3.Connection,
        *,
        alert_id: str,
        batch_id: str,
        run_id: str,
        event_type: str,
        to_status: str,
        created_at: int,
        from_status: str | None = None,
        reason: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> None:
        conn.execute(
            """
            INSERT INTO duty_alert_events (
                alert_id, batch_id, run_id, event_type, from_status, to_status,
                reason, payload_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                alert_id,
                batch_id,
                run_id,
                event_type,
                from_status,
                to_status,
                reason,
                json.dumps(payload or {}, sort_keys=True, ensure_ascii=False),
                created_at,
            ),
        )

    def persist_evaluation(
        self,
        *,
        run: DutyRunRecord,
        items: Sequence[DutyAlertItem],
        is_correction: bool,
        created_at: int,
    ) -> dict[str, list[dict[str, Any]]]:
        """Persist run and reconcile alert lifecycles atomically; return change lists."""
        batch_id = run.batch_id
        with self.store.transaction() as conn:
            # Run row (identical deterministic rerun is a no-op insert).
            conn.execute(
                """
                INSERT OR IGNORE INTO duty_evaluation_runs (
                    run_id, batch_id, revision, snapshot_id, obs_ts,
                    baseline_id, baseline_version, baseline_config_hash,
                    generation_id, input_digest, verdict, coverage_json,
                    summary_json, correction_digest, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run.run_id,
                    run.batch_id,
                    run.revision,
                    run.snapshot_id,
                    run.obs_ts,
                    run.baseline_id,
                    run.baseline_version,
                    run.baseline_config_hash,
                    run.generation_id,
                    run.input_digest,
                    run.verdict,
                    json.dumps(run.coverage, sort_keys=True, ensure_ascii=False),
                    json.dumps(run.summary, sort_keys=True, ensure_ascii=False),
                    run.correction_digest,
                    created_at,
                ),
            )

            existing_rows = conn.execute(
                "SELECT * FROM duty_alert_records WHERE batch_id = ?",
                (batch_id,),
            ).fetchall()
            existing_by_key: dict[tuple[str, str, str], sqlite3.Row] = {
                (str(r["alert_code"]), str(r["scope_type"]), str(r["scope_id"])): r for r in existing_rows
            }

            current_by_key: dict[tuple[str, str, str], DutyAlertItem] = {}
            for item in items:
                key = item.logical_key()
                alert_id = item.alert_id or alert_logical_id(batch_id, *key)
                object.__setattr__(item, "alert_id", alert_id)  # frozen dataclass intent
                current_by_key[key] = item

            raised: list[dict[str, Any]] = []
            reaffirmed: list[dict[str, Any]] = []
            withdrawn: list[dict[str, Any]] = []
            cleared: list[dict[str, Any]] = []

            # Close / transition OPEN alerts that disappeared from the current
            # adjudication. Terminal rows (already WITHDRAWN/CLEARED) are left
            # untouched so identical reruns stay idempotent and do not duplicate events.
            for key, row in existing_by_key.items():
                if key in current_by_key:
                    continue
                record = _row_to_alert(row)
                if record.status in (ALERT_WITHDRAWN, ALERT_CLEARED):
                    continue
                if record.status == ALERT_PENDING:
                    new_status = ALERT_CLEARED
                    reason = CLOSURE_RESTORED
                    event_type = EVENT_CLEARED
                else:
                    new_status = ALERT_WITHDRAWN
                    reason = CLOSURE_CORRECTED if is_correction else CLOSURE_RERUN
                    event_type = EVENT_WITHDRAWN
                conn.execute(
                    """
                    UPDATE duty_alert_records
                    SET status = ?, withdrawn_run_id = ?, withdrawn_at = ?,
                        closure_reason = ?, updated_at = ?
                    WHERE alert_id = ?
                    """,
                    (new_status, run.run_id, created_at, reason, created_at, record.alert_id),
                )
                self._insert_event(
                    conn,
                    alert_id=record.alert_id,
                    batch_id=batch_id,
                    run_id=run.run_id,
                    event_type=event_type,
                    from_status=record.status,
                    to_status=new_status,
                    reason=reason,
                    created_at=created_at,
                    payload={"previous_last_run_id": record.last_run_id},
                )
                closed = self.get_alert(record.alert_id, conn=conn)
                bucket = cleared if new_status == ALERT_CLEARED else withdrawn
                bucket.append(closed.to_dict() if closed else record.to_dict())

            # Upsert current items (new alerts or surviving alerts).
            for key, item in current_by_key.items():
                alert_id = item.alert_id or alert_logical_id(batch_id, *key)
                baseline = item.baseline_ref or {}
                existing = existing_by_key.get(key)
                if existing is None:
                    conn.execute(
                        """
                        INSERT INTO duty_alert_records (
                            alert_id, batch_id, alert_code, scope_type, scope_id,
                            zone_id, plant_id, severity, status, message, evidence_json,
                            baseline_id, baseline_version, baseline_config_hash, generation_id,
                            first_run_id, first_seen_revision, last_run_id, last_seen_revision,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            alert_id,
                            batch_id,
                            item.alert_code,
                            item.scope_type,
                            item.scope_id,
                            item.zone_id,
                            item.plant_id,
                            item.severity,
                            item.status,
                            item.message,
                            json.dumps(item.evidence, sort_keys=True, ensure_ascii=False),
                            str(baseline.get("baseline_id", run.baseline_id)),
                            int(baseline.get("baseline_version", run.baseline_version)),
                            str(baseline.get("baseline_config_hash", run.baseline_config_hash)),
                            run.generation_id,
                            run.run_id,
                            run.revision,
                            run.run_id,
                            run.revision,
                            created_at,
                            created_at,
                        ),
                    )
                    event_type = EVENT_MARKED_PENDING if item.status == ALERT_PENDING else EVENT_RAISED
                    self._insert_event(
                        conn,
                        alert_id=alert_id,
                        batch_id=batch_id,
                        run_id=run.run_id,
                        event_type=event_type,
                        to_status=item.status,
                        created_at=created_at,
                        payload={"alert_code": item.alert_code, "scope_id": item.scope_id},
                    )
                    raised.append(self.get_alert(alert_id, conn=conn).to_dict())
                else:
                    old = _row_to_alert(existing)
                    status_changed = old.status != item.status
                    conn.execute(
                        """
                        UPDATE duty_alert_records SET
                            severity = ?, status = ?, message = ?, evidence_json = ?,
                            baseline_id = ?, baseline_version = ?, baseline_config_hash = ?,
                            generation_id = ?, last_run_id = ?, last_seen_revision = ?,
                            updated_at = ?,
                            withdrawn_run_id = NULL, withdrawn_at = NULL, closure_reason = NULL
                        WHERE alert_id = ?
                        """,
                        (
                            item.severity,
                            item.status,
                            item.message,
                            json.dumps(item.evidence, sort_keys=True, ensure_ascii=False),
                            str(baseline.get("baseline_id", run.baseline_id)),
                            int(baseline.get("baseline_version", run.baseline_version)),
                            str(baseline.get("baseline_config_hash", run.baseline_config_hash)),
                            run.generation_id,
                            run.run_id,
                            run.revision,
                            created_at,
                            alert_id,
                        ),
                    )
                    if status_changed:
                        self._insert_event(
                            conn,
                            alert_id=alert_id,
                            batch_id=batch_id,
                            run_id=run.run_id,
                            event_type=EVENT_STATUS_CHANGED,
                            from_status=old.status,
                            to_status=item.status,
                            created_at=created_at,
                            payload={"alert_code": item.alert_code},
                        )
                    elif old.last_run_id != run.run_id:
                        self._insert_event(
                            conn,
                            alert_id=alert_id,
                            batch_id=batch_id,
                            run_id=run.run_id,
                            event_type=EVENT_REAFFIRMED,
                            from_status=old.status,
                            to_status=item.status,
                            created_at=created_at,
                            payload={"revision": run.revision},
                        )
                    reaffirmed.append(self.get_alert(alert_id, conn=conn).to_dict())

            return {
                "raised": raised,
                "reaffirmed": reaffirmed,
                "withdrawn": withdrawn,
                "cleared": cleared,
            }

    def get_alert(self, alert_id: str, conn: sqlite3.Connection | None = None) -> DutyAlertRecord:
        def _query(connection: sqlite3.Connection) -> DutyAlertRecord:
            row = connection.execute(
                "SELECT * FROM duty_alert_records WHERE alert_id = ?",
                (alert_id,),
            ).fetchone()
            if row is None:
                raise LaundryFeatureError(
                    "DUTY_ALERT_NOT_FOUND",
                    f"Duty alert '{alert_id}' does not exist.",
                    status_code=404,
                )
            return _row_to_alert(row)

        if conn is not None:
            return _query(conn)
        with self.store.readonly() as connection:
            return _query(connection)

    def list_alerts(
        self,
        *,
        batch_id: str | None = None,
        status: str | None = None,
        limit: int = 200,
    ) -> list[DutyAlertRecord]:
        sql = "SELECT * FROM duty_alert_records WHERE 1=1"
        params: list[Any] = []
        if batch_id is not None:
            sql += " AND batch_id = ?"
            params.append(batch_id)
        if status is not None:
            sql += " AND status = ?"
            params.append(status)
        sql += " ORDER BY created_at ASC, alert_id ASC LIMIT ?"
        params.append(max(1, min(int(limit), 1000)))
        with self.store.readonly() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [_row_to_alert(r) for r in rows]

    def list_runs(self, *, batch_id: str | None = None, limit: int = 20) -> list[DutyRunRecord]:
        sql = "SELECT * FROM duty_evaluation_runs"
        params: list[Any] = []
        if batch_id is not None:
            sql += " WHERE batch_id = ?"
            params.append(batch_id)
        sql += " ORDER BY created_at DESC, run_id DESC LIMIT ?"
        params.append(max(1, min(int(limit), 200)))
        with self.store.readonly() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [_row_to_run(r) for r in rows]

    def list_events(self, alert_id: str) -> list[dict[str, Any]]:
        with self.store.readonly() as conn:
            rows = conn.execute(
                "SELECT * FROM duty_alert_events WHERE alert_id = ? ORDER BY event_id ASC",
                (alert_id,),
            ).fetchall()
            return [
                {
                    "event_id": int(r["event_id"]),
                    "alert_id": str(r["alert_id"]),
                    "batch_id": str(r["batch_id"]),
                    "run_id": str(r["run_id"]),
                    "event_type": str(r["event_type"]),
                    "from_status": str(r["from_status"]) if r["from_status"] is not None else None,
                    "to_status": str(r["to_status"]),
                    "reason": str(r["reason"]) if r["reason"] is not None else None,
                    "payload": json.loads(str(r["payload_json"])),
                    "created_at": int(r["created_at"]),
                }
                for r in rows
            ]

    def count_alerts(self, *, batch_id: str | None = None, status: str | None = None) -> int:
        sql = "SELECT COUNT(*) AS cnt FROM duty_alert_records WHERE 1=1"
        params: list[Any] = []
        if batch_id is not None:
            sql += " AND batch_id = ?"
            params.append(batch_id)
        if status is not None:
            sql += " AND status = ?"
            params.append(status)
        with self.store.readonly() as conn:
            row = conn.execute(sql, params).fetchone()
            return int(row["cnt"]) if row else 0
