"""Cross-zone missing-then-corrected acceptance scenario for the duty alert desk.

Runs the same ``batch_id`` through the initial missing-report snapshot and the late
correction rerun, swaps the active baseline between the two evaluations to prove
single-version pinning, then reads alerts and the dispatch receipt back from SQLite /
atomic JSON manifest. Used by ``scripts/accept_duty_alert.py``, the CLI
``duty-accept`` command, and the unit acceptance test.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from laundry_route_feats.turnaround_drift_watch.duty_contracts import BaselineSnapshot


def default_duty_scenario_path() -> Path:
    return Path(__file__).resolve().parents[3] / "sample_data" / "duty_alert_cross_zone_batch.json"


def load_duty_scenario(path: str | Path | None = None) -> dict[str, Any]:
    target = Path(path) if path is not None else default_duty_scenario_path()
    return json.loads(target.read_text(encoding="utf-8"))


def _check(checks: list[dict[str, Any]], name: str, passed: bool, detail: Any = "") -> bool:
    checks.append({"name": name, "passed": bool(passed), "detail": detail})
    return bool(passed)


def run_duty_scenario_acceptance(
    pipeline: Any,
    scenario: dict[str, Any] | None = None,
    *,
    scenario_path: str | Path | None = None,
) -> dict[str, Any]:
    """Execute the canonical two-snapshot acceptance and return a check report."""
    scenario = scenario or load_duty_scenario(scenario_path)
    batch_id = str(scenario["batch_id"])
    snapshots = list(scenario["snapshots"])
    if len(snapshots) < 2:
        raise ValueError("acceptance scenario must contain at least two snapshots")
    desk = pipeline.duty_desk
    checks: list[dict[str, Any]] = []

    # Register every declared baseline version and park the cursor on v1.
    registered = [BaselineSnapshot.from_dict(b) for b in scenario.get("baselines", [])]
    for snapshot in registered:
        desk.baselines.register(snapshot)
    v1 = next((b for b in registered if b.version == 1), registered[0] if registered else None)
    v2 = next((b for b in registered if b.version == 2), None)
    if v1 is not None:
        desk.baselines.publish_active(v1, published_at=v1.published_at or snapshots[0].get("obs_ts", 0))

    # ---- Phase 1: collective cross-zone missing reports ---------------------
    phase_payloads = []
    for snapshot in snapshots:
        payload = dict(snapshot)
        payload.setdefault("batch_id", batch_id)
        phase_payloads.append(payload)

    r1 = pipeline.run_duty_alert_batch(phase_payloads[0])
    items1 = {a["alert_id"]: a for a in r1["alerts"]}
    by_code1: dict[str, list[dict[str, Any]]] = {}
    for alert in r1["alerts"]:
        by_code1.setdefault(alert["alert_code"], []).append(alert)

    overflow1 = next(
        (a for a in by_code1.get("OVERFLOW_RISK", []) if a["scope_id"] == "PLANT_DA_XJH_A"),
        None,
    )
    collective1 = by_code1.get("COLLECTIVE_MISSING_REPORT", [])
    pending_zones1 = {
        a["scope_id"] for a in r1["alerts"] if a["alert_code"] == "ZONE_REPORT_MISSING_PENDING_CONFIRMATION"
    }
    guard_codes1 = {g["code"] for g in r1["guardrail_rejections"]}

    _check(checks, "phase1_verdict_has_active_alert", r1["verdict"] == "HAS_ACTIVE_ALERT", r1["verdict"])
    _check(
        checks,
        "phase1_overflow_alert_scoped_to_reported_plant_critical",
        overflow1 is not None
        and overflow1["status"] == "ACTIVE"
        and overflow1["severity"] == "critical"
        and overflow1["evidence"]["weighted_plant_load"] == 1.28
        and overflow1["baseline_ref"]["baseline_version"] == 1,
        overflow1,
    )
    _check(
        checks,
        "phase1_collective_missing_alert_lists_five_missing_plants",
        len(collective1) == 1
        and collective1[0]["status"] == "ACTIVE"
        and collective1[0]["evidence"]["missing_count"] == 5
        and len(collective1[0]["evidence"]["missing_plants"]) == 5,
        collective1[0]["evidence"] if collective1 else None,
    )
    _check(
        checks,
        "phase1_whole_district_missing_marked_pending",
        pending_zones1 == {"CBD_JINGAN", "CBD_WUJIAOCHANG"},
        sorted(pending_zones1),
    )
    _check(
        checks,
        "phase1_residual_psi_vs_network_baseline_rejected_as_guardrail",
        "RESIDUAL_PSI_VS_NETWORK_BASELINE_WITH_MISSING" in guard_codes1
        and r1["psi_diagnostic"] is not None
        and r1["psi_diagnostic"]["psi_report"]["psi_value"] is not None,
        sorted(guard_codes1),
    )
    _check(
        checks,
        "phase1_no_batch_or_zone_drift_alert_from_residual_samples",
        "LOAD_DRIFT" not in by_code1 and "ZONE_LOAD_DRIFT" not in by_code1,
        sorted(by_code1),
    )
    _check(
        checks,
        "phase1_baseline_pin_is_v1_single_version",
        r1["baseline_ref"]["baseline_id"] == "load_baseline_network"
        and r1["baseline_ref"]["baseline_version"] == 1
        and (v1 is None or r1["baseline_ref"]["baseline_config_hash"] == v1.config_hash),
        r1["baseline_ref"],
    )

    # ---- Concurrent baseline swap after phase 1 ---------------------------
    active_after_swap = None
    if v2 is not None:
        active_after_swap = desk.baselines.publish_active(
            v2, expected_cursor_version=1, published_at=v2.published_at or snapshots[1].get("obs_ts", 0)
        ).to_dict()
        _check(
            checks,
            "baseline_v2_published_concurrently_cursor_moves",
            active_after_swap["baseline_version"] == 2
            and (v1 is None or active_after_swap["baseline_config_hash"] == v2.config_hash),
            active_after_swap,
        )

    # ---- Phase 2: late corrections rerun the SAME batch --------------------
    r2 = pipeline.run_duty_alert_batch(phase_payloads[1])
    recon2 = r2["reconciliation"]
    withdrawn_ids = {a["alert_id"] for a in recon2["withdrawn"]}
    cleared_ids = {a["alert_id"] for a in recon2["cleared"]}
    overflow_id1 = overflow1["alert_id"] if overflow1 else None
    collective_id1 = collective1[0]["alert_id"] if collective1 else None
    pending_ids1 = {a["alert_id"] for a in r1["alerts"] if a["alert_code"] == "ZONE_REPORT_MISSING_PENDING_CONFIRMATION"}

    _check(checks, "phase2_verdict_all_clear", r2["verdict"] == "ALL_CLEAR", r2["verdict"])
    _check(
        checks,
        "phase2_overflow_alert_withdrawn_by_corrected_rerun",
        overflow_id1 in withdrawn_ids
        and any(
            a["alert_id"] == overflow_id1
            and a["closure_reason"] == "CORRECTED_DATA_OVERTURNED"
            and a["withdrawn_run_id"] == r2["run"]["run_id"]
            for a in recon2["withdrawn"]
        ),
        {"overflow_id1": overflow_id1, "withdrawn": recon2["withdrawn"]},
    )
    _check(
        checks,
        "phase2_collective_missing_alert_withdrawn",
        collective_id1 in withdrawn_ids
        and any(a["alert_id"] == collective_id1 and a["status"] == "WITHDRAWN" for a in recon2["withdrawn"]),
        collective_id1,
    )
    _check(
        checks,
        "phase2_zone_pending_marks_cleared_when_reports_restore",
        pending_ids1 <= cleared_ids and len(recon2["cleared"]) == 2,
        {"pending_ids1": sorted(pending_ids1), "cleared": recon2["cleared"]},
    )
    _check(
        checks,
        "phase2_rerun_keeps_pinned_baseline_v1_despite_swap",
        r2["baseline_ref"]["baseline_version"] == 1
        and (v1 is None or r2["baseline_ref"]["baseline_config_hash"] == v1.config_hash),
        r2["baseline_ref"],
    )
    _check(
        checks,
        "phase2_no_new_active_alerts",
        r2["active_alert_ids"] == [] and r2["pending_confirmation"] == [],
        {"active": r2["active_alert_ids"], "pending": r2["pending_confirmation"]},
    )

    # ---- Read back alerts from the registry --------------------------------
    readback = desk.list_alerts(batch_id=batch_id, limit=500)
    records_by_id = {a["alert_id"]: a for a in readback}
    overflow_record = records_by_id.get(overflow_id1 or "")
    collective_record = records_by_id.get(collective_id1 or "")
    _check(
        checks,
        "readback_overflow_record_persisted_withdrawn",
        overflow_record is not None
        and overflow_record["status"] == "WITHDRAWN"
        and overflow_record["withdrawn_run_id"] == r2["run"]["run_id"]
        and overflow_record["closure_reason"] == "CORRECTED_DATA_OVERTURNED",
        overflow_record,
    )
    _check(
        checks,
        "readback_collective_record_persisted_withdrawn",
        collective_record is not None and collective_record["status"] == "WITHDRAWN",
        collective_record,
    )
    cleared_records = [records_by_id[pid] for pid in pending_ids1 if pid in records_by_id]
    _check(
        checks,
        "readback_zone_pending_records_cleared",
        len(cleared_records) == 2 and all(r["status"] == "CLEARED" for r in cleared_records),
        cleared_records,
    )
    events = desk.list_alert_events(overflow_id1) if overflow_id1 else []
    withdrawal_event = next((e for e in events if e["event_type"] == "WITHDRAWN"), None)
    _check(
        checks,
        "readback_append_only_withdrawal_event",
        withdrawal_event is not None
        and withdrawal_event["run_id"] == r2["run"]["run_id"]
        and withdrawal_event["reason"] == "CORRECTED_DATA_OVERTURNED"
        and any(e["event_type"] == "RAISED" for e in events),
        events,
    )

    # ---- Read back the dispatch receipt and its atomic JSON manifest --------
    receipt_id = r2["receipt"]["receipt_id"]
    receipt = pipeline.receipts.get_receipt(receipt_id)
    receipt_payload = receipt.to_dict()
    duty_block = receipt_payload.get("details", {}).get("duty", {})
    manifest_path = Path(receipt.manifest_path)
    manifest_ok = manifest_path.is_file()
    manifest_duty: dict[str, Any] = {}
    if manifest_ok:
        manifest_duty = json.loads(manifest_path.read_text(encoding="utf-8")).get("details", {}).get("duty", {})
    manifest_withdrawn_ids = {w["alert_id"] for w in manifest_duty.get("withdrawn", [])}
    _check(
        checks,
        "receipt_stable_per_batch_and_status_reflects_clear",
        receipt_id == scenario.get("acceptance_expectations", {}).get("snapshot_2", {}).get(
            "receipt_id", f"rcpt_duty_{batch_id}"
        )
        and receipt.psi_status == "DUTY_ALL_CLEAR"
        and duty_block.get("verdict") == "ALL_CLEAR",
        {"receipt_id": receipt_id, "psi_status": receipt.psi_status},
    )
    _check(
        checks,
        "receipt_details_record_withdrawals",
        overflow_id1 in {w["alert_id"] for w in duty_block.get("withdrawn", [])}
        and collective_id1 in {w["alert_id"] for w in duty_block.get("withdrawn", [])},
        duty_block.get("withdrawn"),
    )
    _check(
        checks,
        "receipt_atomic_json_manifest_reflects_withdrawal",
        manifest_ok and overflow_id1 in manifest_withdrawn_ids and collective_id1 in manifest_withdrawn_ids,
        {"manifest_path": str(manifest_path), "withdrawn": sorted(manifest_withdrawn_ids)},
    )
    listed = pipeline.receipts.list_receipts(limit=50)
    _check(
        checks,
        "receipt_listing_contains_batch_receipt",
        any(r.receipt_id == receipt_id for r in listed),
        [r.receipt_id for r in listed][:10],
    )

    return {
        "ok": all(c["passed"] for c in checks),
        "batch_id": batch_id,
        "checks": checks,
        "phase1": {
            "run_id": r1["run"]["run_id"],
            "verdict": r1["verdict"],
            "baseline_ref": r1["baseline_ref"],
            "alert_ids": sorted(items1.keys()),
        },
        "baseline_swap_active_after_swap": active_after_swap,
        "phase2": {
            "run_id": r2["run"]["run_id"],
            "verdict": r2["verdict"],
            "baseline_ref": r2["baseline_ref"],
            "withdrawn": recon2["withdrawn"],
            "cleared": recon2["cleared"],
        },
        "receipt": {
            "receipt_id": receipt_id,
            "manifest_path": str(manifest_path),
            "psi_status": receipt.psi_status,
        },
        "alerts_readback": readback,
    }
