"""Unit tests for washer_load_encoder."""

from __future__ import annotations

import math
import tempfile
import unittest
from pathlib import Path

from laundry_route_feats.core import LaundryFeatureError, LaundrySQLiteStore
from laundry_route_feats.plant_schema_catalog import OperatorGenerationSpec
from laundry_route_feats.washer_load_encoder import (
    CourierSlotSnapshot,
    PlantTelemetryRecord,
    WasherLoadEncoderService,
)
from laundry_route_feats.washer_load_encoder.load_encoder import naive_sum_squares_variance


def _make_gen(gen_id: str = "gen_v1", cfg_hash: str = "hash_v1", weight_dry: float = 0.58) -> OperatorGenerationSpec:
    return OperatorGenerationSpec(
        generation_id=gen_id,
        version=1,
        effective_from=1700000000,
        effective_to=1800000000,
        config_hash=cfg_hash,
        upstream_digest="up_v1",
        params={"dry_clean_weight": weight_dry, "pressing_weight": 1.0 - weight_dry, "feature_bins": 10},
    )


class TestWasherLoadEncoder(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.store = LaundrySQLiteStore(Path(self.tmpdir.name) / "encoder.sqlite3")
        self.service = WasherLoadEncoderService(self.store)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_welford_high_offset_stability_vs_decimal_oracle(self) -> None:
        """1e7 + 1e-4 series matches 50-digit Decimal oracle while naive E[x^2]-E[x]^2 cancels."""
        series = [10000000.0001, 10000000.0002, 10000000.0001, 10000000.0003, 10000000.0002, 10000000.0001]
        welford = self.service.compute_welford(series)
        oracle = self.service.compute_decimal_oracle(series)
        naive_var = naive_sum_squares_variance(series)

        self.assertGreaterEqual(welford.variance, 0.0)
        self.assertAlmostEqual(welford.variance, oracle.variance, places=12)
        self.assertAlmostEqual(welford.std, oracle.std, places=10)
        # Counter-example: naive sum-of-squares loses precision or yields negative variance at 1e7 offset.
        self.assertGreater(abs(naive_var - oracle.variance), 1e-4)

    def test_welford_constant_series_no_zero_division(self) -> None:
        """constant load telemetry yields variance=0, finite std>0, and zero z-score."""
        gen = _make_gen()
        rec = PlantTelemetryRecord(
            plant_id="PLANT_CONST",
            zone_id="CBD_WUJIAOCHANG",
            telemetry_ts=1733399955,
            dry_clean_load=90.0,
            dry_clean_capacity=150.0,
            pressing_load=60.0,
            pressing_capacity=100.0,
            courier_slots=(CourierSlotSnapshot("S09", 10, 15, 24.0),),
            recent_load_series=(0.6, 0.6, 0.6, 0.6),
        )
        encoded = self.service.encode_plant(rec, gen)
        self.assertTrue(encoded.welford_stats.is_constant)
        self.assertTrue(math.isfinite(encoded.welford_stats.std))
        self.assertEqual(encoded.load_z_score, 0.0)

    def test_non_finite_telemetry_rejected(self) -> None:
        with self.assertRaises(LaundryFeatureError) as ctx:
            self.service.compute_welford([0.5, float("nan"), 0.7])
        self.assertEqual(ctx.exception.code, "NON_FINITE_TELEMETRY")

    def test_encode_plant_ratios_and_courier_slots(self) -> None:
        gen = _make_gen()
        rec = PlantTelemetryRecord(
            plant_id="PLANT_A",
            zone_id="CBD_LUJIAZUI",
            telemetry_ts=1733399940,
            dry_clean_load=150.0,
            dry_clean_capacity=200.0,
            pressing_load=80.0,
            pressing_capacity=160.0,
            courier_slots=(
                CourierSlotSnapshot("S09", 15, 20, 20.0),
                CourierSlotSnapshot("S10", 5, 20, 30.0),
            ),
            recent_load_series=(0.60, 0.65, 0.70, 0.75),
        )
        encoded = self.service.encode_plant(rec, gen, use_cache=False)
        self.assertAlmostEqual(encoded.dry_clean_ratio, 0.75, places=6)
        self.assertAlmostEqual(encoded.pressing_ratio, 0.50, places=6)
        self.assertAlmostEqual(encoded.slot_capacity_ratio, 0.50, places=6)
        self.assertEqual(encoded.slot_vector, (0.25, 0.75))

    def test_generation_cache_isolation_and_invalidation(self) -> None:
        """advancing operator generation invalidates cached plant load features."""
        gen1 = _make_gen("gen_v1", "hash_v1", 0.58)
        gen2 = _make_gen("gen_v2", "hash_v2", 0.70)
        rec = PlantTelemetryRecord(
            plant_id="PLANT_CACHE",
            zone_id="CBD_LUJIAZUI",
            telemetry_ts=1733399940,
            dry_clean_load=160.0,
            dry_clean_capacity=200.0,
            pressing_load=80.0,
            pressing_capacity=160.0,
            courier_slots=(CourierSlotSnapshot("S09", 10, 20, 20.0),),
            recent_load_series=(0.65, 0.70),
        )
        first = self.service.encode_plant(rec, gen1, use_cache=True)
        self.assertFalse(first.cache_hit)
        second = self.service.encode_plant(rec, gen1, use_cache=True)
        self.assertTrue(second.cache_hit)
        self.assertEqual(self.service.count_valid_cache(), 1)

        invalidated = self.service.invalidate_stale_cache(gen2)
        self.assertEqual(invalidated, 1)
        self.assertEqual(self.service.count_valid_cache(), 0)

        recomputed = self.service.encode_plant(rec, gen2, use_cache=True)
        self.assertFalse(recomputed.cache_hit)
        self.assertNotAlmostEqual(recomputed.weighted_plant_load, first.weighted_plant_load, places=4)

    def test_empty_slots_safe_fallback_encoding(self) -> None:
        gen = _make_gen()
        rec = PlantTelemetryRecord(
            plant_id="PLANT_NO_SLOTS",
            zone_id="CBD_LUJIAZUI",
            telemetry_ts=1733399940,
            dry_clean_load=100.0,
            dry_clean_capacity=200.0,
            pressing_load=50.0,
            pressing_capacity=100.0,
            courier_slots=(),
            recent_load_series=(),
        )
        encoded = self.service.encode_plant(rec, gen, use_cache=False)
        self.assertEqual(encoded.slot_vector, ())
        self.assertEqual(encoded.slot_capacity_ratio, 0.0)


if __name__ == "__main__":
    unittest.main()
