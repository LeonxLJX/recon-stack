"""On-call watchdog: evaluate alert rules on an interval, print, append to a log.

    python scripts/watch.py --db data/ledger.db --interval 60        # daemon loop
    python scripts/watch.py --db data/ledger.db --once               # CI / cron

Exit code is 1 when any critical alert is present, so a cron job or CI step can
page on it without parsing text.
"""

from __future__ import annotations

import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from recon_stack.ledger.core import Ledger  # noqa: E402
from recon_stack.ops import alerts as alert_rules  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "data", "ledger.db"))
    ap.add_argument("--interval", type=int, default=60)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--webhook", default=os.environ.get("RECON_ALERT_WEBHOOK"),
                    help="POST critical alerts here (Slack / Feishu / pager relay)")
    ap.add_argument("--log", default=os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "reports", "alerts.jsonl"))
    args = ap.parse_args()

    worst = 0
    while True:
        found = []
        if os.path.exists(args.db):
            ledger = Ledger(args.db, busy_timeout_ms=2000)
            try:
                found = alert_rules.evaluate(ledger)
            finally:
                ledger.close()
        else:
            found = [{"rule": "database_missing", "severity": "critical", "detail": {"path": args.db}}]

        for alert in found:
            print(f"[{alert['severity']}] {alert['rule']}: {alert['detail']}")
        if found:
            alert_rules.write_alerts(found, args.log)
        critical = [a for a in found if a["severity"] == alert_rules.CRITICAL]
        if critical and args.webhook:
            result = alert_rules.WebhookSink(args.webhook).send(critical)
            print("  webhook delivered=%s attempts=%s" % (result["ok"], result.get("attempts")))
        worst = 1 if critical else 0
        if args.once:
            return worst
        time.sleep(args.interval)


if __name__ == "__main__":
    raise SystemExit(main())
