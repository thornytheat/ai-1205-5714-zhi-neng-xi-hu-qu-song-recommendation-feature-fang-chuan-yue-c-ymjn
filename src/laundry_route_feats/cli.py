"""Structured CLI entrypoints for laundry_route_feats."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Sequence

from laundry_route_feats.core import LaundryFeatureError
from laundry_route_feats.pipeline import LaundryFeaturePipeline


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
