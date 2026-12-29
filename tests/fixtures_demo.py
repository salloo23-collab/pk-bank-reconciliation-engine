"""Task S (OD-118): a demo dataset that shows the full reconciliation lifecycle.

The Task L profile fixtures exist to test the ledger reader's structure, so
their GL rows copy statement debits into the GL debit column (inverted, see
TASK_S_KIMI.md Part 1) and nothing matches. This module builds the opposite:
for each profile BP-2..BP-5 a 60-row synthetic statement and a ledger workbook
in the real schema that mirrors every statement row with the engine's own
sign convention (statement credit = GL debit = money in; statement debit =
GL credit = money out), plus four planted differences:

1. CHARGE:  a bank charge on the statement, renamed narration, missing from
   the ledger -> finding category BANK_ITEM_NOT_IN_LEDGER;
2. TYPO:    a payment whose ledger amount has two digits swapped
   (1977.25 -> 1797.25) -> finding category LEDGER_ERROR;
3. OP:      a payment issued in the ledger on the last day of the month that
   the bank has not cleared -> finding category OUTSTANDING_PAYMENT;
4. DIT:     a deposit in the ledger on the last day of the month that the
   bank has not credited -> finding category DEPOSIT_IN_TRANSIT.

decisions.csv is written here in the engine's real stage-09 format with a
"@RUN_ID@" placeholder in the run_id column; tests fill it at run time with
`materialize_decisions` (candidate ids and finding ids can only be known
after run 1 has written its candidates.csv and findings.csv). Everything is
synthetic; no 8+ digit runs appear in any literal (K13).
"""
from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from openpyxl import Workbook

from hmb_engine.ledger import GL_HEADERS, TI_HEADERS_RAW, TB_HEADERS
from hmb_engine.profiles import get_profile
from hmb_engine.review import DECISION_COLUMNS
from hmb_engine.util import write_csv
from tests.fixtures_gen import (
    OPENING,
    SyntheticRow,
    build_october_rows,
    write_control_sheet,
    write_currency_declaration,
)
from tests.fixtures_profiles import (
    render_bp2_pdf,
    render_bp3_pdf,
    render_bp4_pdf,
    render_bp5_pdf,
)

OWNER = "SYNTHETIC_OWNER"
DECIDED_ON = "2026-12-29"
RUN_ID_PLACEHOLDER = "@RUN_ID@"

CHARGE_INDEX = 11
TYPO_INDEX = 21
TYPO_LEDGER_AMOUNT = Decimal("1797.25")  # statement side is 1977.25: digits 9 and 7 swapped
OUTSTANDING_PAYMENT_AMOUNT = Decimal("25000.00")
DEPOSIT_IN_TRANSIT_AMOUNT = Decimal("40000.00")
PERIOD_END = "2026-10-31"

OPENING_JOURNAL = "SYN-DEMO-OPEN"
OP_JOURNAL = "SYN-DEMO-GL-OP"
DIT_JOURNAL = "SYN-DEMO-GL-DIT"

RENDERERS = {
    "BP-2": render_bp2_pdf,
    "BP-3": render_bp3_pdf,
    "BP-4": render_bp4_pdf,
    "BP-5": render_bp5_pdf,
}


@dataclass(frozen=True)
class PlantedItem:
    key: str
    category: str
    side: str  # "bank", "ledger", or "both"
    bank_row_no: int  # canonical row numbers, 1-based
    ledger_row_no: int
    amount: Decimal
    journal_id: str = ""


@dataclass
class DemoBundle:
    root: Path
    profile_id: str
    pdf: Path
    control: Path
    declaration: Path
    ledger: Path
    decisions: Path
    rows: list[SyntheticRow]
    opening: Decimal
    closing: Decimal
    expected: list[PlantedItem]


def _ledger_row_no(statement_index: int) -> int:
    """Canonical ledger row number for a mirrored statement row (A is omitted,
    so rows after it shift down by one)."""
    return statement_index if statement_index > CHARGE_INDEX else statement_index + 1


def _add_ti(ti: Workbook, *, iso_date: str, description: str, amount: float, direction: str, code: int) -> int:
    ti.append(
        [
            datetime.fromisoformat(iso_date),
            description,
            amount,
            direction,
            "SYNTHETIC DEMO OPERATING ACCOUNT",
            "Farm",
            "Farm",
            "SYNTHETIC DEMO PARTY",
            "SYNTHETIC DEMO EVIDENCE",
            "Posted",
            None,
            code,
        ]
    )
    return ti.max_row


