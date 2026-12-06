"""Temperature-scaled confidence calibration, OOD distance gating, and district profile fallback."""

from __future__ import annotations

import math
from typing import Sequence

from laundry_route_feats.zone_history_fallback.contracts import (
    CalibrationSummary,
    FallbackDecision,
    ZoneHistoricalProfile,
)


def safe_sigmoid(logit: float) -> float:
    """Overflow-safe logistic sigmoid."""
    if logit >= 60.0:
        return 1.0
    if logit <= -60.0:
        return 0.0
    if logit >= 0.0:
        z = math.exp(-logit)
        return 1.0 / (1.0 + z)
    z = math.exp(logit)
    return z / (1.0 + z)


def calibrate_logit(raw_logit: float, temperature: float = 1.38) -> float:
    """Apply positive temperature scaling to calibrate probability confidence."""
    temp = max(1e-3, float(temperature))
    return safe_sigmoid(float(raw_logit) / temp)


def compute_ece(
    logits: Sequence[float],
    labels: Sequence[int],
    *,
    temperature: float = 1.0,
    n_bins: int = 5,
) -> float:
    """Compute Expected Calibration Error (ECE) over probability bins."""
    n = len(logits)
    if n == 0 or len(labels) != n:
        return 0.0
    bins: list[list[tuple[float, int]]] = [[] for _ in range(max(1, n_bins))]
    for logit, label in zip(logits, labels):
        prob = calibrate_logit(logit, temperature=temperature)
        idx = min(len(bins) - 1, max(0, int(prob * len(bins))))
        bins[idx].append((prob, int(label)))

    ece = 0.0
    for bucket in bins:
        if not bucket:
            continue
        avg_conf = sum(p for p, _ in bucket) / len(bucket)
        avg_acc = sum(y for _, y in bucket) / len(bucket)
        ece += (len(bucket) / n) * abs(avg_acc - avg_conf)
    return ece


def compare_temperature_calibration(
    logits: Sequence[float],
    labels: Sequence[int],
    *,
    temperature: float = 1.38,
    n_bins: int = 5,
) -> CalibrationSummary:
    """Compare uncalibrated (T=1.0) vs temperature-scaled ECE."""
    uncal = compute_ece(logits, labels, temperature=1.0, n_bins=n_bins)
    cal = compute_ece(logits, labels, temperature=temperature, n_bins=n_bins)
    return CalibrationSummary(
        temperature=temperature,
        uncalibrated_ece=uncal,
        calibrated_ece=cal,
        ece_improved=(cal <= uncal),
    )


def compute_ood_distance(
    *,
    dry_clean_ratio: float,
    pressing_ratio: float,
    distance_km: float,
    profile: ZoneHistoricalProfile,
) -> float:
    """Compute standardized RMS Mahalanobis distance against commercial-district baseline."""
    z_dry = (dry_clean_ratio - profile.mean_dry_clean_ratio) / profile.std_dry_clean_ratio
    z_press = (pressing_ratio - profile.mean_pressing_ratio) / profile.std_pressing_ratio
    z_dist = (distance_km - profile.expected_distance_km) / profile.std_distance_km
    return math.sqrt((z_dry * z_dry + z_press * z_press + z_dist * z_dist) / 3.0)


def resolve_with_zone_fallback(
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
    profile: ZoneHistoricalProfile,
    timeout_sec: int = 300,
    ood_threshold: float = 3.25,
    temperature: float = 1.38,
) -> FallbackDecision:
    """Gate telemetry timeout, missing slots, or OOD distance and fall back to district history."""
    raw_conf = safe_sigmoid(raw_logit)
    cal_conf = calibrate_logit(raw_logit, temperature=temperature)

    if telemetry_ts is None or dry_clean_ratio is None or pressing_ratio is None or slot_capacity_ratio is None:
        return FallbackDecision(
            request_id=request_id,
            zone_id=zone_id,
            fallback_triggered=True,
            reason_code="MISSING_TELEMETRY_FALLBACK",
            telemetry_age_sec=-1,
            ood_distance=0.0,
            raw_confidence=raw_conf,
            calibrated_confidence=min(cal_conf, 0.50),
            resolved_dry_clean_ratio=profile.mean_dry_clean_ratio,
            resolved_pressing_ratio=profile.mean_pressing_ratio,
            resolved_slot_capacity_ratio=profile.hist_slot_capacity_ratio,
            resolved_on_time_prior=profile.hist_on_time_rate,
        )

    age_sec = max(0, obs_ts - telemetry_ts)
    ood_dist = compute_ood_distance(
        dry_clean_ratio=dry_clean_ratio,
        pressing_ratio=pressing_ratio,
        distance_km=distance_km,
        profile=profile,
    )

    if age_sec > timeout_sec:
        return FallbackDecision(
            request_id=request_id,
            zone_id=zone_id,
            fallback_triggered=True,
            reason_code="TELEMETRY_TIMEOUT_FALLBACK",
            telemetry_age_sec=age_sec,
            ood_distance=ood_dist,
            raw_confidence=raw_conf,
            calibrated_confidence=min(cal_conf, 0.55),
            resolved_dry_clean_ratio=profile.mean_dry_clean_ratio,
            resolved_pressing_ratio=profile.mean_pressing_ratio,
            resolved_slot_capacity_ratio=profile.hist_slot_capacity_ratio,
            resolved_on_time_prior=0.5 * causal_on_time_prior + 0.5 * profile.hist_on_time_rate,
        )

    if slot_count <= 0:
        return FallbackDecision(
            request_id=request_id,
            zone_id=zone_id,
            fallback_triggered=True,
            reason_code="EMPTY_SLOT_FALLBACK",
            telemetry_age_sec=age_sec,
            ood_distance=ood_dist,
            raw_confidence=raw_conf,
            calibrated_confidence=min(cal_conf, 0.55),
            resolved_dry_clean_ratio=dry_clean_ratio,
            resolved_pressing_ratio=pressing_ratio,
            resolved_slot_capacity_ratio=profile.hist_slot_capacity_ratio,
            resolved_on_time_prior=0.5 * causal_on_time_prior + 0.5 * profile.hist_on_time_rate,
        )

    if ood_dist > ood_threshold:
        damped_conf = cal_conf / (1.0 + max(0.0, ood_dist - ood_threshold))
        return FallbackDecision(
            request_id=request_id,
            zone_id=zone_id,
            fallback_triggered=True,
            reason_code="OOD_FALLBACK_DISTRICT_PROFILE",
            telemetry_age_sec=age_sec,
            ood_distance=ood_dist,
            raw_confidence=raw_conf,
            calibrated_confidence=damped_conf,
            resolved_dry_clean_ratio=profile.mean_dry_clean_ratio,
            resolved_pressing_ratio=profile.mean_pressing_ratio,
            resolved_slot_capacity_ratio=profile.hist_slot_capacity_ratio,
            resolved_on_time_prior=profile.hist_on_time_rate,
        )

    return FallbackDecision(
        request_id=request_id,
        zone_id=zone_id,
        fallback_triggered=False,
        reason_code="LIVE_TELEMETRY_OK",
        telemetry_age_sec=age_sec,
        ood_distance=ood_dist,
        raw_confidence=raw_conf,
        calibrated_confidence=cal_conf,
        resolved_dry_clean_ratio=dry_clean_ratio,
        resolved_pressing_ratio=pressing_ratio,
        resolved_slot_capacity_ratio=slot_capacity_ratio,
        resolved_on_time_prior=causal_on_time_prior,
    )
