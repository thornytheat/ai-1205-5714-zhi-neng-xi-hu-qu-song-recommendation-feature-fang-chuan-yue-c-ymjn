"""Unit tests for turnaround_drift_watch."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from laundry_route_feats.core import LaundrySQLiteStore
from laundry_route_feats.plant_schema_catalog import OperatorGenerationSpec
from laundry_route_feats.turnaround_drift_watch import TurnaroundDriftWatchService


def _gen(gen_id: str = "gen_v1", cfg_hash: str = "hash_v1") -> OperatorGenerationSpec:
    return OperatorGenerationSpec(
        generation_id=gen_id,
        version=1,
        effective_from=1700000000,
        effective_to=1800000000,
        config_hash=cfg_hash,
        upstream_digest="up_v1",
        params={"feature_bins": 4},
    )


class TestTurnaroundDriftWatch(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.store = LaundrySQLiteStore(Path(self.tmpdir.name) / "drift.sqlite3")
        self.service = TurnaroundDriftWatchService(self.store)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_empty_bucket_psi_returns_explicit_status_no_crash(self) -> None:
        """empty observed bucket returns EMPTY_BUCKET and psi_value=None instead of 0/0."""
        rep = self.service.evaluate_load_drift(
            expected_probs=[0.25, 0.25, 0.25, 0.25],
            observed_values=[],
            bin_edges=[0.0, 0.4, 0.7, 1.0, 2.0],
            generation=_gen(),
        )
        self.assertEqual(rep.status_code, "EMPTY_BUCKET")
        self.assertIsNone(rep.psi_value)
        self.assertEqual(rep.empty_bin_count, 4)

    def test_zero_positive_and_all_positive_slices_safe(self) -> None:
        """zero-positive and empty slices emit status codes instead of ZeroDivisionError."""
        slices = self.service.evaluate_zone_slices(
            {
                "empty_zone": ([], []),
                "zero_pos_zone": ([0, 0, 0], [0.2, 0.6, 0.4]),
                "all_pos_zone": ([1, 1, 1], [0.9, 0.8, 0.6]),
            }
        )
        by_name = {s.slice_name: s for s in slices}
        self.assertEqual(by_name["empty_zone"].status_code, "EMPTY_BUCKET")
        self.assertIsNone(by_name["empty_zone"].pr_auc_proxy)
        self.assertEqual(by_name["zero_pos_zone"].status_code, "ZERO_POSITIVE_BUCKET")
        self.assertIsNone(by_name["zero_pos_zone"].recall)
        self.assertEqual(by_name["all_pos_zone"].status_code, "ALL_POSITIVE_BUCKET")
        self.assertAlmostEqual(by_name["all_pos_zone"].pr_auc_proxy or 0.0, 1.0, places=6)

    def test_sparse_bins_psi_smoothed_and_healthy_vs_alert(self) -> None:
        """sparse bins do not explode log(0), while severe shift triggers alert."""
        healthy = self.service.evaluate_load_drift(
            expected_probs=[0.25, 0.25, 0.25, 0.25],
            observed_values=[0.2, 0.5, 0.8, 1.2],
            bin_edges=[0.0, 0.4, 0.7, 1.0, 2.0],
            generation=_gen(),
            slice_tag="healthy",
        )
        self.assertEqual(healthy.severity, "healthy")
        self.assertAlmostEqual(healthy.psi_value or 0.0, 0.0, places=6)

        alert = self.service.evaluate_load_drift(
            expected_probs=[0.4, 0.4, 0.15, 0.05],
            observed_values=[1.5, 1.6, 1.7],
            bin_edges=[0.0, 0.4, 0.7, 1.0, 2.0],
            generation=_gen(),
            slice_tag="alert",
        )
        self.assertEqual(alert.status_code, "SPARSE_BUCKET_SMOOTHED")
        self.assertEqual(alert.severity, "alert")
        self.assertGreater(alert.psi_value or 0.0, 0.25)

    def test_pr_auc_proxy_matches_exact_ranking_oracle(self) -> None:
        metrics = self.service.evaluate_zone_slices(
            {"cbd": ([1, 0, 1, 0], [0.9, 0.7, 0.6, 0.2])}
        )[0]
        # Ranked positives at ranks 1 (prec 1/1) and 3 (prec 2/3): AP = 0.5*(1.0 + 2/3) = 5/6
        self.assertEqual(metrics.status_code, "OK")
        self.assertAlmostEqual(metrics.pr_auc_proxy or 0.0, 5.0 / 6.0, places=6)

    def test_degenerate_reference_distribution_handled(self) -> None:
        rep = self.service.evaluate_load_drift(
            expected_probs=[0.0, 0.0, 0.0],
            observed_values=[0.2, 0.5],
            bin_edges=[0.0, 0.5, 1.0, 2.0],
            generation=_gen(),
        )
        self.assertEqual(rep.status_code, "DEGENERATE_REFERENCE")
        self.assertIsNone(rep.psi_value)

    def test_drift_cache_invalidated_on_generation_change(self) -> None:
        """drift baseline cache invalidates cleanly when generation advances."""
        g1 = _gen("gen_v1", "hash_v1")
        g2 = _gen("gen_v2", "hash_v2")
        first = self.service.evaluate_load_drift(
            expected_probs=[0.5, 0.5],
            observed_values=[0.2, 0.8],
            bin_edges=[0.0, 0.5, 1.0],
            generation=g1,
        )
        self.assertFalse(first.cache_hit)
        second = self.service.evaluate_load_drift(
            expected_probs=[0.5, 0.5],
            observed_values=[0.2, 0.8],
            bin_edges=[0.0, 0.5, 1.0],
            generation=g1,
        )
        self.assertTrue(second.cache_hit)
        self.assertEqual(self.service.invalidate_stale_cache(g2), 1)
        self.assertEqual(self.service.count_valid_cache(), 0)


if __name__ == "__main__":
    unittest.main()
