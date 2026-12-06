"""Contracts for anti-leakage watermark filtering and OOF target encoding."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class HistoricalPickupOrder:
    """Historical pickup order with creation and delivery signoff timestamps."""

    order_id: str
    zone_id: str
    slot_bucket: str
    garment_tier: str
    order_ts: int
    signoff_ts: int | None
    on_time: int
    turnaround_hours: float

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "HistoricalPickupOrder":
        signoff = raw.get("signoff_ts")
        return cls(
            order_id=str(raw["order_id"]),
            zone_id=str(raw["zone_id"]),
            slot_bucket=str(raw["slot_bucket"]),
            garment_tier=str(raw["garment_tier"]),
            order_ts=int(raw["order_ts"]),
            signoff_ts=int(signoff) if signoff is not None else None,
            on_time=int(raw["on_time"]),
            turnaround_hours=float(raw["turnaround_hours"]),
        )


@dataclass(frozen=True)
class WatermarkAuditSummary:
    """Audit counts for strict [obs_ts - lookback_sec, obs_ts) watermark filtering."""

    obs_ts: int
    lookback_sec: int
    total_input_orders: int
    accepted_count: int
    rejected_future_signoff: int
    rejected_future_order: int
    rejected_outside_lookback: int
    rejected_missing_signoff: int
    rejected_order_ids: tuple[str, ...] = field(default_factory=tuple)

    @property
    def total_rejected(self) -> int:
        return (
            self.rejected_future_signoff
            + self.rejected_future_order
            + self.rejected_outside_lookback
            + self.rejected_missing_signoff
        )

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["rejected_order_ids"] = list(self.rejected_order_ids)
        data["total_rejected"] = self.total_rejected
        return data


@dataclass(frozen=True)
class OOFEncodedSample:
    """Out-of-fold Bayesian smoothed target encoding for a causal historical order."""

    order_id: str
    fold_id: int
    zone_id: str
    slot_bucket: str
    garment_tier: str
    oof_on_time_rate: float
    oof_turnaround_hours: float
    support_count: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ServingTargetPrior:
    """Strictly causal historical prior for an online pickup dispatch candidate."""

    zone_id: str
    slot_bucket: str
    garment_tier: str
    prior_on_time_rate: float
    prior_turnaround_hours: float
    causal_support_count: int
    hierarchy_level: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
