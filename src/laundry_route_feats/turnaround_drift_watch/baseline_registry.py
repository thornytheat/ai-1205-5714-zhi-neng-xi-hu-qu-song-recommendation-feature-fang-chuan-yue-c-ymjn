"""SQLite WAL registry for versioned load baselines (bins + reference ratios).

A baseline version is an immutable pair of ``bin_edges`` and ``expected_probs``.
Duty evaluations pin one :class:`BaselineSnapshot` and use that exact object for
both histogram bucketing and reference ratios; publishing a new baseline while an
evaluation is in flight cannot mix two versions inside one run.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from laundry_route_feats.core import LaundryFeatureError, LaundrySQLiteStore
from laundry_route_feats.turnaround_drift_watch.duty_contracts import BaselineSnapshot

BASELINE_CURSOR_NAME = "primary_load_baseline"


class LoadBaselineRegistry:
    """Persists immutable baseline versions and an optimistic active cursor."""

    def __init__(self, store: LaundrySQLiteStore) -> None:
        self.store = store
        self._ensure_tables()

    def _ensure_tables(self) -> None:
        conn = self.store._connect()  # noqa: SLF001 - schema bootstrap on shared store
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS load_baseline_versions (
                    baseline_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    bin_edges_json TEXT NOT NULL,
                    expected_probs_json TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    published_at INTEGER NOT NULL,
                    source TEXT NOT NULL DEFAULT 'inline',
                    PRIMARY KEY (baseline_id, version)
                );

                CREATE TABLE IF NOT EXISTS load_baseline_cursor (
                    cursor_name TEXT PRIMARY KEY,
                    active_baseline_id TEXT NOT NULL,
                    active_version INTEGER NOT NULL,
                    active_config_hash TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                """
            )
        finally:
            conn.close()

    @staticmethod
    def _row_to_snapshot(row: sqlite3.Row) -> BaselineSnapshot:
        return BaselineSnapshot(
            baseline_id=str(row["baseline_id"]),
            version=int(row["version"]),
            bin_edges=tuple(float(x) for x in json.loads(str(row["bin_edges_json"]))),
            expected_probs=tuple(float(x) for x in json.loads(str(row["expected_probs_json"]))),
            config_hash=str(row["config_hash"]),
            published_at=int(row["published_at"]),
            source=str(row["source"]),
        )

    def register(self, snapshot: BaselineSnapshot) -> BaselineSnapshot:
        """Insert an immutable baseline version (idempotent for identical content)."""
        with self.store.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM load_baseline_versions WHERE baseline_id = ? AND version = ?",
                (snapshot.baseline_id, snapshot.version),
            ).fetchone()
            if existing is not None:
                if str(existing["config_hash"]) != snapshot.config_hash:
                    raise LaundryFeatureError(
                        "BASELINE_VERSION_CONFLICT",
                        f"Baseline {snapshot.baseline_id} v{snapshot.version} already exists with different content.",
                        status_code=409,
                        details={
                            "baseline_id": snapshot.baseline_id,
                            "version": snapshot.version,
                            "expected_hash": str(existing["config_hash"]),
                            "submitted_hash": snapshot.config_hash,
                        },
                    )
                return self._row_to_snapshot(existing)
            conn.execute(
                """
                INSERT INTO load_baseline_versions (
                    baseline_id, version, bin_edges_json, expected_probs_json,
                    config_hash, published_at, source
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    snapshot.baseline_id,
                    snapshot.version,
                    json.dumps(list(snapshot.bin_edges), sort_keys=True),
                    json.dumps(list(snapshot.expected_probs), sort_keys=True),
                    snapshot.config_hash,
                    snapshot.published_at,
                    snapshot.source,
                ),
            )
            row = conn.execute(
                "SELECT * FROM load_baseline_versions WHERE baseline_id = ? AND version = ?",
                (snapshot.baseline_id, snapshot.version),
            ).fetchone()
            assert row is not None
            return self._row_to_snapshot(row)

    def publish_active(
        self,
        snapshot: BaselineSnapshot,
        *,
        expected_cursor_version: int | None = None,
        published_at: int | None = None,
    ) -> BaselineSnapshot:
        """Register (if needed) and move the active cursor with optimistic locking."""
        registered = self.register(snapshot)
        ts = int(published_at if published_at is not None else snapshot.published_at or 0)
        with self.store.transaction() as conn:
            cursor = conn.execute(
                "SELECT * FROM load_baseline_cursor WHERE cursor_name = ?",
                (BASELINE_CURSOR_NAME,),
            ).fetchone()
            if cursor is None:
                conn.execute(
                    """
                    INSERT INTO load_baseline_cursor (
                        cursor_name, active_baseline_id, active_version,
                        active_config_hash, updated_at
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        BASELINE_CURSOR_NAME,
                        registered.baseline_id,
                        registered.version,
                        registered.config_hash,
                        ts,
                    ),
                )
                return registered
            if expected_cursor_version is not None and int(cursor["active_version"]) != expected_cursor_version:
                raise LaundryFeatureError(
                    "BASELINE_CURSOR_STALE",
                    f"Baseline cursor expected version {expected_cursor_version}, "
                    f"active is {int(cursor['active_version'])} "
                    f"({str(cursor['active_baseline_id'])}).",
                    status_code=409,
                    details={
                        "expected_version": expected_cursor_version,
                        "actual_version": int(cursor["active_version"]),
                        "active_baseline_id": str(cursor["active_baseline_id"]),
                    },
                )
            cur = conn.execute(
                """
                UPDATE load_baseline_cursor
                SET active_baseline_id = ?, active_version = ?, active_config_hash = ?, updated_at = ?
                WHERE cursor_name = ? AND active_version = ?
                """,
                (
                    registered.baseline_id,
                    registered.version,
                    registered.config_hash,
                    ts,
                    BASELINE_CURSOR_NAME,
                    int(cursor["active_version"]),
                ),
            )
            if cur.rowcount != 1:
                raise LaundryFeatureError(
                    "BASELINE_CURSOR_STALE",
                    "Concurrent baseline publish modified the cursor during commit.",
                    status_code=409,
                )
            return registered

    def get_exact(self, baseline_id: str, version: int) -> BaselineSnapshot:
        with self.store.readonly() as conn:
            row = conn.execute(
                "SELECT * FROM load_baseline_versions WHERE baseline_id = ? AND version = ?",
                (baseline_id, int(version)),
            ).fetchone()
            if row is None:
                raise LaundryFeatureError(
                    "BASELINE_NOT_FOUND",
                    f"Baseline {baseline_id} v{version} is not registered.",
                    status_code=404,
                    details={"baseline_id": baseline_id, "version": version},
                )
            return self._row_to_snapshot(row)

    def get_latest(self, baseline_id: str) -> BaselineSnapshot:
        with self.store.readonly() as conn:
            row = conn.execute(
                """
                SELECT * FROM load_baseline_versions
                WHERE baseline_id = ? ORDER BY version DESC LIMIT 1
                """,
                (baseline_id,),
            ).fetchone()
            if row is None:
                raise LaundryFeatureError(
                    "BASELINE_NOT_FOUND",
                    f"No baseline versions registered for '{baseline_id}'.",
                    status_code=404,
                    details={"baseline_id": baseline_id},
                )
            return self._row_to_snapshot(row)

    def get_active(self) -> BaselineSnapshot:
        with self.store.readonly() as conn:
            cursor = conn.execute(
                "SELECT * FROM load_baseline_cursor WHERE cursor_name = ?",
                (BASELINE_CURSOR_NAME,),
            ).fetchone()
            if cursor is None:
                raise LaundryFeatureError(
                    "BASELINE_CURSOR_EMPTY",
                    "No active load baseline has been published.",
                    status_code=404,
                )
            row = conn.execute(
                "SELECT * FROM load_baseline_versions WHERE baseline_id = ? AND version = ?",
                (str(cursor["active_baseline_id"]), int(cursor["active_version"])),
            ).fetchone()
            if row is None:
                raise LaundryFeatureError(
                    "BASELINE_NOT_FOUND",
                    "Active baseline cursor points at a missing version.",
                    status_code=500,
                )
            return self._row_to_snapshot(row)

    def resolve(self, baseline_id: str | None = None, version: int | None = None) -> BaselineSnapshot:
        """Resolve a pinned version, the latest of an id, or the active cursor."""
        if baseline_id is not None and version is not None:
            return self.get_exact(baseline_id, version)
        if baseline_id is not None:
            return self.get_latest(baseline_id)
        return self.get_active()

    def list_versions(self, baseline_id: str | None = None) -> list[BaselineSnapshot]:
        sql = "SELECT * FROM load_baseline_versions"
        params: tuple[Any, ...] = ()
        if baseline_id is not None:
            sql += " WHERE baseline_id = ?"
            params = (baseline_id,)
        sql += " ORDER BY baseline_id ASC, version ASC"
        with self.store.readonly() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [self._row_to_snapshot(r) for r in rows]
