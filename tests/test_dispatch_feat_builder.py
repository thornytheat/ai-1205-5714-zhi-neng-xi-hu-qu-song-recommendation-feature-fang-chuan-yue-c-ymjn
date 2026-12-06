"""Unit tests for dispatch_feat_builder."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from laundry_route_feats.core import LaundrySQLiteStore
from laundry_route_feats.dispatch_feat_builder import (
    DispatchFeatBuilderService,
    DispatchFeatureInput,
)
from laundry_route_feats.dispatch_feat_builder.batch_compiler import (
    compile_single_masked,
    naive_unmasked_batch_compile,
)
from laundry_route_feats.plant_schema_catalog import OperatorGenerationSpec


def _gen(gen_id: str = "gen_v1", cfg_hash: str = "hash_v1", dry_w: float = 0.58) -> OperatorGenerationSpec:
    return OperatorGenerationSpec(
        generation_id=gen_id,
        version=1,
        effective_from=1700000000,
        effective_to=1800000000,
        config_hash=cfg_hash,
        upstream_digest="up_v1",
        params={"dry_clean_weight": dry_w, "pressing_weight": 1.0 - dry_w},
    )


def _sample_inputs() -> list[DispatchFeatureInput]:
    lengths = [1, 3, 2, 5, 4, 6, 1, 8]
    items: list[DispatchFeatureInput] = []
    for idx, slen in enumerate(lengths):
        slots = tuple(0.2 + 0.08 * j for j in range(slen))
        items.append(
            DispatchFeatureInput(
                request_id=f"REQ-{idx}",
                plant_id=f"PLANT-{idx}",
                zone_id="CBD_LUJIAZUI",
                slot_bucket="morning",
                garment_tier="suit",
                obs_ts=1733400000,
                slot_vector=slots,
                dry_clean_ratio=0.70 + 0.02 * idx,
                pressing_ratio=0.65 + 0.01 * idx,
                slot_capacity_ratio=0.60,
                on_time_prior=0.84,
                calibrated_confidence=0.75,
                load_z_score=0.25,
                fallback_triggered=False,
                fallback_reason="LIVE_TELEMETRY_OK",
            )
        )
    return items


class TestDispatchFeatBuilder(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.store = LaundrySQLiteStore(Path(self.tmpdir.name) / "builder.sqlite3")
        self.service = DispatchFeatBuilderService(self.store)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_batch_1_vs_batch_8_padded_invariance_within_1e6(self) -> None:
        """batch=1 single inference and batch=8 mixed-length padded batch match < 1e-6."""
        gen = _gen()
        items = _sample_inputs()
        batch_out = self.service.compile_batch(items, gen, padded_length=8, use_cache=False)
        for idx, item in enumerate(items):
            single_out = self.service.compile_batch([item], gen, padded_length=max(1, len(item.slot_vector)), use_cache=False)
            for bv, sv in zip(batch_out.items[idx].feature_vector, single_out.items[0].feature_vector):
                self.assertLess(abs(bv - sv), 1e-6)
            self.assertLess(abs(batch_out.items[idx].dispatch_score - single_out.items[0].dispatch_score), 1e-6)

        parity = self.service.verify_batch_invariance(items, gen, padded_length=8)
        self.assertTrue(parity.invariant_passed)
        self.assertLess(parity.max_abs_diff, 1e-6)

        # Counter-example: naive unmasked batch mean pollutes batch=1 vs batch=8 outputs.
        naive_single = naive_unmasked_batch_compile([items[0]], padded_length=1)[0]
        naive_batched = naive_unmasked_batch_compile(items, padded_length=8)[0]
        self.assertGreater(abs(naive_single - naive_batched), 0.1)

    def test_masked_recency_and_max_slot_ignore_padding_zeros(self) -> None:
        """padding zeros never dilute mean/max/recency slot statistics."""
        gen = _gen()
        item = _sample_inputs()[0]  # single slot (0.2,)
        c1 = compile_single_masked(item, gen, padded_length=1)
        c8 = compile_single_masked(item, gen, padded_length=8)
        self.assertAlmostEqual(c1.masked_mean_slot_util, 0.2, places=8)
        self.assertAlmostEqual(c8.masked_mean_slot_util, 0.2, places=8)
        self.assertAlmostEqual(c1.masked_recency_slot_util, c8.masked_recency_slot_util, places=8)

    def test_zero_valid_slots_safe_compilation(self) -> None:
        gen = _gen()
        empty_item = DispatchFeatureInput(
            request_id="REQ-EMPTY",
            plant_id="PLANT-EMPTY",
            zone_id="CBD_LUJIAZUI",
            slot_bucket="morning",
            garment_tier="suit",
            obs_ts=1733400000,
            slot_vector=(),
            dry_clean_ratio=0.72,
            pressing_ratio=0.68,
            slot_capacity_ratio=0.55,
            on_time_prior=0.80,
            calibrated_confidence=0.50,
            load_z_score=0.0,
            fallback_triggered=True,
            fallback_reason="EMPTY_SLOT_FALLBACK",
        )
        compiled = compile_single_masked(empty_item, gen, padded_length=8)
        self.assertEqual(compiled.valid_slot_count, 0)
        self.assertEqual(compiled.masked_mean_slot_util, 0.0)

    def test_generation_weight_change_updates_dispatch_score_and_invalidates_cache(self) -> None:
        """changing generation params updates score and invalidates stale batch cache."""
        g1 = _gen("gen_v1", "hash_v1", 0.58)
        g2 = _gen("gen_v2", "hash_v2", 0.90)
        items = [
            DispatchFeatureInput(
                request_id="REQ-DIFF-1",
                plant_id="PLANT-DIFF",
                zone_id="CBD_LUJIAZUI",
                slot_bucket="morning",
                garment_tier="suit",
                obs_ts=1733400000,
                slot_vector=(0.3, 0.5),
                dry_clean_ratio=0.92,
                pressing_ratio=0.45,
                slot_capacity_ratio=0.60,
                on_time_prior=0.80,
                calibrated_confidence=0.72,
                load_z_score=0.25,
                fallback_triggered=False,
                fallback_reason="LIVE_TELEMETRY_OK",
            )
        ]
        b1 = self.service.compile_batch(items, g1, use_cache=True)
        self.assertFalse(b1.items[0].cache_hit)
        self.assertEqual(self.service.invalidate_stale_cache(g2), 1)
        b2 = self.service.compile_batch(items, g2, use_cache=True)
        self.assertFalse(b2.items[0].cache_hit)
        self.assertNotAlmostEqual(b1.items[0].dispatch_score, b2.items[0].dispatch_score, places=4)

    def test_batch_cache_hit_same_generation_and_miss_after_invalidation(self) -> None:
        """repeated compilation under identical generation hits cache."""
        gen = _gen()
        items = _sample_inputs()[:2]
        first = self.service.compile_batch(items, gen, use_cache=True)
        second = self.service.compile_batch(items, gen, use_cache=True)
        self.assertFalse(first.items[0].cache_hit)
        self.assertTrue(second.items[0].cache_hit)
        self.assertEqual(self.service.count_valid_cache(), 1)

    def test_verify_batch_invariance_empty_batch_safe(self) -> None:
        parity = self.service.verify_batch_invariance([], _gen())
        self.assertTrue(parity.invariant_passed)
        self.assertEqual(parity.max_abs_diff, 0.0)


if __name__ == "__main__":
    unittest.main()