def _append_gl_row(
    gl,
    *,
    iso_date: str,
    journal: str,
    description: str,
    code: int,
    amount: Decimal,
    is_deposit: bool,
    source_row: int | None,
) -> None:
    gl.append(
        [
            datetime.fromisoformat(iso_date),
            journal,
            description,
            code,
            "SYNTHETIC DEMO BANK",
            "Farm",
            float(amount) if is_deposit else None,
            None if is_deposit else float(amount),
            "Transaction Input" if source_row is not None else None,
            source_row,
            None,
            None,
            None,
        ]
    )


def _build_demo_ledger(path: Path, rows: list[SyntheticRow], gl_code: str) -> None:
    """Mirror every statement row (except the bank charge) into the real
    workbook schema with the engine's sign convention, plus the two last-day
    timing items, an out-of-period opening row and a balancing trial balance.
    """
    code = int(gl_code)
    wb = Workbook()
    gl = wb.active
    gl.title = "General Ledger"
    ti = wb.create_sheet("Transaction Input")
    tb = wb.create_sheet("Trial Balance")
    gl.append(GL_HEADERS)
    ti.append(TI_HEADERS_RAW)
    tb.append(TB_HEADERS)

    gl.append(
        [
            datetime(2026, 9, 30),
            OPENING_JOURNAL,
            "SYNTHETIC DEMO OPENING BALANCE",
            code,
            "SYNTHETIC DEMO BANK",
            "Farm",
            float(OPENING),
            None,
            None,
            None,
            None,
            None,
            None,
        ]
    )

    movement = Decimal("0.00")

    def mirror(iso_date: str, journal: str, amount: Decimal, is_deposit: bool, label: str) -> None:
        nonlocal movement
        ti_row = _add_ti(
            ti,
            iso_date=iso_date,
            description=f"SYNTHETIC DEMO TI {label}",
            amount=float(amount),
            direction="Money In" if is_deposit else "Money Out",
            code=code,
        )
        _append_gl_row(
            gl,
            iso_date=iso_date,
            journal=journal,
            description=f"SYNTHETIC DEMO GL {label}",
            code=code,
            amount=amount,
            is_deposit=is_deposit,
            source_row=ti_row,
        )
        movement += amount if is_deposit else -amount

    for idx, row in enumerate(rows):
        if idx == CHARGE_INDEX:
            continue
        amount = TYPO_LEDGER_AMOUNT if idx == TYPO_INDEX else (row.debit if row.debit > 0 else row.credit)
        mirror(row.posting_date, f"SYN-DEMO-GL-{idx:04d}", amount, row.credit > 0, f"{idx:04d}")

    mirror(PERIOD_END, OP_JOURNAL, OUTSTANDING_PAYMENT_AMOUNT, False, "OUTSTANDING PAYMENT ISSUED")
    mirror(PERIOD_END, DIT_JOURNAL, DEPOSIT_IN_TRANSIT_AMOUNT, True, "DEPOSIT IN TRANSIT RECEIVED")

    net = OPENING + movement
    debit_bal = float(net) if net >= 0 else 0.0
    credit_bal = float(-net) if net < 0 else 0.0
    tb.append([code, "SYNTHETIC DEMO BANK", debit_bal, credit_bal])

    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)


