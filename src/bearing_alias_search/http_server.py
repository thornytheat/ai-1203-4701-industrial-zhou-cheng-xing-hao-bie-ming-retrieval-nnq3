"""Standard-library ThreadingHTTPServer exposing bearing alias search and lexicon APIs."""

from __future__ import annotations

import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from bearing_alias_search.pipeline import BearingSearchPipeline
from bearing_alias_search.inquiry_allocation.contracts import StaleAllocationRevisionError
from bearing_alias_search.suffix_rewriter.contracts import RewriteCycleError
from bearing_alias_search.synonym_ledger.contracts import OverlapConflictError, StaleRevisionError


ROUTE_TABLE = [
    {"method": "GET", "path": "/healthz", "summary": "Liveness and SQLite WAL status probe"},
    {"method": "GET", "path": "/routes", "summary": "List registered HTTP API endpoints"},
    {"method": "GET", "path": "/api/v1/status", "summary": "Inspect persisted catalog, active lexicon, and conflict counts"},
    {"method": "GET", "path": "/api/v1/lexicon/versions", "summary": "List all lexicon versions for a standard family"},
    {"method": "POST", "path": "/api/v1/lexicon/publish", "summary": "Publish a new lexicon version with overlap and lock checks"},
    {"method": "POST", "path": "/api/v1/query", "summary": "Execute bearing alias rewrite, retrieval, scoring, and swap gating"},
    {"method": "GET", "path": "/api/v1/audit/traces", "summary": "Read persisted query trace audit records"},
    {"method": "POST", "path": "/api/v1/audit/export", "summary": "Export atomic JSON snapshot of query audit ledger"},
    {"method": "POST", "path": "/api/v1/inventory/sync", "summary": "Upsert on-hand bearing stock levels used by sheet allocation"},
    {"method": "POST", "path": "/api/v1/inquiry/allocate", "summary": "Compute a confirmable whole-sheet allocation from gate-approved recommendations"},
    {"method": "GET", "path": "/api/v1/inquiry/plan", "summary": "Read the latest allocation plan and shortage lines for an inquiry sheet"},
    {"method": "POST", "path": "/api/v1/inquiry/confirm", "summary": "Confirm pending allocations and deduct reserved inventory"},
    {"method": "POST", "path": "/api/v1/inquiry/withdrawal", "summary": "Register a supplier withdrawal, invalidate pending holds, and recompute"},
    {"method": "GET", "path": "/api/v1/inquiry/withdrawals", "summary": "List recorded supplier withdrawal events"},
]


class BearingHttpServer(ThreadingHTTPServer):
    """Threaded HTTP server carrying a bound BearingSearchPipeline instance."""

    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], pipeline: BearingSearchPipeline) -> None:
        self.pipeline = pipeline
        super().__init__(server_address, BearingRequestHandler)


