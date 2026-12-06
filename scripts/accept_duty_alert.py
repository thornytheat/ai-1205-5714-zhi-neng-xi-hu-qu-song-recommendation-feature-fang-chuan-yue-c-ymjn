#!/usr/bin/env python3
"""Acceptance harness for the cross-zone missing-report -> correction duty alert flow.

Runs the same batch from
``sample_data/duty_alert_cross_zone_batch.json`` through the real pipeline (SQLite WAL
+ atomic receipt manifests), then reads back alerts and receipts and checks every
required ruling:

1. concentrated factory missing -> evidence-scoped alert scope (no waiting);
2. whole-district missing -> PENDING_CONFIRMATION;
3. late corrections rerun the same batch -> original alerts WITHDRAWN and the
   dispatch receipt manifest records the withdrawals;
4. baseline swap concurrent with evaluation -> buckets/reference ratios pinned to
   one baseline version per run;
5. read back alerts and receipts from persistence for final acceptance.

Usage:
    .venv/bin/python scripts/accept_duty_alert.py
    .venv/bin/python scripts/accept_duty_alert.py --scenario /path/to/batch.json \\
        --state-dir /tmp/duty-state --report-out test-artifacts/duty_report.json
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from laundry_route_feats.pipeline import LaundryFeaturePipeline  # noqa: E402
from laundry_route_feats.turnaround_drift_watch.duty_scenario import (  # noqa: E402
    default_duty_scenario_path,
    run_duty_scenario_acceptance,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Duty alert cross-zone missing/correction acceptance")
    parser.add_argument("--scenario", default=str(default_duty_scenario_path()), help="Scenario JSON path")
    parser.add_argument("--db-path", default=None, help="SQLite DB path (default: fresh temp dir)")
    parser.add_argument("--state-dir", default=None, help="Receipt/state dir (default: fresh temp dir)")
    parser.add_argument(
        "--report-out",
        default=str(ROOT / "test-artifacts" / "duty_acceptance_report.json"),
        help="Where to write the full acceptance report JSON",
    )
    args = parser.parse_args(argv)

    tmp_dir: tempfile.TemporaryDirectory[str] | None = None
    db_path = args.db_path
    state_dir = args.state_dir
    if db_path is None or state_dir is None:
        tmp_dir = tempfile.TemporaryDirectory(prefix="duty_accept_")
        base = Path(tmp_dir.name)
        db_path = db_path or str(base / "duty_accept.sqlite3")
        state_dir = state_dir or str(base / "state")

    pipeline = LaundryFeaturePipeline(
        db_path=db_path,
        state_dir=state_dir,
        sample_dir=ROOT / "sample_data",
    )
    report = run_duty_scenario_acceptance(pipeline, scenario_path=args.scenario)

    report_path = Path(args.report_out)
    try:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    except OSError as exc:
        print(f"[warn] could not write report to {report_path}: {exc}", file=sys.stderr)

    print("=" * 78)
    print(f"洗护派单负荷漂移 · 值班告警验收 · batch={report['batch_id']}")
    print(f"场景文件: {args.scenario}")
    print(f"状态目录: {state_dir}")
    print("-" * 78)
    for check in report["checks"]:
        mark = "PASS" if check["passed"] else "FAIL"
        print(f"[{mark}] {check['name']}")
        if not check["passed"]:
            print(f"        detail: {json.dumps(check['detail'], ensure_ascii=False)[:600]}")
    print("-" * 78)
    p1 = report["phase1"]
    p2 = report["phase2"]
    print(f"phase1 run={p1['run_id']} verdict={p1['verdict']} baseline=v{p1['baseline_ref']['baseline_version']}")
    print(f"phase2 run={p2['run_id']} verdict={p2['verdict']} baseline=v{p2['baseline_ref']['baseline_version']}")
    print(
        "withdrawn: "
        + ", ".join(f"{a['alert_code']}@{a['scope_id']}({a['alert_id'][:14]})" for a in p2["withdrawn"])
    )
    print("cleared:   " + ", ".join(f"{a['alert_code']}@{a['scope_id']}" for a in p2["cleared"]))
    print(f"receipt:   {report['receipt']['receipt_id']} -> {report['receipt']['manifest_path']}")
    print(f"report:    {report_path}")
    print("=" * 78)
    if report["ok"]:
        print("验收结论：全部检查通过 —— 缺报范围裁定、待确认标记、更正撤回、收据反映撤回、同版基线均成立。")
        if tmp_dir is not None and args.state_dir is None:
            tmp_dir.cleanup()
        return 0
    print("验收结论：存在失败检查，见上方 [FAIL] 与报告 JSON。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
