"""Standard library ThreadingHTTPServer and pure dispatch router for laundry_route_feats."""

from __future__ import annotations

import argparse
import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from laundry_route_feats.core import LaundryFeatureError
from laundry_route_feats.dispatch_feat_builder import DispatchFeatureInput
from laundry_route_feats.pickup_leak_guard import HistoricalPickupOrder
from laundry_route_feats.pipeline import LaundryFeaturePipeline
from laundry_route_feats.washer_load_encoder import PlantTelemetryRecord
from laundry_route_feats.zone_history_fallback import (
    ZoneHistoricalProfile,
    ZoneHistoryFallbackService,
)

ROUTE_MANIFEST: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "Service liveness and active generation"},
    {"method": "GET", "path": "/routes", "summary": "Available JSON API routes"},
    {"method": "GET", "path": "/api/v1/laundry/generations", "summary": "List operator schema generations"},
    {"method": "POST", "path": "/api/v1/laundry/generations/advance", "summary": "Advance generation and invalidate caches"},
    {"method": "POST", "path": "/api/v1/laundry/plants/encode", "summary": "Encode wash-plant telemetry via Welford normalizer"},
    {"method": "POST", "path": "/api/v1/laundry/leak-guard/audit", "summary": "Filter future-signoff leakage and encode OOF"},
    {"method": "POST", "path": "/api/v1/laundry/drift/evaluate", "summary": "Evaluate safe PSI and slice coverage"},
    {"method": "POST", "path": "/api/v1/laundry/drift/duty-evaluate", "summary": "Adjudicate scoped duty alerts for a missing/correction batch"},
    {"method": "GET", "path": "/api/v1/laundry/drift/duty-alerts", "summary": "Read back persisted duty alerts for a batch"},
    {"method": "GET", "path": "/api/v1/laundry/drift/duty-runs", "summary": "Read back duty evaluation runs for a batch"},
    {"method": "GET", "path": "/api/v1/laundry/drift/duty-alerts/{alert_id}/events", "summary": "Read append-only duty alert lifecycle events"},
    {"method": "POST", "path": "/api/v1/laundry/drift/duty-accept", "summary": "Run cross-zone missing->correction acceptance and readback"},
    {"method": "POST", "path": "/api/v1/laundry/fallback/resolve", "summary": "Resolve timeout/OOD commercial-district fallback"},
    {"method": "POST", "path": "/api/v1/laundry/dispatch/compile", "summary": "Compile end-to-end dispatch feature batch"},
    {"method": "GET", "path": "/api/v1/laundry/receipts", "summary": "List persisted feature receipts"},
    {"method": "GET", "path": "/api/v1/laundry/receipts/{receipt_id}", "summary": "Fetch a single receipt manifest"},
)

DUTY_EVALUATE_PATHS = frozenset(
    {
        "/api/v1/laundry/drift/duty-evaluate",
        "/api/v1/laundry/drift/alerts/evaluate",
        "/api/v1/laundry/duty-alerts/evaluate",
        "/api/v1/laundry/duty/evaluate",
    }
)
DUTY_ALERTS_READ_PATHS = frozenset(
    {
        "/api/v1/laundry/drift/duty-alerts",
        "/api/v1/laundry/drift/alerts",
        "/api/v1/laundry/duty-alerts",
        "/api/v1/laundry/duty/alerts",
    }
)
DUTY_RUNS_READ_PATHS = frozenset(
    {
        "/api/v1/laundry/drift/duty-runs",
        "/api/v1/laundry/duty-runs",
    }
)


