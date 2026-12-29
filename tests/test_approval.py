"""Task K stage 10 tests K2-K11 (TASK_K_KIMI.md): approval and report.

The runs are synthetic unit-level run folders assembled from the engine's own
stage builders (like tests.test_independent), with stages 08 and 09 executed
for real inside the run folder. Approvals live in <out>/approvals/; run folders
stay immutable.
"""

from __future__ import annotations

import csv
import json
from decimal import Decimal

ZERO = Decimal("0.00")
from pathlib import Path
from typing import Any

import pytest

from hmb_engine import approval
from hmb_engine.convert import BANK_CANONICAL_COLUMNS, LEDGER_BANK_COLUMNS, LEDGER_CANONICAL_COLUMNS, LEDGER_META_COLUMNS
from hmb_engine.extract import BANK_META_COLUMNS, BANK_STATEMENT_COLUMNS
from hmb_engine.findings import build_findings, findings_csv_bytes
import hmb_engine
from hmb_engine.independent import run_independent_validation_in_run
from hmb_engine.match import run_matching
from hmb_engine.reconcile import build_reconciliation, control_result_to_json, parse_carried_forward
from hmb_engine.review import DECISION_COLUMNS, run_review_in_run
from hmb_engine.util import format_decimal, sha256_file, write_csv, write_json, write_text
from tests.fixtures_match import case_rows
from tests.fixtures_reconcile import unit_inputs
from tests.fixtures_review import xdecision
from tests.test_extract_and_layout import assert_no_long_digits

OWNER = "SYNTHETIC_OWNER"


def _control_sheet_bytes(control: dict[str, Any]) -> str:
    fields = [
        ("period_start", str(control["period_start"])),
        ("period_end", str(control["period_end"])),
        ("opening_balance", format_decimal(Decimal(control["opening_balance"]))),
        ("closing_balance", format_decimal(Decimal(control["closing_balance"]))),
        ("row_count", str(control["row_count"])),
        ("debit_row_count", str(control["debit_row_count"])),
        ("credit_row_count", str(control["credit_row_count"])),
        ("total_debits", format_decimal(Decimal(control["total_debits"]))),
        ("total_credits", format_decimal(Decimal(control["total_credits"]))),
        ("source_sha256", "0" * 64),
        ("signed_by", OWNER),
        ("signed_on", "2026-12-26"),
    ]
    return "field,value,source\n" + "".join(f"{k},{v},synthetic fixture\n" for k, v in fields)


def _declaration_bytes() -> str:
    return "profile_id,currency,declared_by,declared_on,evidence\nBP-1,PKR,SYNTHETIC_OWNER,2026-12-11,Synthetic statement header currency label\n"


def _load_manifest(run_dir: Path) -> dict[str, Any]:
    return json.loads((run_dir / "run_manifest.json").read_text(encoding="utf-8"))


def _record_stage(run_dir: Path, stage_id: str, status: str, outputs: dict[str, str]) -> None:
    manifest = _load_manifest(run_dir)
    manifest["stages"][stage_id] = {"status": status, "outputs": outputs}
    write_json(run_dir / "run_manifest.json", manifest)


def _statement_rows(bank: list[dict[str, str]], opening: Decimal) -> list[dict[str, str]]:
    rows = []
    running = opening
    for raw in bank:
        amount = Decimal(raw["canonical_amount"])
        running += amount
        row = dict(raw)
        # debit/credit/stated_balance are derived from canonical_amount, exactly
        # as stage 02 derives them from the parsed statement lines.
        row["debit"] = format_decimal(-amount if amount < 0 else ZERO)
        row["credit"] = format_decimal(amount if amount > 0 else ZERO)
        row["stated_balance"] = format_decimal(running)
        row["computed_balance"] = format_decimal(running)
        rows.append(row)
    return rows


