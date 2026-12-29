"""demo_run.py (Claude, OD-118/OD-120): full-lifecycle demo of engine release v1.0 on SYNTHETIC data only.

For four bank layouts (BP-2 Alfalah, BP-3 Askari, BP-4 Meezan, BP-5 Standard Chartered) it:
  1. generates a synthetic statement and a ledger that mirrors it, with 4 planted errors;
  2. run 1: the engine matches what it can and flags the planted errors as open items;
  3. applies sample owner decisions (accept the matches, classify each planted error);
  4. run 2: everything resolved -> READY_FOR_APPROVAL;
  5. approves run 2 as the synthetic owner and verifies the approval.
Nothing here reads data_real or runs_real. Usage:
    python demo/demo_run.py --engine . --out demo_runs
"""
from __future__ import annotations

import argparse
import csv
import json
import shutil
import sys
from pathlib import Path

BANKS = [("BP-2", "Bank Alfalah layout"), ("BP-3", "Askari Bank layout"),
         ("BP-4", "Meezan Bank layout"), ("BP-5", "Standard Chartered layout")]
PLAIN = {
    "BANK_ITEM_NOT_IN_LEDGER": "bank charge on the statement, missing from the ledger",
    "LEDGER_ERROR": "payment keyed into the ledger with two digits swapped",
    "OUTSTANDING_PAYMENT": "payment in the ledger, not yet cleared by the bank",
    "DEPOSIT_IN_TRANSIT": "deposit in the ledger, not yet credited by the bank",
}


def _json(p: Path):
    return json.loads(p.read_text(encoding="utf-8"))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--engine", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()
    engine = args.engine.resolve()
    out = args.out.resolve()
    for bad in ("data_real", "runs_real"):
        if bad in out.parts:
            print(f"STOP: demo output must not be inside {bad}")
            return 2
    sys.path.insert(0, str(engine))

    from hmb_engine import approval
    from hmb_engine.pipeline import execute_run
    from tests.fixtures_demo import OWNER, generate_demo, materialize_decisions

    if out.exists():
        shutil.rmtree(out)
    runs = out / "runs"
    results = []
    for profile, label in BANKS:
        print(f"{profile} {label}: synthetic data, run 1, owner decisions, run 2, approval ...")
        bundle = generate_demo(out / "inputs_synthetic" / profile.lower().replace("-", ""), profile)
        common = dict(source=bundle.pdf, control=bundle.control, out_root=runs, ledger=bundle.ledger,
                      currency_decl=bundle.declaration, profile_id=profile)
        _c1, m1 = execute_run(**common)
        run1 = runs / m1["run_id"]
        decisions = materialize_decisions(bundle, run1)
        _c2, m2 = execute_run(decisions=decisions, **common)
        run2 = runs / m2["run_id"]
        decl = out / f"declaration_{m2['run_id']}.txt"
        decl.write_text(f"I, {OWNER}, am the owner and I approve run {m2['run_id']} as APPROVED.\n", encoding="utf-8")
        res = approval.approve(runs, m2["run_id"], "APPROVED", OWNER, decl)
        results.append((profile, label, bundle, run1, m1, run2, m2, res))

    statuses = sorted({str(v.status) for v in approval.verify_approvals(runs)})

    print()
    print("=" * 78)
    print("DEMO RESULT (synthetic data, full lifecycle)")
    print("=" * 78)
    for profile, label, bundle, run1, m1, run2, m2, res in results:
        mc = _json(run1 / "05_match" / "match_report.json")["counts"]
        rv1 = _json(run1 / "09_owner_review" / "review_report.json")
        rv2 = _json(run2 / "09_owner_review" / "review_report.json")
        with (run2 / "09_owner_review" / "carried_forward.csv").open(encoding="utf-8") as fh:
            carried = list(csv.DictReader(fh))
        print(f"\n{profile} {label}")
        with (run1 / "06_findings" / "findings.csv").open(encoding="utf-8") as fh:
            unexplained = [r for r in csv.DictReader(fh) if r["kind"] == "UNMATCHED_ROW"
                           and not r["candidate_ids"] and not r["hint_ids"] and not r["duplicate_ids"]]
        print(f"  Run 1: bank {mc['bank_rows']} rows | ledger {mc['ledger_rows']} rows | "
              f"pairs proposed to the owner {sum(mc['candidates'].values())} | "
              f"unexplained rows {len(unexplained)} | headline {rv1['headline']}")
        print("         reconcile " + m1["stages"]["07_reconcile"]["status"]
              + " | independent recheck " + m1["stages"]["08_independent_validation"]["status"])
        print("  Planted errors the engine caught:")
        for p in bundle.expected:
            print(f"    - {p.category}: {PLAIN.get(p.category, '')} (Rs {p.amount:,.2f})")
        print(f"  Owner decisions applied -> run 2: open items {rv2['status_counts'].get('OPEN', 0)} | "
              f"headline {rv2['headline']}")
        if res.ok:
            print(f"  Approval {res.approval['approval_id']}: {res.approval['recorded_status']} "
                  f"({len(carried)} timing items carried to next month)")
        else:
            print(f"  Approval refused: {res.refusal}")
        print(f"  Read first: {run2 / 'icm' / 'RUN_STATE.md'}")

    print()
    print("Approval verification: " + ", ".join(statuses))
    first = results[0][5] / "icm" / "RUN_STATE.md"
    if first.is_file():
        print("-" * 78)
        print(f"RUN_STATE.md for {results[0][0]}, run 2 (what a person opens first):")
        print("-" * 78)
        print(first.read_text(encoding="utf-8"))
    print("RECONCILED_PROVISIONAL = approved, with timing items that must clear next month.")
    print(f"All demo files: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
