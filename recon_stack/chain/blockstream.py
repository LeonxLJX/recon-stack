"""Real chain adapter: blockstream.info over plain HTTP, no SDK, no API key.

Two modes, and the difference is stated everywhere it matters:

  live     -- calls https://blockstream.info/api and parses the response
  offline  -- replays a recorded response from fixtures/btc/<txid>.json

The fixture is a verbatim capture of the API response plus the tip height it was
fetched at, so an offline run and a live run exercise exactly the same parsing
and confirmation arithmetic. Offline mode exists so `python scripts/run_all.py`
stays reproducible without a network; it is not a mock of the chain.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

API = "https://blockstream.info/api"
FIXTURE_DIR = Path(__file__).resolve().parents[2] / "fixtures" / "btc"
SAT_PER_BTC = 10**8


class ChainUnavailable(RuntimeError):
    """Upstream is down, rate limiting, or the fixture is missing."""


@dataclass
class TxView:
    """What we actually need from a transaction, normalised."""

    txid: str
    block_height: int | None
    confirmations: int
    outputs: list[dict] = field(default_factory=list)  # [{"vout": i, "address": a, "value_sat": v}]
    fee_sat: int | None = None
    size: int | None = None
    source: str = "live"

    def output_for(self, address: str) -> dict | None:
        for out in self.outputs:
            if out["address"] == address:
                return out
        return None

    def to_dict(self) -> dict:
        return {
            "txid": self.txid,
            "block_height": self.block_height,
            "confirmations": self.confirmations,
            "outputs": self.outputs,
            "fee_sat": self.fee_sat,
            "size": self.size,
            "source": self.source,
        }


class BlockstreamClient:
    def __init__(self, offline: bool = False, timeout: float = 15.0, fixture_dir: Path | str | None = None,
                 api_base: str = API, name: str = "blockstream"):
        self.offline = offline
        self.timeout = timeout
        self.fixture_dir = Path(fixture_dir) if fixture_dir else FIXTURE_DIR
        self.api_base = api_base.rstrip("/")
        self.name = name
        self.calls: list[str] = []  # provenance: which endpoints were hit

    # ------------------------------------------------------------------ transport
    def _get(self, path: str) -> str:
        url = f"{self.api_base}{path}"
        self.calls.append(url)
        req = urllib.request.Request(url, headers={"User-Agent": "recon-stack/0.2"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.read().decode("utf-8")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ChainUnavailable(f"GET {url} failed: {exc}") from exc

    def _fixture(self, txid: str) -> dict:
        path = self.fixture_dir / f"{txid}.json"
        if not path.exists():
            raise ChainUnavailable(f"no fixture at {path}; run with --live to record one")
        self.calls.append(f"fixture:{path.name}")
        return json.loads(path.read_text(encoding="utf-8"))

    # ---------------------------------------------------------------------- calls
    def tip_height(self) -> int:
        if self.offline:
            for path in sorted(self.fixture_dir.glob("*.json")):
                meta = json.loads(path.read_text(encoding="utf-8")).get("meta", {})
                if "tip_height" in meta:
                    self.calls.append(f"fixture:{path.name}#meta.tip_height")
                    return int(meta["tip_height"])
            raise ChainUnavailable("no fixture with meta.tip_height")
        return int(self._get("/blocks/tip/height").strip())

    def get_tx(self, txid: str, tip: int | None = None) -> TxView:
        if self.offline:
            doc = self._fixture(txid)
            raw, meta = doc["tx"], doc.get("meta", {})
            tip = int(meta.get("tip_height", tip or 0))
            source = f"fixture ({meta.get('api', API)} fetched {meta.get('fetched_at', 'unknown')})"
        else:
            raw = json.loads(self._get(f"/tx/{txid}"))
            tip = self.tip_height() if tip is None else tip
            source = f"live ({API})"
        return self.parse(raw, tip, source=source)

    # ------------------------------------------------------------------ block hash
    def get_block_hash(self, height: int) -> str:
        """Block hash at a height. This is what makes a same-height reorg visible.

        Tip height alone cannot detect it: a reorg that replaces a block without
        changing the chain length leaves the tip identical, and only the hash
        tells you the history moved under you.
        """
        if self.offline:
            path = self.fixture_dir / f"block_{int(height)}.json"
            if not path.exists():
                raise ChainUnavailable(f"no block fixture at {path}")
            self.calls.append(f"fixture:{path.name}")
            return json.loads(path.read_text(encoding="utf-8"))["hash"]
        return self._get(f"/block-height/{int(height)}").strip()

    # --------------------------------------------------------------------- parsing
    @staticmethod
    def parse(raw: dict, tip: int, source: str = "live") -> TxView:
        status = raw.get("status") or {}
        height = status.get("block_height")
        confirmed = bool(status.get("confirmed")) and height is not None
        # confirmations = tip - height + 1: the block itself counts as one
        conf = max(0, tip - int(height) + 1) if confirmed else 0
        outputs = []
        for idx, out in enumerate(raw.get("vout") or []):
            outputs.append({
                "vout": idx,
                "address": out.get("scriptpubkey_address"),
                "value_sat": int(out.get("value") or 0),
            })
        return TxView(txid=raw.get("txid", ""), block_height=int(height) if confirmed else None,
                      confirmations=conf, outputs=outputs, fee_sat=raw.get("fee"),
                      size=raw.get("size"), source=source)


__all__ = ["BlockstreamClient", "TxView", "ChainUnavailable", "API", "FIXTURE_DIR", "SAT_PER_BTC"]