def build_full_unit_run(
    tmp_path: Path,
    case: str,
    *,
    run_id: str,
    out_root: Path,
    decisions: list[dict[str, str]] | None = None,
    closings: tuple[str, str] | None = None,
    carried_forward_source: Path | None = None,
    reconcile_inputs: Any = None,
    bank_rows: list[dict[str, str]] | None = None,
    ledger_rows: list[dict[str, str]] | None = None,
) -> Path:
    """A synthetic run folder with stages 02/03/05/06/07 built from the engine,
    then stage 08 (independent) and stage 09 (review) run for real. Approver
    fixtures: currency declaration + decisions intake copies."""
    case_bank, case_ledger = case_rows(case)
    bank = case_bank if bank_rows is None else bank_rows
    ledger = case_ledger if ledger_rows is None else ledger_rows

    match_kwargs: dict[str, Any] = {}
    if decisions is not None:
        match_kwargs = {"decisions": decisions, "decisions_format": "extended", "prior_candidate_index": {}, "prior_row_hashes": {}}
    match = run_matching(bank_rows=bank, ledger_rows=ledger, run_id=run_id, **match_kwargs)
    assert match.status == "PASS", match.report
    files = match.output_files
    findings = build_findings(
        bank_rows=bank,
        ledger_rows=ledger,
        matches_rows=files["matches.csv"][1],
        candidates_rows=files["candidates.csv"][1],
        hints_rows=files["hints.csv"][1],
        duplicates_rows=files["duplicates.csv"][1],
        run_id=run_id,
    )
    assert findings.status == "PASS", findings.report

    if reconcile_inputs is None:
        kwargs: dict[str, Any] = {}
        if closings is not None:
            kwargs = {"bank_closing": closings[0], "ledger_closing": closings[1]}
        inputs = unit_inputs(case, **kwargs)
        # Keep the reconcile inputs on the same (possibly overridden) rows the
        # matching stage actually consumed.
        inputs.bank_canonical = bank
        inputs.ledger_canonical = ledger
    else:
        inputs = reconcile_inputs
        inputs.matches = files["matches.csv"][1]
        inputs.findings = [f.to_row(run_id) for f in findings.findings]
    if carried_forward_source is not None:
        # The CF list is an input read from the intake copy, exactly as the
        # real pipeline parses it (stage 07 never trusts in-memory copies).
        inputs.cf_items = parse_carried_forward(carried_forward_source)
    result = build_reconciliation(inputs, run_id)

    run_dir = out_root / run_id
    outputs: dict[str, str] = {}
    intake_files: list[dict[str, Any]] = []

    control_path = run_dir / "01_intake/inputs/control_sheet.csv"
    write_text(control_path, _control_sheet_bytes(inputs.control))
    intake_files.append(
        {"role": "control_sheet", "copy_path": "01_intake/inputs/control_sheet.csv", "sha256": sha256_file(control_path)}
    )
    decl_path = run_dir / "01_intake/inputs/currency_declaration.csv"
    write_text(decl_path, _declaration_bytes())
    intake_files.append(
        {"role": "currency_declaration", "copy_path": "01_intake/inputs/currency_declaration.csv", "sha256": sha256_file(decl_path)}
    )
    if decisions is not None:
        dec_path = run_dir / "01_intake/inputs/decisions.csv"
        write_csv(dec_path, list(DECISION_COLUMNS), decisions)
        intake_files.append(
            {"role": "owner_decisions", "copy_path": "01_intake/inputs/decisions.csv", "sha256": sha256_file(dec_path)}
        )
    if carried_forward_source is not None:
        cf_path = run_dir / "01_intake/inputs/carried_forward.csv"
        cf_path.write_bytes(carried_forward_source.read_bytes())
        intake_files.append(
            {"role": "carried_forward", "copy_path": "01_intake/inputs/carried_forward.csv", "sha256": sha256_file(cf_path)}
        )

    statement_path = run_dir / "02_extract/bank_statement.csv"
    opening = Decimal(inputs.bank_meta["opening_balance"])
    outputs["02_extract/bank_statement.csv"] = write_csv(
        statement_path, list(BANK_STATEMENT_COLUMNS), _statement_rows(bank, opening)
    )
    outputs["02_extract/bank_meta.csv"] = write_csv(
        run_dir / "02_extract/bank_meta.csv", list(BANK_META_COLUMNS), [inputs.bank_meta]
    )
    outputs["03_convert/ledger_bank.csv"] = write_csv(
        run_dir / "03_convert/ledger_bank.csv",
        list(LEDGER_BANK_COLUMNS),
        [{col: raw.get(col, "") for col in LEDGER_BANK_COLUMNS} for raw in ledger],
    )
    outputs["03_convert/ledger_meta.csv"] = write_csv(
        run_dir / "03_convert/ledger_meta.csv", list(LEDGER_META_COLUMNS), [inputs.ledger_meta]
    )
    outputs["03_convert/bank_canonical.csv"] = write_csv(
        run_dir / "03_convert/bank_canonical.csv",
        BANK_CANONICAL_COLUMNS,
        [{col: raw.get(col, "") for col in BANK_CANONICAL_COLUMNS} for raw in inputs.bank_canonical],
    )
    outputs["03_convert/ledger_canonical.csv"] = write_csv(
        run_dir / "03_convert/ledger_canonical.csv",
        LEDGER_CANONICAL_COLUMNS,
        [{col: raw.get(col, "") for col in LEDGER_CANONICAL_COLUMNS} for raw in inputs.ledger_canonical],
    )

    out5 = run_dir / "05_match"
    for name, (columns, rows) in files.items():
        outputs[f"05_match/{name}"] = write_csv(out5 / name, columns, rows)
    outputs["05_match/match_report.json"] = write_json(out5 / "match_report.json", match.report)

    out6 = run_dir / "06_findings"
    out6.mkdir(parents=True, exist_ok=True)
    (out6 / "findings.csv").write_bytes(findings_csv_bytes(findings.findings, run_id))
    outputs["06_findings/findings.csv"] = sha256_file(out6 / "findings.csv")
    outputs["06_findings/findings_report.json"] = write_json(out6 / "findings_report.json", findings.report)

    out7 = run_dir / "07_reconcile"
    controls_doc = {
        "stage": "07_reconcile",
        "run_id": run_id,
        "math_status": result.math_status,
        "controls": {c.control_id: control_result_to_json(c) for c in result.controls},
    }
    outputs["07_reconcile/controls.json"] = write_json(out7 / "controls.json", controls_doc)
    outputs["07_reconcile/reconciliation_statement.md"] = write_text(out7 / "reconciliation_statement.md", result.statement_md)
    outputs["07_reconcile/reconcile_report.json"] = write_json(out7 / "reconcile_report.json", result.report)

    write_json(
        run_dir / "run_manifest.json",
        {
            "run_id": run_id,
            "engine_version": "synthetic",
            "status": "COMPLETE",
            "headline": result.report["headline"],
            "stages": {
                stage: {"status": "PASS", "outputs": {k: v for k, v in outputs.items() if k.startswith(f"{stage}/")}}
                for stage in ("02_extract", "03_convert", "05_match", "06_findings", "07_reconcile")
            },
        },
    )
    write_json(run_dir / "01_intake/manifest.json", {"stage": "01_intake", "status": "PASS", "files": intake_files})

    # Stages 08 and 09 run for real inside the run folder.
    status8, hashes8, _report8 = run_independent_validation_in_run(run_dir=run_dir, run_id=run_id)
    assert status8 == "PASS", _report8
    _record_stage(run_dir, "08_independent_validation", status8, hashes8)

    decisions_path = run_dir / "01_intake/inputs/decisions.csv" if decisions is not None else None
    carried_forward_path = run_dir / "01_intake/inputs/carried_forward.csv" if carried_forward_source is not None else None
    status9, hashes9, report9 = run_review_in_run(
        run_dir=run_dir, run_id=run_id, out_root=out_root, decisions_path=decisions_path,
        carried_forward_path=carried_forward_path,
    )
    _record_stage(run_dir, "09_owner_review", status9, hashes9)
    manifest = _load_manifest(run_dir)
    manifest["headline"] = report9["headline"]
    write_json(run_dir / "run_manifest.json", manifest)
    return run_dir


