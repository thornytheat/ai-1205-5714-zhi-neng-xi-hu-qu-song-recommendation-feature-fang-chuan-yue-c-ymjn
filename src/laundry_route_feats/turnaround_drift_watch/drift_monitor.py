"""Safe PSI drift calculation, degenerate bucket coverage metrics, and generation-keyed cache."""

from __future__ import annotations

import json
import math
from typing import Sequence

from laundry_route_feats.core import LaundrySQLiteStore, stable_config_hash
from laundry_route_feats.plant_schema_catalog.contracts import OperatorGenerationSpec
from laundry_route_feats.turnaround_drift_watch.contracts import CoverageMetrics, PSIReport

MODULE_NAME = "turnaround_drift_watch"


def _assign_bin(value: float, bin_edges: Sequence[float]) -> int:
    num_bins = len(bin_edges) - 1
    if value < bin_edges[0]:
        return 0
    for idx in range(num_bins):
        if bin_edges[idx] <= value < bin_edges[idx + 1]:
            return idx
    return num_bins - 1


def compute_bucket_psi(
    expected_probs: Sequence[float],
    observed_values: Sequence[float],
    bin_edges: Sequence[float],
    generation: OperatorGenerationSpec,
    *,
    floor_eps: float = 1e-6,
    warn_thresh: float = 0.15,
    alert_thresh: float = 0.25,
) -> PSIReport:
    """Compute PSI safely, returning EMPTY_BUCKET instead of 0/0 on empty observations."""
    num_bins = max(1, len(bin_edges) - 1)
    if not observed_values or not expected_probs:
        return PSIReport(
            status_code="EMPTY_BUCKET",
            generation_id=generation.generation_id,
            config_hash=generation.config_hash,
            sample_count=0,
            bin_count=num_bins,
            empty_bin_count=num_bins,
            psi_value=None,
            severity="empty",
            observed_distribution=tuple(0.0 for _ in range(num_bins)),
            cache_hit=False,
        )

    counts = [0] * num_bins
    for val in observed_values:
        if math.isfinite(val):
            counts[_assign_bin(float(val), bin_edges)] += 1

    total = sum(counts)
    if total == 0:
        return PSIReport(
            status_code="EMPTY_BUCKET",
            generation_id=generation.generation_id,
            config_hash=generation.config_hash,
            sample_count=0,
            bin_count=num_bins,
            empty_bin_count=num_bins,
            psi_value=None,
            severity="empty",
            observed_distribution=tuple(0.0 for _ in range(num_bins)),
            cache_hit=False,
        )

    empty_bins = sum(1 for c in counts if c == 0)
    obs_dist = [c / total for c in counts]
    exp_sum = sum(max(0.0, float(p)) for p in expected_probs)
    if exp_sum <= 0.0:
        return PSIReport(
            status_code="DEGENERATE_REFERENCE",
            generation_id=generation.generation_id,
            config_hash=generation.config_hash,
            sample_count=total,
            bin_count=num_bins,
            empty_bin_count=empty_bins,
            psi_value=None,
            severity="degenerate",
            observed_distribution=tuple(obs_dist),
            cache_hit=False,
        )

    exp_norm = [max(0.0, float(p)) / exp_sum for p in expected_probs]
    if len(exp_norm) != num_bins:
        # Align bin count deterministically if generation changed feature_bins.
        exp_norm = [1.0 / num_bins] * num_bins

    psi = 0.0
    for obs_p, exp_p in zip(obs_dist, exp_norm):
        o = max(obs_p, floor_eps)
        e = max(exp_p, floor_eps)
        psi += (o - e) * math.log(o / e)

    if psi >= alert_thresh:
        severity = "alert"
    elif psi >= warn_thresh:
        severity = "warn"
    else:
        severity = "healthy"

    status = "SPARSE_BUCKET_SMOOTHED" if empty_bins > 0 else "OK"
    return PSIReport(
        status_code=status,
        generation_id=generation.generation_id,
        config_hash=generation.config_hash,
        sample_count=total,
        bin_count=num_bins,
        empty_bin_count=empty_bins,
        psi_value=psi,
        severity=severity,
        observed_distribution=tuple(obs_dist),
        cache_hit=False,
    )


