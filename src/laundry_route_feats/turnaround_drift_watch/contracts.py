"""Contracts for turnaround feature drift monitoring and degenerate bucket evaluation."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class PSIReport:
    """Population Stability Index summary with explicit empty/degenerate bucket status."""

    status_code: str
    generation_id: str
    config_hash: str
    sample_count: int
    bin_count: int
    empty_bin_count: int
    psi_value: float | None
    severity: str
    observed_distribution: tuple[float, ...] = field(default_factory=tuple)
    cache_hit: bool = False

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["observed_distribution"] = list(self.observed_distribution)
        return data


@dataclass(frozen=True)
class CoverageMetrics:
    """Safe slice classification metrics avoiding 0/0 crashes on degenerate label distributions."""

    slice_name: str
    status_code: str
    total_count: int
    positive_count: int
    negative_count: int
    positive_rate: float | None
    precision: float | None
    recall: float | None
    f1_score: float | None
    pr_auc_proxy: float | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class DriftSliceReport:
    """Combined PSI drift and slice coverage report."""

    psi_report: PSIReport
    slice_metrics: tuple[CoverageMetrics, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "psi_report": self.psi_report.to_dict(),
            "slice_metrics": [m.to_dict() for m in self.slice_metrics],
        }
