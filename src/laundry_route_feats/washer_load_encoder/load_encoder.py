"""Welford single-pass reduction and generation-keyed plant load encoder."""

from __future__ import annotations

import json
import math
from decimal import Decimal, getcontext
from typing import Sequence

from laundry_route_feats.core import LaundryFeatureError, LaundrySQLiteStore, stable_config_hash
from laundry_route_feats.plant_schema_catalog.contracts import OperatorGenerationSpec
from laundry_route_feats.washer_load_encoder.contracts import (
    EncodedPlantLoad,
    PlantTelemetryRecord,
    WelfordStats,
)

MODULE_NAME = "washer_load_encoder"


def welford_reduce(values: Sequence[float], eps: float = 1e-8) -> WelfordStats:
    """Compute numerically stable mean, variance, and std via Welford single-pass reduction."""
    if not values:
        return WelfordStats(count=0, mean=0.0, variance=0.0, std=math.sqrt(eps), is_constant=True)

    n = 0
    mean = 0.0
    m2 = 0.0
    for raw in values:
        val = float(raw)
        if not math.isfinite(val):
            raise LaundryFeatureError(
                "NON_FINITE_TELEMETRY",
                f"Telemetry load series contains non-finite value: {val}",
                status_code=422,
            )
        n += 1
        delta = val - mean
        mean += delta / n
        delta2 = val - mean
        m2 += delta * delta2

    variance = max(0.0, m2 / n) if n > 0 else 0.0
    std = math.sqrt(variance + eps)
    is_constant = variance <= (1e-12 * max(1.0, abs(mean)))
    return WelfordStats(
        count=n,
        mean=mean,
        variance=variance,
        std=std,
        is_constant=is_constant,
    )


def decimal_oracle_welford(values: Sequence[float], eps: float = 1e-8) -> WelfordStats:
    """High-precision Decimal reference baseline for verifying Welford variance accuracy."""
    if not values:
        return WelfordStats(count=0, mean=0.0, variance=0.0, std=math.sqrt(eps), is_constant=True)
    ctx = getcontext().copy()
    ctx.prec = 50
    dec_vals = [Decimal(str(v)) for v in values]
    n = Decimal(len(dec_vals))
    mean = sum(dec_vals) / n
    var = sum((x - mean) * (x - mean) for x in dec_vals) / n
    if var < Decimal(0):
        var = Decimal(0)
    std = (var + Decimal(str(eps))).sqrt()
    return WelfordStats(
        count=len(dec_vals),
        mean=float(mean),
        variance=float(var),
        std=float(std),
        is_constant=float(var) <= 1e-12 * max(1.0, abs(float(mean))),
    )


def naive_sum_squares_variance(values: Sequence[float]) -> float:
    """Naive E[x^2] - E[x]^2 formula (retained only for counter-example verification tests)."""
    n = len(values)
    if n == 0:
        return 0.0
    mean = sum(values) / n
    mean_sq = sum(x * x for x in values) / n
    return mean_sq - mean * mean


def build_cache_key(generation: OperatorGenerationSpec, plant_id: str, telemetry_ts: int) -> str:
    """Composite cache key bound to operator generation, config hash, and upstream digest."""
    return stable_config_hash(
        {
            "generation_id": generation.generation_id,
            "config_hash": generation.config_hash,
            "upstream_digest": generation.upstream_digest,
            "plant_id": plant_id,
            "telemetry_ts": telemetry_ts,
        }
    )


