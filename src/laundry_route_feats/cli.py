"""Structured CLI entrypoints for laundry_route_feats."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Sequence

from laundry_route_feats.core import LaundryFeatureError
from laundry_route_feats.pipeline import LaundryFeaturePipeline
from laundry_route_feats.turnaround_drift_watch.duty_contracts import BaselineSnapshot
from laundry_route_feats.turnaround_drift_watch.duty_scenario import (
    default_duty_scenario_path,
    load_duty_scenario,
    run_duty_scenario_acceptance,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="laundry-route-feats",
        description="Intra-city central wash-plant feature stream and dispatch feature compiler CLI",
    )
    parser.add_argument("--db-path", default=None, help="Path to SQLite WAL database")
    parser.add_argument("--state-dir", default=None, help="Writable directory for receipt manifests")
    parser.add_argument("--sample-dir", default=None, help="Path to sample_data directory")

    sub = parser.add_subparsers(dest="command", required=True)

    demo_cmd = sub.add_parser("demo", help="Run full dispatch feature batch on sample_data")
    demo_cmd.add_argument("--obs-ts", type=int, default=None, help="Observation timestamp override")

    sub.add_parser("degraded", help="Run degraded/leakage/OOD/generation-propagation scenario")

    adv_cmd = sub.add_parser("advance-gen", help="Advance operator generation with optimistic version lock")
    adv_cmd.add_argument("--generation-id", required=True)
    adv_cmd.add_argument("--expected-version", type=int, required=True)
    adv_cmd.add_argument("--effective-from", type=int, required=True)
    adv_cmd.add_argument("--effective-to", type=int, required=True)
    adv_cmd.add_argument("--dry-clean-weight", type=float, default=0.60)
    adv_cmd.add_argument("--pressing-weight", type=float, default=0.40)
    adv_cmd.add_argument("--feature-bins", type=int, default=10)
    adv_cmd.add_argument("--committed-at", type=int, default=1733400100)

    rcpt_cmd = sub.add_parser("inspect-receipts", help="List persisted feature audit receipts")
    rcpt_cmd.add_argument("--limit", type=int, default=10)

    duty_cmd = sub.add_parser(
        "duty-alert",
        aliases=["duty_alert", "duty-evaluate"],
        help="Adjudicate one duty-alert batch JSON (missing reports / corrections)",
    )
    duty_cmd.add_argument("--batch-file", required=True, help="Path to a duty batch/snapshot JSON")

    scenario_cmd = sub.add_parser(
        "duty-scenario",
        aliases=["duty_scenario"],
        help="Run every snapshot of a duty alert scenario file through the desk",
    )
    scenario_cmd.add_argument("--scenario", default=str(default_duty_scenario_path()), help="Scenario JSON path")

    accept_cmd = sub.add_parser(
        "duty-accept",
        aliases=["duty_accept", "accept-duty"],
        help="Run the cross-zone missing->correction acceptance and read back alerts/receipts",
    )
    accept_cmd.add_argument("--scenario", default=str(default_duty_scenario_path()), help="Scenario JSON path")
    accept_cmd.add_argument("--ephemeral", action="store_true", help="Use a fresh temp DB/state dir")

    alerts_cmd = sub.add_parser(
        "list-alerts",
        aliases=["list_duty_alerts"],
        help="Read back persisted duty alerts for a batch",
    )
    alerts_cmd.add_argument("--batch-id", required=True)
    alerts_cmd.add_argument("--status", default=None, help="Filter by lifecycle status")
    alerts_cmd.add_argument("--limit", type=int, default=200)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        pipeline = LaundryFeaturePipeline(
            db_path=args.db_path,
            state_dir=args.state_dir,
            sample_dir=args.sample_dir,
        )
        if args.command == "demo":
            result = pipeline.run_dispatch_batch(obs_ts=args.obs_ts)
        elif args.command == "degraded":
            result = pipeline.run_degraded_scenario()
        elif args.command == "advance-gen":
            result = pipeline.advance_generation_and_propagate(
                generation_id=args.generation_id,
                expected_version=args.expected_version,
                effective_from=args.effective_from,
                effective_to=args.effective_to,
                params={
                    "feature_bins": args.feature_bins,
                    "dry_clean_weight": args.dry_clean_weight,
                    "pressing_weight": args.pressing_weight,
                },
                committed_at=args.committed_at,
            )
        elif args.command == "inspect-receipts":
            result = {
                "receipts": [r.to_dict() for r in pipeline.receipts.list_receipts(limit=args.limit)]
            }
        elif args.command in ("duty-alert", "duty_alert", "duty-evaluate"):
            payload = json.loads(Path(args.batch_file).read_text(encoding="utf-8"))
            result = pipeline.run_duty_alert_batch(payload)
        elif args.command in ("duty-scenario", "duty_scenario"):
            scenario = load_duty_scenario(args.scenario)
            desk = pipeline.duty_desk
            for baseline in scenario.get("baselines", []):
                desk.baselines.register(BaselineSnapshot.from_dict(baseline))
            results = []
            for snapshot in scenario.get("snapshots", []):
                payload = dict(snapshot)
                payload.setdefault("batch_id", scenario["batch_id"])
                results.append(pipeline.run_duty_alert_batch(payload))
            result = {
                "scenario_id": scenario.get("scenario_id"),
                "batch_id": scenario["batch_id"],
                "snapshot_results": [
                    {
                        "snapshot_id": r["run"]["snapshot_id"],
                        "run_id": r["run"]["run_id"],
                        "revision": r["run"]["revision"],
                        "verdict": r["verdict"],
                        "baseline_ref": r["baseline_ref"],
                        "alerts": r["alerts"],
                        "reconciliation": r["reconciliation"],
                        "receipt_id": r.get("receipt", {}).get("receipt_id"),
                    }
                    for r in results
                ],
            }
        elif args.command in ("duty-accept", "duty_accept", "accept-duty"):
            accept_pipeline = pipeline
            tmp_dir = None
            if getattr(args, "ephemeral", False):
                tmp_dir = tempfile.TemporaryDirectory(prefix="duty_accept_cli_")
                accept_pipeline = LaundryFeaturePipeline(
                    db_path=str(Path(tmp_dir.name) / "duty.sqlite3"),
                    state_dir=str(Path(tmp_dir.name) / "state"),
                    sample_dir=Path(__file__).resolve().parents[2] / "sample_data",
                )
            report = run_duty_scenario_acceptance(accept_pipeline, scenario_path=args.scenario)
            for check in report["checks"]:
                print(f"[{'PASS' if check['passed'] else 'FAIL'}] {check['name']}")
            result = report
            if not report["ok"]:
                print("验收结论：存在失败检查，见上方 [FAIL]。", file=sys.stderr)
                return 1
            print("验收结论：全部检查通过 —— 缺报范围裁定、待确认标记、更正撤回、收据反映撤回、同版基线均成立。")
        elif args.command in ("list-alerts", "list_duty_alerts"):
            result = {
                "batch_id": args.batch_id,
                "alerts": pipeline.duty_desk.list_alerts(
                    batch_id=args.batch_id, status=args.status, limit=args.limit
                ),
            }
        else:
            parser.error(f"Unknown command: {args.command}")
            return 2

        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    except LaundryFeatureError as exc:
        print(json.dumps(exc.to_dict(), ensure_ascii=False, indent=2), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
