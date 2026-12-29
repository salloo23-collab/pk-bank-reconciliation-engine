from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .approval import approve, status, verify_approvals
from .convert import ConfigInvalidError
from .gate import recheck_run
from .pipeline import build_console_lines, execute_run
from .selftest import run_selftest


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hmb_engine", description="Phase 1 statement intake, extraction, conversion and validation engine")
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="Run stages 01_intake through 08_independent_validation with gates")
    run_p.add_argument("--source", required=True, type=Path, help="Bank statement (PDF, CSV or XLSX)")
    run_p.add_argument("--control", required=True, type=Path, help="Owner-signed control_sheet.csv")
    run_p.add_argument("--out", required=True, type=Path, help="Output root folder for runs")
    run_p.add_argument("--overlap", type=Path, default=None, help="Second statement PDF for overlap comparison")
    run_p.add_argument("--ledger", type=Path, default=None, help="Ledger workbook (copied at intake, converted at stage 03)")
    run_p.add_argument("--ack", type=Path, default=None, help="Owner acknowledgements CSV for unknown lines")
    run_p.add_argument("--decisions", type=Path, default=None, help="Owner decisions CSV from an earlier review (spec 3.6)")
    run_p.add_argument(
        "--prior-findings",
        type=Path,
        default=None,
        help="findings_history.csv of an earlier run (append-only history, copied and hashed at intake)",
    )
    run_p.add_argument(
        "--carried-forward",
        type=Path,
        default=None,
        help="carried_forward.csv of the previous approved run (spec §7 control 6; copied and hashed at intake)",
    )
    run_p.add_argument(
        "--expected",
        type=Path,
        default=None,
        help="Owner-signed expected-results CSV for a synthetic golden test (stage 08 test mode: test_id,metric,expected_value)",
    )
    run_p.add_argument(
        "--expected-sha256",
        default=None,
        help="SHA-256 of the signed expected-results file (required with --expected; HT-06)",
    )
    run_p.add_argument("--profile", default="BP-1", help="Bank profile ID (default: BP-1)")
    run_p.add_argument(
        "--ti-rule",
        choices=("counterleg", "strict"),
        default=None,
        help="GL to Transaction Input rule: counterleg (default) or strict",
    )
    run_p.add_argument("--config", type=Path, default=None, help="Optional stage 03 conversion configuration JSON")
    run_p.add_argument(
        "--currency-decl",
        type=Path,
        default=None,
        help="Owner-signed currency declaration CSV for the bank profile (PD-07)",
    )

    sub.add_parser("selftest", help="Run built-in synthetic self-test")

    verify_p = sub.add_parser("verify-run", help="Re-check a run folder, its log chain and external input hashes")
    verify_p.add_argument("--run", required=True, type=Path, help="Path to a run folder")

    _add_approval_commands(sub)

    icm_p = sub.add_parser("icm", help="Regenerate the ICM layer of a run folder (OD-114)")
    icm_p.add_argument("--run", required=True, help="Run ID inside --out")
    icm_p.add_argument("--out", type=Path, default=Path("runs"), help="Output root folder for runs")

    verify_icm_p = sub.add_parser("verify-icm", help="Re-hash every entry of icm/icm_manifest.json")
    verify_icm_p.add_argument("--run", required=True, help="Run ID inside --out")
    verify_icm_p.add_argument("--out", type=Path, default=Path("runs"), help="Output root folder for runs")
    return parser


