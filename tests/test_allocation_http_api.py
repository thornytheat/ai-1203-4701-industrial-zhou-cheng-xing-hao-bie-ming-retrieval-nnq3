"""HTTP integration tests for the M8 inquiry-allocation endpoints."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from bearing_alias_search.http_server import build_http_server
from bearing_alias_search.pipeline import BearingSearchPipeline


PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = PROJECT_ROOT / "configs"
SAMPLE_DIR = PROJECT_ROOT / "sample_data"


class TestAllocationHttpApi(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.pipeline = BearingSearchPipeline(root / "api.sqlite3", CONFIG_DIR, root / "audit")
        self.pipeline.seed_from_directory(SAMPLE_DIR)
        self.server = build_http_server("127.0.0.1", 0, self.pipeline)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self._tmp.cleanup()

    def _post(self, path: str, payload: dict) -> dict:
        req = urllib.request.Request(
            f"{self.base}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _get(self, path: str) -> dict:
        with urllib.request.urlopen(f"{self.base}{path}", timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def test_allocate_withdraw_confirm_flow_over_http(self) -> None:
        catalog = {item["sku_id"]: item["canonical_code"] for item in
                   json.loads((SAMPLE_DIR / "bearing_catalog.json").read_text(encoding="utf-8"))}
        inventory = [
            {"sku_id": "BRG-NU208-EM-C3", "canonical_code": catalog["BRG-NU208-EM-C3"], "on_hand_qty": 1},
            {"sku_id": "BRG-7010C-P4", "canonical_code": catalog["BRG-7010C-P4"], "on_hand_qty": 2},
        ]
        synced = self._post("/api/v1/inventory/sync", {"inventory": inventory})
        self.assertEqual(synced["inventory_count"], 2)

        lines = [
            {"line_id": "L1", "raw_query": "NU208E-TVP2-C3 高温窑炉", "scene": "high_temp_kiln",
             "required_bore_mm": 40.0, "required_dynamic_kn": 54.0, "quantity": 1},
            {"line_id": "L2", "raw_query": "36110P4 主轴精磨", "scene": "spindle_precision",
             "required_bore_mm": 50.0, "required_dynamic_kn": 26.0, "quantity": 1},
        ]
        plan = self._post("/api/v1/inquiry/allocate", {"sheet_id": "HTTP-1", "lines": lines})
        self.assertEqual(plan["shortage_lines"], [])
        self.assertEqual(plan["revision"], 1)

        # Idempotent retry returns the same revision.
        replay = self._post("/api/v1/inquiry/allocate", {"sheet_id": "HTTP-1", "lines": lines})
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(replay["revision"], 1)

        # Withdrawal of the kiln SKU invalidates L1 only.
        receipt = self._post("/api/v1/inquiry/withdrawal", {
            "withdrawal_id": "W-HTTP-1", "sku_id": "BRG-NU208-EM-C3",
            "withdrawn_qty": 1, "reason": "late recall", "sheet_id": "HTTP-1",
        })
        self.assertEqual(receipt["invalidated_lines"], ["L1"])
        self.assertEqual(receipt["plan"]["shortage_lines"], ["L1"])

        read_back = self._get("/api/v1/inquiry/plan?sheet_id=HTTP-1")
        self.assertEqual(read_back["sheet_id"], "HTTP-1")

        # Confirm: L2 confirms, L1 stays short; sheet reports SHORTAGE.
        confirmed = self._post("/api/v1/inquiry/confirm", {"sheet_id": "HTTP-1"})
        states = {line["line_id"]: line["state"] for line in confirmed["lines"]}
        self.assertEqual(states, {"L1": "SHORTAGE", "L2": "CONFIRMED"})
        self.assertEqual(confirmed["sheet_status"], "SHORTAGE")

        withdrawals = self._get("/api/v1/inquiry/withdrawals")
        self.assertEqual(withdrawals["count"], 1)

    def test_allocate_requires_lines(self) -> None:
        import urllib.error
        req = urllib.request.Request(
            f"{self.base}/api/v1/inquiry/allocate",
            data=json.dumps({"sheet_id": "X"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 400)
        ctx.exception.close()


if __name__ == "__main__":
    unittest.main()
