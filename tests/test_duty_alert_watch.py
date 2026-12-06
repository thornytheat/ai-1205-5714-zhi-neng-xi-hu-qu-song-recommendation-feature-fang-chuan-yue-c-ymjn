"""Tests for the duty alert desk: evidence-scoped ruling, pending zones,
correction withdrawal with receipt reflection, and single-version baseline pinning.

The canonical cross-zone missing -> correction sample lives in
``sample_data/duty_alert_cross_zone_batch.json`` and is exercised end-to-end here,
including HTTP readback and the CLI acceptance command.
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from laundry_route_feats.cli import main as cli_main
from laundry_route_feats.core import LaundrySQLiteStore
from laundry_route_feats.pipeline import LaundryFeaturePipeline
from laundry_route_feats.turnaround_drift_watch import DutyAlertDeskService
from laundry_route_feats.turnaround_drift_watch.duty_contracts import BaselineSnapshot
from laundry_route_feats.turnaround_drift_watch.duty_scenario import (
    load_duty_scenario,
    run_duty_scenario_acceptance,
)
from laundry_route_feats.server import create_app

REPO_ROOT = Path(__file__).resolve().parents[1]
SCENARIO_PATH = REPO_ROOT / "sample_data" / "duty_alert_cross_zone_batch.json"


def _scenario() -> dict:
    return load_duty_scenario(SCENARIO_PATH)


def _phase_payloads(scenario: dict) -> list[dict]:
    return [{**snap, "batch_id": scenario["batch_id"]} for snap in scenario["snapshots"]]


class TestDutyAlertAdjudication(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.store = LaundrySQLiteStore(self.root / "duty.sqlite3")
        self.desk = DutyAlertDeskService(self.store)
        self.scenario = _scenario()
        for baseline in self.scenario["baselines"]:
            self.desk.baselines.register(BaselineSnapshot.from_dict(baseline))
        self.desk.baselines.publish_active(
            BaselineSnapshot.from_dict(self.scenario["baselines"][0]),
            published_at=1733300000,
        )
        self.payloads = _phase_payloads(self.scenario)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_phase1_scopes_alerts_to_evidence_and_marks_whole_zones_pending(self) -> None:
        """Missing wave: immediate plant overflow + collective gap + zone pending; no residual PSI alert."""
        result = self.desk.evaluate_batch(self.payloads[0])
        out = result.to_dict()
        self.assertEqual(out["verdict"], "HAS_ACTIVE_ALERT")

        by_code: dict[str, list[dict]] = {}
        for alert in out["alerts"]:
            by_code.setdefault(alert["alert_code"], []).append(alert)

        overflow = by_code["OVERFLOW_RISK"]
        self.assertEqual(len(overflow), 1)
        self.assertEqual(overflow[0]["scope_id"], "PLANT_DA_XJH_A")
        self.assertEqual(overflow[0]["status"], "ACTIVE")
        self.assertEqual(overflow[0]["severity"], "critical")
        self.assertAlmostEqual(overflow[0]["evidence"]["weighted_plant_load"], 1.28)

        collective = by_code["COLLECTIVE_MISSING_REPORT"][0]
        self.assertEqual(collective["status"], "ACTIVE")
        self.assertEqual(collective["evidence"]["missing_count"], 5)
        self.assertEqual(collective["evidence"]["coverage_ratio"], 0.375)
        self.assertEqual(len(collective["evidence"]["missing_plants"]), 5)

        pending_zones = {a["scope_id"] for a in by_code["ZONE_REPORT_MISSING_PENDING_CONFIRMATION"]}
        self.assertEqual(pending_zones, {"CBD_JINGAN", "CBD_WUJIAOCHANG"})
        self.assertTrue(all(a["status"] == "PENDING_CONFIRMATION" for a in by_code["ZONE_REPORT_MISSING_PENDING_CONFIRMATION"]))

        guard_codes = {g["code"] for g in out["guardrail_rejections"]}
        self.assertIn("RESIDUAL_PSI_VS_NETWORK_BASELINE_WITH_MISSING", guard_codes)
        self.assertIsNotNone(out["psi_diagnostic"]["psi_report"]["psi_value"])
        self.assertNotIn("LOAD_DRIFT", by_code)
        self.assertNotIn("ZONE_LOAD_DRIFT", by_code)

        # Every alert in this run is pinned to baseline v1 with matching hash.
        for alert in out["alerts"]:
            self.assertEqual(alert["baseline_ref"]["baseline_version"], 1)
            self.assertEqual(alert["baseline_ref"]["baseline_config_hash"], result.baseline.config_hash)

    def test_corrected_rerun_withdraws_alerts_and_clears_pending(self) -> None:
        """Same batch_id rerun with late corrections withdraws overturned alerts."""
        r1 = self.desk.evaluate_batch(self.payloads[0])
        r1_out = r1.to_dict()
        overflow_id = next(a["alert_id"] for a in r1_out["alerts"] if a["alert_code"] == "OVERFLOW_RISK")
        collective_id = next(a["alert_id"] for a in r1_out["alerts"] if a["alert_code"] == "COLLECTIVE_MISSING_REPORT")
        pending_ids = {
            a["alert_id"] for a in r1_out["alerts"] if a["alert_code"] == "ZONE_REPORT_MISSING_PENDING_CONFIRMATION"
        }

        r2 = self.desk.evaluate_batch(self.payloads[1])
        out2 = r2.to_dict()
        self.assertEqual(out2["verdict"], "ALL_CLEAR")
        self.assertEqual(out2["active_alert_ids"], [])

        withdrawn_ids = {a["alert_id"] for a in out2["reconciliation"]["withdrawn"]}
        cleared_ids = {a["alert_id"] for a in out2["reconciliation"]["cleared"]}
        self.assertIn(overflow_id, withdrawn_ids)
        self.assertIn(collective_id, withdrawn_ids)
        self.assertEqual(pending_ids, cleared_ids)

        # Read back persisted lifecycle rows.
        records = {a["alert_id"]: a for a in self.desk.list_alerts(batch_id=self.scenario["batch_id"])}
        self.assertEqual(records[overflow_id]["status"], "WITHDRAWN")
        self.assertEqual(records[overflow_id]["closure_reason"], "CORRECTED_DATA_OVERTURNED")
        self.assertEqual(records[overflow_id]["withdrawn_run_id"], r2.run.run_id)
        self.assertEqual(records[collective_id]["status"], "WITHDRAWN")
        self.assertTrue(all(records[pid]["status"] == "CLEARED" for pid in pending_ids))

        events = self.desk.list_alert_events(overflow_id)
        types = [(e["event_type"], e["reason"], e["run_id"]) for e in events]
        self.assertIn(("RAISED", None, r1.run.run_id), types)
        withdrawal = next(e for e in events if e["event_type"] == "WITHDRAWN")
        self.assertEqual(withdrawal["run_id"], r2.run.run_id)
        self.assertEqual(withdrawal["reason"], "CORRECTED_DATA_OVERTURNED")

        # Rerunning the corrected snapshot again is idempotent: no new withdrawals.
        r3 = self.desk.evaluate_batch(self.payloads[1])
        self.assertEqual(r3.to_dict()["verdict"], "ALL_CLEAR")
        self.assertEqual(r3.to_dict()["reconciliation"]["withdrawn"], [])

    def test_withdrawn_alert_reopens_with_stale_closure_fields_cleared(self) -> None:
        """Re-evaluating the missing snapshot after correction re-raises and clears closure."""
        r1 = self.desk.evaluate_batch(self.payloads[0])
        overflow_id = next(
            a["alert_id"] for a in r1.to_dict()["alerts"] if a["alert_code"] == "OVERFLOW_RISK"
        )
        self.desk.evaluate_batch(self.payloads[1])
        closed = self.desk.get_alert(overflow_id)
        self.assertEqual(closed["status"], "WITHDRAWN")
        self.assertIsNotNone(closed["withdrawn_run_id"])

        # The t0 evidence state is evaluated again (e.g. a late replay of the old window).
        reopened = self.desk.evaluate_batch(self.payloads[0])
        self.assertEqual(reopened.to_dict()["verdict"], "HAS_ACTIVE_ALERT")
        record = self.desk.get_alert(overflow_id)
        self.assertEqual(record["status"], "ACTIVE")
        self.assertIsNone(record["withdrawn_run_id"])
        self.assertIsNone(record["closure_reason"])

        # The corrected snapshot withdraws it once more.
        self.desk.evaluate_batch(self.payloads[1])
        record = self.desk.get_alert(overflow_id)
        self.assertEqual(record["status"], "WITHDRAWN")
        self.assertEqual(record["closure_reason"], "CORRECTED_DATA_OVERTURNED")

    def test_baseline_swap_mid_concurrency_keeps_buckets_and_refs_same_version(self) -> None:
        """A run pinning v1 keeps v1 edges+probs even after the cursor moves to v2."""
        b1 = BaselineSnapshot.from_dict(
            {
                "baseline_id": "BL",
                "version": 1,
                "bin_edges": [0.0, 0.5, 1.0, 2.0],
                "expected_probs": [0.25, 0.5, 0.25],
            }
        )
        b2 = BaselineSnapshot.from_dict(
            {
                "baseline_id": "BL",
                "version": 2,
                "bin_edges": [0.0, 0.3, 0.7, 1.2, 2.5],
                "expected_probs": [0.2, 0.3, 0.3, 0.2],
            }
        )
        self.desk.baselines.publish_active(b1)
        pinned_v1 = self.desk.baselines.get_exact("BL", 1)
        self.desk.baselines.publish_active(b2, expected_cursor_version=1)
        self.assertEqual(self.desk.baselines.get_active().version, 2)

        payload = {
            "batch_id": "B-CONC-PIN",
            "revision": 1,
            "obs_ts": 1733400600,
            "baseline": pinned_v1,
            "plants": [
                {"plant_id": "P1", "zone_id": "Z1", "reported": True, "weighted_load": 1.35},
                {"plant_id": "P2", "zone_id": "Z1", "reported": False, "missing_reason": "down"},
            ],
        }
        result = self.desk.evaluate_batch(payload)
        out = result.to_dict()
        self.assertEqual(out["baseline_ref"]["baseline_version"], 1)
        self.assertEqual(out["baseline_ref"]["baseline_config_hash"], b1.config_hash)
        self.assertEqual(out["psi_diagnostic"]["psi_report"]["bin_count"], 3)
        for alert in out["alerts"]:
            self.assertEqual(alert["baseline_ref"]["baseline_version"], 1)
        records = self.desk.list_alerts(batch_id="B-CONC-PIN")
        self.assertTrue(records)
        self.assertTrue(all(r["baseline_version"] == 1 and r["baseline_config_hash"] == b1.config_hash for r in records))

        # A run without an explicit pin now resolves the active v2 atomically.
        payload_v2 = {
            "batch_id": "B-CONC-ACTIVE",
            "revision": 1,
            "obs_ts": 1733400600,
            "plants": [{"plant_id": "P9", "zone_id": "Z9", "reported": True, "weighted_load": 0.8}],
        }
        out_v2 = self.desk.evaluate_batch(payload_v2).to_dict()
        self.assertEqual(out_v2["baseline_ref"]["baseline_version"], 2)
        self.assertEqual(out_v2["psi_diagnostic"]["psi_report"]["bin_count"], 4)

    def test_concurrent_evaluations_and_baseline_swap_do_not_mix_versions(self) -> None:
        """Threads evaluating pinned v1 while v2 is published all keep v1 provenance."""
        b1 = BaselineSnapshot.from_dict(
            {"baseline_id": "BLT", "version": 1, "bin_edges": [0.0, 0.5, 1.0, 2.0],
             "expected_probs": [0.25, 0.5, 0.25]}
        )
        b2 = BaselineSnapshot.from_dict(
            {"baseline_id": "BLT", "version": 2, "bin_edges": [0.0, 0.5, 1.0, 2.0],
             "expected_probs": [0.33, 0.34, 0.33]}
        )
        self.desk.baselines.publish_active(b1)
        errors: list[BaseException] = []

        def worker(idx: int) -> None:
            try:
                snap = self.desk.baselines.get_exact("BLT", 1)
                payload = {
                    "batch_id": f"B-THREAD-{idx}",
                    "revision": 1,
                    "obs_ts": 1733400600,
                    "baseline": snap,
                    "plants": [{"plant_id": f"P{idx}", "zone_id": "Z", "reported": True, "weighted_load": 0.7 + idx * 0.01}],
                }
                out = self.desk.evaluate_batch(payload).to_dict()
                assert out["baseline_ref"]["baseline_version"] == 1
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        self.desk.baselines.register(b2)
        self.desk.baselines.publish_active(b2)
        for t in threads:
            t.join(timeout=10)
        self.assertEqual(errors, [])
        for i in range(6):
            # Normal load -> no alerts; runs still recorded with v1 pin.
            runs = self.desk.list_runs(batch_id=f"B-THREAD-{i}")
            self.assertEqual(len(runs), 1)
            self.assertEqual(runs[0]["baseline_version"], 1)

    def test_empty_batch_is_all_clear_without_crash(self) -> None:
        result = self.desk.evaluate_batch(
            {"batch_id": "B-EMPTY", "revision": 1, "obs_ts": 1733400600, "plants": []}
        )
        out = result.to_dict()
        self.assertEqual(out["verdict"], "ALL_CLEAR")
        self.assertEqual(out["alerts"], [])
        self.assertIsNone(out["psi_diagnostic"])
        self.assertEqual(out["coverage"]["total_plants"], 0)

    def test_tolerant_payload_aliases_and_missing_tokens(self) -> None:
        payload = {
            "batch_id": "B-ALIAS",
            "obs_ts": 1000,
            "baseline": {"bin_edges": [0.0, 1.0, 2.0], "expected_probs": [0.5, 0.5]},
            "roster": [{"id": "P1", "zone": "Z1"}, {"id": "P2", "zone": "Z1"}],
            "plants": [
                {"id": "P1", "zone": "Z1", "weighted_load": 1.4},
                {"id": "P2", "zone": "Z1", "report_state": "uplink_failure"},
            ],
        }
        out = self.desk.evaluate_batch(payload).to_dict()
        codes = {a["alert_code"]: a for a in out["alerts"]}
        self.assertIn("OVERFLOW_RISK", codes)
        self.assertEqual(codes["OVERFLOW_RISK"]["scope_id"], "P1")
        self.assertEqual(out["coverage"]["missing_count"], 1)
        self.assertFalse(out["coverage"]["collective_missing"])  # below min_plants=2
        self.assertIn("Z1", out["coverage"]["partial_zones"])


class TestDutyAcceptanceEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.db_path = self.root / "e2e.sqlite3"
        self.state_dir = self.root / "state"
        self.scenario = _scenario()

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_canonical_scenario_acceptance_report_all_checks_pass(self) -> None:
        """The exact cross-zone missing->correction sample passes the readback acceptance."""
        pipeline = LaundryFeaturePipeline(
            db_path=self.db_path,
            state_dir=self.state_dir,
            sample_dir=REPO_ROOT / "sample_data",
        )
        report = run_duty_scenario_acceptance(pipeline, scenario=self.scenario)
        failed = [c for c in report["checks"] if not c["passed"]]
        self.assertEqual(failed, [], msg=json.dumps(failed, ensure_ascii=False, indent=2))
        self.assertTrue(report["ok"])

        # Receipt manifest on disk is the atomic JSON the acceptance reads back.
        receipt_id = report["receipt"]["receipt_id"]
        manifest = json.loads(Path(report["receipt"]["manifest_path"]).read_text(encoding="utf-8"))
        duty = manifest["details"]["duty"]
        self.assertEqual(manifest["psi_status"], "DUTY_ALL_CLEAR")
        withdrawn_codes = {w["alert_code"] for w in duty["withdrawn"]}
        self.assertEqual(withdrawn_codes, {"OVERFLOW_RISK", "COLLECTIVE_MISSING_REPORT"})
        self.assertEqual(len(duty["cleared"]), 2)

    def test_http_duty_accept_route_and_alert_receipt_readback(self) -> None:
        app = create_app(db_path=self.db_path, state_dir=self.state_dir, sample_dir=REPO_ROOT / "sample_data")
        status, report = app.dispatch(
            "POST", "/api/v1/laundry/drift/duty-accept", {"scenario": self.scenario}
        )
        self.assertEqual(status, 200)
        self.assertTrue(report["ok"], msg=json.dumps(report["checks"], ensure_ascii=False))

        batch_id = self.scenario["batch_id"]
        status, alerts_body = app.dispatch(
            "GET", f"/api/v1/laundry/drift/duty-alerts?batch_id={batch_id}&limit=500"
        )
        self.assertEqual(status, 200)
        statuses = {a["alert_code"]: a["status"] for a in alerts_body["alerts"]}
        self.assertEqual(statuses["OVERFLOW_RISK"], "WITHDRAWN")
        self.assertEqual(statuses["COLLECTIVE_MISSING_REPORT"], "WITHDRAWN")
        zone_pending = [a for a in alerts_body["alerts"] if a["alert_code"] == "ZONE_REPORT_MISSING_PENDING_CONFIRMATION"]
        self.assertTrue(all(a["status"] == "CLEARED" for a in zone_pending))

        receipt_id = report["receipt"]["receipt_id"]
        status, receipt = app.dispatch("GET", f"/api/v1/laundry/receipts/{receipt_id}")
        self.assertEqual(status, 200)
        self.assertEqual(receipt["psi_status"], "DUTY_ALL_CLEAR")
        withdrawn = receipt["details"]["duty"]["withdrawn"]
        self.assertIn("PLANT_DA_XJH_A", [w["scope_id"] for w in withdrawn])

        # Events readback route.
        overflow_id = next(a["alert_id"] for a in alerts_body["alerts"] if a["alert_code"] == "OVERFLOW_RISK")
        status, events_body = app.dispatch(
            "GET", f"/api/v1/laundry/drift/duty-alerts/{overflow_id}/events"
        )
        self.assertEqual(status, 200)
        self.assertIn("WITHDRAWN", {e["event_type"] for e in events_body["events"]})

    def test_http_duty_evaluate_alias_route_and_runs_readback(self) -> None:
        app = create_app(db_path=self.db_path, state_dir=self.state_dir, sample_dir=REPO_ROOT / "sample_data")
        baseline = BaselineSnapshot.from_dict(self.scenario["baselines"][0])
        app.pipeline.duty_desk.baselines.register(baseline)
        payload = {**_phase_payloads(self.scenario)[0]}
        status, body = app.dispatch("POST", "/api/v1/laundry/drift/alerts/evaluate", payload)
        self.assertEqual(status, 200, msg=body)
        self.assertEqual(body["verdict"], "HAS_ACTIVE_ALERT")

        # The documented drift endpoint also embeds duty adjudication for batch-shaped bodies.
        status, drift_body = app.dispatch("POST", "/api/v1/laundry/drift/evaluate", payload)
        self.assertEqual(status, 200, msg=drift_body)
        self.assertIn("psi_report", drift_body)
        self.assertEqual(drift_body["duty_alert_summary"]["verdict"], "HAS_ACTIVE_ALERT")
        self.assertIn("receipt_id", drift_body["duty_alert_summary"])

        status, runs = app.dispatch(
            "GET", f"/api/v1/laundry/drift/duty-runs?batch_id={payload['batch_id']}"
        )
        self.assertEqual(status, 200)
        self.assertGreaterEqual(len(runs["runs"]), 1)

        status, missing = app.dispatch(
            "GET", "/api/v1/laundry/drift/duty-alerts"
        )
        self.assertEqual(status, 422)
        self.assertEqual(missing["error"], "INVALID_PAYLOAD")

    def test_cli_duty_accept_command_exits_zero_and_prints_checklist(self) -> None:
        buf = StringIO()
        with patch("sys.stdout", buf):
            rc = cli_main(
                [
                    "--db-path", str(self.root / "cli.sqlite3"),
                    "--state-dir", str(self.state_dir / "cli"),
                    "duty-accept",
                    "--ephemeral",
                    "--scenario", str(SCENARIO_PATH),
                ]
            )
        output = buf.getvalue()
        self.assertEqual(rc, 0)
        self.assertIn("[PASS] phase2_overflow_alert_withdrawn_by_corrected_rerun", output)
        self.assertIn("验收结论：全部检查通过", output)


if __name__ == "__main__":
    unittest.main()
