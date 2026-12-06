"""Contracts for on-call duty alert adjudication under missing/ corrections.

The duty desk turns the safe PSI drift evaluation into scoped值班告警:

* reported plants with overflow-level evidence raise plant-scoped alerts immediately
  (no waiting for factories that never report);
* residual samples against the network-wide baseline are a *diagnostic candidate*
  only while coverage is incomplete -- they must never become a batch-wide alert
  (composition bias would be a false positive);
* a whole commercial district with zero reported plants is marked
  ``PENDING_CONFIRMATION``;
* every run pins one immutable :class:`BaselineSnapshot` so bucketing edges and
  reference ratios always come from the same baseline version, even when a baseline
  swap lands concurrently;
* rerunning the same ``batch_id`` with late corrections reconciles the alert registry:
  overturned ACTIVE alerts are withdrawn (append-only events) and the stable dispatch
  receipt is rewritten to reflect the withdrawal.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from typing import Any

# --- lifecycle / verdict vocabulary (stable wire codes) ---------------------

ALERT_ACTIVE = "ACTIVE"
ALERT_PENDING = "PENDING_CONFIRMATION"
ALERT_WITHDRAWN = "WITHDRAWN"
ALERT_CLEARED = "CLEARED"

VERDICT_HAS_ACTIVE = "HAS_ACTIVE_ALERT"
VERDICT_PENDING = "PENDING_CONFIRMATION"
VERDICT_ALL_CLEAR = "ALL_CLEAR"

EVENT_RAISED = "RAISED"
EVENT_MARKED_PENDING = "MARKED_PENDING"
EVENT_REAFFIRMED = "REAFFIRMED"
EVENT_WITHDRAWN = "WITHDRAWN"
EVENT_CLEARED = "CLEARED"
EVENT_STATUS_CHANGED = "STATUS_CHANGED"

# Alert codes -----------------------------------------------------------------
CODE_OVERFLOW_RISK = "OVERFLOW_RISK"
CODE_COLLECTIVE_MISSING = "COLLECTIVE_MISSING_REPORT"
CODE_ZONE_PENDING = "ZONE_REPORT_MISSING_PENDING_CONFIRMATION"
CODE_BATCH_LOAD_DRIFT = "LOAD_DRIFT"
CODE_ZONE_LOAD_DRIFT = "ZONE_LOAD_DRIFT"

# Guardrail rejection codes (candidates that were deliberately NOT alerted) ---
REJECT_RESIDUAL_VS_NETWORK = "RESIDUAL_PSI_VS_NETWORK_BASELINE_WITH_MISSING"
REJECT_INSUFFICIENT_SAMPLES = "INSUFFICIENT_SAMPLES_FOR_PSI_ALERT"
REJECT_BASELINE_MISMATCH = "BASELINE_CONTRACT_MISMATCH"

CLOSURE_CORRECTED = "CORRECTED_DATA_OVERTURNED"
CLOSURE_RESTORED = "MISSING_REPORT_RESOLVED"
CLOSURE_RERUN = "RERUN_RECONCILED"


@dataclass(frozen=True)
class BaselineSnapshot:
    """Immutable versioned load baseline: bin edges and reference ratios paired."""

    baseline_id: str
    version: int
    bin_edges: tuple[float, ...]
    expected_probs: tuple[float, ...]
    config_hash: str
    published_at: int = 0
    source: str = "inline"

    def __post_init__(self) -> None:
        if len(self.bin_edges) < 2:
            raise ValueError("baseline bin_edges must contain at least two edges")
        if len(self.expected_probs) != len(self.bin_edges) - 1:
            raise ValueError(
                "baseline expected_probs length must equal len(bin_edges)-1 "
                f"(got {len(self.expected_probs)} probs vs {len(self.bin_edges)} edges)"
            )

    @property
    def bin_count(self) -> int:
        return len(self.bin_edges) - 1

    @property
    def ref_sum(self) -> float:
        return sum(max(0.0, float(p)) for p in self.expected_probs)

    def ref_normalized(self) -> tuple[float, ...]:
        total = self.ref_sum
        if total <= 0.0:
            return (1.0 / self.bin_count,) * self.bin_count
        return tuple(max(0.0, float(p)) / total for p in self.expected_probs)

    def ref_dict(self) -> dict[str, Any]:
        return {
            "baseline_id": self.baseline_id,
            "baseline_version": self.version,
            "baseline_config_hash": self.config_hash,
            "published_at": self.published_at,
            "source": self.source,
            "bin_edges": list(self.bin_edges),
            "expected_probs": list(self.expected_probs),
            "bin_count": self.bin_count,
        }

    def to_dict(self) -> dict[str, Any]:
        return self.ref_dict()

    @classmethod
    def from_dict(cls, raw: dict[str, Any], *, fallback_id: str | None = None) -> "BaselineSnapshot":
        edges = tuple(float(x) for x in raw.get("bin_edges", raw.get("load_bin_edges", raw.get("edges", []))))
        probs = tuple(
            float(x)
            for x in raw.get(
                "expected_probs",
                raw.get("baseline_load_histogram", raw.get("reference_probs", raw.get("probs", []))),
            )
        )
        content_hash = hashlib.sha256(
            json.dumps({"edges": list(edges), "probs": list(probs)}, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()[:16]
        # Id-less inline baselines are content-addressed so a tiny test/adhoc baseline
        # never collides with the registered network baseline id+version.
        baseline_id = str(
            raw.get("baseline_id")
            or raw.get("id")
            or fallback_id
            or f"inline_baseline_{content_hash[:12]}"
        )
        version = int(raw.get("version", raw.get("baseline_version", 1)) or 1)
        config_hash = str(
            raw.get("config_hash")
            or raw.get("baseline_config_hash")
            or hashlib.sha256(
                json.dumps(
                    {"baseline_id": baseline_id, "version": version, "edges": list(edges), "probs": list(probs)},
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()[:16]
        )
        return cls(
            baseline_id=baseline_id,
            version=version,
            bin_edges=edges,
            expected_probs=probs,
            config_hash=config_hash,
            published_at=int(raw.get("published_at", raw.get("created_at", 0)) or 0),
            source=str(raw.get("source", "inline")),
        )


@dataclass(frozen=True)
class RosterUnit:
    """One plant that is expected to report for a batch."""

    plant_id: str
    zone_id: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PlantEvidence:
    """Normalized evidence for one roster plant (``is_missing`` when no report arrived)."""

    plant_id: str
    zone_id: str
    is_missing: bool
    weighted_load: float | None = None
    dry_clean_ratio: float | None = None
    pressing_ratio: float | None = None
    slot_capacity_ratio: float | None = None
    telemetry_ts: int | None = None
    fresh: bool = True
    raw_status: str = "reported"
    missing_reason: str | None = None
    correction: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class DutyAlertItem:
    """A single adjudicated duty alert / pending mark for one evaluation run."""

    alert_code: str
    scope_type: str  # "plant" | "zone" | "batch"
    scope_id: str
    severity: str  # critical | alert | warn | info
    status: str  # ACTIVE | PENDING_CONFIRMATION
    message: str
    evidence: dict[str, Any] = field(default_factory=dict)
    zone_id: str | None = None
    plant_id: str | None = None
    alert_id: str | None = None
    baseline_ref: dict[str, Any] = field(default_factory=dict)

    def logical_key(self) -> tuple[str, str, str]:
        return (self.alert_code, self.scope_type, self.scope_id)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        return data


@dataclass(frozen=True)
class DutyAlertRecord:
    """Persisted alert lifecycle row read back from the registry."""

    alert_id: str
    batch_id: str
    alert_code: str
    scope_type: str
    scope_id: str
    zone_id: str | None
    plant_id: str | None
    severity: str
    status: str
    message: str
    evidence: dict[str, Any]
    baseline_id: str
    baseline_version: int
    baseline_config_hash: str
    generation_id: str | None
    first_run_id: str
    first_seen_revision: int
    last_run_id: str
    last_seen_revision: int
    created_at: int
    updated_at: int
    withdrawn_run_id: str | None = None
    withdrawn_at: int | None = None
    closure_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class DutyRunRecord:
    """Persisted evaluation run for one batch snapshot."""

    run_id: str
    batch_id: str
    revision: int
    snapshot_id: str | None
    obs_ts: int
    baseline_id: str
    baseline_version: int
    baseline_config_hash: str
    generation_id: str | None
    input_digest: str
    verdict: str
    coverage: dict[str, Any]
    summary: dict[str, Any]
    correction_digest: str | None
    created_at: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