def encode_plant_record(
    record: PlantTelemetryRecord,
    generation: OperatorGenerationSpec,
    *,
    welford_eps: float = 1e-8,
) -> EncodedPlantLoad:
    """Encode wash-plant capacity ratios, courier slot features, and Welford-normalized z-score."""
    dry_cap = max(record.dry_clean_capacity, 1e-6)
    press_cap = max(record.pressing_capacity, 1e-6)
    dry_ratio = record.dry_clean_load / dry_cap
    press_ratio = record.pressing_load / press_cap

    dry_w = float(generation.params.get("dry_clean_weight", 0.58))
    press_w = float(generation.params.get("pressing_weight", 0.42))
    weight_norm = max(dry_w + press_w, 1e-6)
    weighted_load = (dry_w * dry_ratio + press_w * press_ratio) / weight_norm

    if record.courier_slots:
        total_rem = sum(max(0.0, s.remaining) for s in record.courier_slots)
        total_cap = sum(max(1e-6, s.capacity) for s in record.courier_slots)
        slot_cap_ratio = total_rem / total_cap
        slot_mean_eta = sum(s.eta_min for s in record.courier_slots) / len(record.courier_slots)
        slot_vec = tuple(s.utilization_ratio for s in record.courier_slots)
    else:
        slot_cap_ratio = 0.0
        slot_mean_eta = 60.0
        slot_vec = ()

    series = record.recent_load_series if record.recent_load_series else (weighted_load,)
    wstats = welford_reduce(series, eps=welford_eps)

    if wstats.is_constant:
        load_z = 0.0
    else:
        # Compare latest point against Welford baseline; guards high-offset constant shifts.
        latest_val = series[-1]
        load_z = (latest_val - wstats.mean) / wstats.std

    return EncodedPlantLoad(
        plant_id=record.plant_id,
        zone_id=record.zone_id,
        telemetry_ts=record.telemetry_ts,
        generation_id=generation.generation_id,
        config_hash=generation.config_hash,
        upstream_digest=generation.upstream_digest,
        dry_clean_ratio=dry_ratio,
        pressing_ratio=press_ratio,
        weighted_plant_load=weighted_load,
        slot_capacity_ratio=slot_cap_ratio,
        slot_mean_eta_min=slot_mean_eta,
        slot_vector=slot_vec,
        welford_stats=wstats,
        load_z_score=load_z,
        cache_hit=False,
        diagnostics={
            "slot_count": len(record.courier_slots),
            "series_count": len(series),
            "status": record.status,
        },
    )


class LoadFeatureCache:
    """SQLite-backed generation-aware cache for encoded plant features."""

    def __init__(self, store: LaundrySQLiteStore) -> None:
        self.store = store

    def get(self, cache_key: str, generation: OperatorGenerationSpec) -> EncodedPlantLoad | None:
        with self.store.readonly() as conn:
            row = conn.execute(
                """
                SELECT payload_json, generation_id, config_hash, upstream_digest
                FROM module_feature_cache
                WHERE module_name = ? AND cache_key = ? AND valid = 1
                """,
                (MODULE_NAME, cache_key),
            ).fetchone()
            if row is None:
                return None
            if (
                str(row["generation_id"]) != generation.generation_id
                or str(row["config_hash"]) != generation.config_hash
                or str(row["upstream_digest"]) != generation.upstream_digest
            ):
                return None
            payload = json.loads(str(row["payload_json"]))
            wstats = WelfordStats(**payload["welford_stats"])
            return EncodedPlantLoad(
                plant_id=payload["plant_id"],
                zone_id=payload["zone_id"],
                telemetry_ts=int(payload["telemetry_ts"]),
                generation_id=payload["generation_id"],
                config_hash=payload["config_hash"],
                upstream_digest=payload["upstream_digest"],
                dry_clean_ratio=float(payload["dry_clean_ratio"]),
                pressing_ratio=float(payload["pressing_ratio"]),
                weighted_plant_load=float(payload["weighted_plant_load"]),
                slot_capacity_ratio=float(payload["slot_capacity_ratio"]),
                slot_mean_eta_min=float(payload["slot_mean_eta_min"]),
                slot_vector=tuple(float(x) for x in payload["slot_vector"]),
                welford_stats=wstats,
                load_z_score=float(payload["load_z_score"]),
                cache_hit=True,
                diagnostics=dict(payload.get("diagnostics", {})),
            )

    def put(self, cache_key: str, encoded: EncodedPlantLoad, created_at: int) -> None:
        with self.store.transaction() as conn:
            conn.execute(
                """
                INSERT INTO module_feature_cache (
                    module_name, cache_key, generation_id, config_hash, upstream_digest,
                    payload_json, valid, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT(module_name, cache_key) DO UPDATE SET
                    generation_id = excluded.generation_id,
                    config_hash = excluded.config_hash,
                    upstream_digest = excluded.upstream_digest,
                    payload_json = excluded.payload_json,
                    valid = 1,
                    created_at = excluded.created_at
                """,
                (
                    MODULE_NAME,
                    cache_key,
                    encoded.generation_id,
                    encoded.config_hash,
                    encoded.upstream_digest,
                    json.dumps(encoded.to_dict(), sort_keys=True),
                    created_at,
                ),
            )
