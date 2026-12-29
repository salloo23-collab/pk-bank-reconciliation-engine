"""Synthetic fixtures for stage 07 golden tests (register base scenario B).

Unit-level ReconInputs are built straight from tests.fixtures_match case rows:
canonical rows feed path A, a derived raw-beside-parsed bank statement and the
ledger_bank columns feed control 2 and the independent path B, and the control
sheet values are computed from the bank rows exactly as an owner-signed sheet
would state them.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from hmb_engine.convert import LEDGER_BANK_COLUMNS
from hmb_engine.extract import BANK_STATEMENT_COLUMNS
from hmb_engine.findings import build_findings
from hmb_engine.match import run_matching
from hmb_engine.reconcile import CfItem, ReconInputs
from hmb_engine.util import format_decimal
from tests.fixtures_match import case_rows

PERIOD_START = "2026-11-01"
PERIOD_END = "2026-11-30"

ZERO = Decimal("0.00")

# The register cases whose stage-07 part H3 asserts (Task H section 6).
H3_CASES = (
    "G05", "G06", "G07", "G08", "G09", "G10", "G11", "G12", "G13",
    "G21", "G22", "G27", "G33", "G34", "G35", "G39",
)

# Register-stated closings per golden case: (bank_closing, ledger_closing).
CASE_CLOSINGS: dict[str, tuple[str, str]] = {
    "G01": ("125000.00", "125000.00"),
    "G02G": ("124850.00", "125000.00"),
    "G03G": ("125000.00", "135000.00"),
    "G04G": ("125000.00", "117500.00"),
    "G05": ("125000.00", "125000.00"),
    "G06": ("125000.00", "125000.00"),
    "G07": ("125000.00", "125000.00"),
    "G08": ("125000.00", "125000.00"),
    "G09": ("125000.00", "124999.99"),
    "G10": ("125000.00", "135000.00"),
    "G11": ("122000.00", "119000.00"),
    "G12": ("122000.00", "122000.00"),
    "G13": ("121000.00", "123000.00"),
    "G21": ("125000.00", "125000.00"),
    "G22": ("125000.00", "125000.00"),
    "G27": ("121000.00", "123000.00"),
    "G33": ("125000.00", "125000.00"),
    "G34": ("125000.00", "125000.00"),
    "G35": ("121000.00", "123000.00"),
    "G39": ("120965.00", "120965.00"),
}


def case_result(case: str, run_id: str = "RUNH") -> tuple[Any, Any, list[dict[str, str]], list[dict[str, str]]]:
    """(match result, findings result, bank rows, ledger rows) for a golden case."""
    bank, ledger = case_rows(case)
    match = run_matching(bank_rows=bank, ledger_rows=ledger, run_id=run_id)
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
    return match, findings, bank, ledger


def unit_inputs(
    case: str,
    *,
    bank_closing: str | None = None,
    ledger_closing: str | None = None,
    bank_opening: str = "100000.00",
    ledger_opening: str = "100000.00",
    cf_items: list[CfItem] | None = None,
    control_overrides: dict[str, Any] | None = None,
) -> ReconInputs:
    match, findings, bank, ledger = case_result(case)
    if bank_closing is None or ledger_closing is None:
        default_bank, default_ledger = CASE_CLOSINGS[case]
        bank_closing = bank_closing or default_bank
        ledger_closing = ledger_closing or default_ledger

    statement_rows: list[dict[str, str]] = []
    running = Decimal(bank_opening)
    for raw in bank:
        amount = Decimal(raw["canonical_amount"])
        debit = -amount if amount < 0 else ZERO
        credit = amount if amount > 0 else ZERO
        running += amount
        row = {col: "" for col in BANK_STATEMENT_COLUMNS}
        row.update(
            {
                "row_no": raw["row_no"],
                "txn_date": raw["txn_date"],
                "debit": format_decimal(debit),
                "credit": format_decimal(credit),
                "stated_balance": format_decimal(running),
                "computed_balance": format_decimal(running),
            }
        )
        statement_rows.append(row)
    ledger_bank_rows = [{col: raw.get(col, "") for col in LEDGER_BANK_COLUMNS} for raw in ledger]

    bank_amounts = [Decimal(raw["canonical_amount"]) for raw in bank]
    bank_meta = {
        "profile_id": "BP-1",
        "account_label": "BP-1-PKR",
        "currency": "PKR",
        "period_start": PERIOD_START,
        "period_end": PERIOD_END,
        "opening_balance": bank_opening,
        "closing_balance": bank_closing,
        "statement_total_in": "",
        "statement_total_out": "",
        "source_file_sha256": "synthetic",
    }
    ledger_meta = {
        "workbook_file": "synthetic_base_b.xlsx",
        "workbook_sha256": "synthetic",
        "account_code": "1004",
        "period_start": PERIOD_START,
        "period_end": PERIOD_END,
        "opening_balance": ledger_opening,
        "closing_balance": ledger_closing,
        "gl_rows_in_period": str(len(ledger)),
    }
    total_in = sum((amount for amount in bank_amounts if amount > 0), Decimal("0.00"))
    total_out = sum((-amount for amount in bank_amounts if amount < 0), Decimal("0.00"))
    control: dict[str, Any] = {
        "period_start": PERIOD_START,
        "period_end": PERIOD_END,
        "opening_balance": Decimal(bank_opening),
        "closing_balance": Decimal(bank_closing),
        "row_count": len(bank),
        "debit_row_count": sum(1 for amount in bank_amounts if amount < 0),
        "credit_row_count": sum(1 for amount in bank_amounts if amount > 0),
        "total_debits": total_out,
        "total_credits": total_in,
        "source_sha256": "synthetic",
        "signed_by": "SYNTHETIC_OWNER",
        "signed_on": "2026-12-26",
    }
    if control_overrides:
        control.update(control_overrides)

    return ReconInputs(
        bank_meta=bank_meta,
        ledger_meta=ledger_meta,
        control=control,
        bank_canonical=bank,
        ledger_canonical=ledger,
        bank_statement=statement_rows,
        ledger_bank=ledger_bank_rows,
        matches=match.output_files["matches.csv"][1],
        findings=[finding.to_row("RUNH") for finding in findings.findings],
        cf_items=cf_items or [],
    )


def g31_inputs() -> tuple[ReconInputs, CfItem]:
    """Month 2 of G31 (December): bank shows CHQ103 -7,500.00; ledger empty;
    opening bank 125,000.00, ledger 117,500.00; CF item CHQ103 -7,500.00."""
    bank = [
        {
            "row_no": "1",
            "source_page": "1",
            "source_line": "2",
            "txn_date_raw": "03-Dec-2026",
            "txn_date": "2026-12-03",
            "description_raw": "SYNTHETIC CHQ103 PAYMENT",
            "description_masked": "SYNTHETIC CHQ103 PAYMENT",
            "reference_raw": "CHQ103",
            "reference_type": "CHEQUE",
            "ref_compare_key": "",
            "reference_origin": "STRUCTURED",
            "reference_rule_id": "SYN-BASE-B-STRUCTURED",
            "reference_source_field": "reference",
            "reference_start": "",
            "reference_end": "",
            "reference_context": "",
            "reference_relation": "",
            "debit_raw": "7,500.00",
            "debit": "7500.00",
            "credit_raw": "",
            "credit": "0.00",
            "balance_raw": "117,500.00",
            "balance": "117500.00",
            "computed_balance": "117500.00",
            "canonical_amount": "-7500.00",
            "orig_currency_raw": "",
            "orig_amount_raw": "",
            "fx_flag": "0",
            "row_status": "OK",
        }
    ]
    statement = [
        {
            "row_no": "1",
            "txn_date": "2026-12-03",
            "debit": "7500.00",
            "credit": "0.00",
            "stated_balance": "117500.00",
            "computed_balance": "117500.00",
        }
    ]
    import datetime

    cf_item = CfItem(
        item_id="CF-1",
        side="LEDGER",
        txn_date=datetime.date(2026, 11, 29),
        amount=Decimal("-7500.00"),
        reference_raw="CHQ103",
        reference_type="CHEQUE",
        category="OUTSTANDING_PAYMENT",
        source_run_id="RUN-NOV",
        evidence="synthetic",
    )
    inputs = ReconInputs(
        bank_meta={
            "profile_id": "BP-1",
            "account_label": "BP-1-PKR",
            "currency": "PKR",
            "period_start": "2026-12-01",
            "period_end": "2026-12-31",
            "opening_balance": "125000.00",
            "closing_balance": "117500.00",
            "statement_total_in": "",
            "statement_total_out": "",
            "source_file_sha256": "synthetic",
        },
        ledger_meta={
            "workbook_file": "synthetic_g31.xlsx",
            "workbook_sha256": "synthetic",
            "account_code": "1004",
            "period_start": "2026-12-01",
            "period_end": "2026-12-31",
            "opening_balance": "117500.00",
            "closing_balance": "117500.00",
            "gl_rows_in_period": "0",
        },
        control={
            "period_start": "2026-12-01",
            "period_end": "2026-12-31",
            "opening_balance": Decimal("125000.00"),
            "closing_balance": Decimal("117500.00"),
            "row_count": 1,
            "debit_row_count": 1,
            "credit_row_count": 0,
            "total_debits": Decimal("7500.00"),
            "total_credits": Decimal("0.00"),
            "source_sha256": "synthetic",
            "signed_by": "SYNTHETIC_OWNER",
            "signed_on": "2026-12-26",
        },
        bank_canonical=bank,
        ledger_canonical=[],
        bank_statement=statement,
        ledger_bank=[],
        matches=[],
        findings=[
            {
                "finding_id": "UNMATCHED_ROW-0000-0000-0000-0001",
                "run_id": "RUNH",
                "severity": "UNMATCHED",
                "kind": "UNMATCHED_ROW",
                "code": "",
                "labels": "",
                "status": "OPEN",
                "suggested_category": "BANK_ITEM_NOT_IN_LEDGER",
                "category_label": "SUGGESTED",
                "side": "bank",
                "direction": "OUT",
                "txn_date": "2026-12-03",
                "txn_dates": "2026-12-03",
                "amount": "-7500.00",
                "currency": "PKR",
                "bank_row_nos": "1",
                "bank_locators": "1:2",
                "bank_amounts": "-7500.00",
                "ledger_row_nos": "",
                "ledger_locators": "",
                "ledger_amounts": "",
                "candidate_ids": "",
                "hint_ids": "",
                "duplicate_ids": "",
                "signed_difference": "",
                "absolute_difference": "",
                "info_detail": "",
            }
        ],
        cf_items=[cf_item],
    )
    return inputs, cf_item
