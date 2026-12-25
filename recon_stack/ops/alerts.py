"""Alert rules with severity, evaluated against live state.

The point is not to have alerts. It is that each one names the exact condition
that makes a human stop the exchange, and that the condition is checkable by
running code rather than by reading a dashboard.

    alerts = evaluate(ledger, replica=replica, chain_age_s=900)
    [a for a in alerts if a["severity"] == "critical"]   # must be empty
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone

CRITICAL, WARNING, INFO = "critical", "warning", "info"

DEFAULTS = {
    "open_diff_warning_h": 24,
    "open_diff_critical_h": 72,
    "chain_stale_warning_s": 900,
    "chain_stale_critical_s": 3600,
    "replication_lag_warning": 50,
    "replication_lag_critical": 500,
    "stuck_hold_warning_min": 30,
    "materiality_usdt": 100,
}


def _age_hours(ts: str, now: datetime) -> float:
    try:
        then = datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return 0.0
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    return (now - then).total_seconds() / 3600.0


def evaluate(ledger, replica=None, chain_age_s: float | None = None, now: datetime | None = None,
             thresholds: dict | None = None) -> list[dict]:
    now = now or datetime.now(timezone.utc)
    th = {**DEFAULTS, **(thresholds or {})}
    alerts: list[dict] = []

    def add(rule, severity, detail, **extra):
        alerts.append({"rule": rule, "severity": severity, "detail": detail, **extra})

    # ---- money correctness
    integrity = ledger.check_integrity()
    if not integrity["ok"]:
        add("integrity_failed", CRITICAL, integrity)
    unbalanced = ledger.verify_balanced()
    if unbalanced:
        add("unbalanced_journals", CRITICAL, {"count": len(unbalanced), "sample": unbalanced[:3]})
    audit_ok, audit_msg = ledger.verify_audit_chain()
    if not audit_ok:
        add("audit_chain_broken", CRITICAL, {"message": audit_msg})

    for row in ledger.q("SELECT DISTINCT currency FROM account"):
        ccy = row["currency"]
        custody = -int(ledger.scalar(
            "SELECT COALESCE(SUM(CASE WHEN e.direction='C' THEN e.amount ELSE -e.amount END),0)"
            " FROM entry e JOIN account a ON a.id=e.account_id"
            " WHERE a.currency=? AND a.type IN ('hot_wallet','cold_wallet')", (ccy,), 0))
        liabilities = int(ledger.scalar(
            "SELECT COALESCE(SUM(CASE WHEN e.direction='C' THEN e.amount ELSE -e.amount END),0)"
            " FROM entry e JOIN account a ON a.id=e.account_id WHERE a.currency=? AND a.type='user'",
            (ccy,), 0))
        if liabilities > custody:
            add("solvency_negative", CRITICAL,
                {"currency": ccy, "custody": custody, "liabilities": liabilities,
                 "shortfall": liabilities - custody})

    # ---- operational hygiene
    open_diffs = list(ledger.q("SELECT id, kind, opened_at, amount_delta, currency FROM diff_ticket WHERE state='open'"))
    oldest = max((_age_hours(d["opened_at"], now) for d in open_diffs), default=0.0)
    if oldest >= th["open_diff_critical_h"]:
        add("open_diff_aged", CRITICAL, {"open": len(open_diffs), "oldest_hours": round(oldest, 1)})
    elif oldest >= th["open_diff_warning_h"]:
        add("open_diff_aged", WARNING, {"open": len(open_diffs), "oldest_hours": round(oldest, 1)})

    stuck = list(ledger.q(
        "SELECT id, account_id, amount, created_at FROM hold WHERE state='held'"
        " AND created_at <= datetime('now', ?)", (f"-{int(th['stuck_hold_warning_min'])} minutes",)))
    if stuck:
        add("stuck_hold", WARNING, {"count": len(stuck), "oldest": stuck[0]["created_at"]})

    if chain_age_s is not None:
        if chain_age_s >= th["chain_stale_critical_s"]:
            add("chain_data_stale", CRITICAL, {"age_seconds": chain_age_s})
        elif chain_age_s >= th["chain_stale_warning_s"]:
            add("chain_data_stale", WARNING, {"age_seconds": chain_age_s})

    if replica is not None:
        lag = replica.lag(ledger)
        if lag >= th["replication_lag_critical"]:
            add("replication_lag", CRITICAL, {"lag": lag})
        elif lag >= th["replication_lag_warning"]:
            add("replication_lag", WARNING, {"lag": lag})

    por_salt = os.environ.get("RECON_POR_SALT")
    if not por_salt:
        add("por_salt_default", WARNING, {"why": "RECON_POR_SALT unset: proof-of-reserve salt is the dev default"})

    return alerts


class WebhookSink:
    """Deliver critical alerts somewhere a human sees them.

    Retries with backoff on transport errors and 5xx, gives up on 4xx (a bad
    payload is not going to become good by resending it), and never raises into
    the caller: an alerting failure must not take down the process it is watching.
    """

    def __init__(self, url: str, timeout: float = 5.0, retries: int = 3, backoff: float = 0.2):
        self.url = url
        self.timeout = timeout
        self.retries = max(1, retries)
        self.backoff = backoff
        self.delivered = 0
        self.failed = 0
        self.attempts: list[dict] = []

    def send(self, alerts: list[dict]) -> dict:
        import time as _time
        import urllib.error
        import urllib.request

        body = json.dumps({"alerts": alerts}, ensure_ascii=False).encode()
        last = None
        for attempt in range(1, self.retries + 1):
            req = urllib.request.Request(self.url, data=body, method="POST",
                                         headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    status = resp.status
                self.attempts.append({"attempt": attempt, "status": status})
                self.delivered += len(alerts)
                return {"ok": 200 <= status < 300, "status": status, "attempts": attempt}
            except urllib.error.HTTPError as exc:
                self.attempts.append({"attempt": attempt, "status": exc.code})
                last = exc
                if 400 <= exc.code < 500:
                    break
            except Exception as exc:  # noqa: BLE001 - transport trouble is retryable
                self.attempts.append({"attempt": attempt, "status": None, "error": type(exc).__name__})
                last = exc
            if attempt < self.retries:
                _time.sleep(self.backoff * (2 ** (attempt - 1)))
        self.failed += len(alerts)
        return {"ok": False, "status": self.attempts[-1]["status"] if self.attempts else None,
                "attempts": len(self.attempts), "error": f"{type(last).__name__}: {last}" if last else None}


def write_alerts(alerts: list[dict], path: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        for alert in alerts:
            fh.write(json.dumps({"ts": datetime.now(timezone.utc).isoformat(), **alert}, ensure_ascii=False) + "\n")


__all__ = ["evaluate", "write_alerts", "WebhookSink", "CRITICAL", "WARNING", "INFO", "DEFAULTS"]
