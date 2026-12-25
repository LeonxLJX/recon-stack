"""Concurrency and crash durability: real processes, real file, real kills.

Three questions a ledger has to answer before anyone trusts it with money, and
which a single-process unit test cannot answer:

  1. two pollers see the same confirmed deposit -> how many journals get booked?
  2. two matchers run on the same book -> how many fills?
  3. the process is killed inside a write transaction -> what is left on disk?

Everything below uses `multiprocessing` against a file-backed SQLite database.
The crash test uses `os._exit()`, which skips every Python cleanup path: no
rollback, no connection close, nothing. That is the point.
"""

from __future__ import annotations

import multiprocessing as mp
import os
import shutil
import tempfile

from .core import Ledger
from .exchange import Exchange


# --------------------------------------------------------------------- fixtures
def seed(path: str) -> dict:
    """Minimal but complete book: two users, funded treasury, one pending deposit."""
    ledger = Ledger(path)
    ex = Exchange(ledger)
    ex.bootstrap()
    ex.create_user("alice")
    ex.create_user("bob")
    ex.fund_platform("USDT", "100000", "0xSEED_USDT")
    ex.fund_platform("BTC", "50", "0xSEED_BTC")
    # alice needs quote to buy, bob needs base to sell
    d = ex.sim_deposit("alice", "USDT", "40000", "0xSEED_ALICE")
    ex.sim_confirm("0xSEED_ALICE", 12)
    d2 = ex.sim_deposit("bob", "BTC", "2", "0xSEED_BOB")
    ex.sim_confirm("0xSEED_BOB", 3)
    pending = ex.sim_deposit("alice", "USDT", "500", "0xRACE_DEPOSIT")
    ledger.close()
    return {"pending_tx": pending["tx_hash"], "deposit_tx": d["tx_hash"], "btc_tx": d2["tx_hash"]}


def _place_book(path: str) -> None:
    ledger = Ledger(path)
    ex = Exchange(ledger)
    ex.place_order("bob", "BTC/USDT", "sell", "30000", "0.5")
    ex.place_order("alice", "BTC/USDT", "buy", "30000", "0.5")
    ledger.close()


