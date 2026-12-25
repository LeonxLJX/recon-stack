"""Reproduce every number in the README, in one command.

    python scripts/run_all.py

Writes reports/ (fault acceptance, reconciliation, attribution clean + stress,
extraction runs, CI gate) and prints a summary. Nothing here needs a network or
an API key, and every output carries an environment fingerprint.
"""

from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from recon_stack.evals import harness  # noqa: E402
from recon_stack.evals.report import report_attribution, report_extraction  # noqa: E402
from recon_stack.ledger.durability import run_durability_checks  # noqa: E402
from recon_stack.ledger.faults import build_base, run_all  # noqa: E402
from recon_stack.ledger.recon import Reconciler  # noqa: E402
from recon_stack.ops import metrics  # noqa: E402

REPORTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "reports")


def write(name: str, text: str) -> None:
    os.makedirs(REPORTS, exist_ok=True)
    path = os.path.join(REPORTS, name)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    print(f"  wrote reports/{name}")


def main() -> int:
    print("[C] ledger + 8 fault injections")
    faults = run_all()
    write("faults.json", json.dumps(faults, ensure_ascii=False, indent=2))
    print(f"  {faults['faults_passed']}/{faults['faults_total']} detected or healed, "
          f"balanced={faults['balanced_after_all_faults']}, audit_chain={faults['audit_chain_ok']}")

    print("[C] three-level reconciliation on the base book")
    ledger, ex, _ = build_base()
    rec = Reconciler(ledger, ex)
    recon = rec.run(level=0, as_of="2026-12-26T00:00:00+00:00")
    recon_again = rec.run(level=0, as_of="2026-12-26T00:00:00+00:00")
    proof = rec.reserve_proof("alice", "USDT")
    recon["idempotent"] = recon["result_hash"] == recon_again["result_hash"]
    recon["por"] = {"verified": rec.verify_proof(proof), "forged_rejected": not rec.verify_forged(
        "alice", "USDT", "999999")}
    recon["balanced"] = not ledger.verify_balanced()
    write("recon.json", json.dumps(recon, ensure_ascii=False, indent=2))
    print(f"  diffs={len(recon['diffs'])}, idempotent={recon['idempotent']}, "
          f"por_ok={recon['por']['verified']}, forged_rejected={recon['por']['forged_rejected']}")

    print("[A] attribution agent on the clean 8-class set")
    clean = harness.run_attribution(per_class=20)
    write("attribution_clean.md", report_attribution(clean))
    print(f"  accuracy={clean['accuracy']:.3f} CI={clean['accuracy_ci']}, "
          f"unflagged_error={clean['silent_error_rate']:.3f}")

    print("[A] attribution agent under stress (outage / mislabel / distractor)")
    stress = harness.run_attribution(per_class=15, stress=True)
    write("attribution_stress.md", report_attribution(stress))
    print(f"  accuracy={stress['accuracy']:.3f} CI={stress['accuracy_ci']}, "
          f"abstain={stress['abstain_rate']:.3f}, high_conf_error={stress['high_confidence_error_rate']:.3f}")

    print("[B] extraction runs")
    v1 = harness.run_extraction("v1_naive")
    write("run_v1.md", report_extraction(v1))
    v2 = harness.run_extraction("v2_normalized")
    judge = harness.judge_report(v2)
    write("run_v2.md", report_extraction(v2, judge=judge, base=v1))
    write("judge.json", json.dumps(judge, ensure_ascii=False, indent=2))
    for name, run in (("v1_naive", v1), ("v2_normalized", v2)):
        m = run["metrics"]
        print(f"  {name}: macro_f1={m['field_macro_f1']:.3f} doc_pass={m['doc_pass_rate']:.3f} "
              f"refusal={m['refusal_rate']:.3f} p95={m['latency_p95_ms']:.2f}ms")

    print("[B] CI gate: v2 against v1")
    gate = harness.gate(v2, v1)
    write("gate.json", json.dumps(gate, ensure_ascii=False, indent=2))
    print("  " + ("PASS" if gate["pass"] else "FAIL") + f" {json.dumps(gate['checks'], ensure_ascii=False)}")

    print("[C] durability: 6 concurrent processes + hard kill inside a transaction")
    dur = run_durability_checks(workers=6)
    write("durability.json", json.dumps(dur, ensure_ascii=False, indent=2))
    print(f"  deposit credited {dur['concurrent_credit']['journals_for_deposit']}x by 6 pollers, "
          f"trades {dur['concurrent_match']['trades']} by 6 matchers, "
          f"ghost entry survived kill: {dur['crash_mid_transaction']['ghost_entry_survived']}")

    print("[C] real chain: blockstream fixture -> ledger -> reorg rollback")
    import subprocess  # noqa: F401 - used by the chain and flow subprocess checks

    chain_proc = subprocess.run([sys.executable, os.path.join(os.path.dirname(REPORTS), "scripts", "chain_check.py")],
                                capture_output=True, text=True, encoding="utf-8", errors="replace")
    chain_ok = chain_proc.returncode == 0
    for line in (chain_proc.stdout or "").strip().splitlines():
        print("  " + line)
    if not chain_ok:
        print("  chain check failed:", (chain_proc.stderr or "").strip()[-400:])

    print("[C] real counterparty flow: 139 real deposits to one real exchange address")
    flow_proc = subprocess.run([sys.executable, os.path.join(os.path.dirname(REPORTS), "scripts",
                                                             "real_flow_check.py")],
                               capture_output=True, text=True, encoding="utf-8", errors="replace")
    flow_ok = flow_proc.returncode == 0
    flow_report = {}
    try:
        with open(os.path.join(REPORTS, "real_flow.json"), encoding="utf-8") as fh:
            flow_report = json.load(fh)
    except OSError:
        pass
    for line in (flow_proc.stdout or "").strip().splitlines():
        print("  " + line)
    if not flow_ok:
        print("  real flow check failed:", (flow_proc.stderr or "").strip()[-400:])

    print("[ops] fencing: one lease holder, stale holder refused")
    from recon_stack.ops import fencing
    lease_info = fencing.acquire(ledger, "primary-a", ttl_s=600)
    stale_refused = False
    try:
        fencing.assert_writable(ledger, "replica-b")
    except fencing.FencedOut:
        stale_refused = True
    with ledger.tx():
        ledger.conn.execute("UPDATE lease SET expires_at = 0")
    promoted = fencing.acquire(ledger, "replica-b", ttl_s=600)
    old_refused = False
    try:
        fencing.assert_writable(ledger, "primary-a", lease_info["epoch"])
    except fencing.FencedOut:
        old_refused = True
    print(f"  epoch {lease_info['epoch']} -> {promoted['epoch']}, second holder refused={stale_refused}, "
          f"old primary refused after promotion={old_refused}")
    write("fencing.json", json.dumps({"first_epoch": lease_info["epoch"], "promoted_epoch": promoted["epoch"],
                                      "second_holder_refused": stale_refused,
                                      "old_primary_refused": old_refused}, ensure_ascii=False, indent=2))

    print("[ops] migrations + alert rules on the faulted book")
    from recon_stack.ops import migrations
    from recon_stack.ops import alerts as alert_rules
    mig = migrations.migrate(ledger)
    mig_ok = mig["up_to_date"] and migrations.verify(ledger)[0]
    live = alert_rules.evaluate(ledger)
    crit = [a["rule"] for a in live if a["severity"] == alert_rules.CRITICAL]
    write("alerts.json", json.dumps({"alerts": live, "critical": crit}, ensure_ascii=False, indent=2))
    print(f"  schema v{mig['current_version']} up_to_date={mig_ok}, "
          f"{len(live)} alerts ({len(crit)} critical on a deliberately faulted book)")

    print("[ops] replication + failover (primary killed with os._exit inside a txn)")
    from recon_stack.ops.replication import run_failover_check
    fov = run_failover_check(seed_journals=20, flooded=30, die_after=15)
    write("failover.json", json.dumps(fov, ensure_ascii=False, indent=2))
    print(f"  lag={fov['failover']['final_lag']} digest_equal={fov['failover']['digest_equal']} "
          f"promoted={fov['failover']['promoted_checks']['ok']} PASS={fov['ok']}")

    write("metrics.txt", metrics.render())
    write("metrics.json", json.dumps(metrics.snapshot(), ensure_ascii=False, indent=2))

    print("\nSummary")
    print(f"  faults harness        {faults['faults_passed']}/{faults['faults_total']}")
    print(f"  recon diffs on clean  {len(recon['diffs'])}")
    print(f"  attribution (clean)   {clean['accuracy']:.1%}")
    print(f"  attribution (stress)  {stress['accuracy']:.1%}  abstain {stress['abstain_rate']:.1%}")
    print(f"  extraction v1 → v2    {v1['metrics']['doc_pass_rate']:.1%} → {v2['metrics']['doc_pass_rate']:.1%}")
    print(f"  CI gate               {'PASS' if gate['pass'] else 'FAIL'}")
    print(f"  durability            {'PASS' if dur['all_passed'] else 'FAIL'}")
    print(f"  real chain check      {'PASS' if chain_ok else 'FAIL'}")
    print(f"  schema migrations     {'PASS' if mig_ok else 'FAIL'} (v{mig['current_version']})")
    print(f"  replication/failover  {'PASS' if fov['ok'] else 'FAIL'}")
    print(f"  real flow (139 real)  {'PASS' if flow_ok else 'FAIL'} "
          f"L2={flow_report.get('clean_run', {}).get('l2_diffs', '?')} "
          f"planted_bug_found={flow_report.get('injected_defect', {}).get('detected', '?')}")
    print(f"  fencing               {'PASS' if stale_refused and old_refused else 'FAIL'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
