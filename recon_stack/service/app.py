"""An HTTP surface for the ledger: health, metrics, balances, reconciliation.

Standard library only (`http.server`), because the interesting part is not the
framework — it is the three things every internal money API gets wrong:

  1. **Auth that is not a shared static token in a query string.** Requests are
     HMAC-SHA256 signed over `method + path + timestamp + body`, with a replay
     window. A stolen log line does not give you a working credential.
  2. **Rate limiting that fails closed.** A leaked key must not be able to hammer
     `POST /v1/recon/run` into a denial of service for everyone else.
  3. **Logs that cannot leak the credential.** We log method, path, status and
     duration. Never a header value, never a body.

    python -m recon_stack.service.app --db ledger.sqlite --port 8080
    GET  /healthz            integrity, balance, audit chain, lag, salt hygiene
    GET  /metrics            text exposition (see recon_stack/ops/metrics.py)
    GET  /v1/balance?user=&currency=
    GET  /v1/diffs?state=open
    POST /v1/recon/run       {"level": 0, "as_of": "..."}
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from ..ledger.core import Ledger
from ..ledger.exchange import Exchange
from ..ledger.recon import Reconciler
from ..ops import metrics

REPLAY_WINDOW_S = 300
RATE_LIMIT_PER_MIN = 60
MAX_BODY = 64 * 1024


class AuthError(Exception):
    pass


class RateLimiter:
    """Token bucket per key. Simple on purpose: one lock, no clock theft."""

    def __init__(self, per_minute: int = RATE_LIMIT_PER_MIN):
        self.per_minute = per_minute
        self._buckets: dict[str, tuple[float, float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        with self._lock:
            tokens, last = self._buckets.get(key, (float(self.per_minute), now))
            refill = (now - last) * (self.per_minute / 60.0)
            tokens = min(float(self.per_minute), tokens + refill)
            if tokens < 1.0:
                self._buckets[key] = (tokens, now)
                return False
            self._buckets[key] = (tokens - 1.0, now)
            return True


class Auth:
    def __init__(self, keys: dict[str, str], window_s: int = REPLAY_WINDOW_S,
                 expiries: dict[str, float] | None = None):
        if not keys:
            raise ValueError("no API keys configured")
        self.keys = keys
        self.window_s = window_s
        # key rotation: a key can be given an absolute expiry so it drops out of
        # service without a deploy and without a "just remove it later" promise
        self.expiries = expiries or {}

    def verify(self, headers: dict, method: str, path: str, body: bytes) -> str:
        key_id = headers.get("x-api-key")
        signature = headers.get("x-signature")
        timestamp = headers.get("x-timestamp")
        if not key_id or not signature or not timestamp:
            raise AuthError("missing x-api-key / x-signature / x-timestamp")
        secret = self.keys.get(key_id)
        if not secret:
            raise AuthError("unknown key id")
        expires = self.expiries.get(key_id)
        if expires is not None and time.time() > float(expires):
            raise AuthError("key expired")
        try:
            ts = int(timestamp)
        except ValueError as exc:
            raise AuthError("bad timestamp") from exc
        if abs(time.time() - ts) > self.window_s:
            raise AuthError("timestamp outside replay window")
        mac = hmac.new(secret.encode(), digestmod=hashlib.sha256)
        mac.update(f"{method}\n{path}\n{ts}\n".encode())
        mac.update(body)
        expected = mac.hexdigest()
        if not hmac.compare_digest(expected, signature):
            raise AuthError("bad signature")
        return key_id


def sign(secret: str, method: str, path: str, body: bytes = b"", ts: int | None = None) -> dict:
    """Client side helper — also what the tests use."""
    ts = int(time.time()) if ts is None else int(ts)
    mac = hmac.new(secret.encode(), digestmod=hashlib.sha256)
    mac.update(f"{method}\n{path}\n{ts}\n".encode())
    mac.update(body)
    return {"X-API-Key": "client", "X-Timestamp": str(ts), "X-Signature": mac.hexdigest()}


class App:
    def __init__(self, db_path: str, keys: dict[str, str], por_salt: str | None = None):
        self.ledger = Ledger(db_path, check_same_thread=False)
        self.exchange = Exchange(self.ledger)
        self.reconciler = Reconciler(self.ledger, self.exchange)
        self.auth = Auth(keys)
        self.limiter = RateLimiter()
        self.lock = threading.Lock()
        self.por_salt = por_salt or os.environ.get("RECON_POR_SALT") or "dev-salt"
        self.started_at = time.time()

    # ------------------------------------------------------------------- routes
    def healthz(self) -> dict:
        with self.lock:
            integrity = self.ledger.check_integrity()
            unbalanced = self.ledger.verify_balanced()
            audit_ok, audit_msg = self.ledger.verify_audit_chain()
        return {
            "status": "ok" if integrity["ok"] and not unbalanced and audit_ok else "degraded",
            "integrity": integrity,
            "balanced": not unbalanced,
            "audit_chain": audit_ok,
            "audit_message": audit_msg,
            "entry_seq": self.ledger.entry_seq(),
            "uptime_s": round(time.time() - self.started_at, 1),
            "por_salt_is_default": self.por_salt == "dev-salt",
        }

    def balance(self, user: str, currency: str) -> dict:
        with self.lock:
            return self.ledger.user_balance(user, currency)

    def diffs(self, state: str = "open") -> list[dict]:
        with self.lock:
            rows = self.ledger.q(
                "SELECT id, level, kind, state, amount_delta, currency, root_cause, opened_at"
                " FROM diff_ticket WHERE state = ? ORDER BY opened_at DESC LIMIT 200", (state,))
        return [dict(r) for r in rows]

    def _ensure_idem_table(self) -> None:
        with self.lock:
            self.ledger.conn.execute(
                "CREATE TABLE IF NOT EXISTS api_idempotency ("
                " key TEXT PRIMARY KEY, created_at TEXT NOT NULL, response TEXT NOT NULL)")
            self.ledger.conn.commit()

    def run_recon(self, level: int = 0, as_of: str | None = None,
                  idem_key: str | None = None) -> tuple[dict, bool]:
        """Returns (result, replayed). With an idempotency key the second caller
        of the same key gets the first answer, not a second reconciliation."""
        if idem_key:
            self._ensure_idem_table()
            with self.lock:
                row = self.ledger.one("SELECT response FROM api_idempotency WHERE key = ?", (idem_key,))
            if row:
                return json.loads(row["response"]), True
        with self.lock:
            result = self.reconciler.run(level=level, as_of=as_of)
        if idem_key:
            with self.lock:
                self.ledger.conn.execute(
                    "INSERT OR IGNORE INTO api_idempotency(key, created_at, response) VALUES (?,?,?)",
                    (idem_key, __import__("datetime").datetime.now(
                        __import__("datetime").timezone.utc).isoformat(),
                     json.dumps(result, ensure_ascii=False, default=str)))
                self.ledger.conn.commit()
        return result, False


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = "recon-stack"
        sys_version = ""

        def log_message(self, fmt, *args):  # noqa: D102 - redacted on purpose
            # method, path, status, duration only. No headers, no body.
            sys.stderr.write(f"{self.log_date_time_string()} {self.command} {urlparse(self.path).path} "
                             f"{getattr(self, '_status', '-')}\n")

        def _send(self, code: int, payload) -> None:
            body = payload if isinstance(payload, bytes) else json.dumps(
                payload, ensure_ascii=False, default=str).encode()
            self._status = code
            self.send_response(code)
            self.send_header("Content-Type", "text/plain; charset=utf-8" if isinstance(payload, bytes)
                             else "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            for k, v in getattr(self, "_extra_headers", {}).items():
                self.send_header(k, v)
            self._extra_headers = {}
            self.end_headers()
            self.wfile.write(body)
            metrics.inc("http_requests_total", code=str(code), method=self.command)

        def _guarded(self, method: str) -> None:
            parsed = urlparse(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                return self._send(413, {"error": "body too large"})
            body = self.rfile.read(length) if length else b""
            # the signature covers the full request target: path *and* query string,
            # otherwise `?user=alice` can be swapped for `?user=bob` under a valid mac
            target = parsed.path + (f"?{parsed.query}" if parsed.query else "")
            try:
                key_id = app.auth.verify({k.lower(): v for k, v in self.headers.items()},
                                         method, target, body)
            except AuthError as exc:
                return self._send(401, {"error": str(exc)})
            if not app.limiter.allow(key_id):
                metrics.inc("http_rate_limited_total", key=key_id)
                return self._send(429, {"error": "rate limit exceeded"})
            try:
                self._route(method, parsed, body)
            except Exception as exc:  # noqa: BLE001 - a 500 must not kill the server
                return self._send(500, {"error": f"{type(exc).__name__}: {exc}"})

        def _route(self, method: str, parsed, body: bytes) -> None:
            qs = parse_qs(parsed.query)
            if method == "GET" and parsed.path == "/healthz":
                return self._send(200, app.healthz())
            if method == "GET" and parsed.path == "/metrics":
                return self._send(200, metrics.render().encode())
            if method == "GET" and parsed.path == "/v1/balance":
                user = (qs.get("user") or [""])[0]
                ccy = (qs.get("currency") or ["USDT"])[0]
                return self._send(200, app.balance(user, ccy))
            if method == "GET" and parsed.path == "/v1/diffs":
                state = (qs.get("state") or ["open"])[0]
                return self._send(200, {"diffs": app.diffs(state)})
            if method == "POST" and parsed.path == "/v1/recon/run":
                payload = json.loads(body or b"{}")
                idem = self.headers.get("Idempotency-Key")
                result, replayed = app.run_recon(int(payload.get("level", 0)), payload.get("as_of"), idem)
                self._extra_headers = {"Idempotency-Replayed": "true"} if replayed else {}
                return self._send(200, result)
            return self._send(404, {"error": "no such route"})

        def do_GET(self):  # noqa: N802
            self._guarded("GET")

        def do_POST(self):  # noqa: N802
            self._guarded("POST")

    return Handler


def serve(db_path: str, port: int = 8080, keys: dict[str, str] | None = None,
          certfile: str | None = None, keyfile: str | None = None,
          expiries: dict[str, float] | None = None) -> ThreadingHTTPServer:
    keys = keys or {"client": os.environ.get("RECON_API_KEY") or "dev-secret"}
    app = App(db_path, keys)
    if expiries:
        app.auth.expiries = expiries
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(app))
    if certfile:
        # TLS terminates here when the service is exposed beyond loopback
        import ssl

        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(certfile, keyfile or certfile)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        server.scheme = "https"  # type: ignore[attr-defined]
    else:
        server.scheme = "http"  # type: ignore[attr-defined]
    server.app = app  # type: ignore[attr-defined]
    return server


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=":memory:")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--cert", default=os.environ.get("RECON_TLS_CERT"))
    ap.add_argument("--key", default=os.environ.get("RECON_TLS_KEY"))
    args = ap.parse_args()
    if not os.environ.get("RECON_API_KEY"):
        print("warning: RECON_API_KEY unset, using the development secret", file=sys.stderr)
    server = serve(args.db, args.port, certfile=args.cert, keyfile=args.key)
    print(f"listening on {server.scheme}://127.0.0.1:{server.server_address[1]}")  # type: ignore[attr-defined]
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
