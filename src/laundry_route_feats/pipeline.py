"""End-to-end orchestration pipeline uniting the 7 laundry route feature subpackages."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from laundry_route_feats.core import (
    DEFAULT_POLICY,
    LaundryFeatureError,
    LaundrySQLiteStore,
    load_policy_config,
)
from laundry_route_feats.dispatch_feat_builder import (
    DispatchFeatBuilderService,
    DispatchFeatureInput,
)
from laundry_route_feats.laundry_feat_receipt import (
    CacheInvalidationRecord,
    LaundryFeatReceiptService,
)
from laundry_route_feats.pickup_leak_guard import (
    HistoricalPickupOrder,
    PickupLeakGuardService,
)
from laundry_route_feats.plant_schema_catalog import (
    GenerationAdvanceResult,
    OperatorGenerationSpec,
    PlantSchemaCatalogService,
)
from laundry_route_feats.turnaround_drift_watch import (
    DutyAlertDeskService,
    TurnaroundDriftWatchService,
    sanitize_receipt_id_part,
)
from laundry_route_feats.washer_load_encoder import (
    PlantTelemetryRecord,
    WasherLoadEncoderService,
)
from laundry_route_feats.zone_history_fallback import (
    ZoneHistoricalProfile,
    ZoneHistoryFallbackService,
)


def default_sample_dir() -> Path:
    """Return the repository sample_data directory."""
    return Path(__file__).resolve().parents[2] / "sample_data"


def load_sample_bundle(sample_dir: str | Path | None = None) -> dict[str, Any]:
    """Load the three sample JSON datasets from sample_data/."""
    root = Path(sample_dir) if sample_dir is not None else default_sample_dir()
    telemetry_path = root / "wash_plant_telemetry.json"
    orders_path = root / "pickup_order_stream.json"
    profiles_path = root / "zone_historical_profiles.json"
    for p in (telemetry_path, orders_path, profiles_path):
        if not p.is_file():
            raise LaundryFeatureError(
                "SAMPLE_DATA_MISSING",
                f"Required sample dataset not found: {p}",
                status_code=404,
            )
    return {
        "telemetry": json.loads(telemetry_path.read_text(encoding="utf-8")),
        "orders": json.loads(orders_path.read_text(encoding="utf-8")),
        "profiles": json.loads(profiles_path.read_text(encoding="utf-8")),
    }


def _parse_profiles(profiles_payload: dict[str, Any]) -> dict[str, ZoneHistoricalProfile]:
    raw_zones = profiles_payload.get("zone_profiles", {})
    return {
        zone_id: ZoneHistoricalProfile.from_dict(zone_id, cfg)
        for zone_id, cfg in raw_zones.items()
    }


class LaundryFeaturePipeline:
    """Coordinates schema catalog, encoders, anti-leakage guard, drift monitor, fallback, builder, and receipts."""

    def __init__(
        self,
        *,
        db_path: str | Path | None = None,
        state_dir: str | Path | None = None,
        policy: dict[str, Any] | None = None,
        sample_dir: str | Path | None = None,
    ) -> None:
        self.policy = policy or load_policy_config()
        self.store = LaundrySQLiteStore(db_path=db_path)
        self.sample_dir = Path(sample_dir) if sample_dir is not None else default_sample_dir()

        self.catalog = PlantSchemaCatalogService(self.store, policy=self.policy)
        self.encoder = WasherLoadEncoderService(self.store, policy=self.policy)
        self.leak_guard = PickupLeakGuardService(policy=self.policy)
        self.drift_watch = TurnaroundDriftWatchService(self.store, policy=self.policy)
        self.duty_desk = DutyAlertDeskService(self.store, policy=self.policy)
        self.builder = DispatchFeatBuilderService(self.store, policy=self.policy)
        self.receipts = LaundryFeatReceiptService(self.store, state_dir=state_dir)

        self.catalog.ensure_seeded()

    def advance_generation_and_propagate(
        self,
        *,
        generation_id: str,
        expected_version: int,
        effective_from: int,
        effective_to: int,
        params: dict[str, Any],
        upstream_digest: str | None = None,
        committed_at: int = 1733400100,
    ) -> dict[str, Any]:
        """Advance operator generation and propagate cache invalidations across M2, M4, M6, and M7."""
        advance_res: GenerationAdvanceResult = self.catalog.advance_generation(
            generation_id=generation_id,
            expected_version=expected_version,
            effective_from=effective_from,
            effective_to=effective_to,
            params=params,
            upstream_digest=upstream_digest,
            committed_at=committed_at,
        )
        active_gen: OperatorGenerationSpec = advance_res.active_generation

        inv_encoder = self.encoder.invalidate_stale_cache(active_gen)
        inv_drift = self.drift_watch.invalidate_stale_cache(active_gen)
        inv_builder = self.builder.invalidate_stale_cache(active_gen)

        inv_records = (
            CacheInvalidationRecord("washer_load_encoder", inv_encoder, self.encoder.count_valid_cache()),
            CacheInvalidationRecord("turnaround_drift_watch", inv_drift, self.drift_watch.count_valid_cache()),
            CacheInvalidationRecord("dispatch_feat_builder", inv_builder, self.builder.count_valid_cache()),
        )

        receipt = self.receipts.record_receipt(
            generation=active_gen,
            obs_ts=committed_at,
            batch_size=0,
            invalidation_records=inv_records,
            leak_rejected_count=0,
            fallback_count=0,
            batch_parity_max_diff=0.0,
            psi_status="GENERATION_PROPAGATED",
            created_at=committed_at,
            details={
                "event": "generation_advance",
                "previous_generation_id": advance_res.previous_generation_id,
                "previous_version": advance_res.previous_version,
            },
        )
        return {
            "advance": advance_res.to_dict(),
            "invalidation_records": [r.to_dict() for r in inv_records],
            "receipt": receipt.to_dict(),
        }

    def run_duty_alert_batch(
        self,
        duty_payload: dict[str, Any],
        *,
        record_receipt: bool = True,
    ) -> dict[str, Any]:
        """Adjudicate one missing-report/correction batch and persist duty alerts + receipt.

        The receipt id is stable per ``batch_id`` (``rcpt_duty_<batch_id>``), so rerunning
        the same batch with late corrections upserts the same dispatch receipt and its
        manifest explicitly records the withdrawn alerts.
        """
        payload = dict(duty_payload)
        batch_id = str(payload.get("batch_id") or payload.get("batch") or "UNNAMED_BATCH")
        obs_ts = int(payload.get("obs_ts") or payload.get("evaluated_at") or 1733400000)
        generation = self.catalog.resolve_at(obs_ts)

        result = self.duty_desk.evaluate_batch(payload, generation=generation)
        out = result.to_dict()

        receipt_dict: dict[str, Any] | None = None
        if record_receipt:
            psi_status_map = {
                "HAS_ACTIVE_ALERT": "DUTY_HAS_ACTIVE_ALERT",
                "PENDING_CONFIRMATION": "DUTY_PENDING_CONFIRMATION",
                "ALL_CLEAR": "DUTY_ALL_CLEAR",
            }
            recon = out["reconciliation"]

            def _closure_brief(record: dict[str, Any]) -> dict[str, Any]:
                return {
                    "alert_id": record["alert_id"],
                    "alert_code": record["alert_code"],
                    "scope_type": record["scope_type"],
                    "scope_id": record["scope_id"],
                    "status": record["status"],
                    "closure_reason": record.get("closure_reason"),
                    "withdrawn_run_id": record.get("withdrawn_run_id"),
                }

            duty_details = {
                "event": "duty_alert_evaluation",
                "batch_id": batch_id,
                "run_id": result.run.run_id,
                "revision": result.run.revision,
                "verdict": result.run.verdict,
                "baseline_ref": out["baseline_ref"],
                "coverage": out["coverage"],
                "raised": [a["alert_id"] for a in recon["raised"]],
                "reaffirmed": [a["alert_id"] for a in recon["reaffirmed"]],
                "withdrawn": [_closure_brief(a) for a in recon["withdrawn"]],
                "cleared": [_closure_brief(a) for a in recon["cleared"]],
                "active_alert_ids": out["active_alert_ids"],
                "pending_confirmation": out["pending_confirmation"],
                "guardrail_rejections": out["guardrail_rejections"],
                "alert_readback": out["alert_readback"]["alerts"],
            }
            receipt_id = str(payload.get("receipt_id") or f"rcpt_duty_{sanitize_receipt_id_part(batch_id)}")
            receipt = self.receipts.record_receipt(
                generation=generation,
                obs_ts=obs_ts,
                batch_size=int(out["coverage"]["total_plants"]),
                invalidation_records=(),
                leak_rejected_count=0,
                fallback_count=0,
                batch_parity_max_diff=0.0,
                psi_status=psi_status_map[result.run.verdict],
                created_at=int(payload.get("evaluated_at") or obs_ts),
                receipt_id=receipt_id,
                details={"duty": duty_details},
            )
            receipt_dict = receipt.to_dict()
            out["receipt"] = receipt_dict
        return out

    def run_dispatch_batch(
        self,
        *,
        telemetry_payload: dict[str, Any] | None = None,
        orders_payload: dict[str, Any] | None = None,
        profiles_payload: dict[str, Any] | None = None,
        obs_ts: int | None = None,
        use_cache: bool = True,
        duty_payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Execute the full 7-module dispatch feature compilation pipeline."""
        if telemetry_payload is None or orders_payload is None or profiles_payload is None:
            bundle = load_sample_bundle(self.sample_dir)
            telemetry_payload = telemetry_payload or bundle["telemetry"]
            orders_payload = orders_payload or bundle["orders"]
            profiles_payload = profiles_payload or bundle["profiles"]

        effective_ts = int(
            obs_ts
            if obs_ts is not None
            else orders_payload.get("obs_ts", telemetry_payload.get("obs_ts", 1733400000))
        )
        generation = self.catalog.resolve_at(effective_ts)

        plant_records = [
            PlantTelemetryRecord.from_dict(item)
            for item in telemetry_payload.get("plants", [])
        ]
        encoded_plants = self.encoder.encode_batch(plant_records, generation, use_cache=use_cache)

        raw_orders = [
            HistoricalPickupOrder.from_dict(item)
            for item in orders_payload.get("historical_orders", [])
        ]
        lookback_sec = int(orders_payload.get("lookback_sec", self.policy.get("lookback_sec", 86400)))
        oof_samples, leak_audit = self.leak_guard.audit_and_encode_oof(
            raw_orders,
            effective_ts,
            lookback_sec=lookback_sec,
        )
        causal_orders, _ = self.leak_guard.filter_causal_window(
            raw_orders,
            effective_ts,
            lookback_sec=lookback_sec,
        )

        # Build drift evaluation slices from strictly causal orders + empty/degenerate slice checks.
        zone_slice_inputs: dict[str, tuple[list[int], list[float]]] = {}
        oof_by_id = {s.order_id: s for s in oof_samples}
        for order in causal_orders:
            labels, scores = zone_slice_inputs.setdefault(order.zone_id, ([], []))
            labels.append(order.on_time)
            scores.append(oof_by_id[order.order_id].oof_on_time_rate)
        zone_slice_inputs.setdefault("CBD_EMPTY_ZONE", ([], []))

        observed_loads = [enc.weighted_plant_load for enc in encoded_plants.values()]
        drift_report = self.drift_watch.build_drift_report(
            expected_probs=profiles_payload.get("baseline_load_histogram", []),
            observed_values=observed_loads,
            bin_edges=profiles_payload.get("load_bin_edges", [0.0, 0.5, 1.0, 2.0]),
            generation=generation,
            slice_inputs=zone_slice_inputs,
            obs_ts=effective_ts,
        )

        profiles = _parse_profiles(profiles_payload)
        fallback_service = ZoneHistoryFallbackService(profiles=profiles, policy=self.policy)
        cal_pairs = profiles_payload.get("calibration_validation_pairs", [])
        calibration_summary = fallback_service.verify_calibration_gain(
            [float(p["raw_logit"]) for p in cal_pairs],
            [int(p["label"]) for p in cal_pairs],
        )

        requests = orders_payload.get("dispatch_requests", [])
        compiled_inputs: list[DispatchFeatureInput] = []
        fallback_decisions = []
        for req in requests:
            plant_id = str(req["plant_id"])
            zone_id = str(req["zone_id"])
            slot_bucket = str(req["slot_bucket"])
            garment_tier = str(req["garment_tier"])
            req_ts = int(req.get("obs_ts", effective_ts))
            distance_km = float(req.get("distance_km", 4.0))

            prior, _ = self.leak_guard.query_serving_prior(
                raw_orders,
                req_ts,
                zone_id=zone_id,
                slot_bucket=slot_bucket,
                garment_tier=garment_tier,
                lookback_sec=lookback_sec,
            )

            enc = encoded_plants.get(plant_id)
            raw_rec = next((r for r in plant_records if r.plant_id == plant_id), None)
            decision = fallback_service.resolve_feature_fallback(
                request_id=str(req["request_id"]),
                zone_id=zone_id,
                obs_ts=req_ts,
                telemetry_ts=enc.telemetry_ts if enc else None,
                dry_clean_ratio=enc.dry_clean_ratio if enc else None,
                pressing_ratio=enc.pressing_ratio if enc else None,
                slot_capacity_ratio=enc.slot_capacity_ratio if enc else None,
                slot_count=len(enc.slot_vector) if enc else 0,
                distance_km=distance_km,
                raw_logit=raw_rec.raw_logit if raw_rec else 0.0,
                causal_on_time_prior=prior.prior_on_time_rate,
            )
            fallback_decisions.append(decision)
            compiled_inputs.append(
                DispatchFeatureInput(
                    request_id=str(req["request_id"]),
                    plant_id=plant_id,
                    zone_id=zone_id,
                    slot_bucket=slot_bucket,
                    garment_tier=garment_tier,
                    obs_ts=req_ts,
                    slot_vector=enc.slot_vector if enc else (),
                    dry_clean_ratio=decision.resolved_dry_clean_ratio,
                    pressing_ratio=decision.resolved_pressing_ratio,
                    slot_capacity_ratio=decision.resolved_slot_capacity_ratio,
                    on_time_prior=decision.resolved_on_time_prior,
                    calibrated_confidence=decision.calibrated_confidence,
                    load_z_score=enc.load_z_score if enc else 0.0,
                    fallback_triggered=decision.fallback_triggered,
                    fallback_reason=decision.reason_code,
                )
            )

        compiled_batch = self.builder.compile_batch(compiled_inputs, generation, use_cache=use_cache)
        parity_report = self.builder.verify_batch_invariance(compiled_inputs, generation)

        duty_result = None
        if duty_payload is not None:
            duty_result = self.run_duty_alert_batch(duty_payload)

        inv_records = (
            CacheInvalidationRecord("washer_load_encoder", 0, self.encoder.count_valid_cache()),
            CacheInvalidationRecord("turnaround_drift_watch", 0, self.drift_watch.count_valid_cache()),
            CacheInvalidationRecord("dispatch_feat_builder", 0, self.builder.count_valid_cache()),
        )
        fallback_count = sum(1 for d in fallback_decisions if d.fallback_triggered)
        receipt = self.receipts.record_receipt(
            generation=generation,
            obs_ts=effective_ts,
            batch_size=compiled_batch.batch_size,
            invalidation_records=inv_records,
            leak_rejected_count=leak_audit.total_rejected,
            fallback_count=fallback_count,
            batch_parity_max_diff=parity_report.max_abs_diff,
            psi_status=drift_report.psi_report.status_code,
            created_at=effective_ts,
            details={
                "event": "dispatch_batch_compile",
                "ece_improved": calibration_summary.ece_improved,
            },
        )

        return {
            "generation": generation.to_dict(),
            "encoded_plants": {k: v.to_dict() for k, v in encoded_plants.items()},
            "leak_audit": leak_audit.to_dict(),
            "oof_sample_count": len(oof_samples),
            "drift_report": drift_report.to_dict(),
            "calibration_summary": calibration_summary.to_dict(),
            "fallback_decisions": [d.to_dict() for d in fallback_decisions],
            "compiled_batch": compiled_batch.to_dict(),
            "batch_parity": parity_report.to_dict(),
            "receipt": receipt.to_dict(),
            **({"duty_alerts": duty_result} if duty_result is not None else {}),
        }

    def run_degraded_scenario(self) -> dict[str, Any]:
        """Run demo dispatch plus generation advance propagation to verify all trap safeguards."""
        baseline = self.run_dispatch_batch(use_cache=True)
        active = self.catalog.get_active_generation()
        next_gen_id = f"{active.generation_id}_v{active.version + 1}"
        propagation = self.advance_generation_and_propagate(
            generation_id=next_gen_id,
            expected_version=active.version,
            effective_from=active.effective_from,
            effective_to=active.effective_to,
            params={
                "feature_bins": int(active.params.get("feature_bins", 10)) + 2,
                "dry_clean_weight": 0.65,
                "pressing_weight": 0.35,
            },
            committed_at=1733400200,
        )
        recompiled = self.run_dispatch_batch(use_cache=True)
        return {
            "baseline_summary": {
                "generation_id": baseline["generation"]["generation_id"],
                "leak_rejected_count": baseline["leak_audit"]["total_rejected"],
                "fallback_count": sum(1 for d in baseline["fallback_decisions"] if d["fallback_triggered"]),
                "batch_parity_max_diff": baseline["batch_parity"]["max_abs_diff"],
                "psi_status": baseline["drift_report"]["psi_report"]["status_code"],
                "degenerate_slices": [
                    s["slice_name"]
                    for s in baseline["drift_report"]["slice_metrics"]
                    if s["status_code"] != "OK"
                ],
            },
            "propagation": propagation,
            "recompiled_generation_id": recompiled["generation"]["generation_id"],
            "recompiled_cache_hits": sum(1 for item in recompiled["compiled_batch"]["items"] if item["cache_hit"]),
        }