def _decisions_template_rows(bundle: DemoBundle) -> list[dict[str, str]]:
    """The full decisions file with placeholder ids; every mirrored pair is
    ACCEPTed and the four planted items are classified."""
    rows: list[dict[str, str]] = []
    for idx, row in enumerate(bundle.rows):
        if idx in (CHARGE_INDEX, TYPO_INDEX):
            continue
        rows.append(
            {
                "run_id": RUN_ID_PLACEHOLDER,
                "item_type": "CANDIDATE",
                "item_id": f"@CANDIDATE@B{idx + 1}L{_ledger_row_no(idx)}@",
                "decision": "ACCEPT",
                "category": "",
                "evidence_ref": "synthetic demo mirror pair",
                "journal_id": "",
                "bank_correction_ref": "",
                "decided_by": OWNER,
                "decided_on": DECIDED_ON,
            }
        )
    rows.extend(
        [
            {
                "run_id": RUN_ID_PLACEHOLDER,
                "item_type": "FINDING",
                "item_id": "@FINDING:CHARGE@",
                "decision": "CLASSIFY",
                "category": "BANK_ITEM_NOT_IN_LEDGER",
                "evidence_ref": "synthetic bank charge advice",
                "journal_id": "SYN-DEMO-GL-0000",
                "bank_correction_ref": "",
                "decided_by": OWNER,
                "decided_on": DECIDED_ON,
            },
            {
                "run_id": RUN_ID_PLACEHOLDER,
                "item_type": "FINDING",
                "item_id": "@FINDING:TYPO@",
                "decision": "CLASSIFY",
                "category": "LEDGER_ERROR",
                "evidence_ref": "synthetic payment voucher with the correct amount",
                "journal_id": "SYN-DEMO-GL-0021",
                "bank_correction_ref": "",
                "decided_by": OWNER,
                "decided_on": DECIDED_ON,
            },
            {
                "run_id": RUN_ID_PLACEHOLDER,
                "item_type": "FINDING",
                "item_id": "@FINDING:OP@",
                "decision": "CLASSIFY",
                "category": "OUTSTANDING_PAYMENT",
                "evidence_ref": "synthetic cheque stub, issued on the last day of the month",
                "journal_id": "",
                "bank_correction_ref": "",
                "decided_by": OWNER,
                "decided_on": DECIDED_ON,
            },
            {
                "run_id": RUN_ID_PLACEHOLDER,
                "item_type": "FINDING",
                "item_id": "@FINDING:DIT@",
                "decision": "CLASSIFY",
                "category": "DEPOSIT_IN_TRANSIT",
                "evidence_ref": "synthetic customer remittance advice",
                "journal_id": "",
                "bank_correction_ref": "",
                "decided_by": OWNER,
                "decided_on": DECIDED_ON,
            },
        ]
    )
    return rows


def generate_demo(root: Path, profile_id: str) -> DemoBundle:
    """Build the demo statement, ledger, control sheet, declaration and the
    decisions file (with a @RUN_ID@ placeholder) for one bank profile."""
    if profile_id not in RENDERERS:
        raise ValueError(f"generate_demo supports {sorted(RENDERERS)}, got {profile_id!r}")
    root.mkdir(parents=True, exist_ok=True)
    gl_code = get_profile(profile_id).gl_code

    rows, closing = build_october_rows()
    charge = rows[CHARGE_INDEX]
    rows[CHARGE_INDEX] = SyntheticRow(
        posting_date=charge.posting_date,
        txn_date_in_narration=charge.txn_date_in_narration,
        segments=["SYNTHETIC BANK CHARGES FOR OCTOBER", "Service and incidental charges, synthetic"],
        cross_page_tail=[],
        debit=charge.debit,
        credit=charge.credit,
        stated_balance=charge.stated_balance,
        stan="",
        kind="normal",
    )

    stem = profile_id.lower().replace("-", "")
    pdf = root / f"{stem}_demo.pdf"
    printed = RENDERERS[profile_id](pdf, rows, OPENING, closing)
    if printed is not None:
        assert printed == closing

    control = root / f"{stem}_control.csv"
    write_control_sheet(control, pdf, rows, OPENING, closing, signed_by=OWNER)
    declaration = root / f"{stem}_currency_declaration.csv"
    write_currency_declaration(declaration, profile_id=profile_id, declared_by=OWNER)
    ledger = root / f"{stem}_ledger.xlsx"
    _build_demo_ledger(ledger, rows, gl_code)

    expected = [
        PlantedItem("CHARGE", "BANK_ITEM_NOT_IN_LEDGER", "bank", CHARGE_INDEX + 1, 0, rows[CHARGE_INDEX].debit, "SYN-DEMO-GL-0000"),
        PlantedItem("TYPO", "LEDGER_ERROR", "both", TYPO_INDEX + 1, _ledger_row_no(TYPO_INDEX), rows[TYPO_INDEX].debit, "SYN-DEMO-GL-0021"),
        PlantedItem("OP", "OUTSTANDING_PAYMENT", "ledger", 0, 60, OUTSTANDING_PAYMENT_AMOUNT, ""),
        PlantedItem("DIT", "DEPOSIT_IN_TRANSIT", "ledger", 0, 61, DEPOSIT_IN_TRANSIT_AMOUNT, ""),
    ]

    bundle = DemoBundle(
        root=root,
        profile_id=profile_id,
        pdf=pdf,
        control=control,
        declaration=declaration,
        ledger=ledger,
        decisions=root / f"{stem}_decisions.csv",
        rows=rows,
        opening=OPENING,
        closing=closing,
        expected=expected,
    )
    write_csv(bundle.decisions, list(DECISION_COLUMNS), _decisions_template_rows(bundle))
    return bundle


