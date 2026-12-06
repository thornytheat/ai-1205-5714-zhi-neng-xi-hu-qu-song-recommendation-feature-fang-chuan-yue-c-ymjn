"""SQLite WAL and atomic JSON manifest persistence for laundry feature receipts."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from laundry_route_feats.core import (
    LaundryFeatureError,
    LaundrySQLiteStore,
    atomic_write_json,
    resolve_writable_state_dir,
)
from laundry_route_feats.laundry_feat_receipt.contracts import (
    CacheInvalidationRecord,
    LaundryFeatureReceipt,
)


def _row_to_receipt(row: sqlite3.Row) -> LaundryFeatureReceipt:
    manifest = json.loads(str(row["manifest_json"]))
    invalidation_raw = json.loads(str(row["invalidated_modules_json"]))
    inv_records = tuple(
        CacheInvalidationRecord(
            module_name=str(item["module_name"]),
            invalidated_count=int(item["invalidated_count"]),
            remaining_valid_count=int(item.get("remaining_valid_count", 0)),
        )
        for item in invalidation_raw
    )
    return LaundryFeatureReceipt(
        receipt_id=str(row["receipt_id"]),
        generation_id=str(row["generation_id"]),
        version=int(row["version"]),
        obs_ts=int(row["obs_ts"]),
        batch_size=int(row["batch_size"]),
        invalidation_records=inv_records,
        leak_rejected_count=int(row["leak_rejected_count"]),
        fallback_count=int(row["fallback_count"]),
        batch_parity_max_diff=float(row["batch_parity_max_diff"]),
        psi_status=str(manifest.get("psi_status", "UNKNOWN")),
        manifest_path=str(manifest.get("manifest_path", "")),
        created_at=int(row["created_at"]),
        details=dict(manifest.get("details", {})),
    )


class ReceiptStoreRepository:
    """Persists audit receipts to SQLite WAL and atomic JSON files."""

    def __init__(self, store: LaundrySQLiteStore, state_dir: str | Path | None = None) -> None:
        self.store = store
        self.state_dir = resolve_writable_state_dir(state_dir)

    def save_receipt(
        self,
        *,
        receipt_id: str,
        generation_id: str,
        version: int,
        obs_ts: int,
        batch_size: int,
        invalidation_records: tuple[CacheInvalidationRecord, ...],
        leak_rejected_count: int,
        fallback_count: int,
        batch_parity_max_diff: float,
        psi_status: str,
        created_at: int,
        details: dict[str, Any] | None = None,
    ) -> LaundryFeatureReceipt:
        """Persist receipt atomically to JSON manifest and SQLite WAL table."""
        manifest_file = self.state_dir / "receipts" / f"{receipt_id}.json"
        payload = {
            "receipt_id": receipt_id,
            "generation_id": generation_id,
            "version": version,
            "obs_ts": obs_ts,
            "batch_size": batch_size,
            "invalidation_records": [r.to_dict() for r in invalidation_records],
            "leak_rejected_count": leak_rejected_count,
            "fallback_count": fallback_count,
            "batch_parity_max_diff": batch_parity_max_diff,
            "psi_status": psi_status,
            "created_at": created_at,
            "details": details or {},
        }
        written_path = atomic_write_json(manifest_file, payload)
        payload["manifest_path"] = str(written_path)

        with self.store.transaction() as conn:
            conn.execute(
                """
                INSERT INTO laundry_feat_receipts (
                    receipt_id, generation_id, version, obs_ts, batch_size,
                    invalidated_modules_json, leak_rejected_count, fallback_count,
                    batch_parity_max_diff, manifest_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(receipt_id) DO UPDATE SET
                    generation_id = excluded.generation_id,
                    version = excluded.version,
                    obs_ts = excluded.obs_ts,
                    batch_size = excluded.batch_size,
                    invalidated_modules_json = excluded.invalidated_modules_json,
                    leak_rejected_count = excluded.leak_rejected_count,
                    fallback_count = excluded.fallback_count,
                    batch_parity_max_diff = excluded.batch_parity_max_diff,
                    manifest_json = excluded.manifest_json,
                    created_at = excluded.created_at
                """,
                (
                    receipt_id,
                    generation_id,
                    version,
                    obs_ts,
                    batch_size,
                    json.dumps([r.to_dict() for r in invalidation_records], sort_keys=True),
                    leak_rejected_count,
                    fallback_count,
                    batch_parity_max_diff,
                    json.dumps(payload, sort_keys=True),
                    created_at,
                ),
            )
            row = conn.execute(
                "SELECT * FROM laundry_feat_receipts WHERE receipt_id = ?",
                (receipt_id,),
            ).fetchone()
            assert row is not None
            return _row_to_receipt(row)

    def get_receipt(self, receipt_id: str) -> LaundryFeatureReceipt:
        with self.store.readonly() as conn:
            row = conn.execute(
                "SELECT * FROM laundry_feat_receipts WHERE receipt_id = ?",
                (receipt_id,),
            ).fetchone()
            if row is None:
                raise LaundryFeatureError(
                    "RECEIPT_NOT_FOUND",
                    f"Feature receipt '{receipt_id}' does not exist.",
                    status_code=404,
                )
            return _row_to_receipt(row)

    def list_receipts(self, limit: int = 20) -> list[LaundryFeatureReceipt]:
        with self.store.readonly() as conn:
            rows = conn.execute(
                "SELECT * FROM laundry_feat_receipts ORDER BY created_at DESC, receipt_id DESC LIMIT ?",
                (max(1, limit),),
            ).fetchall()
            return [_row_to_receipt(r) for r in rows]
