"""CLI for the whole stack.

    python -m recon_stack.evals.cli faults                 # project C: 8 fault injections
    python -m recon_stack.evals.cli recon --out r.json     # three-level reconciliation on the base book
    python -m recon_stack.evals.cli attribution            # project A scored (20 diffs per class)
    python -m recon_stack.evals.cli run --adapter v2       # project B: extraction run
    python -m recon_stack.evals.cli gate --cand v2 --base v1
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from . import harness
from .adapters import ADAPTERS
from .report import report_attribution, report_extraction


def _write(path: str, text: str) -> None:
    if not path:
        print(text)
        return
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    print(f"wrote {path}")


def _json(run: dict) -> str:
    return json.dumps(run, ensure_ascii=False, indent=2, default=str)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="recon_stack")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("faults", help="run the 8 fault injections (project C acceptance)")

    pr = sub.add_parser("recon", help="run three-level reconciliation on the base book")
    pr.add_argument("--level", type=int, default=0)
    pr.add_argument("--out", default="")
    pr.add_argument("--por", action="store_true", help="also print a reserve proof check")

    pa = sub.add_parser("attribution", help="score the investigation agent")
    pa.add_argument("--per-class", type=int, default=20)
    pa.add_argument("--stress", action="store_true", help="tool outages, mislabelled kinds, distractors")
    pa.add_argument("--out", default="")

    pj = sub.add_parser("judge", help="judge calibration on demo labels")
    pj.add_argument("--adapter", default="v2_normalized")
    pj.add_argument("--out", default="")

    prun = sub.add_parser("run", help="extraction run")
    prun.add_argument("--adapter", default="v2_normalized", choices=sorted(ADAPTERS))
    prun.add_argument("--splits", default="", help="comma separated, default all")
    prun.add_argument("--repeat", type=int, default=3)
    prun.add_argument("--out", default="", help="markdown report path")
    prun.add_argument("--json", default="", help="raw run json path")
    prun.add_argument("--with-judge", action="store_true")

    pg = sub.add_parser("gate", help="CI gate: compare cand against base")
    pg.add_argument("--cand", default="v2_normalized")
    pg.add_argument("--base", default="v1_naive")
    pg.add_argument("--max-f1-drop", type=float, default=0.02)
    pg.add_argument("--out", default="")

    args = p.parse_args(argv)

    if args.cmd == "faults":
        from ..ledger.faults import run_all

        result = run_all()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["faults_passed"] == result["faults_total"] else 1

    if args.cmd == "recon":
        from ..ledger.faults import build_base
        from ..ledger.recon import Reconciler

        ledger, ex, _ = build_base()
        rec = Reconciler(ledger, ex)
        out = rec.run(level=args.level)
        out["balanced"] = not ledger.verify_balanced()
        if args.por:
            proof = rec.reserve_proof("alice", "USDT")
            out["por"] = {"proof": proof, "verified": rec.verify_proof(proof),
                          "forged_verified": rec.verify_forged("alice", "USDT", "999999")}
        _write(args.out, _json(out))
        return 0

    if args.cmd == "attribution":
        run = harness.run_attribution(per_class=args.per_class, stress=args.stress)
        _write(args.out, report_attribution(run)) if args.out else print(json.dumps(
            {k: v for k, v in run.items() if k not in ("rows", "confusion")}, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "judge":
        run = harness.run_extraction(args.adapter, repeat=1)
        j = harness.judge_report(run)
        _write(args.out, _json(j))
        return 0

    if args.cmd == "run":
        splits = [s.strip() for s in args.splits.split(",") if s.strip()] or None
        run = harness.run_extraction(args.adapter, splits=splits, repeat=args.repeat)
        judge = harness.judge_report(run) if args.with_judge else None
        md = report_extraction(run, judge=judge)
        if args.json:
            _write(args.json, _json({k: v for k, v in run.items() if k != "per_sample"}))
        _write(args.out, md)
        return 0

    if args.cmd == "gate":
        base = harness.run_extraction(args.base)
        cand = harness.run_extraction(args.cand)
        result = harness.gate(cand, base, max_f1_drop=args.max_f1_drop)
        _write(args.out, _json(result))
        print("GATE", "PASS" if result["pass"] else "FAIL")
        return 0 if result["pass"] else 2

    return 1


if __name__ == "__main__":
    sys.exit(main())
