"""Contracts for timeout/OOD detection, probability calibration, and zone historical fallback."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class ZoneHistoricalProfile:
    """Commercial-district historical load, turnaround, and distance baseline."""

    zone_id: str
    mean_dry_clean_ratio: float
    std_dry_clean_ratio: float
    mean_pressing_ratio: float
    std_pressing_ratio: float
    hist_on_time_rate: float
    hist_turnaround_hours: float
    hist_slot_capacity_ratio: float
    expected_distance_km: float
    std_distance_km: float

    @classmethod
    def from_dict(cls, zone_id: str, raw: dict[str, Any]) -> "ZoneHistoricalProfile":
        return cls(
            zone_id=zone_id,
            mean_dry_clean_ratio=float(raw["mean_dry_clean_ratio"]),
            std_dry_clean_ratio=max(1e-3, float(raw["std_dry_clean_ratio"])),
            mean_pressing_ratio=float(raw["mean_pressing_ratio"]),
            std_pressing_ratio=max(1e-3, float(raw["std_pressing_ratio"])),
            hist_on_time_rate=float(raw["hist_on_time_rate"]),
            hist_turnaround_hours=float(raw["hist_turnaround_hours"]),
            hist_slot_capacity_ratio=float(raw["hist_slot_capacity_ratio"]),
            expected_distance_km=float(raw["expected_distance_km"]),
            std_distance_km=max(1e-3, float(raw["std_distance_km"])),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CalibrationSummary:
    """Temperature scaling Expected Calibration Error (ECE) comparison."""

    temperature: float
    uncalibrated_ece: float
    calibrated_ece: float
    ece_improved: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class FallbackDecision:
    """Resolved feature values and OOD/timeout fallback diagnostics for a pickup request."""

    request_id: str
    zone_id: str
    fallback_triggered: bool
    reason_code: str
    telemetry_age_sec: int
    ood_distance: float
    raw_confidence: float
    calibrated_confidence: float
    resolved_dry_clean_ratio: float
    resolved_pressing_ratio: float
    resolved_slot_capacity_ratio: float
    resolved_on_time_prior: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
