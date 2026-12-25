"""Two chain providers, one answer — or an explicit quarantine.

A single indexer is a single point of trust: if it lies, or lags, or rewrites
history, every number downstream is wrong and looks fine. So the chain layer asks
two independent providers and refuses to move money when they disagree.

    consensus = ChainConsensus([blockstream, mempool])
    consensus.block_hash(980575)      -> hash, or disagreement
    consensus.tx(txid)                -> TxView, or disagreement
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .blockstream import API, BlockstreamClient, ChainUnavailable, TxView

MEMPOOL_API = "https://mempool.space/api"


def default_providers(offline: bool = False) -> list[BlockstreamClient]:
    return [
        BlockstreamClient(offline=offline, api_base=API, name="blockstream"),
        BlockstreamClient(offline=offline, api_base=MEMPOOL_API, name="mempool"),
    ]


@dataclass
class Consensus:
    """The answer, plus who said it. `agree=False` means do not act on it."""

    value: object = None
    answers: dict = field(default_factory=dict)  # provider -> value
    agree: bool = False
    providers_ok: list = field(default_factory=list)
    providers_failed: dict = field(default_factory=dict)  # provider -> error

    def to_dict(self) -> dict:
        return {
            "agree": self.agree,
            "providers_ok": self.providers_ok,
            "providers_failed": self.providers_failed,
            "answers": {k: (v.to_dict() if isinstance(v, TxView) else v) for k, v in self.answers.items()},
        }


class ChainConsensus:
    def __init__(self, clients: list[BlockstreamClient]):
        if not clients:
            raise ValueError("need at least one provider")
        self.clients = clients

    def _collect(self, fn) -> Consensus:
        answers: dict = {}
        failed: dict = {}
        for client in self.clients:
            try:
                answers[client.name] = fn(client)
            except (ChainUnavailable, KeyError, ValueError) as exc:
                failed[client.name] = f"{type(exc).__name__}: {exc}"
        distinct = {_fingerprint(v) for v in answers.values()}
        agree = len(answers) >= 2 and len(distinct) == 1
        value = next(iter(answers.values())) if distinct and len(distinct) == 1 else None
        return Consensus(value=value, answers=answers, agree=agree,
                         providers_ok=sorted(answers), providers_failed=failed)

    def tip_height(self) -> Consensus:
        return self._collect(lambda c: c.tip_height())

    def block_hash(self, height: int) -> Consensus:
        return self._collect(lambda c: c.get_block_hash(height))

    def tx(self, txid: str, tip: int | None = None) -> Consensus:
        return self._collect(lambda c: c.get_tx(txid, tip=tip))


def _fingerprint(value):
    if isinstance(value, TxView):
        return (value.txid, value.block_height, value.confirmations,
                tuple((o["vout"], o["address"], o["value_sat"]) for o in value.outputs))
    return value


__all__ = ["ChainConsensus", "Consensus", "default_providers", "MEMPOOL_API"]
