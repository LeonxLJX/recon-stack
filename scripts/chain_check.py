"""Reconcile a real Bitcoin transaction end to end, including both reorg shapes.

    python scripts/chain_check.py            # replay recorded fixtures (offline)
    python scripts/chain_check.py --live     # hit blockstream.info + mempool.space now

Three things get proven here:

  1. a real tx is parsed by a real adapter, and the deposit is credited at the
     right precision (3000 sat, not 0.003 BTC);
  2. a *depth* reorg (tip falls below the block) rolls the credit back;
  3. a *same-height* reorg (same height, different block hash) also rolls back —
     this one is invisible to tip-height-only reconciliation, which is why the
     block hash is recorded at ingest time.

And it states what it does not prove: the ledger side of the deposit is recorded
by us, so this validates the adapter, the confirmation math and the reorg paths —
not that a real exchange book was reconciled.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from recon_stack.chain import BlockstreamClient, ingest_deposit, refresh_from_chain  # noqa: E402
from recon_stack.chain.blockstream import ChainUnavailable  # noqa: E402
from recon_stack.chain.providers import ChainConsensus, default_providers  # noqa: E402
from recon_stack.evals.harness import env_fingerprint  # noqa: E402
from recon_stack.ledger.core import Ledger  # noqa: E402
from recon_stack.ledger.exchange import Exchange  # noqa: E402
from recon_stack.ledger.recon import Reconciler  # noqa: E402

TXID = "9a90ce7a3af9bad79ffa5c12d4aad401aaa6fa7550e5d18b66657714ad40d6d0"
ADDRESS = "34xp4vRoCGJym3xR7yCVPFHoCNxv4Twseo"
REPORTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "reports")


class RewrittenProvider(BlockstreamClient):
    """A provider whose history was rewritten at the same height."""

    def __init__(self, *args, forged_hash: str = "00" * 32, **kwargs):
        super().__init__(*args, **kwargs)
        self.forged_hash = forged_hash

    def get_block_hash(self, height: int) -> str:
        return self.forged_hash


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="call the real APIs instead of fixtures")
    ap.add_argument("--txid", default=TXID)
    ap.add_argument("--address", default=ADDRESS)
    args = ap.parse_args()
    offline = not args.live

    consensus = ChainConsensus(default_providers(offline=offline))
    try:
        tx_answer = consensus.tx(args.txid)
    except ChainUnavailable as exc:
        print(f"chain unavailable: {exc}")
        return 2

    if not tx_answer.agree:
        print("providers disagree on the transaction itself; refusing to ingest")
        print(json.dumps(tx_answer.to_dict(), indent=2))
        return 3
    view = tx_answer.value
    block_answer = consensus.block_hash(int(view.block_height))
    block_hash = block_answer.value if block_answer.agree else None

    ledger = Ledger(":memory:")
    ex = Exchange(ledger)
    ex.bootstrap()
    ex.create_user("carol")
    rec = Reconciler(ledger, ex)

    ingested = ingest_deposit(ledger, ex, "carol", view, args.address,
                              block_hash=block_hash, provider="+".join(tx_answer.providers_ok))
    after_ingest = [d.to_dict() for d in rec.recon_l2()]
    balance = ledger.user_balance("carol", "BTC")

    # --- same-height reorg: same block number, different block hash
    liar = RewrittenProvider(offline=offline)
    same_height = refresh_from_chain(ledger, ex, liar, tip=view.block_height)
    l2_same_height = [d.to_dict() for d in rec.recon_l2()]
    balance_same_height = ledger.user_balance("carol", "BTC")

    # --- put it back the way the truth says, then do a depth reorg
    ledger2 = Ledger(":memory:")
    ex2 = Exchange(ledger2)
    ex2.bootstrap()
    ex2.create_user("carol")
    rec2 = Reconciler(ledger2, ex2)
    ingest_deposit(ledger2, ex2, "carol", view, args.address, block_hash=block_hash, provider="consensus")
    depth = refresh_from_chain(ledger2, ex2, consensus, tip=view.block_height - 1)
    l2_depth = [d.to_dict() for d in rec2.recon_l2()]
    balance_depth = ledger2.user_balance("carol", "BTC")

    tickets = [dict(r) for r in ledger.q("SELECT id, kind, state, root_cause FROM diff_ticket")]
    report = {
        "mode": "live" if args.live else "fixture",
        "providers": tx_answer.providers_ok,
        "providers_failed": tx_answer.providers_failed,
        "provider_agreement_on_tx": tx_answer.agree,
        "provider_agreement_on_block_hash": block_answer.agree,
        "block_hash": block_hash,
        "tx": view.to_dict(),
        "ingested": ingested,
        "l2_after_ingest": after_ingest,
        "balance_after_ingest": balance["net_human"],
        "same_height_reorg": {
            "detected": same_height["reorged"],
            "events": same_height["events"],
            "l2_diffs": l2_same_height,
            "balance": balance_same_height["net_human"],
        },
        "depth_reorg": {
            "detected": depth["reorged"],
            "tip": depth["tip"],
            "l2_diffs": l2_depth,
            "balance": balance_depth["net_human"],
        },
        "tickets": tickets,
        "ledger_balanced": not ledger.verify_balanced() and not ledger2.verify_balanced(),
        "audit_chain_ok": ledger.verify_audit_chain()[0] and ledger2.verify_audit_chain()[0],
        "honest_scope": (
            "chain data is real and cross-checked across two providers; the deposit record and the "
            "user balance are created here. Proves adapter, confirmation math, same-height and depth "
            "reorg handling — not that a real exchange book was reconciled."
        ),
        "env": env_fingerprint(),
    }

    os.makedirs(REPORTS, exist_ok=True)
    name = "chain_recon_live.json" if args.live else "chain_recon.json"
    with open(os.path.join(REPORTS, name), "w", encoding="utf-8", newline="\n") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)

    print(f"[{report['mode']}] providers={tx_answer.providers_ok} agree_tx={tx_answer.agree} "
          f"agree_hash={block_answer.agree}")
    print(f"  {args.txid[:16]}… {ingested['amount_sat']} sat, {view.confirmations} conf @ "
          f"height {view.block_height}, hash {(block_hash or 'n/a')[:16]}…")
    print(f"  credited once, balance {balance['net_human']} BTC, L2 diffs {len(after_ingest)}")
    print(f"  same-height reorg detected={same_height['reorged']} balance {balance_same_height['net_human']} "
          f"L2 diffs {len(l2_same_height)}")
    print(f"  depth reorg detected={depth['reorged']} balance {balance_depth['net_human']} "
          f"L2 diffs {len(l2_depth)}")
    print(f"  wrote reports/{name}")
    ok = (not after_ingest and same_height["reorged"] == 1 and depth["reorged"] == 1
          and not l2_same_height and not l2_depth and report["ledger_balanced"])
    print("  PASS" if ok else "  FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
