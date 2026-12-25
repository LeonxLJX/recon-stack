"""The service over a real socket: auth, replay window, rate limit, redaction."""

import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from recon_stack.ledger.core import Ledger
from recon_stack.ledger.exchange import Exchange
from recon_stack.service import App, serve, sign

KEY = "test-secret"
BASE = {"X-API-Key": "client"}


class ServiceOverSocket(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        server = serve(":memory:", port=0, keys={"client": KEY})
        cls.server: ThreadingHTTPServer = server
        cls.app: App = server.app  # type: ignore[attr-defined]
        ex = Exchange(cls.app.ledger)
        ex.bootstrap()
        ex.create_user("alice")
        ex.fund_platform("USDT", "1000", "0xSVC")
        ex.sim_deposit("alice", "USDT", "250", "0xSVC_DEP")
        ex.sim_confirm("0xSVC_DEP", 12)
        cls.port = server.server_address[1]
        cls.thread = threading.Thread(target=server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    # ------------------------------------------------------------------ helpers
    def _call(self, method, path, headers=None, body=b""):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=body or None,
                                     method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def _signed(self, method, path, body=b""):
        headers = sign(KEY, method, path, body)
        headers["Content-Type"] = "application/json"
        return headers

    # -------------------------------------------------------------------- tests
    def test_unsigned_request_is_rejected(self):
        code, _ = self._call("GET", "/healthz")
        self.assertEqual(code, 401)
        code, _ = self._call("GET", "/healthz", {**BASE, "X-Timestamp": "1", "X-Signature": "deadbeef"})
        self.assertEqual(code, 401)

    def test_signed_request_returns_health(self):
        code, body = self._call("GET", "/healthz", self._signed("GET", "/healthz"))
        self.assertEqual(code, 200)
        payload = json.loads(body)
        self.assertEqual(payload["status"], "ok")
        self.assertTrue(payload["balanced"])
        self.assertTrue(payload["por_salt_is_default"])  # loud, because it is not production hygiene

    def test_replay_outside_window_is_rejected(self):
        headers = sign(KEY, "GET", "/healthz", ts=1)
        code, _ = self._call("GET", "/healthz", headers)
        self.assertEqual(code, 401)

    def test_body_signature_binds_the_payload(self):
        body = b'{"level": 0}'
        headers = self._signed("POST", "/v1/recon/run", body)
        tampered = b'{"level": 3}'
        code, _ = self._call("POST", "/v1/recon/run", headers, tampered)
        self.assertEqual(code, 401)
        code, payload = self._call("POST", "/v1/recon/run", self._signed("POST", "/v1/recon/run", body), body)
        self.assertEqual(code, 200)
        self.assertIn("result_hash", json.loads(payload))

    def test_balance_endpoint(self):
        path = "/v1/balance?user=alice&currency=USDT"
        code, body = self._call("GET", path, self._signed("GET", path))
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["net_human"], "250.000000")

    def test_idempotency_key_returns_the_first_answer(self):
        body = b'{"level": 0}'
        headers = self._signed("POST", "/v1/recon/run", body)
        headers["Idempotency-Key"] = "recon-2026-12-26"
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/v1/recon/run", data=body,
                                     method="POST", headers=headers)
        with urllib.request.urlopen(req, timeout=5) as resp:
            first = resp.read()
            first_replayed = resp.headers.get("Idempotency-Replayed")
        with urllib.request.urlopen(req, timeout=5) as resp:
            second = resp.read()
            second_replayed = resp.headers.get("Idempotency-Replayed")
        self.assertIsNone(first_replayed)
        self.assertEqual(second_replayed, "true")
        self.assertEqual(json.loads(first)["result_hash"], json.loads(second)["result_hash"])

    def test_metrics_endpoint_is_text_exposition(self):
        code, body = self._call("GET", "/metrics", self._signed("GET", "/metrics"))
        self.assertEqual(code, 200)
        text = body.decode()
        self.assertIn("http_requests_total", text)
        self.assertNotIn("test-secret", text)

    def test_rate_limit_returns_429(self):
        app = App(":memory:", {"client": KEY})
        app.limiter.per_minute = 2
        server = ThreadingHTTPServer(("127.0.0.1", 0), __import__(
            "recon_stack.service.app", fromlist=["make_handler"]).make_handler(app))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            codes = []
            for _ in range(4):
                headers = sign(KEY, "GET", "/healthz")
                req = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}/healthz", headers=headers)
                try:
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        codes.append(resp.status)
                except urllib.error.HTTPError as exc:
                    codes.append(exc.code)
            self.assertIn(429, codes)
        finally:
            server.shutdown()
            server.server_close()

    def test_rate_limiter_refills_over_time(self):
        from recon_stack.service import RateLimiter

        rl = RateLimiter(per_minute=60)
        self.assertTrue(rl.allow("k", now=0))
        for _ in range(59):
            rl.allow("k", now=0)
        self.assertFalse(rl.allow("k", now=0))
        self.assertTrue(rl.allow("k", now=2))  # 2s x 1/s refill

    def test_ledger_state_is_readable_after_traffic(self):
        ledger = Ledger.__new__(Ledger)  # noqa: F841 - documentation: app owns the connection
        self.assertEqual(self.app.ledger.scalar(
            "SELECT COUNT(*) FROM chain_tx WHERE tx_hash = '0xSVC_DEP'"), 1)


if __name__ == "__main__":
    unittest.main()
