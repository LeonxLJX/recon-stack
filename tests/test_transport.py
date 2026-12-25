"""Transport-level tests: TLS handshake, key expiry, and alert delivery over HTTP."""

import json
import os
import shutil
import ssl
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from recon_stack.ops.alerts import WebhookSink
from recon_stack.service import serve, sign

KEY = "tls-secret"


def _openssl() -> str | None:
    return shutil.which("openssl")


class TLS(unittest.TestCase):
    @unittest.skipUnless(_openssl(), "openssl not installed: cannot mint a throwaway cert")
    def test_https_round_trip_with_a_real_handshake(self):
        workdir = tempfile.mkdtemp(prefix="recon_tls_")
        cert = os.path.join(workdir, "cert.pem")
        key = os.path.join(workdir, "key.pem")
        env = dict(os.environ)
        for candidate in (env.get("OPENSSL_CONF"), r"C:\Program Files\Git\usr\ssl\openssl.cnf",
                          "/etc/ssl/openssl.cnf", "/usr/local/etc/openssl/openssl.cnf"):
            if candidate and os.path.exists(candidate):
                env["OPENSSL_CONF"] = candidate
                break
        proc = subprocess.run(
            [_openssl(), "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
             "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
             "-keyout", key, "-out", cert],
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=env)
        if proc.returncode != 0:
            # Git for Windows ships an openssl.exe that cannot run outside its own
            # environment (missing DLLs). That is an environment limitation, not a
            # TLS defect, so say so instead of failing or pretending to pass.
            self.skipTest("openssl here cannot mint a cert: " + proc.stderr.strip()[-200:])

        server = serve(":memory:", port=0, keys={"client": KEY}, certfile=cert, keyfile=key)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        ctx = ssl.create_default_context()
        ctx.check_hostname = False          # self-signed in a test; the handshake is still real
        ctx.verify_mode = ssl.CERT_NONE
        try:
            url = f"https://127.0.0.1:{server.server_address[1]}/healthz"
            req = urllib.request.Request(url, headers=sign(KEY, "GET", "/healthz"))
            with urllib.request.urlopen(req, timeout=5, context=ctx) as resp:
                payload = json.loads(resp.read())
            self.assertEqual(payload["status"], "ok")
            self.assertEqual(server.scheme, "https")
            # plaintext to a TLS port must fail, or the wrap did nothing
            with self.assertRaises(Exception):
                urllib.request.urlopen(f"http://127.0.0.1:{server.server_address[1]}/healthz", timeout=3)
        finally:
            server.shutdown()
            server.server_close()
            shutil.rmtree(workdir, ignore_errors=True)


class KeyExpiry(unittest.TestCase):
    def test_expired_key_is_rejected_and_live_key_is_not(self):
        import time as _time

        server = serve(":memory:", port=0, keys={"client": KEY, "retired": "old-secret"},
                       expiries={"retired": _time.time() - 1})
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        port = server.server_address[1]
        try:
            good = sign(KEY, "GET", "/healthz")
            req = urllib.request.Request(f"http://127.0.0.1:{port}/healthz", headers=good)
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
            stale = sign("old-secret", "GET", "/healthz")
            stale["X-API-Key"] = "retired"
            stale_req = urllib.request.Request(f"http://127.0.0.1:{port}/healthz", headers=stale)
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(stale_req, timeout=5)
            self.assertEqual(ctx.exception.code, 401)
        finally:
            server.shutdown()
            server.server_close()


class _Sink(BaseHTTPRequestHandler):
    codes = [500, 200]
    received: list[dict] = []

    def log_message(self, fmt, *args):  # noqa: D102 - silence
        pass

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        _Sink.received.append(json.loads(self.rfile.read(length) or b"{}"))
        code = _Sink.codes.pop(0) if _Sink.codes else 200
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self.end_headers()


class Webhook(unittest.TestCase):
    def setUp(self):
        _Sink.codes = [500, 200]
        _Sink.received = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Sink)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/hook"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_retries_a_5xx_then_delivers(self):
        sink = WebhookSink(self.url, retries=3, backoff=0.01)
        result = sink.send([{"rule": "solvency_negative", "severity": "critical", "detail": {"currency": "USDT"}}])
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["attempts"], 2)
        self.assertEqual(sink.delivered, 1)
        self.assertEqual(_Sink.received[-1]["alerts"][0]["rule"], "solvency_negative")

    def test_gives_up_on_4xx_without_hammering(self):
        _Sink.codes = [400]
        sink = WebhookSink(self.url, retries=3, backoff=0.01)
        result = sink.send([{"rule": "x", "severity": "critical", "detail": {}}])
        self.assertFalse(result["ok"])
        self.assertEqual(result["attempts"], 1)
        self.assertEqual(sink.failed, 1)

    def test_unreachable_sink_does_not_raise(self):
        sink = WebhookSink("http://127.0.0.1:9/nope", retries=2, backoff=0.01)
        result = sink.send([{"rule": "x", "severity": "critical", "detail": {}}])
        self.assertFalse(result["ok"])
        self.assertIn("attempts", result)


if __name__ == "__main__":
    unittest.main()