class LaundryRouteApp:
    """Testable in-process JSON router backing ThreadingHTTPServer."""

    def __init__(
        self,
        *,
        db_path: str | Path | None = None,
        state_dir: str | Path | None = None,
        sample_dir: str | Path | None = None,
    ) -> None:
        self.pipeline = LaundryFeaturePipeline(
            db_path=db_path,
            state_dir=state_dir,
            sample_dir=sample_dir,
        )

    def dispatch(
        self,
        method: str,
        raw_path: str,
        payload: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Dispatch an HTTP request and return (status_code, json_dict)."""
        parsed = urlparse(raw_path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)
        verb = method.upper()
        body = payload or {}

        try:
            if verb == "GET" and path == "/healthz":
                active = self.pipeline.catalog.get_active_generation()
                return 200, {
                    "status": "ok",
                    "service": "laundry_route_feats",
                    "active_generation_id": active.generation_id,
                    "active_version": active.version,
                }

            if verb == "GET" and path == "/routes":
                return 200, {"routes": list(ROUTE_MANIFEST)}

            if verb == "GET" and path == "/api/v1/laundry/generations":
                active = self.pipeline.catalog.get_active_generation()
                gens = [g.to_dict() for g in self.pipeline.catalog.list_generations()]
                return 200, {"active": active.to_dict(), "generations": gens}

            if verb == "POST" and path == "/api/v1/laundry/generations/advance":
                res = self.pipeline.advance_generation_and_propagate(
                    generation_id=str(body["generation_id"]),
                    expected_version=int(body["expected_version"]),
                    effective_from=int(body["effective_from"]),
                    effective_to=int(body["effective_to"]),
                    params=dict(body.get("params") or {}),
                    upstream_digest=body.get("upstream_digest"),
                    committed_at=int(body.get("committed_at", 1733400100)),
                )
                return 200, res

            if verb == "POST" and path == "/api/v1/laundry/plants/encode":
                obs_ts = int(body.get("obs_ts", 1733400000))
                gen = self.pipeline.catalog.resolve_at(obs_ts)
                records = [PlantTelemetryRecord.from_dict(p) for p in body.get("plants", [])]
                encoded = self.pipeline.encoder.encode_batch(
                    records,
                    gen,
                    use_cache=bool(body.get("use_cache", True)),
                )
                return 200, {
                    "generation_id": gen.generation_id,
                    "encoded_plants": {k: v.to_dict() for k, v in encoded.items()},
                }

            if verb == "POST" and path == "/api/v1/laundry/leak-guard/audit":
                obs_ts = int(body.get("obs_ts", 1733400000))
                lookback_sec = body.get("lookback_sec")
                orders = [HistoricalPickupOrder.from_dict(o) for o in body.get("orders", [])]
                oof, audit = self.pipeline.leak_guard.audit_and_encode_oof(
                    orders,
                    obs_ts,
                    lookback_sec=int(lookback_sec) if lookback_sec is not None else None,
                )
                return 200, {
                    "audit": audit.to_dict(),
                    "oof_samples": [s.to_dict() for s in oof],
                }

            if verb == "POST" and path == "/api/v1/laundry/drift/evaluate":
                obs_ts = int(body.get("obs_ts", 1733400000))
                gen = self.pipeline.catalog.resolve_at(obs_ts)
                raw_slices = body.get("slice_inputs", {})
                slice_inputs = {
                    name: ([int(y) for y in vals["labels"]], [float(s) for s in vals["scores"]])
                    for name, vals in raw_slices.items()
                }
                report = self.pipeline.drift_watch.build_drift_report(
                    expected_probs=[float(x) for x in body.get("expected_probs", [])],
                    observed_values=[float(x) for x in body.get("observed_values", [])],
                    bin_edges=[float(x) for x in body.get("bin_edges", [0.0, 0.5, 1.0, 2.0])],
                    generation=gen,
                    slice_inputs=slice_inputs,
                    obs_ts=obs_ts,
                )
                response = report.to_dict()
                # Optional duty-alert adjudication embedded in the drift evaluation:
                # either an explicit {"duty_batch": {...}} block or a batch-shaped body
                # (batch_id + plants with report/missing state).
                duty_payload = body.get("duty_batch") or body.get("duty")
                if duty_payload is None and ("batch_id" in body or "batch" in body) and isinstance(body.get("plants"), list):
                    duty_payload = body
                if isinstance(duty_payload, dict):
                    duty_result = self.pipeline.run_duty_alert_batch(duty_payload)
                    response["duty_alerts"] = duty_result
                    response["duty_alert_summary"] = {
                        "batch_id": duty_result["run"]["batch_id"],
                        "run_id": duty_result["run"]["run_id"],
                        "verdict": duty_result["verdict"],
                        "baseline_ref": duty_result["baseline_ref"],
                        "active_alert_ids": duty_result["active_alert_ids"],
                        "withdrawn": duty_result["reconciliation"]["withdrawn"],
                        "cleared": duty_result["reconciliation"]["cleared"],
                        "receipt_id": duty_result.get("receipt", {}).get("receipt_id"),
                    }
                return 200, response

            if verb == "POST" and path in DUTY_EVALUATE_PATHS:
                return 200, self.pipeline.run_duty_alert_batch(body)

            if verb == "POST" and path in (
                "/api/v1/laundry/drift/duty-accept",
                "/api/v1/laundry/duty-accept",
            ):
                from laundry_route_feats.turnaround_drift_watch.duty_scenario import (
                    load_duty_scenario,
                    run_duty_scenario_acceptance,
                )

                scenario = body.get("scenario")
                if scenario is None:
                    scenario_path = body.get("scenario_path")
                    scenario = load_duty_scenario(scenario_path) if scenario_path else None
                if scenario is None:
                    return 422, {
                        "error": "INVALID_PAYLOAD",
                        "message": "duty-accept requires 'scenario' object or 'scenario_path'.",
                    }
                report = run_duty_scenario_acceptance(self.pipeline, scenario=scenario)
                return (200 if report["ok"] else 409), report

            if verb == "GET" and path in DUTY_ALERTS_READ_PATHS:
                batch_id = (query.get("batch_id") or [body.get("batch_id") if isinstance(body, dict) else None])[0]
                status = (query.get("status") or [None])[0]
                limit = int((query.get("limit") or ["200"])[0])
                if not batch_id:
                    return 422, {"error": "INVALID_PAYLOAD", "message": "query parameter 'batch_id' is required."}
                return 200, {
                    "batch_id": batch_id,
                    "status": status,
                    "alerts": self.pipeline.duty_desk.list_alerts(
                        batch_id=str(batch_id), status=status, limit=limit
                    ),
                }

            if verb == "GET" and path in DUTY_RUNS_READ_PATHS:
                batch_id = (query.get("batch_id") or [None])[0]
                limit = int((query.get("limit") or ["20"])[0])
                return 200, {
                    "batch_id": batch_id,
                    "runs": self.pipeline.duty_desk.list_runs(batch_id=batch_id, limit=limit),
                }

            if verb == "GET" and path.startswith("/api/v1/laundry/drift/duty-alerts/") and path.endswith("/events"):
                alert_id = path.split("/")[6]
                return 200, {
                    "alert_id": alert_id,
                    "events": self.pipeline.duty_desk.list_alert_events(alert_id),
                }

            if verb == "POST" and path == "/api/v1/laundry/fallback/resolve":
                zone_id = str(body["zone_id"])
                raw_profiles = body.get("zone_profiles", {})
                profiles = {
                    zid: ZoneHistoricalProfile.from_dict(zid, cfg)
                    for zid, cfg in raw_profiles.items()
                }
                svc = ZoneHistoryFallbackService(profiles=profiles, policy=self.pipeline.policy)
                decision = svc.resolve_feature_fallback(
                    request_id=str(body["request_id"]),
                    zone_id=zone_id,
                    obs_ts=int(body["obs_ts"]),
                    telemetry_ts=int(body["telemetry_ts"]) if body.get("telemetry_ts") is not None else None,
                    dry_clean_ratio=float(body["dry_clean_ratio"]) if body.get("dry_clean_ratio") is not None else None,
                    pressing_ratio=float(body["pressing_ratio"]) if body.get("pressing_ratio") is not None else None,
                    slot_capacity_ratio=float(body["slot_capacity_ratio"]) if body.get("slot_capacity_ratio") is not None else None,
                    slot_count=int(body.get("slot_count", 0)),
                    distance_km=float(body.get("distance_km", 4.0)),
                    raw_logit=float(body.get("raw_logit", 0.0)),
                    causal_on_time_prior=float(body.get("causal_on_time_prior", 0.80)),
                )
                return 200, decision.to_dict()

            if verb == "POST" and path == "/api/v1/laundry/dispatch/compile":
                if "items" in body:
                    obs_ts = int(body.get("obs_ts", 1733400000))
                    gen = self.pipeline.catalog.resolve_at(obs_ts)
                    items = [
                        DispatchFeatureInput(
                            request_id=str(it["request_id"]),
                            plant_id=str(it["plant_id"]),
                            zone_id=str(it["zone_id"]),
                            slot_bucket=str(it.get("slot_bucket", "morning")),
                            garment_tier=str(it.get("garment_tier", "suit")),
                            obs_ts=int(it.get("obs_ts", obs_ts)),
                            slot_vector=tuple(float(v) for v in it.get("slot_vector", [])),
                            dry_clean_ratio=float(it["dry_clean_ratio"]),
                            pressing_ratio=float(it["pressing_ratio"]),
                            slot_capacity_ratio=float(it["slot_capacity_ratio"]),
                            on_time_prior=float(it["on_time_prior"]),
                            calibrated_confidence=float(it.get("calibrated_confidence", 0.75)),
                            load_z_score=float(it.get("load_z_score", 0.0)),
                            fallback_triggered=bool(it.get("fallback_triggered", False)),
                            fallback_reason=str(it.get("fallback_reason", "LIVE_TELEMETRY_OK")),
                        )
                        for it in body["items"]
                    ]
                    batch = self.pipeline.builder.compile_batch(items, gen)
                    parity = self.pipeline.builder.verify_batch_invariance(items, gen)
                    return 200, {
                        "compiled_batch": batch.to_dict(),
                        "batch_parity": parity.to_dict(),
                    }

                res = self.pipeline.run_dispatch_batch(
                    telemetry_payload=body.get("telemetry"),
                    orders_payload=body.get("orders"),
                    profiles_payload=body.get("profiles"),
                    obs_ts=int(body["obs_ts"]) if body.get("obs_ts") is not None else None,
                    use_cache=bool(body.get("use_cache", True)),
                    duty_payload=body.get("duty_batch") or body.get("duty"),
                )
                return 200, res

            if verb == "GET" and path == "/api/v1/laundry/receipts":
                items = [r.to_dict() for r in self.pipeline.receipts.list_receipts()]
                return 200, {"receipts": items}

            if verb == "GET" and path.startswith("/api/v1/laundry/receipts/"):
                receipt_id = path.split("/")[-1]
                receipt = self.pipeline.receipts.get_receipt(receipt_id)
                return 200, receipt.to_dict()

            return 404, {"error": "ROUTE_NOT_FOUND", "message": f"Unknown route: {verb} {path}"}
        except LaundryFeatureError as exc:
            return exc.status_code, exc.to_dict()
        except (KeyError, TypeError, ValueError) as exc:
            return 422, {"error": "INVALID_PAYLOAD", "message": str(exc)}


def create_app(
    *,
    db_path: str | Path | None = None,
    state_dir: str | Path | None = None,
    sample_dir: str | Path | None = None,
) -> LaundryRouteApp:
    """Factory returning an in-process LaundryRouteApp instance."""
    return LaundryRouteApp(db_path=db_path, state_dir=state_dir, sample_dir=sample_dir)


def _make_handler(app: LaundryRouteApp) -> type[BaseHTTPRequestHandler]:
    class LaundryHTTPHandler(BaseHTTPRequestHandler):
        def _send_json(self, status_code: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(HTTPStatus(status_code))
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            status_code, body = app.dispatch("GET", self.path, None)
            self._send_json(status_code, body)

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw_bytes = self.rfile.read(length) if length > 0 else b"{}"
            try:
                payload = json.loads(raw_bytes.decode("utf-8") or "{}")
            except json.JSONDecodeError as exc:
                self._send_json(400, {"error": "MALFORMED_JSON", "message": str(exc)})
                return
            status_code, body = app.dispatch("POST", self.path, payload)
            self._send_json(status_code, body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
            return

    return LaundryHTTPHandler


def serve(
    *,
    host: str = "0.0.0.0",
    port: int = 8000,
    db_path: str | Path | None = None,
    state_dir: str | Path | None = None,
    sample_dir: str | Path | None = None,
) -> None:
    """Start ThreadingHTTPServer bound to host:port."""
    app = create_app(db_path=db_path, state_dir=state_dir, sample_dir=sample_dir)
    server = ThreadingHTTPServer((host, port), _make_handler(app))
    try:
        server.serve_forever()
    finally:
        server.server_close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run laundry_route_feats HTTP API server")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--db-path", default=None)
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--sample-dir", default=None)
    args = parser.parse_args()
    serve(
        host=args.host,
        port=args.port,
        db_path=args.db_path,
        state_dir=args.state_dir,
        sample_dir=args.sample_dir,
    )


if __name__ == "__main__":
    main()
