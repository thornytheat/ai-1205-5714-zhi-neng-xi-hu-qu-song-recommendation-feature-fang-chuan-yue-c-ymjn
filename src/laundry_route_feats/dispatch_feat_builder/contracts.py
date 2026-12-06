"""Contracts for batch-invariant dispatch feature compilation."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class DispatchFeatureInput:
    """Self-contained per-request input assembled for dispatch feature compilation."""

    request_id: str
    plant_id: str
    zone_id: str
    slot_bucket: str
    garment_tier: str
    obs_ts: int
    slot_vector: tuple[float, ...]
    dry_clean_ratio: float
    pressing_ratio: float
    slot_capacity_ratio: float
    on_time_prior: float
    calibrated_confidence: float
    load_z_score: float
    fallback_triggered: bool
    fallback_reason: str

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["slot_vector"] = list(self.slot_vector)
        return data


@dataclass(frozen=True)
class CompiledDispatchFeature:
    """Compiled fixed-dimension feature vector and slot-sequence pooling summary."""

    request_id: str
    plant_id: str
    zone_id: str
    generation_id: str
    config_hash: str
    valid_slot_count: int
    padded_slot_length: int
    masked_mean_slot_util: float
    masked_max_slot_util: float
    masked_recency_slot_util: float
    feature_vector: tuple[float, ...]
    dispatch_score: float
    fallback_triggered: bool
    fallback_reason: str
    cache_hit: bool = False

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["feature_vector"] = list(self.feature_vector)
        return data


@dataclass(frozen=True)
class CompiledDispatchBatch:
    """Batch compilation result bound to a single operator generation."""

    generation_id: str
    config_hash: str
    upstream_digest: str
    batch_size: int
    padded_slot_length: int
    items: tuple[CompiledDispatchFeature, ...]
    diagnostics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "generation_id": self.generation_id,
            "config_hash": self.config_hash,
            "upstream_digest": self.upstream_digest,
            "batch_size": self.batch_size,
            "padded_slot_length": self.padded_slot_length,
            "items": [item.to_dict() for item in self.items],
            "diagnostics": self.diagnostics,
        }


@dataclass(frozen=True)
class BatchParityReport:
    """Verification report comparing batch=1 vs padded batch=N compilation outputs."""

    batch_size: int
    padded_slot_length: int
    max_abs_diff: float
    tolerance: float
    invariant_passed: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