def _declaration(tmp_path: Path, run_id: str, decision: str, approver: str = OWNER, line: str | None = None) -> Path:
    path = tmp_path / f"declaration_{run_id}_{decision}.txt"
    tmp_path.mkdir(parents=True, exist_ok=True)
    path.write_text(line if line is not None else f"I, {approver}, am the owner and I approve run {run_id} as {decision}.\n", encoding="utf-8")
    return path


def _g03g_decisions(run_dir: Path) -> list[dict[str, str]]:
    with (run_dir / "06_findings/findings.csv").open("r", encoding="utf-8", newline="") as handle:
        finding = next(r for r in csv.DictReader(handle) if r["kind"] == "UNMATCHED_ROW")
    return [
        xdecision(
            run_dir.name,
            "FINDING",
            finding["finding_id"],
            "CLASSIFY",
            category="DEPOSIT_IN_TRANSIT",
            evidence="customer remittance advice, synthetic",
        )
    ]


def _hash_tree(root: Path, *, skip: tuple[str, ...] = ()) -> dict[str, str]:
    def keep(path: Path) -> bool:
        return not any(part in skip for part in path.relative_to(root).parts)

    return {
        str(path.relative_to(root)): sha256_file(path)
        for path in sorted(root.rglob("*"))
        if path.is_file() and keep(path)
    }


# K2 -------------------------------------------------------------------------


def _classify_finding_decision(case: str, run_id: str, category: str, evidence: str) -> list[dict[str, str]]:
    """A CLASSIFY decision for the case's single unmatched-row finding."""
    bank, ledger = case_rows(case)
    match = run_matching(bank_rows=bank, ledger_rows=ledger, run_id=run_id)
    files = match.output_files
    findings = build_findings(
        bank_rows=bank,
        ledger_rows=ledger,
        matches_rows=files["matches.csv"][1],
        candidates_rows=files["candidates.csv"][1],
        hints_rows=files["hints.csv"][1],
        duplicates_rows=files["duplicates.csv"][1],
        run_id=run_id,
    )
    finding_row = next(f.to_row(run_id) for f in findings.findings if f.kind == "UNMATCHED_ROW")
    return [xdecision(run_id, "FINDING", finding_row["finding_id"], "CLASSIFY", category=category, evidence=evidence)]


def _build(tmp_path: Path, case: str, run_id: str, decisions: list[dict[str, str]], **kwargs: Any) -> Path:
    return build_full_unit_run(tmp_path, case, run_id=run_id, out_root=tmp_path / "runs", decisions=decisions, **kwargs)


def test_K2_g23_approve_provisional_then_invalidated(tmp_path: Path) -> None:
    """G23: DEPOSIT_IN_TRANSIT resolved with evidence -> READY_FOR_APPROVAL
    exit 0 -> approve APPROVED -> RECONCILED_PROVISIONAL; one byte changed in
    findings.csv -> verify reports APPROVAL INVALIDATED."""
    decisions = _classify_finding_decision(
        "G03G", "RUN-K2", "DEPOSIT_IN_TRANSIT", "customer remittance advice, synthetic"
    )
    run_dir = _build(tmp_path, "G03G", "RUN-K2", decisions)
    out_root = tmp_path / "runs"
    manifest = _load_manifest(run_dir)
    assert manifest["headline"] == "READY_FOR_APPROVAL"
    assert (run_dir / "09_owner_review/carried_forward.csv").is_file()

    declaration = _declaration(tmp_path, "RUN-K2", "APPROVED")
    result = approval.approve(out_root, "RUN-K2", "APPROVED", OWNER, declaration)
    assert result.ok, result.refusal
    assert result.approval is not None
    assert result.approval["recorded_status"] == "RECONCILED_PROVISIONAL"
    assert (out_root / "approvals/approvals.csv").is_file()
    assert (out_root / f"approvals/{result.approval['approval_id']}/final_report.md").is_file()

    verifications = approval.verify_approvals(out_root)
    assert [v.status for v in verifications] == ["VALID"]

    # HT-04: one byte changed in an approved output -> INVALIDATED.
    target = run_dir / "06_findings/findings.csv"
    original = target.read_bytes()
    try:
        with target.open("ab") as handle:
            handle.write(b" ")
        verifications = approval.verify_approvals(out_root)
        assert verifications[0].status == "APPROVAL_INVALIDATED"
        assert "findings.csv" in (verifications[0].first_mismatch or "")
    finally:
        target.write_bytes(original)
    assert approval.verify_approvals(out_root)[0].status == "VALID"


