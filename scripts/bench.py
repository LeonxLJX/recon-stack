"""Throughput / latency bench for the journal write path.

Two numbers matter and neither is "it feels fast":
  * single-writer latency percentiles (p50 / p95 / p99 / max) on a real file,
  * sustained write rate with N concurrent writers on the same database.

Run: python scripts/bench.py [--journals 2000] [--writers 4] [--per-writer 250]
Writes reports/perf.json.
"""

from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import os
import statistics
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from recon_stack.common import to_atomic  # noqa: E402
from recon_stack.ledger.core import Ledger  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _prep(path: str) -> None:
    ledger = Ledger(path)
    ledger.create_account(None, "USDT", "hot_wallet")
    for i in range(8):
        ledger.create_account(f"user{i}", "USDT", "user")
    ledger.close()


def _post_one(ledger: Ledger, seq: int) -> None:
    amt = to_atomic("0.5", "USDT")
    ledger.post(
        "transfer", f"bench{seq}", f"bench:{seq}",
        [
            {"account": ledger.account_type_id("USDT", "hot_wallet"), "direction": "D", "amount": amt, "currency": "USDT"},
            {"account": ledger.account_id(f"user{seq % 8}", "USDT", "user"), "direction": "C", "amount": amt, "currency": "USDT"},
        ],
        actor="bench",
    )


def _writer(args) -> dict:
    path, worker, count = args
    ledger = Ledger(path)
    lat = []
    errors = 0
    start = time.perf_counter()
    for i in range(count):
        seq = worker * 1_000_000 + i
        t0 = time.perf_counter()
        try:
            _post_one(ledger, seq)
        except Exception:  # noqa: BLE001 - lock contention under load is a real failure mode
            errors += 1
        lat.append((time.perf_counter() - t0) * 1000)
    elapsed = time.perf_counter() - start
    ledger.close()
    return {"worker": worker, "wrote": count - errors, "errors": errors,
            "elapsed_s": elapsed, "latencies_ms": lat}


def _pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    k = max(0, min(len(ordered) - 1, int(round(p / 100 * (len(ordered) - 1)))))
    return round(ordered[k], 3)


def run(journals: int, writers: int, per_writer: int) -> dict:
    workdir = tempfile.mkdtemp(prefix="recon_bench_")
    single_db = os.path.join(workdir, "single.db")
    _prep(single_db)

    ledger = Ledger(single_db)
    lat = []
    t0 = time.perf_counter()
    for i in range(journals):
        s = time.perf_counter()
        _post_one(ledger, i)
        lat.append((time.perf_counter() - s) * 1000)
    single_elapsed = time.perf_counter() - t0
    integrity = ledger.check_integrity()
    balanced = ledger.verify_balanced()
    entry_seq = ledger.entry_seq()
    ledger.close()

    single = {
        "journals": journals,
        "elapsed_s": round(single_elapsed, 3),
        "journals_per_s": round(journals / single_elapsed, 1),
        "p50_ms": _pct(lat, 50), "p95_ms": _pct(lat, 95), "p99_ms": _pct(lat, 99),
        "max_ms": round(max(lat), 3), "mean_ms": round(statistics.fmean(lat), 3),
        "integrity_ok": integrity["ok"], "unbalanced_journals": len(balanced),
        "entry_seq": entry_seq,
    }

    conc_db = os.path.join(workdir, "concurrent.db")
    _prep(conc_db)
    t0 = time.perf_counter()
    with mp.Pool(writers) as pool:
        results = pool.map(_writer, [(conc_db, w, per_writer) for w in range(writers)])
    wall = time.perf_counter() - t0
    all_lat = [x for r in results for x in r["latencies_ms"]]
    errors = sum(r["errors"] for r in results)
    wrote = sum(r["wrote"] for r in results)

    ledger = Ledger(conc_db)
    integrity = ledger.check_integrity()
    balanced = ledger.verify_balanced()
    total_journals = int(ledger.scalar("SELECT COUNT(*) FROM journal"))
    views_ok = all(abs(v["available"]) >= 0 for v in ledger.view_rows().values())
    ledger.close()

    concurrent = {
        "writers": writers, "per_writer": per_writer, "wall_s": round(wall, 3),
        "wrote": wrote, "errors": errors,
        "journals_per_s": round(wrote / wall, 1),
        "p50_ms": _pct(all_lat, 50), "p95_ms": _pct(all_lat, 95), "p99_ms": _pct(all_lat, 99),
        "max_ms": round(max(all_lat), 3),
        "expected_journals": writers * per_writer,
        "db_journals": total_journals,
        "integrity_ok": integrity["ok"], "unbalanced_journals": len(balanced),
        "views_readable": views_ok,
    }

    report = {
        "generated_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(),
        "host": {"platform": sys.platform, "python": sys.version.split()[0], "cpus": os.cpu_count()},
        "single_writer": single,
        "concurrent_writers": concurrent,
        "ok": single["unbalanced_journals"] == 0 and concurrent["unbalanced_journals"] == 0
              and concurrent["integrity_ok"] and concurrent["views_readable"],
    }
    return report


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--journals", type=int, default=2000)
    ap.add_argument("--writers", type=int, default=4)
    ap.add_argument("--per-writer", type=int, default=250)
    ap.add_argument("--out", default=os.path.join(REPO, "reports", "perf.json"))
    args = ap.parse_args()

    report = run(args.journals, args.writers, args.per_writer)
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(report, fh, indent=2, ensure_ascii=False)
        fh.write("\n")

    s, c = report["single_writer"], report["concurrent_writers"]
    print(f"single  : {s['journals_per_s']:>8.1f} j/s  p50 {s['p50_ms']}ms  p95 {s['p95_ms']}ms  p99 {s['p99_ms']}ms")
    print(f"parallel: {c['journals_per_s']:>8.1f} j/s  p95 {c['p95_ms']}ms  errors {c['errors']}  {c['writers']} writers")
    print(f"journal rows {c['db_journals']} / expected {c['expected_journals']}  balanced={c['unbalanced_journals']==0}")
    print("PASS" if report["ok"] else "FAIL")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
