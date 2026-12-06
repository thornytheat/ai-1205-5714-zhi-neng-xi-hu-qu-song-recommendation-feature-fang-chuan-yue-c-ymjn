"""Public service facade for batch-invariant dispatch feature compilation."""

from __future__ import annotations

from typing import Any, Sequence

from laundry_route_feats.core import DEFAULT_POLICY, LaundrySQLiteStore
from laundry_route_feats.dispatch_feat_builder.batch_compiler import (
    MODULE_NAME,
    DispatchBatchCache,
    compile_single_masked,
    verify_single_vs_batch_parity,
)
from laundry_route_feats.dispatch_feat_builder.contracts import (
    BatchParityReport,
    CompiledDispatchBatch,
    DispatchFeatureInput,
)
from laundry_route_feats.plant_schema_catalog.contracts import OperatorGenerationSpec


class DispatchFeatBuilderService:
    """Compiles mask-isolated dispatch feature batches and enforces generation cache invalidation."""

    def __init__(self, store: LaundrySQLiteStore, policy: dict[str, Any] | None = None) -> None:
        self.store = store
        self.policy = policy or DEFAULT_POLICY
        self.cache = DispatchBatchCache(store)
        self.max_slots = int(self.policy.get("max_sequence_slots", 8))
        self.parity_atol = float(self.policy.get("batch_parity_atol", 1e-6))

    def compile_batch(
        self,
        items: Sequence[DispatchFeatureInput],
        generation: OperatorGenerationSpec,
        *,
        padded_length: int | None = None,
        use_cache: bool = True,
    ) -> CompiledDispatchBatch:
        """Compile a batch of dispatch requests with strict mask isolation and generation caching."""
        width = padded_length or max(self.max_slots, max((len(it.slot_vector) for it in items), default=1))
        cache_key = self.cache.make_key(generation, items, width)
        if use_cache:
            cached = self.cache.get(cache_key, generation)
            if cached is not None:
                return cached

        compiled_items = tuple(
            compile_single_masked(it, generation, padded_length=width)
            for it in items
        )
        batch = CompiledDispatchBatch(
            generation_id=generation.generation_id,
            config_hash=generation.config_hash,
            upstream_digest=generation.upstream_digest,
            batch_size=len(compiled_items),
            padded_slot_length=width,
            items=compiled_items,
            diagnostics={
                "fallback_count": sum(1 for item in compiled_items if item.fallback_triggered),
                "mean_dispatch_score": (
                    sum(item.dispatch_score for item in compiled_items) / len(compiled_items)
                    if compiled_items
                    else 0.0
                ),
            },
        )
        if use_cache and items:
            self.cache.put(cache_key, batch, created_at=items[0].obs_ts)
        return batch

    def verify_batch_invariance(
        self,
        items: Sequence[DispatchFeatureInput],
        generation: OperatorGenerationSpec,
        *,
        padded_length: int | None = None,
    ) -> BatchParityReport:
        """Compare batch=1 individual compilation vs padded batch compilation."""
        width = padded_length or self.max_slots
        return verify_single_vs_batch_parity(
            items,
            generation,
            padded_length=width,
            tolerance=self.parity_atol,
        )

    def invalidate_stale_cache(self, active_generation: OperatorGenerationSpec | None = None) -> int:
        """Invalidate cached dispatch batches not matching active_generation."""
        if active_generation is None:
            return self.store.invalidate_module_cache(MODULE_NAME)
        return self.store.invalidate_module_cache(
            MODULE_NAME,
            keep_generation_id=active_generation.generation_id,
            keep_config_hash=active_generation.config_hash,
        )

    def count_valid_cache(self) -> int:
        """Return count of currently valid cached dispatch batches."""
        return self.store.count_valid_cache_entries(MODULE_NAME)