# K3 / K4 --------------------------------------------------------------------


def _month1_g37(tmp_path: Path, out_root: Path) -> tuple[Path, Path]:
    """G29/G37 month 1 (G04G-like): CHQ103 -7,500.00 classified as timing with
    evidence -> READY_FOR_APPROVAL with a one-row carried_forward.csv. The
    ledger row carries CHQ103 as a structured reference so the item can clear
    in a later month (G31); the bank side never sees it this month."""
    decisions = _classify_finding_decision(
        "G04G", "RUN-K3-M1", "OUTSTANDING_PAYMENT", "synthetic cheque stub"
    )
    _case_bank, case_ledger = case_rows("G04G")
    ledger_rows = [dict(row) for row in case_ledger]
    ledger_rows[3].update({"reference_raw": "CHQ103", "reference_type": "CHEQUE", "reference_origin": "STRUCTURED"})
    run_dir = build_full_unit_run(
        tmp_path, "G04G", run_id="RUN-K3-M1", out_root=out_root, decisions=decisions, ledger_rows=ledger_rows
    )
    cf = run_dir / "09_owner_review/carried_forward.csv"
    assert cf.is_file()
    return run_dir, cf


def _g31_inputs_with_bank(rows: list[dict[str, str]], bank_meta_overrides: dict[str, str]) -> Any:
    from tests.fixtures_reconcile import g31_inputs

    inputs, _cf_item = g31_inputs()
    import copy

    inputs = copy.deepcopy(inputs)
    inputs.bank_canonical = copy.deepcopy(rows)
    inputs.bank_statement = []
    running = Decimal(inputs.bank_meta["opening_balance"])
    for raw in rows:
        running += Decimal(raw["canonical_amount"])
        inputs.bank_statement.append(
            {
                "row_no": raw["row_no"],
                "txn_date": raw["txn_date"],
                "debit": raw["debit"],
                "credit": raw["credit"],
                "stated_balance": format_decimal(running),
                "computed_balance": format_decimal(running),
            }
        )
    inputs.bank_meta.update(bank_meta_overrides)
    inputs.control["row_count"] = len(rows)
    inputs.control["debit_row_count"] = sum(1 for r in rows if Decimal(r["canonical_amount"]) < 0)
    inputs.control["credit_row_count"] = sum(1 for r in rows if Decimal(r["canonical_amount"]) > 0)
    inputs.control["total_debits"] = format_decimal(sum((-Decimal(r["canonical_amount"]) for r in rows if Decimal(r["canonical_amount"]) < 0), Decimal("0.00")))
    inputs.control["total_credits"] = format_decimal(sum((Decimal(r["canonical_amount"]) for r in rows if Decimal(r["canonical_amount"]) > 0), Decimal("0.00")))
    inputs.control["closing_balance"] = Decimal(inputs.bank_meta["closing_balance"])
    inputs.ledger_canonical = []
    inputs.ledger_bank = []
    inputs.ledger_meta["gl_rows_in_period"] = "0"
    inputs.ledger_meta["closing_balance"] = inputs.ledger_meta["opening_balance"]
    return inputs


def _chq103_bank_row() -> dict[str, str]:
    base = case_rows("G01")[0][2]
    row = dict(base)
    row.update(
        {
            "row_no": "1",
            "txn_date": "2026-12-03",
            "description_raw": "SYNTHETIC CHQ103 PAYMENT",
            "reference_raw": "CHQ103",
            "reference_type": "CHEQUE",
            "reference_origin": "STRUCTURED",
            "debit": "7500.00",
            "debit_raw": "7,500.00",
            "credit": "0.00",
            "credit_raw": "",
            "canonical_amount": "-7500.00",
        }
    )
    return row


