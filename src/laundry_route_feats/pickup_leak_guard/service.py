"""Public service facade for pickup signoff anti-leakage watermark guard."""

from __future__ import annotations

from typing import Any, Sequence

from laundry_route_feats.core import DEFAULT_POLICY
from laundry_route_feats.pickup_leak_guard.contracts import (
    HistoricalPickupOrder,
    OOFEncodedSample,
    ServingTargetPrior,
    WatermarkAuditSummary,
)
from laundry_route_feats.pickup_leak_guard.watermark_shield import (
    compute_oof_target_encoding,
    filter_causal_orders,
    query_causal_serving_prior,
)


class PickupLeakGuardService:
    """Enforces causal watermark isolation [obs_ts - lookback_sec, obs_ts) and OOF encoding."""

    def __init__(self, policy: dict[str, Any] | None = None) -> None:
        self.policy = policy or DEFAULT_POLICY
        self.default_lookback_sec = int(self.policy.get("lookback_sec", 86400))
        self.oof_folds = int(self.policy.get("oof_folds", 5))
        self.prior_weight = float(self.policy.get("oof_smoothing_prior", 12.0))

    def filter_causal_window(
        self,
        orders: Sequence[HistoricalPickupOrder],
        obs_ts: int,
        *,
        lookback_sec: int | None = None,
    ) -> tuple[list[HistoricalPickupOrder], WatermarkAuditSummary]:
        """Return strictly causal orders inside [obs_ts - lookback_sec, obs_ts) and audit summary."""
        lb = self.default_lookback_sec if lookback_sec is None else lookback_sec
        return filter_causal_orders(orders, obs_ts, lb)

    def audit_and_encode_oof(
        self,
        orders: Sequence[HistoricalPickupOrder],
        obs_ts: int,
        *,
        lookback_sec: int | None = None,
    ) -> tuple[list[OOFEncodedSample], WatermarkAuditSummary]:
        """Filter future-leakage records first, then encode causal samples strictly out-of-fold."""
        causal_orders, audit = self.filter_causal_window(orders, obs_ts, lookback_sec=lookback_sec)
        oof_samples = compute_oof_target_encoding(
            causal_orders,
            n_folds=self.oof_folds,
            prior_weight=self.prior_weight,
        )
        return oof_samples, audit

    def query_serving_prior(
        self,
        orders: Sequence[HistoricalPickupOrder],
        obs_ts: int,
        *,
        zone_id: str,
        slot_bucket: str,
        garment_tier: str,
        lookback_sec: int | None = None,
    ) -> tuple[ServingTargetPrior, WatermarkAuditSummary]:
        """Filter causal orders and return hierarchical smoothed serving prior for a dispatch request."""
        causal_orders, audit = self.filter_causal_window(orders, obs_ts, lookback_sec=lookback_sec)
        prior = query_causal_serving_prior(
            causal_orders,
            zone_id=zone_id,
            slot_bucket=slot_bucket,
            garment_tier=garment_tier,
            prior_weight=self.prior_weight,
        )
        return prior, audit
