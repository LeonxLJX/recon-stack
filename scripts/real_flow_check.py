"""Real counterparty traffic, end to end: 139 real deposits, L2/L3, and a planted bug.

    python scripts/real_flow_check.py            # offline replay of the fixture
    python scripts/real_flow_check.py --live     # re-fetch from blockstream first

What this proves, and what it does not (printed as `honest_scope` in the report):
  proves  : the adapter handles real volume and real value distribution; deposits
            reconcile to zero diffs against the chain; a 1-satoshi booking error
            is *found* by L2 and disappears when corrected; custody equals chain
            net at L3.
  not     : that a real exchange's books were reconciled. The liability side is
            our own ledger; the chain side is one address's real history.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from recon_stack.chain import flow  # noqa: E402
from recon_stack.ledger.core import Ledger  # noqa: E402
from recon_stack.ledger.exchange import Exchange  # noqa: E402
from recon_stack.ledger.recon import Reconciler  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AS_OF = "2026-12-26T00:00:00+00:00"


def build(views, address: str) -> tuple[Ledger, Exchange, dict]:
    ledger = Ledger(":memory:")
    ex = Exchange(ledger)
    ex.bootstrap()
    ex.create_user("alice")
    info = flow.ingest_views(ledger, ex, views, address=address)
    return ledger, ex, info


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--out", default=os.path.join(REPO, "reports", "real_flow.json"))
    args = ap.parse_args()

    payload = flow.fetch_flow() if args.live else flow.load_flow()
    address = payload["meta"]["address"]
    views = flow.to_views(payload)
    meta = payload["meta"]

    print(f"[real flow] {address}: {meta['tx_count']} txs fetched {meta['fetched_at']}, "
          f"tip {meta['tip_height']}, {len(views)} confirmed outputs to the address")

    ledger, ex, info = build(views, address)
    rec = Reconciler(ledger, ex)
    l2 = rec.recon_l2(as_of=AS_OF)
    l3 = rec.recon_l3(as_of=AS_OF)
    ledger_balanced = not ledger.verify_balanced()
    audit_ok, _ = ledger.verify_audit_chain()
    print(f"  booked {info['booked']} deposits, {info['total_btc']} BTC, "
          f"L2 diffs {len(l2)}, L3 diffs {len(l3)}, balanced {ledger_balanced}")

    # ---- planted bug: the chain says 1 sat more than we booked on one deposit
    victim = ledger.one(
        "SELECT tx_hash, amount FROM chain_tx WHERE status='confirmed' AND reorged=0"
        " ORDER BY amount DESC LIMIT 1")
    with ledger.tx():
        ledger.conn.execute("UPDATE chain_tx SET amount = amount + 1 WHERE tx_hash = ? AND ref_id = ?",
                            (victim["tx_hash"], "vout:0"))
    injected = rec.recon_l2(as_of=AS_OF)
    found = [d for d in injected if d.kind == "amount_mismatch"]
    print(f"  injected 1 sat under-booking on {victim['tx_hash'][:16]}… → "
          f"L2 finds {len(found)} amount_mismatch (delta {found[0].amount_delta if found else None})")

    # ---- correction: post the missing satoshi as a compensating journal. Entries are
    # append-only, so the chain value stays as the chain reported it and the repair is
    # its own journal, keyed `shortfall:<tx_hash>` so reconciliation can net it in.
    ledger.post(
        "adjustment", f"fix:{victim['tx_hash']}", f"shortfall:{victim['tx_hash']}",
        [
            {"account": ledger.account_type_id("BTC", "hot_wallet"), "direction": "D", "amount": 1, "currency": "BTC"},
            {"account": ledger.account_id("alice", "BTC", "user"), "direction": "C", "amount": 1, "currency": "BTC"},
        ],
        actor="ops:correction",
    )
    after = rec.recon_l2(as_of=AS_OF)
    l3_after = rec.recon_l3(as_of=AS_OF)
    print(f"  correction posted → L2 diffs {len(after)}, L3 diffs {len(l3_after)}")

    report = {
        "address": address,
        "source": {"api": meta["api"], "fetched_at": meta["fetched_at"], "tip_height": meta["tip_height"],
                   "tx_count": meta["tx_count"], "confirmed_outputs": len(views)},
        "ingest": info,
        "clean_run": {"l2_diffs": len(l2), "l3_diffs": len(l3), "ledger_balanced": ledger_balanced,
                      "audit_chain_ok": audit_ok},
        "injected_defect": {
            "what": "one confirmed deposit booked 1 satoshi below the chain value",
            "detected": bool(found),
            "diff_kind": found[0].kind if found else None,
            "diff_delta": found[0].amount_delta if found else None,
            "l2_diffs_while_present": len(injected),
        },
        "after_correction": {"l2_diffs": len(after), "l3_diffs": len(l3_after)},
        "honest_scope": (
            "Chain side is 139 real outputs to one real exchange address, with real values and "
            "confirmation counts. The liability side is this repo's own double-entry book. Nothing here "
            "read a custodian or counterparty statement."),
        "ok": (not l2 and not l3 and bool(found) and not after and not l3_after and ledger_balanced and audit_ok),
    }
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    print(f"  wrote reports/{os.path.basename(args.out)}")
    print("PASS" if report["ok"] else "FAIL")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
