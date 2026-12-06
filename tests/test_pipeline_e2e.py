"""End-to-end pipeline, CLI, and HTTP server regression tests."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from laundry_route_feats.cli import main as cli_main
from laundry_route_feats.pipeline import LaundryFeaturePipeline
from laundry_route_feats.server import _make_handler, create_app


class TestPipelineE2E(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.db_path = self.root / "e2e.sqlite3"
        self.state_dir = self.root / "state"
        self.sample_dir = Path(__file__).resolve().parents[1] / "sample_data"

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_sample_data_full_pipeline_end_to_end(self) -> None:
        """E2E: sample_data exercises Welford, watermark, PSI, OOD/timeout, parity."""
        pipe = LaundryFeaturePipeline(db_path=self.db_path, state_dir=self.state_dir, sample_dir=self.sample_dir)
        out = pipe.run_dispatch_batch()

        self.assertEqual(out["compiled_batch"]["batch_size"], 5)
        self.assertGreaterEqual(out["leak_audit"]["rejected_future_signoff"], 2)
        self.assertGreaterEqual(out["leak_audit"]["rejected_future_order"], 1)
        self.assertTrue(out["batch_parity"]["invariant_passed"])
        self.assertLess(out["batch_parity"]["max_abs_diff"], 1e-6)
        self.assertTrue(out["calibration_summary"]["ece_improved"])

        reasons = {d["request_id"]: d["reason_code"] for d in out["fallback_decisions"]}
        self.assertEqual(reasons["REQ-5714-04"], "TELEMETRY_TIMEOUT_FALLBACK")
        self.assertEqual(reasons["REQ-5714-05"], "OOD_FALLBACK_DISTRICT_PROFILE")

    def test_generation_advance_propagates_cache_invalidation_across_modules(self) -> None:
        """//advancing generation invalidates M2, M4, M6 caches and logs receipt."""
        pipe = LaundryFeaturePipeline(db_path=self.db_path, state_dir=self.state_dir, sample_dir=self.sample_dir)
        pipe.run_dispatch_batch(use_cache=True)
        self.assertGreater(pipe.encoder.count_valid_cache(), 0)
        self.assertGreater(pipe.drift_watch.count_valid_cache(), 0)
        self.assertGreater(pipe.builder.count_valid_cache(), 0)

        prop = pipe.advance_generation_and_propagate(
            generation_id="gen_202612_v2",
            expected_version=1,
            effective_from=1700000000,
            effective_to=1800000000,
            params={"feature_bins": 12, "dry_clean_weight": 0.65, "pressing_weight": 0.35},
            committed_at=1733400300,
        )
        inv_map = {r["module_name"]: r for r in prop["invalidation_records"]}
        self.assertGreater(inv_map["washer_load_encoder"]["invalidated_count"], 0)
        self.assertGreater(inv_map["turnaround_drift_watch"]["invalidated_count"], 0)
        self.assertGreater(inv_map["dispatch_feat_builder"]["invalidated_count"], 0)
        self.assertEqual(pipe.encoder.count_valid_cache(), 0)
        self.assertEqual(pipe.drift_watch.count_valid_cache(), 0)
        self.assertEqual(pipe.builder.count_valid_cache(), 0)

    def test_cli_demo_and_degraded_exit_zero_with_valid_json(self) -> None:
        buf_demo = StringIO()
        with patch("sys.stdout", buf_demo):
            rc_demo = cli_main([
                "--db-path", str(self.db_path),
                "--state-dir", str(self.state_dir),
                "--sample-dir", str(self.sample_dir),
                "demo",
            ])
        self.assertEqual(rc_demo, 0)
        demo_json = json.loads(buf_demo.getvalue())
        self.assertEqual(demo_json["compiled_batch"]["batch_size"], 5)

        buf_deg = StringIO()
        with patch("sys.stdout", buf_deg):
            rc_deg = cli_main([
                "--db-path", str(self.db_path),
                "--state-dir", str(self.state_dir),
                "--sample-dir", str(self.sample_dir),
                "degraded",
            ])
        self.assertEqual(rc_deg, 0)
        deg_json = json.loads(buf_deg.getvalue())
        self.assertEqual(deg_json["recompiled_generation_id"], "gen_202612_v1_v2")

    def test_http_app_dispatch_routes_and_healthz(self) -> None:
        app = create_app(db_path=self.db_path, state_dir=self.state_dir, sample_dir=self.sample_dir)
        status_h, health = app.dispatch("GET", "/healthz")
        self.assertEqual(status_h, 200)
        self.assertEqual(health["status"], "ok")

        status_r, routes = app.dispatch("GET", "/routes")
        self.assertEqual(status_r, 200)
        self.assertGreaterEqual(len(routes["routes"]), 8)

    def test_http_app_dispatch_compile_and_generation_advance(self) -> None:
        app = create_app(db_path=self.db_path, state_dir=self.state_dir, sample_dir=self.sample_dir)
        status_c, compiled = app.dispatch("POST", "/api/v1/laundry/dispatch/compile", {})
        self.assertEqual(status_c, 200)
        receipt_id = compiled["receipt"]["receipt_id"]

        status_rcpt, fetched = app.dispatch("GET", f"/api/v1/laundry/receipts/{receipt_id}")
        self.assertEqual(status_rcpt, 200)
        self.assertEqual(fetched["receipt_id"], receipt_id)

        status_adv, adv = app.dispatch(
            "POST",
            "/api/v1/laundry/generations/advance",
            {
                "generation_id": "gen_http_v2",
                "expected_version": 1,
                "effective_from": 1700000000,
                "effective_to": 1800000000,
                "params": {"feature_bins": 12, "dry_clean_weight": 0.61, "pressing_weight": 0.39},
            },
        )
        self.assertEqual(status_adv, 200)
        self.assertEqual(adv["advance"]["active_generation"]["version"], 2)

    def test_http_app_stale_version_returns_409(self) -> None:
        """HTTP generation advance with stale expected_version returns HTTP 409."""
        app = create_app(db_path=self.db_path, state_dir=self.state_dir, sample_dir=self.sample_dir)
        status_1, _ = app.dispatch(
            "POST",
            "/api/v1/laundry/generations/advance",
            {
                "generation_id": "gen_http_v2",
                "expected_version": 1,
                "effective_from": 1700000000,
                "effective_to": 1800000000,
                "params": {"feature_bins": 10},
            },
        )
        self.assertEqual(status_1, 200)
        status_2, err = app.dispatch(
            "POST",
            "/api/v1/laundry/generations/advance",
            {
                "generation_id": "gen_http_stale",
                "expected_version": 1,
                "effective_from": 1700000000,
                "effective_to": 1800000000,
                "params": {"feature_bins": 10},
            },
        )
        self.assertEqual(status_2, 409)
        self.assertEqual(err["error"], "STALE_VERSION_CONFLICT")

    def test_real_threading_http_server_roundtrip(self) -> None:
        app = create_app(db_path=self.db_path, state_dir=self.state_dir, sample_dir=self.sample_dir)
        server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(app))
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                payload = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(payload["status"], "ok")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
