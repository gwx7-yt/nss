import os
import sys
import tempfile
import types
import unittest
from unittest.mock import MagicMock, patch

os.environ["ARTHYQ_SKIP_STARTUP_TASKS"] = "1"
os.environ["MARKET_CACHE_TTL_SECONDS"] = "45"
os.environ["ALLOWED_CORS_ORIGINS"] = "https://arthyq.com,http://127.0.0.1:4173"

# Allow running security/cache unit tests on dev machines without optional Render-only packages.
if "psycopg2" not in sys.modules:
    try:
        import psycopg2  # noqa: F401
    except ImportError:
        pg_stub = types.ModuleType("psycopg2")
        pg_stub.extras = types.SimpleNamespace(RealDictCursor=object, execute_batch=MagicMock())
        pg_stub.connect = MagicMock()
        sys.modules["psycopg2"] = pg_stub
        sys.modules["psycopg2.extras"] = pg_stub.extras

if "pandas" not in sys.modules:
    try:
        import pandas  # noqa: F401
    except ImportError:
        sys.modules["pandas"] = types.ModuleType("pandas")

if "httpx" not in sys.modules:
    try:
        import httpx  # noqa: F401
    except ImportError:
        httpx_stub = types.ModuleType("httpx")
        httpx_stub.HTTPStatusError = type("HTTPStatusError", (Exception,), {})
        sys.modules["httpx"] = httpx_stub

_needs_nepse_stub = True
if "nepse" in sys.modules and hasattr(sys.modules["nepse"], "Nepse"):
    _needs_nepse_stub = False
else:
    try:
        from nepse import Nepse as _ExistingNepse  # noqa: F401
        _needs_nepse_stub = False
    except Exception:
        _needs_nepse_stub = True

if _needs_nepse_stub:
    nepse_stub = types.ModuleType("nepse")

    class _StubNepse:
        def __init__(self):
            self.tls_verification = None

        def setTLSVerification(self, enabled):
            self.tls_verification = enabled

        def getPriceVolume(self):
            return []

        def getCompanyList(self):
            return []

        def getSecurityList(self):
            return []

        def getTopGainers(self):
            return []

        def getTopLosers(self):
            return []

        def getLiveMarket(self):
            return []

        def getSummary(self):
            return []

        def isNepseOpen(self):
            return {"isOpen": "CLOSE"}

        def getNepseSubIndices(self):
            return []

        def getNepseIndex(self):
            return []

    nepse_stub.Nepse = _StubNepse
    sys.modules["nepse"] = nepse_stub

import read_data


