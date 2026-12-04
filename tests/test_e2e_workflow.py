"""End-to-end tests covering CLI, ThreadingHTTPServer API, SQLite WAL restart persistence, and dirty traps."""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from bearing_alias_search.cli import main as cli_main
from bearing_alias_search.http_server import build_http_server
from bearing_alias_search.pipeline import BearingSearchPipeline


PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = PROJECT_ROOT / "configs"
SAMPLE_DIR = PROJECT_ROOT / "sample_data"


class TestBearingE2EWorkflow(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "e2e.sqlite3"
        self.audit_dir = Path(self._tmp.name) / "audit"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_cli(self, *args: str) -> tuple[int, dict]:
        buf = io.StringIO()
        argv = [
            "--db-path",
            str(self.db_path),
            "--config-dir",
            str(CONFIG_DIR),
            "--audit-dir",
            str(self.audit_dir),
            *args,
        ]
        with redirect_stdout(buf):
            code = cli_main(argv)
        return code, json.loads(buf.getvalue())

    def test_cli_init_search_and_restart_state_readback(self) -> None:
        code, seeded = self._run_cli("init", "--sample-dir", str(SAMPLE_DIR))
        self.assertEqual(code, 0)
        self.assertEqual(seeded["journal_mode"].lower(), "wal")
        self.assertGreaterEqual(seeded["catalog_skus"], 10)

        code, searched = self._run_cli(
            "search",
            "--query",
            "NU208E-TVP2-C3 高温窑炉",
            "--scene",
            "high_temp_kiln",
            "--bore-mm",
            "40.0",
            "--dynamic-kn",
            "54.0",
        )
        self.assertEqual(code, 0)
        self.assertEqual(searched["status_code"], "OK")
        self.assertTrue(searched["lexed"]["offsets_verified"])
        approved_codes = [c["canonical_code"] for c in searched["approved_candidates"]]
        blocked_codes = [c["canonical_code"] for c in searched["blocked_candidates"]]
        self.assertIn("NU208EM/C3", approved_codes)
        self.assertIn("NU208ECP/C3", blocked_codes)

        restarted = BearingSearchPipeline(self.db_path, CONFIG_DIR, self.audit_dir)
        traces = restarted.audit.list_traces()
        self.assertEqual(len(traces), 1)
        self.assertEqual(traces[0]["trace_id"], searched["trace_id"])

    def test_cli_dirty_diagnostics_and_snapshot_export(self) -> None:
        code, dirty = self._run_cli("demo-dirty", "--sample-dir", str(SAMPLE_DIR))
        self.assertEqual(code, 0)
        self.assertEqual(dirty["overlap_check"]["conflict_flag"], "OVERLAP_CONFLICT")
        self.assertIn("REWRITE_GRAPH_CYCLE_DETECTED", dirty["cycle_guard_error"])
        self.assertEqual(dirty["duplicate_key_conflicts"]["conflict_count"], 1)
        self.assertEqual(dirty["empty_match_response"]["status_code"], "EMPTY_MATCH_SET")
        self.assertTrue(dirty["offset_alignment_verified"])

        code, status = self._run_cli("audit-status", "--export-snapshot")
        self.assertEqual(code, 0)
        self.assertIn("snapshot_receipt", status)
        snap_file = Path(status["snapshot_receipt"]["snapshot_path"])
        self.assertTrue(snap_file.is_file())

    def test_cli_publish_next_lexicon_invalidates_rewrite_and_updates_traces(self) -> None:
        self._run_cli("init", "--sample-dir", str(SAMPLE_DIR))
        code, pub = self._run_cli(
            "publish-lexicon",
            "--file",
            str(SAMPLE_DIR / "standard_aliases_v2_dirty.json"),
            "--section",
            "valid_next_version",
        )
        self.assertEqual(code, 0)
        self.assertTrue(pub["accepted"])
        self.assertEqual(pub["version_tag"], "lex-2026.07")
        code, searched = self._run_cli("search", "--query", "6205-ZZ/HT200", "--scene", "high_temp_kiln")
        self.assertEqual(code, 0)
        self.assertEqual(searched["lexicon_version"], "lex-2026.07")
        self.assertIn("C3HT", searched["expansion"]["expanded_tokens"])

    def test_http_server_healthz_routes_query_and_conflict_status(self) -> None:
        pipeline = BearingSearchPipeline(self.db_path, CONFIG_DIR, self.audit_dir)
        pipeline.seed_from_directory(SAMPLE_DIR)
        server = build_http_server("127.0.0.1", 0, pipeline)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{port}"
            with urllib.request.urlopen(f"{base}/healthz", timeout=3) as resp:
                health = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(health["status"], "ok")
            with urllib.request.urlopen(f"{base}/routes", timeout=3) as resp:
                routes = json.loads(resp.read().decode("utf-8"))
                self.assertGreaterEqual(len(routes["routes"]), 6)

            req = urllib.request.Request(
                f"{base}/api/v1/query",
                data=json.dumps({"raw_query": "６２０５－２ＲＳＲ／Ｃ３ ⚙️", "scene": "general_motor"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                res = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(res["status_code"], "OK")
                self.assertTrue(res["lexed"]["offsets_verified"])

            dirty = json.loads((SAMPLE_DIR / "standard_aliases_v2_dirty.json").read_text(encoding="utf-8"))
            bad_req = urllib.request.Request(
                f"{base}/api/v1/lexicon/publish",
                data=json.dumps(dirty["overlapping_version"]).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as err_ctx:
                urllib.request.urlopen(bad_req, timeout=3)
            self.assertEqual(err_ctx.exception.code, 409)
            err_ctx.exception.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_anti_naive_spindle_scene_blocks_downgraded_p0_bearing(self) -> None:
        pipeline = BearingSearchPipeline(self.db_path, CONFIG_DIR, self.audit_dir)
        pipeline.seed_from_directory(SAMPLE_DIR)
        res = pipeline.search_query(
            raw_query="36110P4 主轴精磨",
            scene="spindle_precision",
            required_bore_mm=50.0,
            required_dynamic_kn=26.0,
        )
        approved = [c["canonical_code"] for c in res["approved_candidates"]]
        blocked = [c["canonical_code"] for c in res["blocked_candidates"]]
        self.assertIn("7010C/P4", approved)
        self.assertIn("7010C/P0", blocked)
