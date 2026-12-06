"""Public facade for the on-call duty alert desk inside turnaround drift watch."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from laundry_route_feats.core import DEFAULT_POLICY, LaundrySQLiteStore, stable_config_hash
from laundry_route_feats.plant_schema_catalog.contracts import OperatorGenerationSpec
from laundry_route_feats.turnaround_drift_watch.alert_registry import (
    DutyAlertRegistry,
    run_logical_id,
)
from laundry_route_feats.turnaround_drift_watch.baseline_registry import LoadBaselineRegistry
from laundry_route_feats.turnaround_drift_watch.duty_adjudicator import adjudicate_batch
from laundry_route_feats.turnaround_drift_watch.duty_contracts import (
    BaselineSnapshot,
    DutyRunRecord,
)


def sanitize_receipt_id_part(batch_id: str) -> str:
    """Make a batch id safe to use inside a receipt file name / primary key."""
    out = "".join(ch if (ch.isalnum() or ch in "._-") else "_" for ch in str(batch_id))
    return out[:120] or "unnamed_batch"


@dataclass
class DutyEvaluationResult:
    """Full result of one duty evaluation: adjudication + persisted reconciliation."""

    run: DutyRunRecord
    adjudication: dict[str, Any]
    reconciliation: dict[str, list[dict[str, Any]]]
    baseline: BaselineSnapshot
    generation_ref: dict[str, Any] | None
    created_at: int
    alert_readback: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run": self.run.to_dict(),
            "baseline_ref": self.baseline.to_dict(),
            "generation": self.generation_ref,
            "created_at": self.created_at,
            **self.adjudication,
            "reconciliation": self.reconciliation,
            "alert_readback": {"batch_id": self.run.batch_id, "alerts": self.alert_readback},
        }


class DutyAlertDeskService:
    """Evaluates missing-report-aware load drift and owns alert lifecycle readback."""

    def __init__(self, store: LaundrySQLiteStore, policy: dict[str, Any] | None = None) -> None:
        self.store = store
        self.policy = policy or DEFAULT_POLICY
        self.baselines = LoadBaselineRegistry(store)
        self.registry = DutyAlertRegistry(store)

    # -- baseline resolution -------------------------------------------------

    def _resolve_baseline(self, payload: dict[str, Any]) -> BaselineSnapshot:
        inline = payload.get("baseline")
        if isinstance(inline, BaselineSnapshot):
            self.baselines.register(inline)
            return inline
        if isinstance(inline, dict):
            snapshot = BaselineSnapshot.from_dict(inline)
            self.baselines.register(snapshot)
            return snapshot

        baseline_id = payload.get("baseline_id")
        baseline_version = payload.get("baseline_version")
        if baseline_id is not None:
            return self.baselines.resolve(str(baseline_id), int(baseline_version) if baseline_version is not None else None)

        # Legacy profile-style inline histogram at top level.
        if payload.get("expected_probs") or payload.get("baseline_load_histogram"):
            snapshot = BaselineSnapshot.from_dict(
                {
                    "baseline_id": payload.get("baseline_id", "load_baseline_network"),
                    "version": int(payload.get("baseline_version", 1) or 1),
                    "bin_edges": payload.get("bin_edges", payload.get("load_bin_edges")),
                    "expected_probs": payload.get("expected_probs", payload.get("baseline_load_histogram")),
                    "published_at": payload.get("obs_ts", 0),
                    "source": "payload_profile",
                }
            )
            self.baselines.register(snapshot)
            return snapshot

        return self.baselines.get_active()

    @staticmethod
    def _fallback_generation(policy: dict[str, Any]) -> OperatorGenerationSpec:
        cfg = policy.get("default_generation") or DEFAULT_POLICY["default_generation"]
        params = {
            "feature_bins": int(cfg.get("feature_bins", 10)),
            "dry_clean_weight": float(cfg.get("dry_clean_weight", 0.58)),
            "pressing_weight": float(cfg.get("pressing_weight", 0.42)),
        }
        return OperatorGenerationSpec(
            generation_id=str(cfg.get("generation_id", "gen_202612_v1")),
            version=int(cfg.get("version", 1)),
            effective_from=int(cfg.get("effective_from", 1700000000)),
            effective_to=int(cfg.get("effective_to", 1800000000)),
            config_hash=stable_config_hash(params),
            upstream_digest=stable_config_hash({"seed": "duty_desk"}),
            params=params,
        )

    # -- main entry -----------------------------------------------------------

    def evaluate_batch(
        self,
        payload: dict[str, Any],
        *,
        generation: OperatorGenerationSpec | None = None,
        persist: bool = True,
    ) -> DutyEvaluationResult:
        """Adjudicate one batch snapshot and reconcile the persisted alert registry."""
        if not isinstance(payload, dict):
            raise ValueError("duty batch payload must be a JSON object")
        batch_id = str(payload.get("batch_id") or payload.get("batch") or "UNNAMED_BATCH")
        revision = int(payload.get("revision", payload.get("snapshot_revision", 1)) or 1)
        obs_ts = int(payload.get("obs_ts") or payload.get("observed_at") or 0)
        created_at = int(payload.get("evaluated_at") or payload.get("created_at") or obs_ts or 0)

        baseline = self._resolve_baseline(payload)
        gen = generation or self._fallback_generation(self.policy)

        prior_runs = self.registry.list_runs(batch_id=batch_id, limit=50)
        prior_revisions = {r.revision for r in prior_runs}
        explicit_correction = payload.get("is_correction")
        if explicit_correction is not None:
            is_correction = bool(explicit_correction)
        else:
            is_correction = bool(payload.get("corrections")) or (
                revision > 1 and any(rev < revision for rev in prior_revisions)
            )

        adjudication = adjudicate_batch(
            payload=payload,
            baseline=baseline,
            generation=gen,
            policy=self.policy,
            is_correction=is_correction,
        )

        run_id = str(payload.get("run_id") or run_logical_id(
            batch_id, revision, adjudication.input_digest, baseline.config_hash
        ))
        run = DutyRunRecord(
            run_id=run_id,
            batch_id=batch_id,
            revision=revision,
            snapshot_id=str(payload["snapshot_id"]) if payload.get("snapshot_id") else None,
            obs_ts=obs_ts,
            baseline_id=baseline.baseline_id,
            baseline_version=baseline.version,
            baseline_config_hash=baseline.config_hash,
            generation_id=gen.generation_id,
            input_digest=adjudication.input_digest,
            verdict=adjudication.verdict,
            coverage=adjudication.coverage,
            summary={
                "active_alert_count": len(adjudication.active_items()),
                "pending_confirmation_count": len(adjudication.pending_items()),
                "guardrail_rejection_codes": [g["code"] for g in adjudication.guardrail_rejections],
                "collective_missing": adjudication.coverage["collective_missing"],
            },
            correction_digest=adjudication.correction_digest,
            created_at=created_at,
        )

        if persist:
            reconciliation = self.registry.persist_evaluation(
                run=run,
                items=adjudication.items,
                is_correction=is_correction,
                created_at=created_at,
            )
            alert_readback = [
                rec.to_dict() for rec in self.registry.list_alerts(batch_id=batch_id, limit=500)
            ]
        else:
            reconciliation = {"raised": [], "reaffirmed": [], "withdrawn": [], "cleared": []}
            alert_readback = []

        return DutyEvaluationResult(
            run=run,
            adjudication=adjudication.to_dict(),
            reconciliation=reconciliation,
            baseline=baseline,
            generation_ref=gen.to_dict() if generation is not None else None,
            created_at=created_at,
            alert_readback=alert_readback,
        )

    # -- readback -------------------------------------------------------------

    def list_alerts(self, *, batch_id: str | None = None, status: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        return [r.to_dict() for r in self.registry.list_alerts(batch_id=batch_id, status=status, limit=limit)]

    def get_alert(self, alert_id: str) -> dict[str, Any]:
        return self.registry.get_alert(alert_id).to_dict()

    def list_alert_events(self, alert_id: str) -> list[dict[str, Any]]:
        return self.registry.list_events(alert_id)

    def list_runs(self, *, batch_id: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        return [r.to_dict() for r in self.registry.list_runs(batch_id=batch_id, limit=limit)]
