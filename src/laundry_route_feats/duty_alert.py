"""Top-level convenience entry for the laundry dispatch duty alert desk.

The canonical implementation lives in
:mod:`laundry_route_feats.turnaround_drift_watch`; this module re-exports the
duty-alert public surface so acceptance harnesses can import it directly.
"""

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

__all__ = [
    "DutyAlertDeskService",
    "DutyEvaluationResult",
    "DutyAlertItem",
    "DutyAlertRecord",
    "DutyRunRecord",
    "BaselineSnapshot",
    "sanitize_receipt_id_part",
    "ALERT_ACTIVE",
    "ALERT_PENDING",
    "ALERT_WITHDRAWN",
    "ALERT_CLEARED",
    "VERDICT_HAS_ACTIVE",
    "VERDICT_PENDING",
    "VERDICT_ALL_CLEAR",
]
