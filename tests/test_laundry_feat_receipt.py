"""Unit tests for laundry_feat_receipt."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from laundry_route_feats.core import LaundryFeatureError, LaundrySQLiteStore, resolve_writable_state_dir
from laundry_route_feats.laundry_feat_receipt import CacheInvalidationRecord, LaundryFeatReceiptService
from laundry_route_feats.plant_schema_catalog import OperatorGenerationSpec


def _gen(gen_id: str = "gen_v1", version: int = 1) -> OperatorGenerationSpec:
    return OperatorGenerationSpec(
        generation_id=gen_id,
        version=version,
        effective_from=1700000000,
        effective_to=1800000000,
        config_hash="hash_v1",
        upstream_digest="up_v1",
        params={"feature_bins": 10},
    )


class TestLaundryFeatReceipt(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.store = LaundrySQLiteStore(self.root / "receipts.sqlite3")
        self.service = LaundryFeatReceiptService(self.store, state_dir=self.root / "state")

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_receipt_persists_to_sqlite_and_atomic_json_manifest(self) -> None:
        receipt = self.service.record_receipt(
            generation=_gen(),
            obs_ts=1733400000,
            batch_size=5,
            invalidation_records=(CacheInvalidationRecord("washer_load_encoder", 0, 2),),
            leak_rejected_count=4,
            fallback_count=2,
            batch_parity_max_diff=0.0,
            psi_status="SPARSE_BUCKET_SMOOTHED",
        )
        fetched = self.service.get_receipt(receipt.receipt_id)
        self.assertEqual(fetched.receipt_id, receipt.receipt_id)
        manifest_path = Path(fetched.manifest_path)
        self.assertTrue(manifest_path.is_file())
        parsed = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(parsed["leak_rejected_count"], 4)

    def test_receipt_records_cross_module_invalidation_counts(self) -> None:
        """propagation receipt captures invalidation counts for M2, M4, M6."""
        inv = (
            CacheInvalidationRecord("washer_load_encoder", 3, 0),
            CacheInvalidationRecord("turnaround_drift_watch", 1, 0),
            CacheInvalidationRecord("dispatch_feat_builder", 2, 0),
        )
        receipt = self.service.record_receipt(
            generation=_gen("gen_v2", 2),
            obs_ts=1733400200,
            batch_size=0,
            invalidation_records=inv,
            leak_rejected_count=0,
            fallback_count=0,
            batch_parity_max_diff=0.0,
            psi_status="GENERATION_PROPAGATED",
        )
        self.assertEqual(sum(r.invalidated_count for r in receipt.invalidation_records), 6)

    def test_missing_receipt_raises_404_error(self) -> None:
        with self.assertRaises(LaundryFeatureError) as ctx:
            self.service.get_receipt("rcpt_does_not_exist")
        self.assertEqual(ctx.exception.code, "RECEIPT_NOT_FOUND")
        self.assertEqual(ctx.exception.status_code, 404)

    def test_list_receipts_orders_newest_first(self) -> None:
        self.service.record_receipt(
            generation=_gen("gen_v1", 1),
            obs_ts=1733400000,
            batch_size=3,
            invalidation_records=(),
            leak_rejected_count=1,
            fallback_count=0,
            batch_parity_max_diff=0.0,
            psi_status="OK",
            created_at=100,
            receipt_id="rcpt_1",
        )
        self.service.record_receipt(
            generation=_gen("gen_v2", 2),
            obs_ts=1733400100,
            batch_size=4,
            invalidation_records=(),
            leak_rejected_count=2,
            fallback_count=1,
            batch_parity_max_diff=0.0,
            psi_status="OK",
            created_at=200,
            receipt_id="rcpt_2",
        )
        listed = self.service.list_receipts(limit=5)
        self.assertEqual([r.receipt_id for r in listed], ["rcpt_2", "rcpt_1"])

    def test_ro_workspace_fallback_writes_to_writable_temp_dir(self) -> None:
        resolved = resolve_writable_state_dir("/nonexistent_ro_root/forbidden_path/state")
        self.assertTrue(resolved.exists())

    def test_receipt_upsert_idempotency(self) -> None:
        for _ in range(2):
            self.service.record_receipt(
                generation=_gen(),
                obs_ts=1733400000,
                batch_size=5,
                invalidation_records=(),
                leak_rejected_count=3,
                fallback_count=1,
                batch_parity_max_diff=0.0,
                psi_status="OK",
                receipt_id="rcpt_fixed",
            )
        listed = self.service.list_receipts(limit=10)
        self.assertEqual(len(listed), 1)


if __name__ == "__main__":
    unittest.main()
