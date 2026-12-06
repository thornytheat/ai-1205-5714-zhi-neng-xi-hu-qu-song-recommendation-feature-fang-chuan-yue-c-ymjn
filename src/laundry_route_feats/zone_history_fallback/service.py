"""Public service facade for commercial-district historical fallback and OOD calibration."""

from __future__ import annotations

from typing import Any, Sequence

from laundry_route_feats.core import DEFAULT_POLICY
from laundry_route_feats.zone_history_fallback.contracts import (
    CalibrationSummary,
    FallbackDecision,
    ZoneHistoricalProfile,
)
from laundry_route_feats.zone_history_fallback.zone_fallback import (
    compare_temperature_calibration,
    resolve_with_zone_fallback,
)


class ZoneHistoryFallbackService:
    """Provides calibrated OOD/timeout gating and commercial-district fallback profiles."""

    def __init__(
        self,
        profiles: dict[str, ZoneHistoricalProfile] | None = None,
        policy: dict[str, Any] | None = None,
    ) -> None:
        self.policy = policy or DEFAULT_POLICY
        self.profiles = dict(profiles or {})
        self.timeout_sec = int(self.policy.get("telemetry_timeout_sec", 300))
        self.ood_threshold = float(self.policy.get("ood_mahalanobis_threshold", 3.25))
        self.temperature = float(self.policy.get("ece_temperature", 1.38))

    def get_profile(self, zone_id: str) -> ZoneHistoricalProfile:
        """Return commercial-district profile with fallback to CBD_DEFAULT."""
        if zone_id in self.profiles:
            return self.profiles[zone_id]
        if "CBD_DEFAULT" in self.profiles:
            return self.profiles["CBD_DEFAULT"]
        return ZoneHistoricalProfile(
            zone_id=zone_id,
            mean_dry_clean_ratio=0.70,
            std_dry_clean_ratio=0.15,
            mean_pressing_ratio=0.66,
            std_pressing_ratio=0.14,
            hist_on_time_rate=0.80,
            hist_turnaround_hours=7.5,
            hist_slot_capacity_ratio=0.55,
            expected_distance_km=5.0,
            std_distance_km=2.2,
        )

    def resolve_feature_fallback(
        self,
        *,
        request_id: str,
        zone_id: str,
        obs_ts: int,
        telemetry_ts: int | None,
        dry_clean_ratio: float | None,
        pressing_ratio: float | None,
        slot_capacity_ratio: float | None,
        slot_count: int,
        distance_km: float,
        raw_logit: float,
        causal_on_time_prior: float,
    ) -> FallbackDecision:
        """Evaluate staleness/OOD gating and return resolved feature values."""
        profile = self.get_profile(zone_id)
        return resolve_with_zone_fallback(
            request_id=request_id,
            zone_id=zone_id,
            obs_ts=obs_ts,
            telemetry_ts=telemetry_ts,
            dry_clean_ratio=dry_clean_ratio,
            pressing_ratio=pressing_ratio,
            slot_capacity_ratio=slot_capacity_ratio,
            slot_count=slot_count,
            distance_km=distance_km,
            raw_logit=raw_logit,
            causal_on_time_prior=causal_on_time_prior,
            profile=profile,
            timeout_sec=self.timeout_sec,
            ood_threshold=self.ood_threshold,
            temperature=self.temperature,
        )

    def verify_calibration_gain(
        self,
        logits: Sequence[float],
        labels: Sequence[int],
        *,
        n_bins: int = 5,
    ) -> CalibrationSummary:
        """Compute uncalibrated vs temperature-scaled ECE comparison."""
        return compare_temperature_calibration(
            logits,
            labels,
            temperature=self.temperature,
            n_bins=n_bins,
        )
