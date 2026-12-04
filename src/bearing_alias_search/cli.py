"""Command-line interface for bearing alias search, lexicon versioning, dirty demos, and HTTP serving."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Sequence

from bearing_alias_search.http_server import build_http_server
from bearing_alias_search.pipeline import BearingSearchPipeline


def _default_paths() -> dict[str, str]:
    project_root = Path(__file__).resolve().parents[2]
    return {
        "db": os.environ.get("BEARING_DB_PATH", str(project_root / "data" / "bearing_ledger.sqlite3")),
        "configs": os.environ.get("BEARING_CONFIG_DIR", str(project_root / "configs")),
        "audit": os.environ.get("BEARING_AUDIT_DIR", str(project_root / "data" / "audit_snapshots")),
        "samples": os.environ.get("BEARING_SAMPLE_DIR", str(project_root / "sample_data")),
    }


def build_parser() -> argparse.ArgumentParser:
    defaults = _default_paths()
    parser = argparse.ArgumentParser(
        prog="bearing-alias-search",
        description="Industrial rolling-bearing alias rewrite and versioned retrieval CLI",
    )
    parser.add_argument("--db-path", default=defaults["db"], help="SQLite WAL ledger file path")
    parser.add_argument("--config-dir", default=defaults["configs"], help="Configuration JSON directory")
    parser.add_argument("--audit-dir", default=defaults["audit"], help="Atomic JSON audit snapshot directory")

    subparsers = parser.add_subparsers(dest="command", required=True)

    p_init = subparsers.add_parser("init", help="Seed bearing catalog, v1 alias lexicon, and swap rules")
    p_init.add_argument("--sample-dir", default=defaults["samples"], help="Sample data folder")

    p_search = subparsers.add_parser("search", help="Run a bearing alias procurement query")
    p_search.add_argument("--query", required=True, help="Raw bearing model designation query")
    p_search.add_argument("--scene", default="general_motor", help="Operating scene policy")
    p_search.add_argument("--bore-mm", type=float, default=None, help="Required bore diameter in mm")
    p_search.add_argument("--dynamic-kn", type=float, default=None, help="Required dynamic load in kN")
    p_search.add_argument("--top-k", type=int, default=8, help="Maximum candidates to return")
    p_search.add_argument("--auto-seed", action="store_true", help="Seed sample catalog if database is empty")
    p_search.add_argument("--sample-dir", default=defaults["samples"], help="Sample data folder for auto-seed")

    p_pub = subparsers.add_parser("publish-lexicon", help="Publish a new alias lexicon JSON file")
    p_pub.add_argument("--file", required=True, help="Path to lexicon JSON payload")
    p_pub.add_argument("--section", default="", help="Optional nested object key inside JSON file")

    p_dirty = subparsers.add_parser("demo-dirty", help="Run dirty-data resilience checks (overlap, cycle, conflicts, empty)")
    p_dirty.add_argument("--sample-dir", default=defaults["samples"], help="Sample data folder")

    p_status = subparsers.add_parser("audit-status", help="Read persisted SQLite state and optionally export snapshot")
    p_status.add_argument("--export-snapshot", action="store_true", help="Write atomic JSON audit snapshot")

    p_serve = subparsers.add_parser("serve", help="Start standard-library ThreadingHTTPServer API")
    p_serve.add_argument("--host", default=os.environ.get("BEARING_HOST", "127.0.0.1"))
    p_serve.add_argument("--port", type=int, default=int(os.environ.get("BEARING_PORT", "8000")))
    p_serve.add_argument("--sample-dir", default=defaults["samples"])

    p_inv = subparsers.add_parser("inventory-sync", help="Upsert on-hand stock levels from a JSON file")
    p_inv.add_argument("--file", required=True, help="JSON file with an inventory list (sku_id, canonical_code, on_hand_qty)")

    p_alloc = subparsers.add_parser("allocate", help="Compute a confirmable whole-sheet allocation plan")
    p_alloc.add_argument("--sheet-id", required=True, help="Stable inquiry sheet identifier")
    p_alloc.add_argument("--file", required=True, help="JSON file containing the inquiry line list")
    p_alloc.add_argument("--full-rebuild", action="store_true", help="Force recomputing every line")

    p_plan = subparsers.add_parser("allocation-plan", help="Read the latest allocation plan for a sheet")
    p_plan.add_argument("--sheet-id", required=True)

    p_confirm = subparsers.add_parser("confirm-allocation", help="Confirm pending allocations and deduct stock")
    p_confirm.add_argument("--sheet-id", required=True)
    p_confirm.add_argument("--expected-revision", type=int, default=None)

    p_withdraw = subparsers.add_parser("withdrawal", help="Register a supplier withdrawal and recompute the sheet")
    p_withdraw.add_argument("--withdrawal-id", required=True)
    p_withdraw.add_argument("--sku-id", required=True)
    p_withdraw.add_argument("--qty", type=int, required=True)
    p_withdraw.add_argument("--reason", default="supplier late withdrawal")
    p_withdraw.add_argument("--sheet-id", default="")
    p_withdraw.add_argument("--no-recompute", action="store_true")

    return parser


def _ensure_seeded(pipeline: BearingSearchPipeline, sample_dir: str) -> None:
    counts = pipeline.db.table_counts()
    if counts.get("bearing_skus", 0) == 0 or counts.get("lexicon_versions", 0) == 0:
        pipeline.seed_from_directory(sample_dir)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    pipeline = BearingSearchPipeline(
        db_path=args.db_path,
        config_dir=args.config_dir,
        audit_dir=args.audit_dir,
    )

    if args.command == "init":
        result = pipeline.seed_from_directory(args.sample_dir)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "search":
        if args.auto_seed:
            _ensure_seeded(pipeline, args.sample_dir)
        result = pipeline.search_query(
            raw_query=args.query,
            scene=args.scene,
            required_bore_mm=args.bore_mm,
            required_dynamic_kn=args.dynamic_kn,
            top_k=args.top_k,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "publish-lexicon":
        raw_payload = json.loads(Path(args.file).read_text(encoding="utf-8"))
        payload = raw_payload[args.section] if args.section else raw_payload
        result = pipeline.publish_lexicon_payload(payload)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["accepted"] else 2

    if args.command == "demo-dirty":
        _ensure_seeded(pipeline, args.sample_dir)
        result = pipeline.run_dirty_diagnostics(args.sample_dir)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "audit-status":
        summary = pipeline.state_summary()
        if args.export_snapshot and summary.get("active_lexicon"):
            active = summary["active_lexicon"]
            receipt = pipeline.audit.export_atomic_snapshot(
                active_lexicon_version=active["version_tag"],
                active_lexicon_hash=active["content_hash"],
                config_hash=pipeline.config_hash,
            )
            summary["snapshot_receipt"] = receipt.to_dict()
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    if args.command == "serve":
        _ensure_seeded(pipeline, args.sample_dir)
        server = build_http_server(args.host, args.port, pipeline)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
        return 0

    if args.command == "inventory-sync":
        payload = json.loads(Path(args.file).read_text(encoding="utf-8"))
        rows = payload["inventory"] if isinstance(payload, dict) else payload
        print(json.dumps(pipeline.sync_inventory(rows), ensure_ascii=False, indent=2))
        return 0

    if args.command == "allocate":
        payload = json.loads(Path(args.file).read_text(encoding="utf-8"))
        lines = payload["lines"] if isinstance(payload, dict) else payload
        plan = pipeline.allocate_sheet(args.sheet_id, lines, full_rebuild=args.full_rebuild)
        print(json.dumps(plan.to_dict(), ensure_ascii=False, indent=2))
        return 0

    if args.command == "allocation-plan":
        print(json.dumps(pipeline.get_allocation(args.sheet_id).to_dict(), ensure_ascii=False, indent=2))
        return 0

    if args.command == "confirm-allocation":
        plan = pipeline.confirm_allocation(args.sheet_id, expected_revision=args.expected_revision)
        print(json.dumps(plan.to_dict(), ensure_ascii=False, indent=2))
        return 0

    if args.command == "withdrawal":
        receipt = pipeline.register_supplier_withdrawal(
            withdrawal_id=args.withdrawal_id,
            sku_id=args.sku_id,
            withdrawn_qty=args.qty,
            reason=args.reason,
            sheet_id=args.sheet_id,
            recompute=not args.no_recompute,
        )
        print(json.dumps(receipt.to_dict(), ensure_ascii=False, indent=2))
        return 0

    parser.error(f"Unsupported command: {args.command}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
