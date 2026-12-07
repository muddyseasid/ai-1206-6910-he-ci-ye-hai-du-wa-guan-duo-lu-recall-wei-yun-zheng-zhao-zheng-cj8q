from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from helium_dewar_recall.hazmat_policy_vault import StalePolicyVersionError
from helium_dewar_recall.http_server import create_http_server
from helium_dewar_recall.service_bus import DewarRecallServiceBus


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="helium_dewar_recall",
        description="MRI liquid helium dewar multi-channel recall, hazmat gating, and allocation CLI",
    )
    parser.add_argument("--db-path", default=None, help="Path to SQLite WAL database file")
    parser.add_argument("--policy-path", default=None, help="Path to hazmat policy JSON config")
    parser.add_argument("--fleet-path", default=None, help="Path to dewar fleet JSON config")

    sub = parser.add_subparsers(dest="command", required=True)

    serve_p = sub.add_parser("serve", help="Start standard library HTTP API server")
    serve_p.add_argument("--host", default="0.0.0.0")
    serve_p.add_argument("--port", type=int, default=8000)

    demo_p = sub.add_parser("demo", help="Run clean end-to-end dispatch demonstration")
    demo_p.add_argument("--export-path", default=None)

    deg_p = sub.add_parser("degraded", help="Run dirty-data and isolation demonstration")
    deg_p.add_argument("--export-path", default=None)

    disp_p = sub.add_parser(
        "dispatch",
        help="Run per-order dispatch sheet with actual tank IDs, gaps, contention arbitration and ledger reconciliation",
    )
    disp_p.add_argument("--requests", default=None, help="JSON file with raw dispatch requests (default: contention scenario)")
    disp_p.add_argument("--fleet", default=None, help="JSON file with dewar fleet (default: contention scenario fleet)")
    disp_p.add_argument("--check-utc", default=None, help="Evaluation timestamp (ISO-8601 UTC)")
    disp_p.add_argument("--top-k", type=int, default=20)
    disp_p.add_argument("--export-path", default=None)

    parse_p = sub.add_parser("parse-req", help="Parse and normalize dewar request JSON file")
    parse_p.add_argument("--input", required=True)

    pol_p = sub.add_parser("publish-policy", help="Publish hazmat policy update with optimistic lock")
    pol_p.add_argument("--expected-version", type=int, required=True)
    pol_p.add_argument("--max-boiloff", type=float, default=None)
    pol_p.add_argument("--temperature", type=float, default=None)
    pol_p.add_argument("--note", default="cli policy update")

    eval_p = sub.add_parser("eval", help="Evaluate Recall@K, MRR, and quarantine F1 from JSON cases")
    eval_p.add_argument("--input", required=True)
    eval_p.add_argument("--k", type=int, default=5)

    exp_p = sub.add_parser("export-ledger", help="Atomically export audit ledger JSON")
    exp_p.add_argument("--output", required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    bus = DewarRecallServiceBus(
        db_path=args.db_path,
        policy_path=args.policy_path,
        fleet_path=args.fleet_path,
    )

    if args.command == "serve":
        server = create_http_server(bus, host=args.host, port=args.port)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
        return 0

    if args.command == "demo":
        out = bus.run_demo_scenario(export_path=args.export_path)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if args.command == "degraded":
        out = bus.run_degraded_scenario(export_path=args.export_path)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if args.command == "dispatch":
        if args.requests:
            raw_requests = json.loads(Path(args.requests).read_text(encoding="utf-8-sig"))
            requests_list = raw_requests if isinstance(raw_requests, list) else [raw_requests]
            raw_fleet = None
            if args.fleet:
                fleet_data = json.loads(Path(args.fleet).read_text(encoding="utf-8-sig"))
                raw_fleet = fleet_data if isinstance(fleet_data, list) else [fleet_data]
            out = bus.execute_dispatch(
                raw_requests=requests_list,
                raw_fleet=raw_fleet,
                check_utc=args.check_utc,
                top_k=args.top_k,
                export_path=args.export_path,
            )
        else:
            out = bus.run_contention_scenario(export_path=args.export_path)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if args.command == "parse-req":
        raw = json.loads(Path(args.input).read_text(encoding="utf-8-sig"))
        items = raw if isinstance(raw, list) else [raw]
        res = bus.lexer.parse_batch(items)
        print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2))
        return 0

    if args.command == "publish-policy":
        updates: dict[str, object] = {}
        if args.max_boiloff is not None:
            updates["max_daily_boiloff_pct"] = args.max_boiloff
        if args.temperature is not None:
            updates["temperature"] = args.temperature
        try:
            receipt = bus.publish_policy_update(
                expected_version=args.expected_version,
                updates=updates,
                created_by="cli_operator",
                note=args.note,
            )
            print(json.dumps(receipt, ensure_ascii=False, indent=2))
            return 0
        except StalePolicyVersionError as exc:
            print(json.dumps({"error": str(exc), "code": "STALE_POLICY_VERSION"}, ensure_ascii=False))
            return 2

    if args.command == "eval":
        cases = json.loads(Path(args.input).read_text(encoding="utf-8-sig"))
        report = bus.evaluator.evaluate_suite(cases, k=args.k)
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        return 0

    if args.command == "export-ledger":
        summary = bus.ledger.export_atomic_json(args.output)
        print(json.dumps(summary.to_dict(), ensure_ascii=False, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
