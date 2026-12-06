"""Public service facade for wash-plant dry-cleaning/pressing load encoding."""

from __future__ import annotations

from typing import Any, Sequence

from laundry_route_feats.core import DEFAULT_POLICY, LaundrySQLiteStore
from laundry_route_feats.plant_schema_catalog.contracts import OperatorGenerationSpec
from laundry_route_feats.washer_load_encoder.contracts import (
    EncodedPlantLoad,
    PlantTelemetryRecord,
    WelfordStats,
)
from laundry_route_feats.washer_load_encoder.load_encoder import (
    MODULE_NAME,
    LoadFeatureCache,
    build_cache_key,
    decimal_oracle_welford,
    encode_plant_record,
    welford_reduce,
)


class WasherLoadEncoderService:
    """Encodes central wash-plant load ratios and manages generation-scoped feature cache."""

    def __init__(self, store: LaundrySQLiteStore, policy: dict[str, Any] | None = None) -> None:
        self.store = store
        self.policy = policy or DEFAULT_POLICY
        self.cache = LoadFeatureCache(store)
        self.welford_eps = float(self.policy.get("welford_eps", 1e-8))

    def encode_plant(
        self,
        record: PlantTelemetryRecord,
        generation: OperatorGenerationSpec,
        *,
        use_cache: bool = True,
    ) -> EncodedPlantLoad:
        """Encode one plant telemetry snapshot, respecting operator generation cache isolation."""
        cache_key = build_cache_key(generation, record.plant_id, record.telemetry_ts)
        if use_cache:
            cached = self.cache.get(cache_key, generation)
            if cached is not None:
                return cached

        encoded = encode_plant_record(record, generation, welford_eps=self.welford_eps)
        if use_cache:
            self.cache.put(cache_key, encoded, created_at=record.telemetry_ts)
        return encoded

    def encode_batch(
        self,
        records: Sequence[PlantTelemetryRecord],
        generation: OperatorGenerationSpec,
        *,
        use_cache: bool = True,
    ) -> dict[str, EncodedPlantLoad]:
        """Encode a list of plant telemetry records keyed by plant_id."""
        return {
            rec.plant_id: self.encode_plant(rec, generation, use_cache=use_cache)
            for rec in records
        }

    def invalidate_stale_cache(self, active_generation: OperatorGenerationSpec | None = None) -> int:
        """Invalidate cached plant load features not matching active_generation."""
        if active_generation is None:
            return self.store.invalidate_module_cache(MODULE_NAME)
        return self.store.invalidate_module_cache(
            MODULE_NAME,
            keep_generation_id=active_generation.generation_id,
            keep_config_hash=active_generation.config_hash,
        )

    def count_valid_cache(self) -> int:
        """Return count of currently valid cached plant load entries."""
        return self.store.count_valid_cache_entries(MODULE_NAME)

    def compute_welford(self, values: Sequence[float]) -> WelfordStats:
        """Public helper to compute stable Welford statistics."""
        return welford_reduce(values, eps=self.welford_eps)

    def compute_decimal_oracle(self, values: Sequence[float]) -> WelfordStats:
        """Public helper returning high-precision Decimal reference stats."""
        return decimal_oracle_welford(values, eps=self.welford_eps)
