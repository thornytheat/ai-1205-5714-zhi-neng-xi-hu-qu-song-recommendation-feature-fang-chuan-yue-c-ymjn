"""Public service facade for turnaround drift and degenerate bucket monitoring."""

from __future__ import annotations

from typing import Any, Sequence

from laundry_route_feats.core import DEFAULT_POLICY, LaundrySQLiteStore
from laundry_route_feats.plant_schema_catalog.contracts import OperatorGenerationSpec
from laundry_route_feats.turnaround_drift_watch.contracts import (
    CoverageMetrics,
    DriftSliceReport,
    PSIReport,
)
from laundry_route_feats.turnaround_drift_watch.drift_monitor import (
    MODULE_NAME,
    DriftBaselineCache,
    compute_bucket_psi,
    evaluate_slice_coverage,
)


class TurnaroundDriftWatchService:
    """Evaluates load distribution shift and safe slice metrics across commercial districts."""

    def __init__(self, store: LaundrySQLiteStore, policy: dict[str, Any] | None = None) -> None:
        self.store = store
        self.policy = policy or DEFAULT_POLICY
        self.cache = DriftBaselineCache(store)
        self.floor_eps = float(self.policy.get("psi_floor_eps", 1e-6))
        self.warn_thresh = float(self.policy.get("psi_warn_threshold", 0.15))
        self.alert_thresh = float(self.policy.get("psi_alert_threshold", 0.25))

    def evaluate_load_drift(
        self,
        *,
        expected_probs: Sequence[float],
        observed_values: Sequence[float],
        bin_edges: Sequence[float],
        generation: OperatorGenerationSpec,
        slice_tag: str = "global",
        obs_ts: int = 1733400000,
        use_cache: bool = True,
    ) -> PSIReport:
        """Compute PSI drift safely with generation-scoped caching."""
        cache_key = self.cache.make_key(generation, slice_tag, observed_values)
        if use_cache:
            cached = self.cache.get(cache_key, generation)
            if cached is not None:
                return cached

        report = compute_bucket_psi(
            expected_probs,
            observed_values,
            bin_edges,
            generation,
            floor_eps=self.floor_eps,
            warn_thresh=self.warn_thresh,
            alert_thresh=self.alert_thresh,
        )
        if use_cache:
            self.cache.put(cache_key, report, generation, created_at=obs_ts)
        return report

    def evaluate_zone_slices(
        self,
        slice_inputs: dict[str, tuple[Sequence[int], Sequence[float]]],
        *,
        score_threshold: float = 0.5,
    ) -> list[CoverageMetrics]:
        """Evaluate coverage/PR-AUC metrics for each zone slice without 0/0 crashes."""
        return [
            evaluate_slice_coverage(name, labels, scores, score_threshold=score_threshold)
            for name, (labels, scores) in sorted(slice_inputs.items())
        ]

    def build_drift_report(
        self,
        *,
        expected_probs: Sequence[float],
        observed_values: Sequence[float],
        bin_edges: Sequence[float],
        generation: OperatorGenerationSpec,
        slice_inputs: dict[str, tuple[Sequence[int], Sequence[float]]],
        obs_ts: int = 1733400000,
    ) -> DriftSliceReport:
        """Produce combined PSI drift and zone slice coverage report."""
        psi = self.evaluate_load_drift(
            expected_probs=expected_probs,
            observed_values=observed_values,
            bin_edges=bin_edges,
            generation=generation,
            obs_ts=obs_ts,
        )
        slices = tuple(self.evaluate_zone_slices(slice_inputs))
        return DriftSliceReport(psi_report=psi, slice_metrics=slices)

    def invalidate_stale_cache(self, active_generation: OperatorGenerationSpec | None = None) -> int:
        """Invalidate cached drift reports when operator generation advances."""
        if active_generation is None:
            return self.store.invalidate_module_cache(MODULE_NAME)
        return self.store.invalidate_module_cache(
            MODULE_NAME,
            keep_generation_id=active_generation.generation_id,
            keep_config_hash=active_generation.config_hash,
        )

    def count_valid_cache(self) -> int:
        """Count valid cached drift evaluations."""
        return self.store.count_valid_cache_entries(MODULE_NAME)