def test_K3_g37_provisional_becomes_approved_or_open_items(tmp_path: Path) -> None:
    """G37: month 2 clears the item -> status shows RECONCILED_APPROVED and a
    status_history row; without the clearing row the item is AGED -> OPEN_ITEMS."""
    out_root = tmp_path / "runs"
    _run1, cf = _month1_g37(tmp_path, out_root)
    declaration = _declaration(tmp_path, "RUN-K3-M1", "APPROVED")
    result = approval.approve(out_root, "RUN-K3-M1", "APPROVED", OWNER, declaration)
    assert result.ok and result.approval["recorded_status"] == "RECONCILED_PROVISIONAL"

    # Month 2 clears the item (G31).
    month2_inputs = _g31_inputs_with_bank(
        [_chq103_bank_row()],
        {"period_start": "2026-12-01", "period_end": "2026-12-31", "opening_balance": "125000.00", "closing_balance": "117500.00"},
    )
    build_full_unit_run(
        tmp_path,
        "G01",
        run_id="RUN-K3-M2",
        out_root=out_root,
        decisions=[],
        reconcile_inputs=month2_inputs,
        bank_rows=[_chq103_bank_row()],
        ledger_rows=[],
        carried_forward_source=cf,
    )
    review2 = json.loads((out_root / "RUN-K3-M2/09_owner_review/review_report.json").read_text(encoding="utf-8"))
    assert review2["cf_items"][0]["state"] == "CLEARED"

    status_result = approval.status(out_root, "RUN-K3-M1")
    assert status_result.effective == "RECONCILED_APPROVED"
    assert status_result.status_history_appended
    history = approval.read_status_history(out_root)
    assert len(history) == 1
    assert history[0]["effective_status"] == "RECONCILED_APPROVED"

    # Variant: a different month consumed the CF list without the clearing row.
    out2 = tmp_path / "runs2"
    run1b = build_full_unit_run(
        tmp_path / "b",
        "G04G",
        run_id="RUN-K4-M1",
        out_root=out2,
        decisions=_classify_finding_decision("G04G", "RUN-K4-M1", "OUTSTANDING_PAYMENT", "synthetic cheque stub"),
    )
    cf2 = run1b / "09_owner_review/carried_forward.csv"
    declaration_b = _declaration(tmp_path / "b", "RUN-K4-M1", "APPROVED")
    approved_b = approval.approve(out2, "RUN-K4-M1", "APPROVED", OWNER, declaration_b)
    assert approved_b.ok and approved_b.approval["recorded_status"] == "RECONCILED_PROVISIONAL"

    other_row = dict(_chq103_bank_row())
    other_row.update(
        {
            "row_no": "1",
            "txn_date": "2026-12-04",
            "description_raw": "SYNTHETIC OTHER PAYMENT",
            "reference_raw": "OTHR01",
            "debit": "1000.00",
            "debit_raw": "1,000.00",
            "credit": "0.00",
            "credit_raw": "",
            "canonical_amount": "-1000.00",
        }
    )
    month_b_inputs = _g31_inputs_with_bank(
        [other_row],
        {"period_start": "2026-12-01", "period_end": "2026-12-31", "opening_balance": "125000.00", "closing_balance": "124000.00"},
    )
    build_full_unit_run(
        tmp_path / "b",
        "G01",
        run_id="RUN-K4-M2",
        out_root=out2,
        decisions=[],
        reconcile_inputs=month_b_inputs,
        bank_rows=[other_row],
        ledger_rows=[],
        carried_forward_source=cf2,
    )
    review_b = json.loads((out2 / "RUN-K4-M2/09_owner_review/review_report.json").read_text(encoding="utf-8"))
    assert review_b["cf_items"][0]["state"] == "AGED"
    status_b = approval.status(out2, "RUN-K4-M1")
    assert status_b.effective == "OPEN_ITEMS"
    assert approval.read_status_history(out2)[0]["effective_status"] == "OPEN_ITEMS"


def test_K4_aged_month_cannot_reach_reconciled(tmp_path: Path) -> None:
    """G29: the misclassified timing item not cleared next month -> AGED and
    reopened; that month can never reach RECONCILED_APPROVED."""
    out_root = tmp_path / "runs"
    _run1, cf = _month1_g37(tmp_path, out_root)
    declaration = _declaration(tmp_path, "RUN-K3-M1", "APPROVED")
    result = approval.approve(out_root, "RUN-K3-M1", "APPROVED", OWNER, declaration)
    assert result.approval["recorded_status"] == "RECONCILED_PROVISIONAL"

    other_row = dict(_chq103_bank_row())
    other_row.update(
        {
            "txn_date": "2026-12-04",
            "description_raw": "SYNTHETIC OTHER PAYMENT",
            "reference_raw": "OTHR01",
            "debit": "1000.00",
            "debit_raw": "1,000.00",
            "credit": "0.00",
            "credit_raw": "",
            "canonical_amount": "-1000.00",
        }
    )
    month_inputs = _g31_inputs_with_bank(
        [other_row],
        {"period_start": "2026-12-01", "period_end": "2026-12-31", "opening_balance": "125000.00", "closing_balance": "124000.00"},
    )
    run_dir = build_full_unit_run(
        tmp_path,
        "G01",
        run_id="RUN-K4-M2",
        out_root=out_root,
        decisions=[],
        reconcile_inputs=month_inputs,
        bank_rows=[other_row],
        ledger_rows=[],
        carried_forward_source=cf,
    )
    manifest = _load_manifest(run_dir)
    assert manifest["headline"] == "OPEN_ITEMS"
    review = json.loads((run_dir / "09_owner_review/review_report.json").read_text(encoding="utf-8"))
    assert review["cf_items"][0]["state"] == "AGED"
    aged_entry = next(e for e in review["findings"] if e["state"] == "AGED")
    assert aged_entry["category"] == "OUTSTANDING_PAYMENT"
    status_result = approval.status(out_root, "RUN-K3-M1")
    assert status_result.effective == "OPEN_ITEMS"
    # The AGED month itself: APPROVED is refused outright.
    declaration2 = _declaration(tmp_path, "RUN-K4-M2", "APPROVED")
    refused = approval.approve(out_root, "RUN-K4-M2", "APPROVED", OWNER, declaration2)
    assert not refused.ok


# K5 -------------------------------------------------------------------------


