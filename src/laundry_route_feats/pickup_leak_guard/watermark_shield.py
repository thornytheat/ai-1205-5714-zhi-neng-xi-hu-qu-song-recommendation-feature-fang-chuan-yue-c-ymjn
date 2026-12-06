"""Strict causal watermark shield and deterministic Out-Of-Fold (OOF) target encoder."""

from __future__ import annotations

import hashlib
from collections import defaultdict
from typing import Sequence

from laundry_route_feats.pickup_leak_guard.contracts import (
    HistoricalPickupOrder,
    OOFEncodedSample,
    ServingTargetPrior,
    WatermarkAuditSummary,
)


def deterministic_fold_id(order_id: str, n_folds: int) -> int:
    """Assign a stable fold index in [0, n_folds) independent of dataset ordering."""
    folds = max(2, n_folds)
    digest = hashlib.sha256(order_id.encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big") % folds


def filter_causal_orders(
    orders: Sequence[HistoricalPickupOrder],
    obs_ts: int,
    lookback_sec: int,
) -> tuple[list[HistoricalPickupOrder], WatermarkAuditSummary]:
    """Filter orders strictly inside the half-open causal window [obs_ts - lookback_sec, obs_ts)."""
    window_start = obs_ts - max(1, lookback_sec)
    accepted: list[HistoricalPickupOrder] = []
    rejected_ids: list[str] = []
    rej_future_signoff = 0
    rej_future_order = 0
    rej_outside_lookback = 0
    rej_missing_signoff = 0

    for order in orders:
        if order.order_ts >= obs_ts:
            rej_future_order += 1
            rejected_ids.append(order.order_id)
            continue
        if order.signoff_ts is None:
            rej_missing_signoff += 1
            rejected_ids.append(order.order_id)
            continue
        if order.signoff_ts >= obs_ts:
            rej_future_signoff += 1
            rejected_ids.append(order.order_id)
            continue
        if order.signoff_ts < window_start:
            rej_outside_lookback += 1
            rejected_ids.append(order.order_id)
            continue
        accepted.append(order)

    accepted.sort(key=lambda o: (o.signoff_ts or 0, o.order_id))
    summary = WatermarkAuditSummary(
        obs_ts=obs_ts,
        lookback_sec=lookback_sec,
        total_input_orders=len(orders),
        accepted_count=len(accepted),
        rejected_future_signoff=rej_future_signoff,
        rejected_future_order=rej_future_order,
        rejected_outside_lookback=rej_outside_lookback,
        rejected_missing_signoff=rej_missing_signoff,
        rejected_order_ids=tuple(rejected_ids),
    )
    return accepted, summary


def _group_stats(orders: Sequence[HistoricalPickupOrder]) -> tuple[float, float]:
    if not orders:
        return 0.80, 7.5
    n = len(orders)
    return (
        sum(float(o.on_time) for o in orders) / n,
        sum(float(o.turnaround_hours) for o in orders) / n,
    )


def compute_oof_target_encoding(
    causal_orders: Sequence[HistoricalPickupOrder],
    *,
    n_folds: int = 5,
    prior_weight: float = 12.0,
) -> list[OOFEncodedSample]:
    """Compute strictly Out-Of-Fold smoothed target statistics using only non-target folds."""
    if not causal_orders:
        return []

    folds = max(2, n_folds)
    fold_map = {o.order_id: deterministic_fold_id(o.order_id, folds) for o in causal_orders}

    # Pre-aggregate global and per-fold sums so fold exclusion is exact and O(1) per sample.
    total_cnt = len(causal_orders)
    total_on_time = sum(float(o.on_time) for o in causal_orders)
    total_turnaround = sum(float(o.turnaround_hours) for o in causal_orders)

    fold_cnt: dict[int, int] = defaultdict(int)
    fold_on_time: dict[int, float] = defaultdict(float)
    fold_turnaround: dict[int, float] = defaultdict(float)

    key_total_cnt: dict[tuple[str, str, str], int] = defaultdict(int)
    key_total_on_time: dict[tuple[str, str, str], float] = defaultdict(float)
    key_total_turnaround: dict[tuple[str, str, str], float] = defaultdict(float)

    key_fold_cnt: dict[tuple[tuple[str, str, str], int], int] = defaultdict(int)
    key_fold_on_time: dict[tuple[tuple[str, str, str], int], float] = defaultdict(float)
    key_fold_turnaround: dict[tuple[tuple[str, str, str], int], float] = defaultdict(float)

    for order in causal_orders:
        fid = fold_map[order.order_id]
        key = (order.zone_id, order.slot_bucket, order.garment_tier)
        fold_cnt[fid] += 1
        fold_on_time[fid] += float(order.on_time)
        fold_turnaround[fid] += float(order.turnaround_hours)

        key_total_cnt[key] += 1
        key_total_on_time[key] += float(order.on_time)
        key_total_turnaround[key] += float(order.turnaround_hours)

        key_fold_cnt[(key, fid)] += 1
        key_fold_on_time[(key, fid)] += float(order.on_time)
        key_fold_turnaround[(key, fid)] += float(order.turnaround_hours)

    encoded: list[OOFEncodedSample] = []
    for order in causal_orders:
        fid = fold_map[order.order_id]
        key = (order.zone_id, order.slot_bucket, order.garment_tier)

        oof_global_cnt = total_cnt - fold_cnt[fid]
        if oof_global_cnt > 0:
            global_on_time_prior = (total_on_time - fold_on_time[fid]) / oof_global_cnt
            global_turn_prior = (total_turnaround - fold_turnaround[fid]) / oof_global_cnt
        else:
            global_on_time_prior = 0.80
            global_turn_prior = 7.5

        sup_cnt = key_total_cnt[key] - key_fold_cnt[(key, fid)]
        sup_on_time = key_total_on_time[key] - key_fold_on_time[(key, fid)]
        sup_turn = key_total_turnaround[key] - key_fold_turnaround[(key, fid)]

        denom = sup_cnt + prior_weight
        oof_rate = (sup_on_time + prior_weight * global_on_time_prior) / denom
        oof_turn = (sup_turn + prior_weight * global_turn_prior) / denom

        encoded.append(
            OOFEncodedSample(
                order_id=order.order_id,
                fold_id=fid,
                zone_id=order.zone_id,
                slot_bucket=order.slot_bucket,
                garment_tier=order.garment_tier,
                oof_on_time_rate=oof_rate,
                oof_turnaround_hours=oof_turn,
                support_count=sup_cnt,
            )
        )
    return encoded


def naive_leaky_target_encoding(
    all_orders: Sequence[HistoricalPickupOrder],
    *,
    prior_weight: float = 12.0,
) -> dict[str, float]:
    """Naive full-sample target encoding (retained for anti-leakage counter-example testing)."""
    global_rate, _ = _group_stats(all_orders)
    grp_cnt: dict[tuple[str, str, str], int] = defaultdict(int)
    grp_sum: dict[tuple[str, str, str], float] = defaultdict(float)
    for o in all_orders:
        k = (o.zone_id, o.slot_bucket, o.garment_tier)
        grp_cnt[k] += 1
        grp_sum[k] += float(o.on_time)
    return {
        o.order_id: (grp_sum[(o.zone_id, o.slot_bucket, o.garment_tier)] + prior_weight * global_rate)
        / (grp_cnt[(o.zone_id, o.slot_bucket, o.garment_tier)] + prior_weight)
        for o in all_orders
    }


def query_causal_serving_prior(
    causal_orders: Sequence[HistoricalPickupOrder],
    *,
    zone_id: str,
    slot_bucket: str,
    garment_tier: str,
    prior_weight: float = 12.0,
) -> ServingTargetPrior:
    """Compute hierarchical Bayesian smoothed prior from strictly causal closed orders."""
    global_rate, global_turn = _group_stats(causal_orders)
    exact = [
        o for o in causal_orders
        if o.zone_id == zone_id and o.slot_bucket == slot_bucket and o.garment_tier == garment_tier
    ]
    if exact:
        cnt = len(exact)
        rate = (sum(float(o.on_time) for o in exact) + prior_weight * global_rate) / (cnt + prior_weight)
        turn = (sum(float(o.turnaround_hours) for o in exact) + prior_weight * global_turn) / (cnt + prior_weight)
        return ServingTargetPrior(
            zone_id=zone_id,
            slot_bucket=slot_bucket,
            garment_tier=garment_tier,
            prior_on_time_rate=rate,
            prior_turnaround_hours=turn,
            causal_support_count=cnt,
            hierarchy_level="zone_slot_tier",
        )

    zone_slot = [o for o in causal_orders if o.zone_id == zone_id and o.slot_bucket == slot_bucket]
    if zone_slot:
        cnt = len(zone_slot)
        rate = (sum(float(o.on_time) for o in zone_slot) + prior_weight * global_rate) / (cnt + prior_weight)
        turn = (sum(float(o.turnaround_hours) for o in zone_slot) + prior_weight * global_turn) / (cnt + prior_weight)
        return ServingTargetPrior(
            zone_id=zone_id,
            slot_bucket=slot_bucket,
            garment_tier=garment_tier,
            prior_on_time_rate=rate,
            prior_turnaround_hours=turn,
            causal_support_count=cnt,
            hierarchy_level="zone_slot",
        )

    zone_only = [o for o in causal_orders if o.zone_id == zone_id]
    if zone_only:
        cnt = len(zone_only)
        rate = (sum(float(o.on_time) for o in zone_only) + prior_weight * global_rate) / (cnt + prior_weight)
        turn = (sum(float(o.turnaround_hours) for o in zone_only) + prior_weight * global_turn) / (cnt + prior_weight)
        return ServingTargetPrior(
            zone_id=zone_id,
            slot_bucket=slot_bucket,
            garment_tier=garment_tier,
            prior_on_time_rate=rate,
            prior_turnaround_hours=turn,
            causal_support_count=cnt,
            hierarchy_level="zone_only",
        )

    return ServingTargetPrior(
        zone_id=zone_id,
        slot_bucket=slot_bucket,
        garment_tier=garment_tier,
        prior_on_time_rate=global_rate,
        prior_turnaround_hours=global_turn,
        causal_support_count=len(causal_orders),
        hierarchy_level="global_prior",
    )
