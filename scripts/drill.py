"""One-command production gate: chaos drill + SLO thresholds.

Rationale: a repo can pass 86 happy tests and still be un-shippable if nobody
ever asks "what happens when the writer dies, the replica lags, two processes
think they own the book, or the perf story is a single lucky run". This script
runs the destructive scenarios back to back and turns the results into a single
PASS/FAIL against explicit thresholds, so a deploy gate can be a number instead
of a vibe.

Run:  python scripts/drill.py            # run everything, write reports/drill.json
      python scripts/drill.py --gate     # same, but exit 1 when any SLO is missed

Thresholds are deliberately loose enough to pass on a laptop and tight enough
to catch a real regression (they fail a 10x slowdown, not a 20% wobble).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from recon_stack.ledger.durability import run_durability_checks  # noqa: E402
from recon_stack.ops.replication import run_failover_check  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPORTS = os.path.join(REPO, "reports")

# SLO table: name -> (threshold, comparison)
SLO = {
    "durable_after_kill9": True,
    "replica_lag_journals": 0,
    "replica_digest_equal": True,
    "promoted_accepts_writes": True,
    "fencing_single_winner": True,
    "stale_owner_writes": 0,
    "single_p99_ms": 60.0,
    "group_journals_per_s": 3000.0,
}


def _load(name: str) -> dict | None:
    path = os.path.join(REPORTS, name)
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _scenario(name: str, fn) -> dict:
    started = time.time()
    try:
        detail = fn()
        ok = bool(detail.pop("_ok", False))
        err = None
    except Exception as exc:  # a drill that crashes is a failed drill, not a stack trace
        detail, ok, err = {}, False, f"{type(exc).__name__}: {exc}"
    out = {
        "scenario": name,
        "ok": ok,
        "seconds": round(time.time() - started, 2),
        "detail": detail,
    }
    if err:
        out["error"] = err
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}  ({out['seconds']}s)"
          + (f"  {err}" if err else ""))
    return out


def s_durability() -> dict:
    res = run_durability_checks()
    credit = res.get("concurrent_credit", {})
    match = res.get("concurrent_match", {})
    crash = res.get("crash_mid_transaction", {})
    detail = {
        "single_credit": credit.get("single_credit"),
        "journals_for_deposit": credit.get("journals_for_deposit"),
        "alice_usdt_net": credit.get("alice_usdt_net"),
        "expected_net": credit.get("expected_net"),
        "trades": match.get("trades"),
        "no_overfill": match.get("no_overfill"),
        "unbalanced_journals": match.get("unbalanced_journals"),
        "ghost_journal_survived": crash.get("ghost_journal_survived"),
        "ghost_entry_survived": crash.get("ghost_entry_survived"),
        "clean_after_kill": crash.get("clean_after_kill"),
        "projection_rebuilt_matches": crash.get("projection_rebuilt_matches"),
        "integrity": (crash.get("integrity") or {}).get("integrity"),
        "durable_after_kill9": bool(res.get("all_passed")),
    }
    detail["_ok"] = bool(
        res.get("all_passed")
        and credit.get("single_credit")
        and match.get("no_overfill")
        and not crash.get("ghost_journal_survived")
        and crash.get("clean_after_kill")
        and (crash.get("integrity") or {}).get("ok")
    )
    return detail


def s_failover() -> dict:
    res = run_failover_check()
    fo = res.get("failover", {})
    detail = {
        "max_lag_seen_during_flood": res.get("during", {}).get("max_lag_seen"),
        "primary_exit_code": fo.get("primary_died_with_exit_code"),
        "final_lag": fo.get("final_lag"),
        "digest_equal": fo.get("digest_equal"),
        "promoted_ok": (fo.get("promoted_checks") or {}).get("ok"),
        "post_promotion_ok": (fo.get("post_promotion_checks") or {}).get("ok"),
        "post_promotion_balance": fo.get("post_promotion_balance"),
        "replica_lag_journals": fo.get("final_lag"),
        "replica_digest_equal": fo.get("digest_equal"),
        "promoted_accepts_writes": bool(fo.get("post_promotion_still_balanced")),
    }
    detail["_ok"] = bool(
        res.get("ok")
        and fo.get("final_lag") == 0
        and fo.get("digest_equal")
        and (fo.get("post_promotion_checks") or {}).get("ok")
    )
    return detail


def s_fencing() -> dict:
    """Two ledgers, one lease: the stale owner must be rejected, not silently win."""
    import multiprocessing as mp
    import tempfile

    from recon_stack.ledger.core import Ledger
    from recon_stack.ops.fencing import FencedLedger, FencedOut, acquire
    from recon_stack.ops.fencing_race import race_acquire

    tmp = tempfile.mkdtemp(prefix="drill-fence-")
    path = os.path.join(tmp, "lease.db")
    Ledger(path).close()
    args = [(path, f"w{i}", "") for i in range(6)]
    with mp.Pool(6) as pool:
        results = pool.map(race_acquire, args)
    winners = [(h, ok, ep) for h, ok, ep in results if ok]
    stale_writes = 0
    stale_blocked = False
    if len(winners) == 1:
        holder, _, epoch = winners[0]
        ledger = Ledger(path)
        # A live lease is not stealable — that is the point. Model the real case:
        # the old holder stopped heartbeating and the lease expired, so a new
        # owner legitimately takes over at a higher epoch.
        ledger.conn.execute("UPDATE lease SET expires_at = 0 WHERE book = 'main'")
        ledger.conn.commit()
        acquire(ledger, "intruder", book="main")  # epoch bump
        fenced = FencedLedger(ledger, holder, epoch=epoch)
        try:
            fenced.post("transfer", "stale", "drill:stale", [])
        except FencedOut:
            stale_blocked = True
        except Exception:
            stale_writes += 1
        ledger.close()
    return {
        "writers": 6,
        "winners": len(winners),
        "epochs": sorted({ep for _, _, ep in winners}),
        "stale_owner_blocked": stale_blocked,
        "fencing_single_winner": len(winners) == 1,
        "stale_owner_writes": stale_writes,
        "_ok": len(winners) == 1 and stale_blocked and stale_writes == 0,
    }


def s_chain_reorg() -> dict:
    """Reuse the chain_check scenario (same-height + depth reorg) as a gate."""
    proc = subprocess.run(
        [sys.executable, os.path.join(REPO, "scripts", "chain_check.py")],
        cwd=REPO, capture_output=True, text=True, errors="replace", timeout=300,
    )
    tail = (proc.stdout or "").strip().splitlines()[-6:]
    return {
        "exit_code": proc.returncode,
        "tail": tail,
        "stderr": (proc.stderr or "").strip()[-300:],
        "_ok": proc.returncode == 0,
    }


def s_perf() -> dict:
    """Read the numbers bench.py already measured; do not re-time by hand."""
    perf = _load("perf.json")
    if not perf:
        return {"skipped": "reports/perf.json missing — run scripts/bench.py first",
                "_ok": True}
    single = perf.get("single_writer", {})
    group = perf.get("group_commit", {})
    p99 = float(single.get("p99_ms", 1e9))
    gps = float(group.get("journals_per_s", 0))
    return {
        "single_p99_ms": p99,
        "group_journals_per_s": gps,
        "single_p99_under_slo": p99 <= SLO["single_p99_ms"],
        "group_rate_over_slo": gps >= SLO["group_journals_per_s"],
        "_ok": p99 <= SLO["single_p99_ms"] and gps >= SLO["group_journals_per_s"],
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--gate", action="store_true", help="exit 1 when any SLO is missed")
    args = ap.parse_args()

    print("chaos drill (each scenario is destructive and uses its own temp db)")
    scenarios = [
        _scenario("kill -9 mid-transaction + 6-way deposit/match race", s_durability),
        _scenario("replica lag -> failover -> promote", s_failover),
        _scenario("lease race: 1 winner, stale owner fenced out", s_fencing),
        _scenario("chain reorg: same-height rewrite + depth rollback", s_chain_reorg),
        _scenario("perf SLO from the last bench run", s_perf),
    ]

    def verdict(name, value, want):
        if value is None:
            return False
        if isinstance(want, bool):
            return bool(value) is want
        if name.endswith("_ms"):
            return float(value) <= float(want)
        if name.endswith("_per_s"):
            return float(value) >= float(want)
        return value == want

    detail = {sc["scenario"]: sc["detail"] for sc in scenarios}
    d = detail.get("kill -9 mid-transaction + 6-way deposit/match race", {})
    f = detail.get("replica lag -> failover -> promote", {})
    z = detail.get("lease race: 1 winner, stale owner fenced out", {})
    r = detail.get("chain reorg: same-height rewrite + depth rollback", {})
    p = detail.get("perf SLO from the last bench run", {})

    checks = [
        ("kill9_leaves_no_ghost_rows", not d.get("ghost_journal_survived"), True),
        ("kill9_integrity_ok", d.get("integrity") == "ok", True),
        ("six_way_deposit_single_credit", d.get("single_credit"), True),
        ("six_way_match_no_overfill", d.get("no_overfill"), True),
        ("replica_lag_journals", f.get("final_lag"), 0),
        ("replica_digest_equal", f.get("digest_equal"), True),
        ("promoted_accepts_writes", f.get("post_promotion_ok"), True),
        ("fencing_single_winner", z.get("fencing_single_winner"), True),
        ("stale_owner_writes", z.get("stale_owner_writes"), 0),
        ("reorg_scenario_exit_0", r.get("exit_code"), 0),
        ("single_p99_ms", p.get("single_p99_ms"), SLO["single_p99_ms"]),
        ("group_journals_per_s", p.get("group_journals_per_s"), SLO["group_journals_per_s"]),
    ]
    failed = [(n, v, w) for n, v, w in checks if not verdict(n, v, w)]

    report = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "slo": SLO,
        "scenarios": scenarios,
        "checks": [{"name": n, "value": v, "threshold": t} for n, v, t in checks],
        "failed": [n for n, _v, _w in failed],
        "ok": not failed and all(s["ok"] for s in scenarios),
    }
    os.makedirs(REPORTS, exist_ok=True)
    with open(os.path.join(REPORTS, "drill.json"), "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)

    print()
    print(f"gate: {'PASS' if report['ok'] else 'FAIL'}")
    if report["failed"]:
        print(f"  missed: {report['failed']}")
    print("wrote reports/drill.json")
    if args.gate and not report["ok"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