def test_K5_g30_classified_needs_open_items_approval(tmp_path: Path) -> None:
    """G30: BANK_ITEM_NOT_IN_LEDGER classified without a journal -> approve
    APPROVED refused; APPROVED_WITH_OPEN_ITEMS accepted, recorded as such and
    never becoming RECONCILED_APPROVED."""
    decisions = [
        xdecision(
            "RUN-K5",
            "FINDING",
            "PLACEHOLDER",
            "CLASSIFY",
            category="BANK_ITEM_NOT_IN_LEDGER",
            evidence="bank charge advice, synthetic",
        )
    ]
    bank, ledger = case_rows("G02G")
    match = run_matching(bank_rows=bank, ledger_rows=ledger, run_id="RUN-K5")
    files = match.output_files
    findings = build_findings(
        bank_rows=bank,
        ledger_rows=ledger,
        matches_rows=files["matches.csv"][1],
        candidates_rows=files["candidates.csv"][1],
        hints_rows=files["hints.csv"][1],
        duplicates_rows=files["duplicates.csv"][1],
        run_id="RUN-K5",
    )
    finding_row = next(f.to_row("RUN-K5") for f in findings.findings if f.kind == "UNMATCHED_ROW")
    decisions[0]["item_id"] = finding_row["finding_id"]
    out_root = tmp_path / "runs"
    build_full_unit_run(tmp_path, "G02G", run_id="RUN-K5", out_root=out_root, decisions=decisions)
    review = json.loads((out_root / "RUN-K5/09_owner_review/review_report.json").read_text(encoding="utf-8"))
    assert review["findings"][0]["state"] == "CLASSIFIED"

    refused = approval.approve(out_root, "RUN-K5", "APPROVED", OWNER, _declaration(tmp_path, "RUN-K5", "APPROVED"))
    assert not refused.ok
    assert "RESOLVED" in (refused.refusal or "")
    assert not (out_root / "approvals/approvals.csv").exists()

    accepted = approval.approve(
        out_root, "RUN-K5", "APPROVED_WITH_OPEN_ITEMS", OWNER, _declaration(tmp_path, "RUN-K5", "APPROVED_WITH_OPEN_ITEMS")
    )
    assert accepted.ok, accepted.refusal
    assert accepted.approval["recorded_status"] == "APPROVED_WITH_OPEN_ITEMS"
    status_result = approval.status(out_root, "RUN-K5")
    assert status_result.effective == "APPROVED_WITH_OPEN_ITEMS"


# K6 -------------------------------------------------------------------------


def test_K6_ht04_ht10_ht14_invalidate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """HT-04 output byte change, HT-10 engine version or engine file change,
    HT-14 decisions file changed after use: each -> APPROVAL INVALIDATED."""
    decisions = _classify_finding_decision(
        "G03G", "RUN-K6", "DEPOSIT_IN_TRANSIT", "customer remittance advice, synthetic"
    )
    run_dir = _build(tmp_path, "G03G", "RUN-K6", decisions)
    out_root = tmp_path / "runs"
    result = approval.approve(out_root, "RUN-K6", "APPROVED", OWNER, _declaration(tmp_path, "RUN-K6", "APPROVED"))
    assert result.ok
    approval_id = result.approval["approval_id"]

    def one() -> approval.VerificationResult:
        found = approval.verify_approvals(out_root, approval_id)
        assert len(found) == 1
        return found[0]

    # HT-04: an output byte change.
    target = run_dir / "05_match/matches.csv"
    original = target.read_bytes()
    try:
        with target.open("ab") as handle:
            handle.write(b" ")
        assert one().status == "APPROVAL_INVALIDATED"
    finally:
        target.write_bytes(original)
    assert one().status == "VALID"

    # HT-14: the decisions intake copy changed after use.
    dec_copy = run_dir / "01_intake/inputs/decisions.csv"
    original = dec_copy.read_bytes()
    try:
        with dec_copy.open("ab") as handle:
            handle.write(b"# tampered\n")
        check = one()
        assert check.status == "APPROVAL_INVALIDATED"
        assert "decisions.csv" in (check.first_mismatch or "")
    finally:
        dec_copy.write_bytes(original)
    assert one().status == "VALID"

    # HT-10: an engine file change, simulated by patching the hash table.
    # The real hmb_engine/util.py is never written (Task R, OD-116).
    real_hashes = approval.engine_file_hashes()
    tampered_hashes = dict(real_hashes)
    tampered_hashes["util.py"] = "f" * 64
    monkeypatch.setattr(approval, "engine_file_hashes", lambda: tampered_hashes)
    check = one()
    assert check.status == "APPROVAL_INVALIDATED"
    assert "engine files changed" in (check.first_mismatch or "")
    monkeypatch.undo()
    assert one().status == "VALID"

    # HT-10: engine version change.
    import hmb_engine

    original_version = hmb_engine.ENGINE_VERSION
    try:
        hmb_engine.ENGINE_VERSION = "0.0.0-tampered"
        check = one()
        assert check.status == "APPROVAL_INVALIDATED"
        assert "engine version" in (check.first_mismatch or "")
    finally:
        hmb_engine.ENGINE_VERSION = original_version
    assert one().status == "VALID"


# K7 -------------------------------------------------------------------------


