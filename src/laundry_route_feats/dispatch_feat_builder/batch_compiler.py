"""Mask-isolated batch-invariant sequence feature compiler and generation-keyed cache."""

from __future__ import annotations

import json
import math
from typing import Sequence

from laundry_route_feats.core import LaundrySQLiteStore, stable_config_hash
from laundry_route_feats.dispatch_feat_builder.contracts import (
    BatchParityReport,
    CompiledDispatchBatch,
    CompiledDispatchFeature,
    DispatchFeatureInput,
)
from laundry_route_feats.plant_schema_catalog.contracts import OperatorGenerationSpec

MODULE_NAME = "dispatch_feat_builder"


def pad_slot_sequence(
    slot_vector: Sequence[float],
    target_length: int,
) -> tuple[tuple[float, ...], tuple[int, ...]]:
    """Pad a variable-length slot sequence to target_length with explicit 0/1 validity mask."""
    width = max(1, target_length)
    trimmed = [float(x) for x in slot_vector[:width]]
    valid_len = len(trimmed)
    padded = tuple(trimmed + [0.0] * (width - valid_len))
    mask = tuple([1] * valid_len + [0] * (width - valid_len))
    return padded, mask


def _masked_slot_reductions(
    padded_slots: Sequence[float],
    valid_mask: Sequence[int],
) -> tuple[float, float, float, int]:
    """Reduce padded slot vector using strictly masked per-sample arithmetic."""
    valid_count = sum(1 for m in valid_mask if m == 1)
    if valid_count == 0:
        return 0.0, 0.0, 0.0, 0

    masked_sum = 0.0
    masked_max = -math.inf
    weighted_sum = 0.0
    weight_total = 0.0
    decay_base = 0.72

    for idx, (val, mask) in enumerate(zip(padded_slots, valid_mask)):
        if mask != 1:
            continue
        masked_sum += val
        if val > masked_max:
            masked_max = val
        w = decay_base ** idx
        weighted_sum += val * w
        weight_total += w

    mean_util = masked_sum / valid_count
    recency_util = weighted_sum / max(weight_total, 1e-12)
    return mean_util, masked_max, recency_util, valid_count


def compile_single_masked(
    item: DispatchFeatureInput,
    generation: OperatorGenerationSpec,
    *,
    padded_length: int = 8,
) -> CompiledDispatchFeature:
    """Compile one dispatch request with explicit slot masking for strict batch invariance."""
    padded, mask = pad_slot_sequence(item.slot_vector, padded_length)
    mean_u, max_u, recency_u, valid_cnt = _masked_slot_reductions(padded, mask)

    dry_w = float(generation.params.get("dry_clean_weight", 0.58))
    press_w = float(generation.params.get("pressing_weight", 0.42))
    weight_sum = max(dry_w + press_w, 1e-6)
    plant_pressure = (dry_w * item.dry_clean_ratio + press_w * item.pressing_ratio) / weight_sum

    feature_vec = (
        round(item.dry_clean_ratio, 8),
        round(item.pressing_ratio, 8),
        round(item.slot_capacity_ratio, 8),
        round(item.on_time_prior, 8),
        round(mean_u, 8),
        round(max_u, 8),
        round(recency_u, 8),
        round(item.calibrated_confidence, 8),
    )

    raw_score = (
        0.42 * item.on_time_prior
        + 0.24 * item.slot_capacity_ratio
        + 0.22 * item.calibrated_confidence
        - 0.18 * plant_pressure
        - 0.12 * recency_u
    )
    if item.fallback_triggered:
        raw_score -= 0.08
    dispatch_score = max(0.0, min(1.0, 0.30 + raw_score))

    return CompiledDispatchFeature(
        request_id=item.request_id,
        plant_id=item.plant_id,
        zone_id=item.zone_id,
        generation_id=generation.generation_id,
        config_hash=generation.config_hash,
        valid_slot_count=valid_cnt,
        padded_slot_length=len(padded),
        masked_mean_slot_util=mean_u,
        masked_max_slot_util=max_u,
        masked_recency_slot_util=recency_u,
        feature_vector=feature_vec,
        dispatch_score=dispatch_score,
        fallback_triggered=item.fallback_triggered,
        fallback_reason=item.fallback_reason,
        cache_hit=False,
    )