def evaluate_slice_coverage(
    slice_name: str,
    labels: Sequence[int],
    scores: Sequence[float],
    *,
    score_threshold: float = 0.5,
) -> CoverageMetrics:
    """Evaluate precision/recall/F1/PR-AUC safely on empty, zero-positive, or all-positive slices."""
    n = len(labels)
    if n == 0 or len(scores) != n:
        return CoverageMetrics(
            slice_name=slice_name,
            status_code="EMPTY_BUCKET",
            total_count=0,
            positive_count=0,
            negative_count=0,
            positive_rate=None,
            precision=None,
            recall=None,
            f1_score=None,
            pr_auc_proxy=None,
        )

    positives = sum(1 for y in labels if int(y) == 1)
    negatives = n - positives
    pos_rate = positives / n

    if positives == 0:
        return CoverageMetrics(
            slice_name=slice_name,
            status_code="ZERO_POSITIVE_BUCKET",
            total_count=n,
            positive_count=0,
            negative_count=negatives,
            positive_rate=0.0,
            precision=None,
            recall=None,
            f1_score=None,
            pr_auc_proxy=None,
        )

    tp = sum(1 for y, s in zip(labels, scores) if int(y) == 1 and float(s) >= score_threshold)
    fp = sum(1 for y, s in zip(labels, scores) if int(y) == 0 and float(s) >= score_threshold)
    fn = positives - tp

    precision = (tp / (tp + fp)) if (tp + fp) > 0 else 0.0
    recall = tp / positives
    f1 = (2.0 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0

    # Compute exact step-wise PR-AUC sorted by descending predicted score.
    ranked = sorted(zip(scores, labels), key=lambda pair: (-float(pair[0]), -int(pair[1])))
    cum_tp = 0
    cum_fp = 0
    prev_recall = 0.0
    pr_auc = 0.0
    for _, y in ranked:
        if int(y) == 1:
            cum_tp += 1
        else:
            cum_fp += 1
        cur_recall = cum_tp / positives
        cur_precision = cum_tp / (cum_tp + cum_fp)
        pr_auc += (cur_recall - prev_recall) * cur_precision
        prev_recall = cur_recall

    status = "ALL_POSITIVE_BUCKET" if negatives == 0 else "OK"
    return CoverageMetrics(
        slice_name=slice_name,
        status_code=status,
        total_count=n,
        positive_count=positives,
        negative_count=negatives,
        positive_rate=pos_rate,
        precision=precision,
        recall=recall,
        f1_score=f1,
        pr_auc_proxy=pr_auc,
    )


class DriftBaselineCache:
    """Generation-keyed SQLite cache for PSI drift evaluations."""

    def __init__(self, store: LaundrySQLiteStore) -> None:
        self.store = store

    @staticmethod
    def make_key(generation: OperatorGenerationSpec, slice_tag: str, observed_values: Sequence[float]) -> str:
        return stable_config_hash(
            {
                "generation_id": generation.generation_id,
                "config_hash": generation.config_hash,
                "upstream_digest": generation.upstream_digest,
                "slice_tag": slice_tag,
                "observed_values": [round(float(x), 6) for x in observed_values],
            }
        )

    def get(self, cache_key: str, generation: OperatorGenerationSpec) -> PSIReport | None:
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
            return PSIReport(
                status_code=payload["status_code"],
                generation_id=payload["generation_id"],
                config_hash=payload["config_hash"],
                sample_count=int(payload["sample_count"]),
                bin_count=int(payload["bin_count"]),
                empty_bin_count=int(payload["empty_bin_count"]),
                psi_value=payload["psi_value"],
                severity=payload["severity"],
                observed_distribution=tuple(float(x) for x in payload["observed_distribution"]),
                cache_hit=True,
            )

    def put(self, cache_key: str, report: PSIReport, generation: OperatorGenerationSpec, created_at: int) -> None:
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
                    generation.generation_id,
                    generation.config_hash,
                    generation.upstream_digest,
                    json.dumps(report.to_dict(), sort_keys=True),
                    created_at,
                ),
            )
