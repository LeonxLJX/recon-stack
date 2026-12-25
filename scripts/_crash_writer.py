"""Child process for the batched-path crash check: commit N, then die mid-batch.

Killed with os._exit(9) from the parent, so nothing here gets a chance to clean up.
Prints one line of JSON so the parent knows how far it got.
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from recon_stack.common import to_atomic  # noqa: E402
from recon_stack.ledger.batch import BatchWriter  # noqa: E402
from recon_stack.ledger.core import Ledger  # noqa: E402


def main() -> int:
    path, committed, killed_batch = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
    ledger = Ledger(path)
    amt = to_atomic("0.5", "USDT")
    hot = ledger.account_type_id("USDT", "hot_wallet")
    users = [ledger.account_id(f"user{i}", "USDT", "user") for i in range(8)]

    def line(seq: int):
        return [{"account": hot, "direction": "D", "amount": amt, "currency": "USDT"},
                {"account": users[seq % 8], "direction": "C", "amount": amt, "currency": "USDT"}]

    # first: committed journals, in durable batches
    bw = BatchWriter(ledger, batch_size=50)
    for i in range(committed):
        bw.add("transfer", f"c{i}", f"c:{i}", line(i))
    bw.flush()

    # then: a batch that will never commit
    # batch_size strictly larger than the number added, so the batch is still OPEN\n    # when we die: that is the state a power cut leaves behind\n    open_bw = BatchWriter(ledger, batch_size=killed_batch + 50)
    for i in range(killed_batch):
        open_bw.add("transfer", f"k{i}", f"k:{i}", line(i))
    print("crash-writer:" + json.dumps({"committed": committed, "killed_batch_of": killed_batch}), flush=True)
    sys.stdout.flush()
    os._exit(9)  # dies with an open batch, exactly like a power cut


if __name__ == "__main__":
    raise SystemExit(main())
