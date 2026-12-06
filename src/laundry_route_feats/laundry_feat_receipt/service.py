"""Public service facade for laundry feature receipts and generation propagation audits."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Sequence

from laundry_route_feats.core import LaundrySQLiteStore, stable_config_hash
from laundry_route_feats.laundry_feat_receipt.contracts import (
    CacheInvalidationRecord,
    LaundryFeatureReceipt,
)
from laundry_route_feats.laundry_feat_receipt.receipt_store import ReceiptStoreRepository
from laundry_route_feats.plant_schema_catalog.contracts import OperatorGenerationSpec


class LaundryFeatReceiptService:
    """Records cross-module cache invalidations, anti-leakage audits, and parity manifests."""

    def __init__(self, store: LaundrySQLiteStore, state_dir: str | Path | None = None) -> None:
        self.store = store
        self.repo = ReceiptStoreRepository(store, state_dir=state_dir)

    def record_receipt(
        self,
        *,
        generation: OperatorGenerationSpec,
        obs_ts: int,
        batch_size: int,
        invalidation_records: Sequence[CacheInvalidationRecord],
        leak_rejected_count: int,
        fallback_count: int,
        batch_parity_max_diff: float,
        psi_status: str,
        created_at: int | None = None,
        receipt_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> LaundryFeatureReceipt:
        """Create and persist a deterministic receipt for a feature compilation or generation advance."""
        ts = obs_ts if created_at is None else created_at
        rid = receipt_id or f"rcpt_{generation.generation_id}_{stable_config_hash({'obs_ts': obs_ts, 'batch_size': batch_size, 'ver': generation.version, 'ts': ts})}"
        return self.repo.save_receipt(
            receipt_id=rid,
            generation_id=generation.generation_id,
            version=generation.version,
            obs_ts=obs_ts,
            batch_size=batch_size,
            invalidation_records=tuple(invalidation_records),
            leak_rejected_count=leak_rejected_count,
            fallback_count=fallback_count,
            batch_parity_max_diff=batch_parity_max_diff,
            psi_status=psi_status,
            created_at=ts,
            details=details,
        )

    def get_receipt(self, receipt_id: str) -> LaundryFeatureReceipt:
        """Fetch an existing feature audit receipt by receipt_id."""
        return self.repo.get_receipt(receipt_id)

    def list_receipts(self, limit: int = 20) -> list[LaundryFeatureReceipt]:
        """List recent feature audit receipts."""
        return self.repo.list_receipts(limit=limit)
