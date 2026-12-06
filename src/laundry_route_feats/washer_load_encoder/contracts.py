"""Contracts for wash-plant dry-cleaning/pressing load encoding and courier slot capacity."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class CourierSlotSnapshot:
    """Single courier pickup time-slot snapshot."""

    slot_id: str
    remaining: float
    capacity: float
    eta_min: float

    @property
    def utilization_ratio(self) -> float:
        if self.capacity <= 0.0:
            return 1.0
        return max(0.0, 1.0 - (self.remaining / self.capacity))

    def to_dict(self) -> dict[str, Any]:
        return {
            "slot_id": self.slot_id,
            "remaining": self.remaining,
            "capacity": self.capacity,
            "eta_min": self.eta_min,
            "utilization_ratio": self.utilization_ratio,
        }


@dataclass(frozen=True)
class PlantTelemetryRecord:
    """Real-time wash-plant load and courier slot telemetry payload."""

    plant_id: str
    zone_id: str
    telemetry_ts: int
    dry_clean_load: float
    dry_clean_capacity: float
    pressing_load: float
    pressing_capacity: float
    courier_slots: tuple[CourierSlotSnapshot, ...]
    recent_load_series: tuple[float, ...]
    raw_logit: float = 0.0
    status: str = "normal"

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "PlantTelemetryRecord":
        slots = tuple(
            CourierSlotSnapshot(
                slot_id=str(item["slot_id"]),
                remaining=float(item["remaining"]),
                capacity=float(item["capacity"]),
                eta_min=float(item["eta_min"]),
            )
            for item in raw.get("courier_slots", [])
        )
        series = tuple(float(x) for x in raw.get("recent_load_series", []))
        return cls(
            plant_id=str(raw["plant_id"]),
            zone_id=str(raw["zone_id"]),
            telemetry_ts=int(raw["telemetry_ts"]),
            dry_clean_load=float(raw["dry_clean_load"]),
            dry_clean_capacity=float(raw["dry_clean_capacity"]),
            pressing_load=float(raw["pressing_load"]),
            pressing_capacity=float(raw["pressing_capacity"]),
            courier_slots=slots,
            recent_load_series=series,
            raw_logit=float(raw.get("raw_logit", 0.0)),
            status=str(raw.get("status", "normal")),
        )


@dataclass(frozen=True)
class WelfordStats:
    """Single-pass numerically stable mean/variance summary."""

    count: int
    mean: float
    variance: float
    std: float
    is_constant: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class EncodedPlantLoad:
    """Encoded wash-plant capacity features keyed by operator generation."""

    plant_id: str
    zone_id: str
    telemetry_ts: int
    generation_id: str
    config_hash: str
    upstream_digest: str
    dry_clean_ratio: float
    pressing_ratio: float
    weighted_plant_load: float
    slot_capacity_ratio: float
    slot_mean_eta_min: float
    slot_vector: tuple[float, ...]
    welford_stats: WelfordStats
    load_z_score: float
    cache_hit: bool = False
    diagnostics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["slot_vector"] = list(self.slot_vector)
        return data