def _add_approval_commands(sub: argparse._SubParsersAction) -> None:
    status_p = sub.add_parser("status", help="Stage 10: run status, best decision now, approval state (G37)")
    status_p.add_argument("--run", required=True, help="Run ID inside --out")
    status_p.add_argument("--out", required=True, type=Path, help="Output root folder for runs")

    approve_p = sub.add_parser("approve", help="Stage 10: record an owner approval (spec §10)")
    approve_p.add_argument("--run", required=True, help="Run ID inside --out")
    approve_p.add_argument("--decision", required=True, choices=("APPROVED", "APPROVED_WITH_OPEN_ITEMS", "REJECTED"))
    approve_p.add_argument("--approver", required=True, help="Owner name (must equal the currency declaration declared_by)")
    approve_p.add_argument("--declaration-file", required=True, type=Path, help="File with the single owner declaration line")
    approve_p.add_argument("--out", required=True, type=Path, help="Output root folder for runs")

    verify_a = sub.add_parser("verify", help="Stage 10: re-hash every hashed item of the approvals (HT-04, HT-10, HT-14)")
    verify_a.add_argument("--out", required=True, type=Path, help="Output root folder for runs")
    verify_a.add_argument("--approval", default=None, help="Restrict verification to one approval_id")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "selftest":
        return run_selftest()

    if args.command == "verify-run":
        result = recheck_run(args.run)
        print(f"run_recheck: {result['status']}")
        for reason in result["reasons"]:
            print(f"reason: {reason}")
        return 0 if result["status"] == "VALID" else 1

    if args.command == "status":
        try:
            result = status(args.out, args.run)
        except Exception as exc:
            print(f"status_error: {type(exc).__name__}: {exc}")
            return 1
        for line in result.lines:
            print(line)
        return 0

    if args.command == "approve":
        try:
            result = approve(args.out, args.run, args.decision, args.approver, args.declaration_file)
        except Exception as exc:
            print(f"approve_error: {type(exc).__name__}: {exc}")
            return 1
        if not result.ok:
            print(f"approve: REFUSED ({result.refusal})")
            return 2
        print(f"approval_id: {result.approval['approval_id']}")
        print(f"recorded_status: {result.approval['recorded_status']}")
        print(f"approvals_file: approvals/approvals.csv")
        print(f"final_report: approvals/{result.approval['approval_id']}/final_report.md")
        return 0

    if args.command == "icm":
        from .icm import generate_icm

        run_dir = args.out / args.run
        if not run_dir.is_dir():
            print(f"icm_error: run folder not found: {args.run}")
            return 1
        generate_icm(run_dir, args.out)
        print("icm: regenerated")
        print(f"icm_state: {run_dir / 'icm' / 'RUN_STATE.md'}")
        return 0

    if args.command == "verify-icm":
        from .icm import verify_icm

        run_dir = args.out / args.run
        ok, mismatches = verify_icm(run_dir)
        if ok:
            print("icm_verify: VALID")
            return 0
        print("icm_verify: MISMATCH")
        for item in mismatches:
            print(f"mismatch: {item}")
        return 1

    if args.command == "verify":
        try:
            results = verify_approvals(args.out, args.approval)
        except Exception as exc:
            print(f"verify_error: {type(exc).__name__}: {exc}")
            return 1
        if not results:
            print("verify: no approvals")
            return 1
        for result in results:
            line = f"approval: {result.approval_id} | run: {result.run_id} | status: {result.status}"
            if result.first_mismatch:
                line += f" | first_mismatch: {result.first_mismatch}"
            print(line)
        return 0 if all(result.status == "VALID" for result in results) else 1

    if args.command == "run":
        if (args.expected is None) != (args.expected_sha256 is None):
            print("run_error: --expected and --expected-sha256 must be given together")
            return 2
        if args.expected_sha256 is not None:
            digest = args.expected_sha256.strip().lower()
            try:
                if len(digest) != 64:
                    raise ValueError
                int(digest, 16)
            except ValueError:
                print("run_error: --expected-sha256 must be 64 lowercase hex digits")
                return 2
            args.expected_sha256 = digest
        try:
            exit_code, manifest = execute_run(
                source=args.source,
                control=args.control,
                out_root=args.out,
                overlap=args.overlap,
                ledger=args.ledger,
                ack=args.ack,
                profile_id=args.profile,
                ti_rule=args.ti_rule,
                config_path=args.config,
                currency_decl=args.currency_decl,
                decisions=args.decisions,
                prior_findings=args.prior_findings,
                carried_forward=args.carried_forward,
                expected=args.expected,
                expected_sha256=args.expected_sha256,
            )
        except ConfigInvalidError as exc:
            print(f"run_error: {exc}")
            return 2
        except Exception as exc:
            print(f"run_error: {type(exc).__name__}: {exc}")
            return 1
        run_dir = args.out / manifest["run_id"]
        for line in build_console_lines(run_dir, manifest):
            print(line)
        return exit_code

    parser.error("Unknown command")
    return 2


if __name__ == "__main__":
    sys.exit(main())
