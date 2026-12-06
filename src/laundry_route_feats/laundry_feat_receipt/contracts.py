"""Contracts for generation propagation receipts and dispatch audit manifests."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class CacheInvalidationRecord:
    """Number of stale cache entries invalidated in a downstream subpackage."""

    module_name: str
    invalidated_count: int
    remaining_valid_count: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class LaundryFeatureReceipt:
    """Auditable receipt capturing generation propagation, leakage guard, and batch parity."""

    receipt_id: str
    generation_id: str
    version: int
    obs_ts: int
    batch_size: int
    invalidation_records: tuple[CacheInvalidationRecord, ...]
    leak_rejected_count: int
    fallback_count: int
    batch_parity_max_diff: float
    psi_status: str
    manifest_path: str
    created_at: int
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "generation_id": self.generation_id,
            "version": self.version,
            "obs_ts": self.obs_ts,
            "batch_size": self.batch_size,
            "invalidation_records": [r.to_dict() for r in self.invalidation_records],
            "leak_rejected_count": self.leak_rejected_count,
            "fallback_count": self.fallback_count,
            "batch_parity_max_diff": self.batch_parity_max_diff,
            "psi_status": self.psi_status,
            "manifest_path": self.manifest_path,
            "created_at": self.created_at,
            "details": self.details,
        }