def naive_unmasked_batch_compile(
    items: Sequence[DispatchFeatureInput],
    *,
    padded_length: int = 8,
) -> list[float]:
    """Naive batch compiler dividing by padded_length and batch mean (for  counter-example)."""
    if not items:
        return []
    padded_rows = [pad_slot_sequence(it.slot_vector, padded_length)[0] for it in items]
    row_means = [sum(row) / len(row) for row in padded_rows]
    batch_mean = sum(row_means) / len(row_means)
    return [m - 0.1 * batch_mean for m in row_means]


def verify_single_vs_batch_parity(
    items: Sequence[DispatchFeatureInput],
    generation: OperatorGenerationSpec,
    *,
    padded_length: int = 8,
    tolerance: float = 1e-6,
) -> BatchParityReport:
    """Verify batch=1 individual compilation matches padded batch=N compilation within tolerance."""
    if not items:
        return BatchParityReport(
            batch_size=0,
            padded_slot_length=padded_length,
            max_abs_diff=0.0,
            tolerance=tolerance,
            invariant_passed=True,
        )

    dynamic_width = max(padded_length, max((len(it.slot_vector) for it in items), default=1))
    batch_compiled = [
        compile_single_masked(it, generation, padded_length=dynamic_width)
        for it in items
    ]
    single_compiled = [
        compile_single_masked(it, generation, padded_length=max(1, len(it.slot_vector)))
        for it in items
    ]

    max_diff = 0.0
    for b_feat, s_feat in zip(batch_compiled, single_compiled):
        for bv, sv in zip(b_feat.feature_vector, s_feat.feature_vector):
            max_diff = max(max_diff, abs(bv - sv))
        max_diff = max(max_diff, abs(b_feat.dispatch_score - s_feat.dispatch_score))

    return BatchParityReport(
        batch_size=len(items),
        padded_slot_length=dynamic_width,
        max_abs_diff=max_diff,
        tolerance=tolerance,
        invariant_passed=(max_diff < tolerance),
    )


class DispatchBatchCache:
    """SQLite cache for compiled dispatch batches keyed by generation and config hash."""

    def __init__(self, store: LaundrySQLiteStore) -> None:
        self.store = store

    @staticmethod
    def make_key(generation: OperatorGenerationSpec, items: Sequence[DispatchFeatureInput], padded_length: int) -> str:
        return stable_config_hash(
            {
                "generation_id": generation.generation_id,
                "config_hash": generation.config_hash,
                "upstream_digest": generation.upstream_digest,
                "padded_length": padded_length,
                "request_ids": [it.request_id for it in items],
                "obs_ts": [it.obs_ts for it in items],
            }
        )

    def get(self, cache_key: str, generation: OperatorGenerationSpec) -> CompiledDispatchBatch | None:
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
            items = tuple(
                CompiledDispatchFeature(
                    request_id=raw["request_id"],
                    plant_id=raw["plant_id"],
                    zone_id=raw["zone_id"],
                    generation_id=raw["generation_id"],
                    config_hash=raw["config_hash"],
                    valid_slot_count=int(raw["valid_slot_count"]),
                    padded_slot_length=int(raw["padded_slot_length"]),
                    masked_mean_slot_util=float(raw["masked_mean_slot_util"]),
                    masked_max_slot_util=float(raw["masked_max_slot_util"]),
                    masked_recency_slot_util=float(raw["masked_recency_slot_util"]),
                    feature_vector=tuple(float(v) for v in raw["feature_vector"]),
                    dispatch_score=float(raw["dispatch_score"]),
                    fallback_triggered=bool(raw["fallback_triggered"]),
                    fallback_reason=raw["fallback_reason"],
                    cache_hit=True,
                )
                for raw in payload["items"]
            )
            return CompiledDispatchBatch(
                generation_id=payload["generation_id"],
                config_hash=payload["config_hash"],
                upstream_digest=payload["upstream_digest"],
                batch_size=int(payload["batch_size"]),
                padded_slot_length=int(payload["padded_slot_length"]),
                items=items,
                diagnostics=dict(payload.get("diagnostics", {})),
            )

    def put(self, cache_key: str, batch: CompiledDispatchBatch, created_at: int) -> None:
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
                    batch.generation_id,
                    batch.config_hash,
                    batch.upstream_digest,
                    json.dumps(batch.to_dict(), sort_keys=True),
                    created_at,
                ),
            )
