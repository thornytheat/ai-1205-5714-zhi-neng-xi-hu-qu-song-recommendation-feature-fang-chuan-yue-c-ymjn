"""SQLite WAL catalog enforcing half-open validity windows and optimistic version commits."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from laundry_route_feats.core import LaundryFeatureError, LaundrySQLiteStore, stable_config_hash
from laundry_route_feats.plant_schema_catalog.contracts import (
    GenerationAdvanceResult,
    GenerationPublishRequest,
    OperatorGenerationSpec,
    WindowOverlapConflict,
)

CURSOR_NAME = "primary_operator_catalog"


def half_open_windows_overlap(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    """Check whether two half-open intervals [a_start, a_end) and [b_start, b_end) intersect."""
    return a_start < b_end and b_start < a_end


def validate_half_open_window(effective_from: int, effective_to: int) -> None:
    """Validate that [effective_from, effective_to) is non-empty."""
    if effective_from >= effective_to:
        raise LaundryFeatureError(
            "INVALID_EFFECTIVE_WINDOW",
            f"Half-open window must satisfy effective_from < effective_to, got [{effective_from}, {effective_to})",
            status_code=422,
            details={"effective_from": effective_from, "effective_to": effective_to},
        )


def _row_to_spec(row: sqlite3.Row) -> OperatorGenerationSpec:
    return OperatorGenerationSpec(
        generation_id=str(row["generation_id"]),
        version=int(row["version"]),
        effective_from=int(row["effective_from"]),
        effective_to=int(row["effective_to"]),
        config_hash=str(row["config_hash"]),
        upstream_digest=str(row["upstream_digest"]),
        params=json.loads(str(row["params_json"])),
        status=str(row["status"]),
        updated_at=int(row["updated_at"]),
    )


class CatalogWALRepository:
    """Transactional SQLite WAL storage for operator generations and optimistic cursor locks."""

    def __init__(self, store: LaundrySQLiteStore) -> None:
        self.store = store

    def ensure_default_generation(self, default_cfg: dict[str, Any], committed_at: int) -> OperatorGenerationSpec:
        """Seed the initial operator generation idempotently if the catalog is empty."""
        gen_id = str(default_cfg["generation_id"])
        version = int(default_cfg.get("version", 1))
        eff_from = int(default_cfg["effective_from"])
        eff_to = int(default_cfg["effective_to"])
        validate_half_open_window(eff_from, eff_to)

        params = {
            "feature_bins": int(default_cfg.get("feature_bins", 10)),
            "dry_clean_weight": float(default_cfg.get("dry_clean_weight", 0.58)),
            "pressing_weight": float(default_cfg.get("pressing_weight", 0.42)),
        }
        config_hash = stable_config_hash(params)
        upstream_digest = stable_config_hash({"seed_generation": gen_id, "version": version})

        with self.store.transaction() as conn:
            cursor_row = conn.execute(
                "SELECT active_generation_id FROM generation_cursor WHERE cursor_name = ?",
                (CURSOR_NAME,),
            ).fetchone()
            if cursor_row is not None:
                active_row = conn.execute(
                    "SELECT * FROM operator_generations WHERE generation_id = ?",
                    (cursor_row["active_generation_id"],),
                ).fetchone()
                if active_row is not None:
                    return _row_to_spec(active_row)

            conn.execute(
                """
                INSERT OR IGNORE INTO operator_generations (
                    generation_id, version, effective_from, effective_to,
                    config_hash, upstream_digest, params_json, status, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?)
                """,
                (
                    gen_id,
                    version,
                    eff_from,
                    eff_to,
                    config_hash,
                    upstream_digest,
                    json.dumps(params, sort_keys=True),
                    committed_at,
                ),
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO generation_cursor (
                    cursor_name, active_generation_id, active_version, active_config_hash, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (CURSOR_NAME, gen_id, version, config_hash, committed_at),
            )
            row = conn.execute(
                "SELECT * FROM operator_generations WHERE generation_id = ?",
                (gen_id,),
            ).fetchone()
            assert row is not None
            return _row_to_spec(row)

    def detect_window_overlaps(
        self,
        conn: sqlite3.Connection,
        effective_from: int,
        effective_to: int,
        *,
        exclude_generation_id: str | None = None,
    ) -> list[WindowOverlapConflict]:
        """Return any active generations whose [effective_from, effective_to) intersects the candidate."""
        rows = conn.execute(
            "SELECT generation_id, effective_from, effective_to FROM operator_generations WHERE status = 'active'"
        ).fetchall()
        conflicts: list[WindowOverlapConflict] = []
        for row in rows:
            gid = str(row["generation_id"])
            if exclude_generation_id and gid == exclude_generation_id:
                continue
            c_from = int(row["effective_from"])
            c_to = int(row["effective_to"])
            if half_open_windows_overlap(effective_from, effective_to, c_from, c_to):
                conflicts.append(
                    WindowOverlapConflict(
                        conflicting_generation_id=gid,
                        conflicting_from=c_from,
                        conflicting_to=c_to,
                        requested_from=effective_from,
                        requested_to=effective_to,
                    )
                )
        return conflicts

    def commit_generation(self, req: GenerationPublishRequest, *, retire_previous: bool = True) -> GenerationAdvanceResult:
        """Advance catalog generation using optimistic version locking and half-open window checks."""
        validate_half_open_window(req.effective_from, req.effective_to)
        config_hash = stable_config_hash(req.params)

        with self.store.transaction() as conn:
            cursor_row = conn.execute(
                "SELECT * FROM generation_cursor WHERE cursor_name = ?",
                (CURSOR_NAME,),
            ).fetchone()
            if cursor_row is None:
                raise LaundryFeatureError(
                    "CATALOG_NOT_INITIALIZED",
                    "Operator catalog cursor has not been initialized.",
                    status_code=500,
                )

            current_version = int(cursor_row["active_version"])
            previous_gen_id = str(cursor_row["active_generation_id"])
            if req.expected_version != current_version:
                raise LaundryFeatureError(
                    "STALE_VERSION_CONFLICT",
                    f"Optimistic lock failed: expected version {req.expected_version}, active version is {current_version}",
                    status_code=409,
                    details={
                        "expected_version": req.expected_version,
                        "actual_version": current_version,
                        "active_generation_id": previous_gen_id,
                    },
                )

            existing_dup = conn.execute(
                "SELECT generation_id FROM operator_generations WHERE generation_id = ?",
                (req.generation_id,),
            ).fetchone()
            if existing_dup is not None:
                raise LaundryFeatureError(
                    "DUPLICATE_GENERATION_ID",
                    f"Generation '{req.generation_id}' already exists.",
                    status_code=409,
                    details={"generation_id": req.generation_id},
                )

            exclude_id = previous_gen_id if (retire_previous or req.allow_replace_same_window) else None
            conflicts = self.detect_window_overlaps(
                conn,
                req.effective_from,
                req.effective_to,
                exclude_generation_id=exclude_id,
            )
            if conflicts:
                raise LaundryFeatureError(
                    "OVERLAPPING_EFFECTIVE_WINDOW",
                    "Requested half-open [effective_from, effective_to) overlaps active generations.",
                    status_code=409,
                    details={"conflicts": [c.to_dict() for c in conflicts]},
                )

            next_version = current_version + 1
            if retire_previous:
                conn.execute(
                    "UPDATE operator_generations SET status = 'retired', updated_at = ? WHERE generation_id = ?",
                    (req.committed_at, previous_gen_id),
                )

            conn.execute(
                """
                INSERT INTO operator_generations (
                    generation_id, version, effective_from, effective_to,
                    config_hash, upstream_digest, params_json, status, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?)
                """,
                (
                    req.generation_id,
                    next_version,
                    req.effective_from,
                    req.effective_to,
                    config_hash,
                    req.upstream_digest,
                    json.dumps(req.params, sort_keys=True),
                    req.committed_at,
                ),
            )

            cur = conn.execute(
                """
                UPDATE generation_cursor
                SET active_generation_id = ?, active_version = ?, active_config_hash = ?, updated_at = ?
                WHERE cursor_name = ? AND active_version = ?
                """,
                (
                    req.generation_id,
                    next_version,
                    config_hash,
                    req.committed_at,
                    CURSOR_NAME,
                    req.expected_version,
                ),
            )
            if cur.rowcount != 1:
                raise LaundryFeatureError(
                    "STALE_VERSION_CONFLICT",
                    "Concurrent update modified catalog version during commit.",
                    status_code=409,
                )

            new_row = conn.execute(
                "SELECT * FROM operator_generations WHERE generation_id = ?",
                (req.generation_id,),
            ).fetchone()
            assert new_row is not None
            new_spec = _row_to_spec(new_row)
            return GenerationAdvanceResult(
                previous_generation_id=previous_gen_id,
                previous_version=current_version,
                active_generation=new_spec,
                cache_invalidation_required=(
                    new_spec.generation_id != previous_gen_id
                    or new_spec.config_hash != str(cursor_row["active_config_hash"])
                ),
            )

    def get_active(self) -> OperatorGenerationSpec:
        with self.store.readonly() as conn:
            cursor_row = conn.execute(
                "SELECT active_generation_id FROM generation_cursor WHERE cursor_name = ?",
                (CURSOR_NAME,),
            ).fetchone()
            if cursor_row is None:
                raise LaundryFeatureError("CATALOG_NOT_INITIALIZED", "No active operator generation.", status_code=404)
            row = conn.execute(
                "SELECT * FROM operator_generations WHERE generation_id = ?",
                (cursor_row["active_generation_id"],),
            ).fetchone()
            if row is None:
                raise LaundryFeatureError("GENERATION_NOT_FOUND", "Active generation missing.", status_code=404)
            return _row_to_spec(row)

    def resolve_at(self, obs_ts: int) -> OperatorGenerationSpec:
        """Resolve the single active generation matching half-open [effective_from, effective_to)."""
        with self.store.readonly() as conn:
            rows = conn.execute(
                """
                SELECT * FROM operator_generations
                WHERE status = 'active' AND effective_from <= ? AND ? < effective_to
                ORDER BY version DESC
                """,
                (obs_ts, obs_ts),
            ).fetchall()
            if not rows:
                raise LaundryFeatureError(
                    "NO_ACTIVE_GENERATION_AT_TS",
                    f"No active operator generation covers obs_ts={obs_ts}.",
                    status_code=404,
                    details={"obs_ts": obs_ts},
                )
            if len(rows) > 1:
                raise LaundryFeatureError(
                    "AMBIGUOUS_GENERATION_WINDOW",
                    f"Multiple active generations cover obs_ts={obs_ts}.",
                    status_code=409,
                    details={"generation_ids": [str(r["generation_id"]) for r in rows]},
                )
            return _row_to_spec(rows[0])

    def list_all(self) -> list[OperatorGenerationSpec]:
        with self.store.readonly() as conn:
            rows = conn.execute(
                "SELECT * FROM operator_generations ORDER BY version ASC, effective_from ASC"
            ).fetchall()
            return [_row_to_spec(r) for r in rows]