def test_K7_approver_and_mode_checks(tmp_path: Path) -> None:
    """Wrong name, AI-like name, missing or altered declaration line, a run
    without stage 09 DECISIONS and 08 not PASS: each refuses, nothing written."""
    decisions = _classify_finding_decision(
        "G03G", "RUN-K7", "DEPOSIT_IN_TRANSIT", "customer remittance advice, synthetic"
    )
    _build(tmp_path, "G03G", "RUN-K7", decisions)
    out_root = tmp_path / "runs"

    def approvals_file_count() -> int:
        path = out_root / "approvals/approvals.csv"
        return len(approval.read_approvals(out_root)) if path.is_file() else 0

    # Wrong name.
    refused = approval.approve(out_root, "RUN-K7", "APPROVED", "NOT_THE_OWNER", _declaration(tmp_path, "RUN-K7", "APPROVED"))
    assert not refused.ok and refused.refusal == "APPROVER_NOT_OWNER"
    # AI-like name.
    refused = approval.approve(out_root, "RUN-K7", "APPROVED", "Kimi AI", _declaration(tmp_path, "RUN-K7", "APPROVED", approver="Kimi AI"))
    assert not refused.ok and refused.refusal == "APPROVER_NOT_OWNER"
    # Missing declaration file.
    refused = approval.approve(out_root, "RUN-K7", "APPROVED", OWNER, tmp_path / "no_such_file.txt")
    assert not refused.ok
    # Altered declaration line.
    bad_line = "I, SYNTHETIC_OWNER, approve this run.\n"
    refused = approval.approve(out_root, "RUN-K7", "APPROVED", OWNER, _declaration(tmp_path, "RUN-K7", "APPROVED", line=bad_line))
    assert not refused.ok and refused.refusal == "DECLARATION_INVALID"
    # Two declaration lines.
    two_lines = (
        "I, SYNTHETIC_OWNER, am the owner and I approve run RUN-K7 as APPROVED.\n"
        "extra line\n"
    )
    refused = approval.approve(out_root, "RUN-K7", "APPROVED", OWNER, _declaration(tmp_path, "RUN-K7", "APPROVED", line=two_lines))
    assert not refused.ok and refused.refusal == "DECLARATION_INVALID"
    assert approvals_file_count() == 0

    # Run without stage 09 DECISIONS mode (template only): refused.
    build_full_unit_run(tmp_path, "G03G", run_id="RUN-K7-TPL", out_root=out_root, decisions=None)
    refused = approval.approve(out_root, "RUN-K7-TPL", "APPROVED", OWNER, _declaration(tmp_path, "RUN-K7-TPL", "APPROVED"))
    assert not refused.ok and "DECISIONS" in (refused.refusal or "")

    # Stage 08 not PASS: refuse before looking at anything else.
    run_no08 = build_full_unit_run(
        tmp_path, "G03G", run_id="RUN-K7-NO8", out_root=out_root, decisions=decisions
    )
    manifest = _load_manifest(run_no08)
    manifest["stages"]["08_independent_validation"]["status"] = "FAIL"
    write_json(run_no08 / "run_manifest.json", manifest)
    refused = approval.approve(out_root, "RUN-K7-NO8", "APPROVED", OWNER, _declaration(tmp_path, "RUN-K7-NO8", "APPROVED"))
    assert not refused.ok and "08" in (refused.refusal or "")
    assert approvals_file_count() == 0


# K8 -------------------------------------------------------------------------


def test_K8_reconciled_approved_directly(tmp_path: Path) -> None:
    """A month with no timing items and every finding RESOLVED (here: no
    findings at all) -> RECONCILED_APPROVED directly."""
    out_root = tmp_path / "runs"
    run_dir = _build(tmp_path, "G01", "RUN-K8", [])
    manifest = _load_manifest(run_dir)
    assert manifest["headline"] == "READY_FOR_APPROVAL"
    result = approval.approve(out_root, "RUN-K8", "APPROVED", OWNER, _declaration(tmp_path, "RUN-K8", "APPROVED"))
    assert result.ok, result.refusal
    assert result.approval["recorded_status"] == "RECONCILED_APPROVED"
    status_result = approval.status(out_root, "RUN-K8")
    assert status_result.effective == "RECONCILED_APPROVED"
    assert not status_result.status_history_appended


# K9 -------------------------------------------------------------------------


def test_K9_run_folders_immutable(tmp_path: Path) -> None:
    """Approve, verify and status write nothing inside run folders, except the
    ICM layer: OD-114 sanctions <run_dir>/icm/ refreshes at approve time, so
    the tree comparison excludes that subtree."""
    decisions = _classify_finding_decision(
        "G03G", "RUN-K9", "DEPOSIT_IN_TRANSIT", "customer remittance advice, synthetic"
    )
    run_dir = _build(tmp_path, "G03G", "RUN-K9", decisions)
    out_root = tmp_path / "runs"
    before = _hash_tree(run_dir, skip=("icm",))
    result = approval.approve(out_root, "RUN-K9", "APPROVED", OWNER, _declaration(tmp_path, "RUN-K9", "APPROVED"))
    assert result.ok
    approval.verify_approvals(out_root)
    approval.status(out_root, "RUN-K9")
    assert _hash_tree(run_dir, skip=("icm",)) == before


# K10 ------------------------------------------------------------------------


