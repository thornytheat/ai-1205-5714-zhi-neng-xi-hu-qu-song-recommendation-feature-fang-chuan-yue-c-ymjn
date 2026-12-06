"""Unit tests for plant_schema_catalog."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from laundry_route_feats.core import LaundryFeatureError, LaundrySQLiteStore
from laundry_route_feats.plant_schema_catalog import PlantSchemaCatalogService


class TestPlantSchemaCatalog(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "catalog.sqlite3"
        self.store = LaundrySQLiteStore(self.db_path)
        self.service = PlantSchemaCatalogService(self.store)
        self.seeded = self.service.ensure_seeded(committed_at=1733390000)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_half_open_window_boundary_and_overlap_detection(self) -> None:
        """adjacent [start, mid) and [mid, end) allowed; overlapping windows rejected."""
        res = self.service.register_adjacent_generation(
            generation_id="gen_202612_v2_adj",
            expected_version=self.seeded.version,
            effective_from=self.seeded.effective_to,
            effective_to=self.seeded.effective_to + 50000,
            params={"feature_bins": 12, "dry_clean_weight": 0.6, "pressing_weight": 0.4},
            committed_at=1733400100,
        )
        self.assertEqual(res.active_generation.version, 2)
        boundary_gen = self.service.resolve_at(self.seeded.effective_to)
        self.assertEqual(boundary_gen.generation_id, "gen_202612_v2_adj")
        prior_gen = self.service.resolve_at(self.seeded.effective_to - 1)
        self.assertEqual(prior_gen.generation_id, self.seeded.generation_id)

        with self.assertRaises(LaundryFeatureError) as ctx:
            self.service.register_adjacent_generation(
                generation_id="gen_202612_v3_overlap",
                expected_version=2,
                effective_from=self.seeded.effective_to - 100,
                effective_to=self.seeded.effective_to + 100,
                params={"feature_bins": 10},
            )
        self.assertEqual(ctx.exception.code, "OVERLAPPING_EFFECTIVE_WINDOW")

    def test_optimistic_version_commit_rejects_stale_writer(self) -> None:
        """stale expected_version cannot overwrite newer committed generation."""
        adv = self.service.advance_generation(
            generation_id="gen_202612_v2",
            expected_version=1,
            effective_from=1700000000,
            effective_to=1800000000,
            params={"feature_bins": 14, "dry_clean_weight": 0.62, "pressing_weight": 0.38},
        )
        self.assertEqual(adv.active_generation.version, 2)

        with self.assertRaises(LaundryFeatureError) as ctx:
            self.service.advance_generation(
                generation_id="gen_202612_stale",
                expected_version=1,
                effective_from=1700000000,
                effective_to=1800000000,
                params={"feature_bins": 8, "dry_clean_weight": 0.5, "pressing_weight": 0.5},
            )
        self.assertEqual(ctx.exception.code, "STALE_VERSION_CONFLICT")
        self.assertEqual(self.service.get_active_generation().generation_id, "gen_202612_v2")

    def test_invalid_empty_effective_window_rejected(self) -> None:
        """empty or reversed [effective_from, effective_to) interval is rejected."""
        with self.assertRaises(LaundryFeatureError) as ctx:
            self.service.advance_generation(
                generation_id="gen_bad_window",
                expected_version=1,
                effective_from=1750000000,
                effective_to=1750000000,
                params={"feature_bins": 10},
            )
        self.assertEqual(ctx.exception.code, "INVALID_EFFECTIVE_WINDOW")

    def test_resolve_at_missing_timestamp_raises_404(self) -> None:
        with self.assertRaises(LaundryFeatureError) as ctx:
            self.service.resolve_at(1699999999)
        self.assertEqual(ctx.exception.code, "NO_ACTIVE_GENERATION_AT_TS")

    def test_duplicate_generation_id_rejected(self) -> None:
        with self.assertRaises(LaundryFeatureError) as ctx:
            self.service.advance_generation(
                generation_id=self.seeded.generation_id,
                expected_version=1,
                effective_from=1700000000,
                effective_to=1800000000,
                params={"feature_bins": 10},
            )
        self.assertEqual(ctx.exception.code, "DUPLICATE_GENERATION_ID")

    def test_list_generations_preserves_version_order(self) -> None:
        self.service.advance_generation(
            generation_id="gen_202612_v2",
            expected_version=1,
            effective_from=1700000000,
            effective_to=1800000000,
            params={"feature_bins": 12},
        )
        gens = self.service.list_generations()
        self.assertEqual([g.version for g in gens], [1, 2])
        self.assertEqual(gens[0].status, "retired")
        self.assertEqual(gens[1].status, "active")


if __name__ == "__main__":
    unittest.main()
