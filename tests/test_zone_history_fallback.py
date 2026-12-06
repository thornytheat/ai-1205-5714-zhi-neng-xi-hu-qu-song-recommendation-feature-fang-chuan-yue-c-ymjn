"""Unit tests for zone_history_fallback."""

from __future__ import annotations

import unittest

from laundry_route_feats.zone_history_fallback import (
    ZoneHistoricalProfile,
    ZoneHistoryFallbackService,
)


def _profiles() -> dict[str, ZoneHistoricalProfile]:
    return {
        "CBD_LUJIAZUI": ZoneHistoricalProfile(
            zone_id="CBD_LUJIAZUI",
            mean_dry_clean_ratio=0.72,
            std_dry_clean_ratio=0.11,
            mean_pressing_ratio=0.68,
            std_pressing_ratio=0.10,
            hist_on_time_rate=0.86,
            hist_turnaround_hours=6.8,
            hist_slot_capacity_ratio=0.62,
            expected_distance_km=3.5,
            std_distance_km=1.4,
        ),
        "CBD_DEFAULT": ZoneHistoricalProfile(
            zone_id="CBD_DEFAULT",
            mean_dry_clean_ratio=0.70,
            std_dry_clean_ratio=0.15,
            mean_pressing_ratio=0.66,
            std_pressing_ratio=0.14,
            hist_on_time_rate=0.80,
            hist_turnaround_hours=7.5,
            hist_slot_capacity_ratio=0.55,
            expected_distance_km=5.0,
            std_distance_km=2.2,
        ),
    }


class TestZoneHistoryFallback(unittest.TestCase):
    def setUp(self) -> None:
        self.service = ZoneHistoryFallbackService(
            profiles=_profiles(),
            policy={"telemetry_timeout_sec": 300, "ood_mahalanobis_threshold": 3.25, "ece_temperature": 1.38},
        )

    def test_telemetry_timeout_triggers_district_profile_fallback(self) -> None:
        """stale telemetry (>300s) triggers TELEMETRY_TIMEOUT_FALLBACK."""
        decision = self.service.resolve_feature_fallback(
            request_id="R-TIMEOUT",
            zone_id="CBD_LUJIAZUI",
            obs_ts=1733400000,
            telemetry_ts=1733398800,
            dry_clean_ratio=0.95,
            pressing_ratio=0.92,
            slot_capacity_ratio=0.10,
            slot_count=3,
            distance_km=3.5,
            raw_logit=2.9,
            causal_on_time_prior=0.82,
        )
        self.assertTrue(decision.fallback_triggered)
        self.assertEqual(decision.reason_code, "TELEMETRY_TIMEOUT_FALLBACK")
        self.assertAlmostEqual(decision.resolved_dry_clean_ratio, 0.72, places=6)
        self.assertLessEqual(decision.calibrated_confidence, 0.55)

    def test_ood_overload_surge_triggers_damped_confidence_and_fallback(self) -> None:
        """OOD surge (3.3x load, 19km) blocks overconfident 0.99 raw sigmoid."""
        decision = self.service.resolve_feature_fallback(
            request_id="R-OOD",
            zone_id="CBD_LUJIAZUI",
            obs_ts=1733400000,
            telemetry_ts=1733399960,
            dry_clean_ratio=3.3,
            pressing_ratio=3.4,
            slot_capacity_ratio=0.05,
            slot_count=4,
            distance_km=19.5,
            raw_logit=4.85,
            causal_on_time_prior=0.85,
        )
        self.assertTrue(decision.fallback_triggered)
        self.assertEqual(decision.reason_code, "OOD_FALLBACK_DISTRICT_PROFILE")
        self.assertGreater(decision.raw_confidence, 0.99)
        self.assertLess(decision.calibrated_confidence, 0.15)
        self.assertAlmostEqual(decision.resolved_on_time_prior, 0.86, places=6)

    def test_temperature_calibration_reduces_ece_on_sample_pairs(self) -> None:
        """temperature scaling lowers Expected Calibration Error vs raw logits."""
        logits = [3.2, 2.8, 2.5, 1.9, 1.4, -2.4, -2.8, -1.5, 0.8, -0.7]
        labels = [1, 1, 0, 1, 0, 0, 0, 1, 1, 0]
        summary = self.service.verify_calibration_gain(logits, labels)
        self.assertTrue(summary.ece_improved)
        self.assertLess(summary.calibrated_ece, summary.uncalibrated_ece)

    def test_missing_telemetry_and_empty_slots_fallback(self) -> None:
        """missing telemetry or empty slots safely revert to district profile."""
        missing = self.service.resolve_feature_fallback(
            request_id="R-MISS",
            zone_id="CBD_LUJIAZUI",
            obs_ts=1733400000,
            telemetry_ts=None,
            dry_clean_ratio=None,
            pressing_ratio=None,
            slot_capacity_ratio=None,
            slot_count=0,
            distance_km=3.0,
            raw_logit=2.0,
            causal_on_time_prior=0.80,
        )
        self.assertEqual(missing.reason_code, "MISSING_TELEMETRY_FALLBACK")

        empty_slot = self.service.resolve_feature_fallback(
            request_id="R-EMPTY-SLOT",
            zone_id="CBD_LUJIAZUI",
            obs_ts=1733400000,
            telemetry_ts=1733399950,
            dry_clean_ratio=0.73,
            pressing_ratio=0.69,
            slot_capacity_ratio=0.0,
            slot_count=0,
            distance_km=3.5,
            raw_logit=1.5,
            causal_on_time_prior=0.85,
        )
        self.assertEqual(empty_slot.reason_code, "EMPTY_SLOT_FALLBACK")
        self.assertAlmostEqual(empty_slot.resolved_slot_capacity_ratio, 0.62, places=6)

    def test_in_distribution_fresh_telemetry_stays_live(self) -> None:
        decision = self.service.resolve_feature_fallback(
            request_id="R-OK",
            zone_id="CBD_LUJIAZUI",
            obs_ts=1733400000,
            telemetry_ts=1733399950,
            dry_clean_ratio=0.74,
            pressing_ratio=0.70,
            slot_capacity_ratio=0.65,
            slot_count=3,
            distance_km=3.4,
            raw_logit=1.45,
            causal_on_time_prior=0.84,
        )
        self.assertFalse(decision.fallback_triggered)
        self.assertEqual(decision.reason_code, "LIVE_TELEMETRY_OK")
        self.assertAlmostEqual(decision.resolved_dry_clean_ratio, 0.74, places=6)

    def test_unknown_zone_falls_back_to_cbd_default(self) -> None:
        profile = self.service.get_profile("CBD_UNKNOWN")
        self.assertEqual(profile.zone_id, "CBD_DEFAULT")


if __name__ == "__main__":
    unittest.main()