# ----------------------------------------------------------------------- workers
def _worker_confirm(path: str, tx_hash: str, barrier, out) -> None:
    """A deposit poller: sees the same confirmed tx and tries to credit it."""
    try:
        ledger = Ledger(path)
        ex = Exchange(ledger)
        barrier.wait(timeout=30)
        try:
            res = ex.sim_confirm(tx_hash, 12)
            out.put({"ok": True, "created": bool(res.get("created")), "journal": res.get("credited_journal")})
        except Exception as exc:  # noqa: BLE001 - reported, not swallowed
            out.put({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        finally:
            ledger.close()
    except Exception as exc:  # noqa: BLE001
        out.put({"ok": False, "error": f"{type(exc).__name__}: {exc}"})


def _worker_match(path: str, symbol: str, barrier, out) -> None:
    try:
        ledger = Ledger(path)
        ex = Exchange(ledger)
        barrier.wait(timeout=30)
        try:
            trades = ex.match(symbol)
            out.put({"ok": True, "trades": len(trades)})
        except Exception as exc:  # noqa: BLE001
            out.put({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        finally:
            ledger.close()
    except Exception as exc:  # noqa: BLE001
        out.put({"ok": False, "error": f"{type(exc).__name__}: {exc}"})


def _worker_crash_mid_tx(path: str, journals_to_post: int, crash_after: int) -> None:
    """Post journals, then die inside an open transaction without committing."""
    ledger = Ledger(path)
    hot = ledger.account_type_id("USDT", "hot_wallet")
    alice = ledger.account_id("alice", "USDT", "user")
    for i in range(journals_to_post):
        ledger.post("crash_test", f"pre{i}", f"crash:pre:{i}", [
            {"account": hot, "direction": "D", "amount": 1000, "currency": "USDT"},
            {"account": alice, "direction": "C", "amount": 1000, "currency": "USDT"},
        ])
        if i + 1 == crash_after:
            # inside the transaction: journal row + one entry written, then gone
            ledger.conn.execute("BEGIN IMMEDIATE")
            ledger.conn.execute(
                "INSERT INTO journal(id, biz_type, biz_id, idem_key, status, created_at)"
                " VALUES ('jrnl_ghost','crash_test','ghost','crash:ghost','sealed','2026-01-01T00:00:00+00:00')"
            )
            ledger.conn.execute(
                "INSERT INTO entry(id, journal_id, account_id, direction, amount, currency, seq)"
                " VALUES ('ent_ghost','jrnl_ghost',?, 'D', 999, 'USDT', 999999)",
                (hot,),
            )
            os._exit(9)  # no rollback, no close, no atexit
    ledger.close()


# ------------------------------------------------------------------------ checks
def _drain(q, n) -> list[dict]:
    results = []
    for _ in range(n):
        try:
            results.append(q.get(timeout=60))
        except Exception:  # noqa: BLE001 - a hung worker is a result too
            results.append({"ok": False, "error": "timeout"})
    return results


def run_durability_checks(workers: int = 6) -> dict:
    """Run the three checks and return machine-readable evidence."""
    tmp = tempfile.mkdtemp(prefix="recon-durability-")
    ctx = mp.get_context("spawn")
    report: dict = {"workers": workers}
    try:
        # ---- 1. concurrent deposit crediting
        path = os.path.join(tmp, "credit.sqlite")
        seed_ctx = seed(path)
        barrier, out = ctx.Barrier(workers), ctx.Queue()
        procs = [ctx.Process(target=_worker_confirm, args=(path, seed_ctx["pending_tx"], barrier, out))
                 for _ in range(workers)]
        for p in procs:
            p.start()
        results = _drain(out, workers)
        for p in procs:
            p.join(timeout=60)
        ledger = Ledger(path)
        journals_for_tx = int(ledger.scalar(
            "SELECT COUNT(*) FROM journal WHERE idem_key = ?", (f"chain:{seed_ctx['pending_tx']}",)))
        alice_net = ledger.user_balance("alice", "USDT")["net"]
        report["concurrent_credit"] = {
            "workers": workers,
            "errors": [r for r in results if not r.get("ok")],
            "workers_reporting_created": sum(1 for r in results if r.get("created")),
            "journals_for_deposit": journals_for_tx,
            "alice_usdt_net": alice_net,
            "expected_net": 40000 * 10**6 + 500 * 10**6,
            "single_credit": journals_for_tx == 1 and alice_net == 40000 * 10**6 + 500 * 10**6,
        }
        ledger.close()

        # ---- 2. concurrent matching of the same book
        path = os.path.join(tmp, "match.sqlite")
        seed(path)
        _place_book(path)
        barrier, out = ctx.Barrier(workers), ctx.Queue()
        procs = [ctx.Process(target=_worker_match, args=(path, "BTC/USDT", barrier, out)) for _ in range(workers)]
        for p in procs:
            p.start()
        results = _drain(out, workers)
        for p in procs:
            p.join(timeout=60)
        ledger = Ledger(path)
        trades = int(ledger.scalar("SELECT COUNT(*) FROM trade"))
        filled = int(ledger.scalar('SELECT COALESCE(SUM(filled),0) FROM "order"'))
        order_qty = int(ledger.scalar('SELECT COALESCE(SUM(qty),0) FROM "order"'))
        unbalanced = ledger.verify_balanced()
        report["concurrent_match"] = {
            "workers": workers,
            "errors": [r for r in results if not r.get("ok")],
            "trades": trades,
            "filled_total": filled,
            "order_qty_total": order_qty,
            "unbalanced_journals": len(unbalanced),
            "no_overfill": trades == 1 and filled <= order_qty and not unbalanced,
        }
        ledger.close()

        # ---- 3. hard kill inside a write transaction
        path = os.path.join(tmp, "crash.sqlite")
        seed(path)
        probe = Ledger(path)
        baseline = int(probe.scalar("SELECT COUNT(*) FROM journal"))
        probe.close()
        crash_after = 3  # commit this many, then die inside the next transaction
        proc = ctx.Process(target=_worker_crash_mid_tx, args=(path, 5, crash_after))
        proc.start()
        proc.join(timeout=60)
        exit_code = proc.exitcode
        ledger = Ledger(path)
        integrity = ledger.check_integrity()
        ghost_journal = ledger.one("SELECT * FROM journal WHERE id = 'jrnl_ghost'")
        ghost_entry = ledger.one("SELECT * FROM entry WHERE id = 'ent_ghost'")
        view_before = {k: (v["net"], v["frozen"]) for k, v in ledger.view_rows().items()}
        ledger.rebuild_view()
        view_after = {k: (v["net"], v["frozen"]) for k, v in ledger.view_rows().items()}
        committed = int(ledger.scalar("SELECT COUNT(*) FROM journal"))
        report["crash_mid_transaction"] = {
            "exit_code": exit_code,
            "ghost_journal_survived": ghost_journal is not None,
            "ghost_entry_survived": ghost_entry is not None,
            "journals_committed": committed,
            "journals_expected": baseline + crash_after,
            "integrity": integrity,
            "unbalanced_journals": len(ledger.verify_balanced()),
            "projection_rebuilt_matches": view_before == view_after,
            "clean_after_kill": (
                exit_code == 9
                and ghost_journal is None
                and ghost_entry is None
                and committed == baseline + crash_after
                and integrity["ok"]
                and not ledger.verify_balanced()
                and view_before == view_after
            ),
        }
        ledger.close()

        report["all_passed"] = all(
            report[k].get(single) for k, single in (
                ("concurrent_credit", "single_credit"),
                ("concurrent_match", "no_overfill"),
                ("crash_mid_transaction", "clean_after_kill"),
            )
        )
        return report
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


__all__ = ["run_durability_checks", "seed"]