def _split_row_nos(raw: str) -> list[int]:
    return [int(part) for part in (raw or "").split(";") if part.strip()]


def _finding_category(finding: dict[str, str], bundle: DemoBundle) -> str | None:
    """Map an unmatched-row finding of run 1 to its planted item's category."""
    bank_rows = set(_split_row_nos(finding.get("bank_row_nos", "")))
    ledger_rows = set(_split_row_nos(finding.get("ledger_row_nos", "")))
    for plant in bundle.expected:
        hits = (plant.bank_row_no in bank_rows) if plant.bank_row_no else False
        hits = hits or ((plant.ledger_row_no in ledger_rows) if plant.ledger_row_no else False)
        if hits:
            return plant.category
    return None


def materialize_decisions(bundle: DemoBundle, run1_dir: Path) -> Path:
    """Fill the decisions file with run 1's real run id and item ids (candidate
    ids from run 1's candidates.csv, finding ids from its findings.csv) and
    return the decisions path for the second run."""
    run_ref = run1_dir.name
    with (run1_dir / "05_match" / "candidates.csv").open("r", encoding="utf-8", newline="") as handle:
        candidates = list(csv.DictReader(handle))
    with (run1_dir / "06_findings" / "findings.csv").open("r", encoding="utf-8", newline="") as handle:
        findings = [
            row
            for row in csv.DictReader(handle)
            if row["kind"] == "UNMATCHED_ROW"
            and not row["candidate_ids"]
            and not row["hint_ids"]
            and not row["duplicate_ids"]
        ]

    with bundle.decisions.open("r", encoding="utf-8", newline="") as handle:
        template = list(csv.DictReader(handle))
    template_pairs = set()
    for row in template:
        if row["item_type"] != "CANDIDATE":
            continue
        token = row["item_id"].split("@")[2]  # e.g. "B12L21"
        bank_part, ledger_part = token[1:].split("L")
        template_pairs.add((int(bank_part), int(ledger_part)))
    actual_pairs = {
        (int(candidate["bank_row_no"].split(";")[0]), int(candidate["ledger_row_no"].split(";")[0]))
        for candidate in candidates
    }
    assert template_pairs == actual_pairs, (
        f"demo candidate set drifted: template={sorted(template_pairs)} actual={sorted(actual_pairs)}"
    )

    template_findings = {row["item_id"].split("@")[1].split(":")[1]: row for row in template if row["item_type"] == "FINDING"}
    rows: list[dict[str, str]] = []
    for candidate in candidates:
        rows.append(
            {
                "run_id": run_ref,
                "item_type": "CANDIDATE",
                "item_id": candidate["candidate_id"],
                "decision": "ACCEPT",
                "category": "",
                "evidence_ref": "synthetic demo mirror pair",
                "journal_id": "",
                "bank_correction_ref": "",
                "decided_by": OWNER,
                "decided_on": DECIDED_ON,
            }
        )
    classified: set[str] = set()
    for finding in findings:
        category = _finding_category(finding, bundle)
        assert category is not None, f"unmatched finding {finding['finding_id']} maps to no planted item: {finding}"
        key = {"BANK_ITEM_NOT_IN_LEDGER": "CHARGE", "LEDGER_ERROR": "TYPO", "OUTSTANDING_PAYMENT": "OP", "DEPOSIT_IN_TRANSIT": "DIT"}[category]
        classified.add(key)
        proto = template_findings[key]
        rows.append({**proto, "run_id": run_ref, "item_id": finding["finding_id"]})
    assert classified == {"CHARGE", "TYPO", "OP", "DIT"}, f"planted items missing findings: {classified}"

    write_csv(bundle.decisions, list(DECISION_COLUMNS), rows)
    return bundle.decisions
