"""Reconcile a real Bitcoin transaction end to end.

    python scripts/chain_check.py            # replay the recorded fixture (offline)
    python scripts/chain_check.py --live     # hit blockstream.info right now

What this proves: the chain side of the reconciliation is real data, parsed by a
real HTTP adapter, with confirmation arithmetic and reorg handling driven by the
tip height. What it does not prove: that the *ledger* side is real. The deposit
is recorded by us, from the real tx, and then reconciled against it. That is
stated in the report too, because a demo that hides this is lying.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from recon_stack.chain import BlockstreamClient, ingest_deposit, refresh_from_chain  # noqa: E402
from recon_stack.chain.blockstream import ChainUnavailable  # noqa: E402
from recon_stack.evals.harness import env_fingerprint  # noqa: E402
from recon_stack.ledger.core import Ledger  # noqa: E402
from recon_stack.ledger.exchange import Exchange  # noqa: E402
from recon_stack.ledger.recon import Reconciler  # noqa: E402

DEPOSITS = [
    {
        "txid": "9a90ce7a3af9bad79ffa5c12d4aad401aaa6fa7550e5d18b66657714ad40d6d0",
        "address": "34xp4vRoCGJym3xR7yCVPFHoCNxv4Twseo",
        "note": "3000 sat output to a real Binance cold-wallet address",
    }
]
REPORTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "reports")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="call blockstream.info instead of the fixture")
    ap.add_argument("--address", default=DEPOSITS[0]["address"])
    ap.add_argument("--txid", default=DEPOSITS[0]["txid"])
    args = ap.parse_args()

    client = BlockstreamClient(offline=not args.live)
    try:
        view = client.get_tx(args.txid)
    except ChainUnavailable as exc:
        print(f"chain unavailable: {exc}")
        print("offline mode needs fixtures/btc/<txid>.json; live mode needs network access")
        return 2

    ledger = Ledger(":memory:")
    ex = Exchange(ledger)
    ex.bootstrap()
    ex.create_user("carol")
    rec = Reconciler(ledger, ex)

    ingested = ingest_deposit(ledger, ex, "carol", view, args.address)
    after_ingest = [d.to_dict() for d in rec.recon_l2()]
    balance = ledger.user_balance("carol", "BTC")

    # the chain changes its mind: replay the same block at a lower tip
    rewound = refresh_from_chain(ledger, ex, client, tip=(view.block_height or 0) - 1)
    after_reorg = [d.to_dict() for d in rec.recon_l2()]
    balance_after = ledger.user_balance("carol", "BTC")
    tickets = [dict(r) for r in ledger.q("SELECT id, kind, state, root_cause FROM diff_ticket")]

    report = {
        "mode": "live" if args.live else "fixture",
        "chain_source": view.source,
        "api_calls": client.calls,
        "tx": view.to_dict(),
        "ingested": ingested,
        "l2_after_ingest": after_ingest,
        "balance_after_ingest": balance["net_human"],
        "rewind_to_tip": rewound,
        "l2_after_reorg": after_reorg,
        "balance_after_reorg": balance_after["net_human"],
        "tickets": tickets,
        "ledger_balanced": not ledger.verify_balanced(),
        "audit_chain_ok": ledger.verify_audit_chain()[0],
        "honest_scope": (
            "chain side is real data from blockstream.info; the deposit record and the user "
            "balance are created here. This proves the adapter, the confirmation math and the "
            "reorg path, not that a real exchange book was reconciled."
        ),
        "env": env_fingerprint(),
    }

    os.makedirs(REPORTS, exist_ok=True)
    name = "chain_recon_live.json" if args.live else "chain_recon.json"
    with open(os.path.join(REPORTS, name), "w", encoding="utf-8", newline="\n") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)

    print(f"[{report['mode']}] {args.txid[:16]}… vout={ingested['vout']} "
          f"{ingested['amount_sat']} sat, {view.confirmations} confirmations @ height {view.block_height}")
    print(f"  credited: {ingested['credited']['journal_id'] if ingested['credited'] else None}, "
          f"balance {balance['net_human']} BTC, L2 diffs {len(after_ingest)}")
    print(f"  rewind tip to {rewound['tip']}: reorged={rewound['reorged']} "
          f"balance {balance_after['net_human']} BTC, L2 diffs {len(after_reorg)}, tickets {len(tickets)}")
    print(f"  wrote reports/{name}")
    ok = not after_ingest and not after_reorg and rewound["reorged"] == 1
    print("  PASS" if ok else "  FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
