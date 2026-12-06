"""Unit tests for pickup_leak_guard."""

from __future__ import annotations

import unittest

from laundry_route_feats.pickup_leak_guard import HistoricalPickupOrder, PickupLeakGuardService
from laundry_route_feats.pickup_leak_guard.watermark_shield import naive_leaky_target_encoding


def _sample_orders() -> list[HistoricalPickupOrder]:
    return [
        HistoricalPickupOrder("O1", "CBD_LUJIAZUI", "morning", "suit", 1000, 1200, 1, 6.0),
        HistoricalPickupOrder("O2", "CBD_LUJIAZUI", "morning", "suit", 1050, 1300, 1, 6.5),
        HistoricalPickupOrder("O3", "CBD_LUJIAZUI", "morning", "suit", 1100, 1400, 0, 8.0),
        HistoricalPickupOrder("O4", "CBD_LUJIAZUI", "morning", "suit", 1150, 1500, 1, 5.5),
        HistoricalPickupOrder("O5", "CBD_LUJIAZUI", "morning", "suit", 1200, 1600, 1, 6.2),
        # Future signoff leakage bait: signoff_ts >= obs_ts (2000)
        HistoricalPickupOrder("O_LEAK_EQ", "CBD_LUJIAZUI", "morning", "suit", 1800, 2000, 0, 12.0),
        HistoricalPickupOrder("O_LEAK_FUT", "CBD_LUJIAZUI", "morning", "suit", 1850, 2300, 0, 15.0),
        # Future order_ts >= obs_ts (2000)
        HistoricalPickupOrder("O_FUT_ORD", "CBD_LUJIAZUI", "morning", "suit", 2050, 2500, 0, 14.0),
    ]


class TestPickupLeakGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.service = PickupLeakGuardService(
            {"lookback_sec": 1000, "oof_folds": 5, "oof_smoothing_prior": 10.0}
        )

    def test_watermark_rejects_future_and_boundary_signoff_leakage(self) -> None:
        """mutating future signoff_ts >= obs_ts labels never changes causal OOF features."""
        obs_ts = 2000
        base_orders = _sample_orders()
        mutated_orders = [
            HistoricalPickupOrder(
                o.order_id,
                o.zone_id,
                o.slot_bucket,
                o.garment_tier,
                o.order_ts,
                o.signoff_ts,
                1 if (o.signoff_ts or 0) >= obs_ts else o.on_time,
                o.turnaround_hours,
            )
            for o in base_orders
        ]

        oof_base, audit_base = self.service.audit_and_encode_oof(base_orders, obs_ts)
        oof_mut, audit_mut = self.service.audit_and_encode_oof(mutated_orders, obs_ts)

        self.assertEqual(audit_base.accepted_count, 5)
        self.assertEqual(audit_base.rejected_future_signoff, 2)
        self.assertEqual(audit_base.rejected_future_order, 1)
        self.assertEqual([s.oof_on_time_rate for s in oof_base], [s.oof_on_time_rate for s in oof_mut])

        # Counter-example: naive full-dataset target encoding leaks future label flips.
        naive_base = naive_leaky_target_encoding(base_orders)
        naive_mut = naive_leaky_target_encoding(mutated_orders)
        self.assertNotAlmostEqual(naive_base["O1"], naive_mut["O1"], places=4)

    def test_oof_target_encoding_excludes_own_fold(self) -> None:
        """flipping a sample's own label does not change its own OOF feature."""
        orders = _sample_orders()[:5]
        oof_a, _ = self.service.audit_and_encode_oof(orders, obs_ts=2000)
        target_id = orders[0].order_id
        flipped = [
            HistoricalPickupOrder(
                o.order_id, o.zone_id, o.slot_bucket, o.garment_tier,
                o.order_ts, o.signoff_ts, 0 if o.order_id == target_id else o.on_time, o.turnaround_hours,
            )
            for o in orders
        ]
        oof_b, _ = self.service.audit_and_encode_oof(flipped, obs_ts=2000)
        rate_a = next(s.oof_on_time_rate for s in oof_a if s.order_id == target_id)
        rate_b = next(s.oof_on_time_rate for s in oof_b if s.order_id == target_id)
        self.assertEqual(rate_a, rate_b)

    def test_lookback_window_lower_bound_half_open(self) -> None:
        """causal window is half-open [obs_ts - lookback_sec, obs_ts)."""
        orders = [
            HistoricalPickupOrder("O_IN", "CBD_LUJIAZUI", "morning", "suit", 900, 1000, 1, 6.0),
            HistoricalPickupOrder("O_OLD", "CBD_LUJIAZUI", "morning", "suit", 800, 999, 1, 6.0),
        ]
        causal, audit = self.service.filter_causal_window(orders, obs_ts=2000, lookback_sec=1000)
        self.assertEqual([o.order_id for o in causal], ["O_IN"])
        self.assertEqual(audit.rejected_outside_lookback, 1)

    def test_missing_signoff_and_future_order_ts_rejected(self) -> None:
        orders = [
            HistoricalPickupOrder("O_OPEN", "CBD_LUJIAZUI", "morning", "suit", 1500, None, 0, 0.0),
            HistoricalPickupOrder("O_FUT", "CBD_LUJIAZUI", "morning", "suit", 2000, 2100, 1, 5.0),
        ]
        causal, audit = self.service.filter_causal_window(orders, obs_ts=2000)
        self.assertEqual(causal, [])
        self.assertEqual(audit.rejected_missing_signoff, 1)
        self.assertEqual(audit.rejected_future_order, 1)

    def test_hierarchical_serving_prior_fallback_levels(self) -> None:
        orders = _sample_orders()
        exact, _ = self.service.query_serving_prior(
            orders, 2000, zone_id="CBD_LUJIAZUI", slot_bucket="morning", garment_tier="suit"
        )
        zone_slot, _ = self.service.query_serving_prior(
            orders, 2000, zone_id="CBD_LUJIAZUI", slot_bucket="morning", garment_tier="leather"
        )
        zone_only, _ = self.service.query_serving_prior(
            orders, 2000, zone_id="CBD_LUJIAZUI", slot_bucket="night", garment_tier="leather"
        )
        global_p, _ = self.service.query_serving_prior(
            orders, 2000, zone_id="CBD_NEW_ZONE", slot_bucket="night", garment_tier="leather"
        )
        self.assertEqual(exact.hierarchy_level, "zone_slot_tier")
        self.assertEqual(zone_slot.hierarchy_level, "zone_slot")
        self.assertEqual(zone_only.hierarchy_level, "zone_only")
        self.assertEqual(global_p.hierarchy_level, "global_prior")

    def test_deterministic_fold_assignment_order_invariant(self) -> None:
        orders = _sample_orders()[:5]
        oof_fwd, _ = self.service.audit_and_encode_oof(orders, 2000)
        oof_rev, _ = self.service.audit_and_encode_oof(list(reversed(orders)), 2000)
        map_fwd = {s.order_id: s.oof_on_time_rate for s in oof_fwd}
        map_rev = {s.order_id: s.oof_on_time_rate for s in oof_rev}
        self.assertEqual(map_fwd, map_rev)


if __name__ == "__main__":
    unittest.main()