class BackendSecurityAndCacheTests(unittest.TestCase):
    def setUp(self):
        self.client = read_data.app.test_client()
        with read_data._cache_lock:
            read_data._cache_store.clear()
        with read_data._rate_limit_lock:
            read_data._rate_limit_bucket.clear()

    def test_obsolete_unauthenticated_endpoints_removed(self):
        self.assertEqual(self.client.get("/get_user?username=admin").status_code, 404)
        self.assertEqual(self.client.post("/simulateTrade", json={"symbol": "NABIL", "credits": 1000}).status_code, 404)
        self.assertEqual(self.client.get("/checkProfitLoss?symbol=NABIL").status_code, 404)
        self.assertEqual(self.client.get("/debug/dns").status_code, 404)

    def test_ohlc_admin_endpoints_require_configured_token(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ARTHYQ_OHLC_ADMIN_TOKEN", None)
            self.assertEqual(self.client.get("/api/ohlc/refresh").status_code, 405)
            self.assertEqual(self.client.post("/api/ohlc/refresh").status_code, 503)
            self.assertEqual(self.client.post("/api/ohlc/snapshot").status_code, 503)

    def test_ohlc_admin_endpoints_reject_wrong_token_and_accept_valid_token(self):
        with patch.dict(os.environ, {"ARTHYQ_OHLC_ADMIN_TOKEN": "top-secret-token"}):
            self.assertEqual(self.client.post("/api/ohlc/refresh").status_code, 401)
            self.assertEqual(
                self.client.post("/api/ohlc/refresh", headers={"Authorization": "Bearer wrong"}).status_code,
                401,
            )
            self.assertEqual(
                self.client.post("/api/ohlc/snapshot", headers={"Authorization": "Bearer wrong"}).status_code,
                401,
            )

            with patch.object(read_data, "ensure_ohlc_table"), patch.object(
                read_data, "refresh_daily_ohlc", return_value={"upserted": 2}
            ):
                resp = self.client.post(
                    "/api/ohlc/refresh",
                    headers={"Authorization": "Bearer top-secret-token"},
                )
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.get_json(), {"upserted": 2})

            with tempfile.TemporaryDirectory() as tmpdir:
                tmp_history = os.path.join(tmpdir, "ohlc_history.json")
                with patch.object(read_data, "OHLC_HISTORY_PATH", tmp_history), patch.object(
                    read_data.nepse,
                    "getPriceVolume",
                    return_value=[
                        {
                            "symbol": "NABIL",
                            "openPrice": 510,
                            "highPrice": 525,
                            "lowPrice": 505,
                            "lastTradedPrice": 520,
                            "totalTradeQuantity": 1000,
                        }
                    ],
                ):
                    snap = self.client.post(
                        "/api/ohlc/snapshot",
                        headers={"Authorization": "Bearer top-secret-token"},
                    )
                    self.assertEqual(snap.status_code, 200)
                    self.assertEqual(snap.get_json()["symbolsUpdated"], 1)

    def test_cors_allows_configured_origins_and_blocks_evil_origin(self):
        with patch.object(read_data.nepse, "isNepseOpen", return_value={"isOpen": "CLOSE"}):
            ok_resp = self.client.get("/IsNepseOpen", headers={"Origin": "https://arthyq.com"})
            self.assertEqual(ok_resp.headers.get("Access-Control-Allow-Origin"), "https://arthyq.com")

            evil_resp = self.client.get("/IsNepseOpen", headers={"Origin": "https://evil.example"})
            self.assertIsNone(evil_resp.headers.get("Access-Control-Allow-Origin"))

    def test_tls_verification_enabled_by_default_and_no_silent_insecure_fallback(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NEPSE_INSECURE_TLS", None)
            self.assertFalse(read_data._allow_insecure_nepse_tls())
            self.assertNotEqual(read_data._nepse_tls_verify(), False)

            with patch.object(
                read_data.requests,
                "get",
                side_effect=read_data.SSLError("certificate verify failed"),
            ) as mock_get:
                with self.assertRaises(read_data.SSLError):
                    read_data._fetch_nepse_json("/api/nots/security/1")
                for call in mock_get.call_args_list:
                    self.assertNotEqual(call.kwargs.get("verify"), False)

    def test_market_endpoints_share_ttl_cache(self):
        pv_mock = MagicMock(
            return_value=[
                {"symbol": "NABIL", "lastTradedPrice": 520.0, "percentageChange": 1.25},
            ]
        )
        comp_mock = MagicMock(
            return_value=[
                {"symbol": "NABIL", "companyName": "Nabil Bank", "sectorName": "Commercial Banks"},
            ]
        )
        with patch.object(read_data.nepse, "getPriceVolume", pv_mock), patch.object(
            read_data.nepse, "getCompanyList", comp_mock
        ):
            r1 = self.client.get("/PriceVolume")
            r2 = self.client.get("/PriceVolume")
            r3 = self.client.get("/StockPrice?symbol=NABIL")
            r4 = self.client.get("/AllStocks")
            r5 = self.client.get("/AllStocks")

            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(r3.status_code, 200)
            self.assertEqual(r3.get_json(), {"symbol": "NABIL", "price": 520.0})
            self.assertEqual(r4.status_code, 200)
            self.assertEqual(r5.status_code, 200)
            self.assertEqual(pv_mock.call_count, 1)
            self.assertEqual(comp_mock.call_count, 1)

    def test_rate_limit_uses_rightmost_forwarded_ip_against_spoofing(self):
        with patch.object(read_data.nepse, "getNepseIndex", return_value=[]):
            for idx in range(read_data.RATE_LIMIT_MAX_REQUESTS):
                # Attacker rotates leftmost spoofed IP while proxy appends real IP 203.0.113.9
                resp = self.client.get(
                    "/api/nepse-index",
                    headers={"X-Forwarded-For": f"10.0.0.{idx}, 203.0.113.9"},
                )
                self.assertEqual(resp.status_code, 200)
            blocked = self.client.get(
                "/api/nepse-index",
                headers={"X-Forwarded-For": "10.0.0.99, 203.0.113.9"},
            )
            self.assertEqual(blocked.status_code, 429)


if __name__ == "__main__":
    unittest.main()
