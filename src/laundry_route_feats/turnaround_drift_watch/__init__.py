"""Turnaround feature drift monitor, degenerate bucket guard, and duty alert desk."""

from laundry_route_feats.turnaround_drift_watch.baseline_registry import LoadBaselineRegistry
from laundry_route_feats.turnaround_drift_watch.alert_registry import DutyAlertRegistry, alert_logical_id
from laundry_route_feats.turnaround_drift_watch.contracts import (
    CoverageMetrics,
    DriftSliceReport,
    PSIReport,
)
from laundry_route_feats.turnaround_drift_watch.duty_contracts import (
    ALERT_ACTIVE,
    ALERT_CLEARED,
    ALERT_PENDING,
    ALERT_WITHDRAWN,
    BaselineSnapshot,
    DutyAlertItem,
    DutyAlertRecord,
    DutyRunRecord,
    VERDICT_ALL_CLEAR,
    VERDICT_HAS_ACTIVE,
    VERDICT_PENDING,
)
from laundry_route_feats.turnaround_drift_watch.duty_service import (
    DutyAlertDeskService,
    DutyEvaluationResult,
    sanitize_receipt_id_part,
)
from laundry_route_feats.turnaround_drift_watch.service import TurnaroundDriftWatchService

__all__ = [
    "CoverageMetrics",
    "DriftSliceReport",
    "PSIReport",
    "TurnaroundDriftWatchService",
    # Duty alert desk
    "DutyAlertDeskService",
    "DutyEvaluationResult",
    "DutyAlertRegistry",
    "DutyAlertItem",
    "DutyAlertRecord",
    "DutyRunRecord",
    "LoadBaselineRegistry",
    "BaselineSnapshot",
    "alert_logical_id",
    "sanitize_receipt_id_part",
    "ALERT_ACTIVE",
    "ALERT_PENDING",
    "ALERT_WITHDRAWN",
    "ALERT_CLEARED",
    "VERDICT_HAS_ACTIVE",
    "VERDICT_PENDING",
    "VERDICT_ALL_CLEAR",
]