def test_K10_condition_dispositions(tmp_path: Path) -> None:
    """A valid dispositions file is accepted and missing conditions are listed;
    a bad disposition value refuses; an absent file is reported as not
    supplied."""
    decisions = _classify_finding_decision(
        "G03G", "RUN-K10", "DEPOSIT_IN_TRANSIT", "customer remittance advice, synthetic"
    )
    run_dir = _build(tmp_path, "G03G", "RUN-K10", decisions)
    out_root = tmp_path / "runs"

    # Absent: approval proceeds; the final report says not supplied.
    result = approval.approve(out_root, "RUN-K10", "APPROVED", OWNER, _declaration(tmp_path, "RUN-K10", "APPROVED"))
    assert result.ok, result.refusal
    assert "condition_dispositions.csv: not supplied" in (result.final_report or "")
    assert result.approval is not None

    # Valid file: accepted; missing conditions listed in the report. Since the
    # double-approval guard (Task Q, OD-114) forbids a second approval of the
    # same run, the disposition-accepted approval targets a fresh run.
    dispositions = out_root / "approvals/condition_dispositions.csv"
    rows = [
        {"condition_id": "P01-COND-001", "disposition": "DEFERRED", "evidence": "synthetic", "decided_by": OWNER, "decided_on": "2026-12-27"},
        {"condition_id": "P01-COND-002", "disposition": "RESOLVED", "evidence": "synthetic", "decided_by": OWNER, "decided_on": "2026-12-27"},
    ]
    write_csv(dispositions, list(approval.DISPOSITION_COLUMNS), rows)
    loaded = approval.load_dispositions(out_root)
    assert loaded.error is None
    assert len(loaded.dispositions) == 2
    assert len(loaded.missing) == 30

    _build(tmp_path, "G03G", "RUN-K10-B", decisions)
    result = approval.approve(out_root, "RUN-K10-B", "APPROVED_WITH_OPEN_ITEMS", OWNER, _declaration(tmp_path, "RUN-K10-B", "APPROVED_WITH_OPEN_ITEMS"))
    assert result.ok, result.refusal
    report = result.final_report or ""
    assert "disposed: 2 of 32 P01 conditions" in report
    assert "no disposition: P01-COND-003" in report

    # Bad disposition value: refused, nothing appended. Uses a run with no
    # approval yet — the double-approval guard answers first for RUN-K10-B.
    _build(tmp_path, "G03G", "RUN-K10-C", decisions)
    bad_rows = [dict(rows[0], disposition="MAYBE_LATER")]
    write_csv(dispositions, list(approval.DISPOSITION_COLUMNS), bad_rows)
    loaded = approval.load_dispositions(out_root)
    assert loaded.error is not None
    refused = approval.approve(out_root, "RUN-K10-C", "REJECTED", OWNER, _declaration(tmp_path, "RUN-K10-C", "REJECTED"))
    assert not refused.ok and "DISPOSITIONS_INVALID" in (refused.refusal or "")
    # For a run with a VALID earlier approval the guard answers first.
    guarded = approval.approve(out_root, "RUN-K10-B", "REJECTED", OWNER, _declaration(tmp_path, "RUN-K10-B", "REJECTED"))
    assert not guarded.ok and "ALREADY_APPROVED" in (guarded.refusal or "")


# K11 ------------------------------------------------------------------------


def test_K11_console_masking_and_report_contents(tmp_path: Path, capsys: Any) -> None:
    """Console prints counts, statuses and hashes only (no rows); K13 masking
    holds for the new tracked files; the final report lists open items by id,
    date, amount and category only (no descriptions)."""
    from hmb_engine.__main__ import main as cli_main

    decisions = _classify_finding_decision(
        "G02G", "RUN-K11", "BANK_ITEM_NOT_IN_LEDGER", "bank charge advice, synthetic"
    )
    _build(tmp_path, "G02G", "RUN-K11", decisions)
    out_root = tmp_path / "runs"

    exit_code = cli_main(
        [
            "approve",
            "--run",
            "RUN-K11",
            "--decision",
            "APPROVED_WITH_OPEN_ITEMS",
            "--approver",
            OWNER,
            "--declaration-file",
            str(_declaration(tmp_path, "RUN-K11", "APPROVED_WITH_OPEN_ITEMS")),
            "--out",
            str(out_root),
        ]
    )
    assert exit_code == 0
    exit_code = cli_main(["status", "--run", "RUN-K11", "--out", str(out_root)])
    assert exit_code == 0
    exit_code = cli_main(["verify", "--out", str(out_root)])
    assert exit_code == 0
    captured = capsys.readouterr()
    out = captured.out
    assert "headline:" in out
    assert "best_decision:" in out
    assert "open_items: 1 |" in out
    assert "status: VALID" in out
    assert "BANK CHARGES" not in out  # no statement rows or descriptions
    assert_no_long_digits(out)

    approvals_text = (out_root / "approvals/approvals.csv").read_text(encoding="utf-8")
    assert_no_long_digits(approvals_text)
    # status_history.csv is written on the first effective-status change only.
    history_path = out_root / "approvals/status_history.csv"
    if history_path.is_file():
        assert_no_long_digits(history_path.read_text(encoding="utf-8"))
    approvals = approval.read_approvals(out_root)
    report_text = (out_root / "approvals" / approvals[0]["approval_id"] / "final_report.md").read_text(encoding="utf-8")
    assert_no_long_digits(report_text)
    assert "BANK CHARGES" not in report_text  # no descriptions in the final report
    assert "open_items_count: 1" in report_text
    assert "BANK_ITEM_NOT_IN_LEDGER" in report_text
    # The open item is listed by id, date, amount and category only.
    open_line = next(line for line in report_text.splitlines() if " | " in line and "UNMATCHED_ROW" in line)
    fields = [field.strip() for field in open_line.split("|")]
    assert len(fields) == 4
    assert fields[1] == "2026-11-30"
    assert fields[2] == "-150.00"
    assert fields[3] == "BANK_ITEM_NOT_IN_LEDGER"


def test_engine_version_matches_package() -> None:
    """The recorded engine version is the built engine's version."""
    assert hmb_engine.ENGINE_VERSION == "0.7.0"


def test_K12_approval_ids_never_contain_long_digit_runs() -> None:
    """K13: the approval id is a tracked, console-printed hex token; its tail
    must never contain an 8+ digit run, for any timestamp."""
    from tests.test_extract_and_layout import assert_no_long_digits

    for second in range(300):
        timestamp = f"2026-12-27T09:{second // 60:02d}:{second % 60:02d}+05:00"
        for decision in approval.DECISIONS:
            approval_id = approval.approval_id_for("RUN-X", decision, "SYNTHETIC_OWNER", timestamp)
            assert approval_id.startswith("APR-")
            assert_no_long_digits(approval_id)