class BearingRequestHandler(BaseHTTPRequestHandler):
    """JSON request handler routing GET/POST requests to BearingSearchPipeline."""

    server: BearingHttpServer

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = int(self.headers.get("Content-Length", "0"))
        if raw_len <= 0:
            return {}
        raw_bytes = self.rfile.read(raw_len)
        parsed = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("JSON request body must be an object")
        return parsed

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        try:
            if path == "/healthz":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "status": "ok",
                        "service": "bearing_alias_search",
                        "journal_mode": self.server.pipeline.db.journal_mode(),
                    },
                )
                return
            if path == "/routes":
                self._send_json(HTTPStatus.OK, {"routes": ROUTE_TABLE})
                return
            if path == "/api/v1/status":
                family = query.get("family", ["ISO_MULTI_STD"])[0]
                self._send_json(HTTPStatus.OK, self.server.pipeline.state_summary(family))
                return
            if path == "/api/v1/lexicon/versions":
                family = query.get("family", ["ISO_MULTI_STD"])[0]
                versions = self.server.pipeline.ledger.list_versions(family)
                self._send_json(HTTPStatus.OK, {"family": family, "versions": versions})
                return
            if path == "/api/v1/audit/traces":
                limit = int(query.get("limit", ["50"])[0])
                lexicon_ver = query.get("lexicon_version", [""])[0]
                traces = self.server.pipeline.audit.list_traces(limit=limit, lexicon_version=lexicon_ver)
                self._send_json(HTTPStatus.OK, {"count": len(traces), "traces": traces})
                return
            if path == "/api/v1/inquiry/plan":
                sheet_id = query.get("sheet_id", [""])[0]
                if not sheet_id:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "sheet_id is required"})
                    return
                self._send_json(HTTPStatus.OK, self.server.pipeline.get_allocation(sheet_id).to_dict())
                return
            if path == "/api/v1/inquiry/withdrawals":
                rows = self.server.pipeline.allocator.list_withdrawals()
                self._send_json(HTTPStatus.OK, {"count": len(rows), "withdrawals": rows})
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown route: {path}"})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            body = self._read_json_body()
            if path == "/api/v1/query":
                raw_query = str(body.get("raw_query", "")).strip()
                if not raw_query:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "raw_query is required"})
                    return
                res = self.server.pipeline.search_query(
                    raw_query=raw_query,
                    scene=str(body.get("scene", "general_motor")),
                    required_bore_mm=body.get("required_bore_mm"),
                    required_dynamic_kn=body.get("required_dynamic_kn"),
                    top_k=int(body.get("top_k", 8)),
                    query_id=str(body.get("query_id", "HTTP-Q")),
                    family=str(body.get("family", "ISO_MULTI_STD")),
                    enable_ips=bool(body.get("enable_ips", True)),
                )
                self._send_json(HTTPStatus.OK, res)
                return
            if path == "/api/v1/lexicon/publish":
                pub_res = self.server.pipeline.publish_lexicon_payload(body)
                status_code = HTTPStatus.CREATED if pub_res["accepted"] else HTTPStatus.CONFLICT
                self._send_json(status_code, pub_res)
                return
            if path == "/api/v1/audit/export":
                family = str(body.get("family", "ISO_MULTI_STD"))
                filename = str(body.get("filename", "query_trace_snapshot.json"))
                active = self.server.pipeline.ledger.get_active_version(family)
                receipt = self.server.pipeline.audit.export_atomic_snapshot(
                    active_lexicon_version=active.version_tag,
                    active_lexicon_hash=active.content_hash,
                    config_hash=self.server.pipeline.config_hash,
                    filename=filename,
                )
                self._send_json(HTTPStatus.OK, receipt.to_dict())
                return
            if path == "/api/v1/inventory/sync":
                inventory_rows = body.get("inventory", [])
                if not isinstance(inventory_rows, list) or not inventory_rows:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "inventory list is required"})
                    return
                self._send_json(HTTPStatus.OK, self.server.pipeline.sync_inventory(inventory_rows))
                return
            if path == "/api/v1/inquiry/allocate":
                sheet_id = str(body.get("sheet_id", "")).strip()
                payload_lines = body.get("lines", [])
                if not sheet_id:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "sheet_id is required"})
                    return
                if not isinstance(payload_lines, list) or not payload_lines:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "lines list is required"})
                    return
                plan = self.server.pipeline.allocate_sheet(
                    sheet_id=sheet_id,
                    payload_lines=payload_lines,
                    full_rebuild=bool(body.get("full_rebuild", False)),
                )
                self._send_json(HTTPStatus.OK, plan.to_dict())
                return
            if path == "/api/v1/inquiry/confirm":
                sheet_id = str(body.get("sheet_id", "")).strip()
                if not sheet_id:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "sheet_id is required"})
                    return
                expected_revision = body.get("expected_revision")
                plan = self.server.pipeline.confirm_allocation(
                    sheet_id,
                    expected_revision=int(expected_revision) if expected_revision is not None else None,
                )
                self._send_json(HTTPStatus.OK, plan.to_dict())
                return
            if path == "/api/v1/inquiry/withdrawal":
                withdrawal_id = str(body.get("withdrawal_id", "")).strip()
                sku_id = str(body.get("sku_id", "")).strip()
                if not withdrawal_id or not sku_id:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "withdrawal_id and sku_id are required"})
                    return
                receipt = self.server.pipeline.register_supplier_withdrawal(
                    withdrawal_id=withdrawal_id,
                    sku_id=sku_id,
                    withdrawn_qty=int(body.get("withdrawn_qty", 1)),
                    reason=str(body.get("reason", "")),
                    sheet_id=str(body.get("sheet_id", "")),
                    recompute=bool(body.get("recompute", True)),
                )
                self._send_json(HTTPStatus.OK, receipt.to_dict())
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown route: {path}"})
        except (StaleRevisionError, OverlapConflictError, StaleAllocationRevisionError) as exc:
            self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
        except (RewriteCycleError, ValueError, KeyError, json.JSONDecodeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})


def build_http_server(host: str, port: int, pipeline: BearingSearchPipeline) -> BearingHttpServer:
    return BearingHttpServer((host, port), pipeline)
