from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from openpyxl import Workbook

from hmb_engine.ledger import GL_HEADERS, TB_HEADERS, TI_HEADERS_RAW
from hmb_engine.util import write_text

GL_CODE = "1004"
OTHER_BANK_CODE = "1003"
EXPENSE_CODE = "5001"
EQUITY_CODE = "3001"

NON_TI_SOURCES = (
    None,
    "Statement Adjustments v139",
    "H2 v431 source workbook | Cross-bank Reconciliation v346",
    "Owner statement 17-Nov-2026",
)

FLOAT_OK_VALUE = float(Decimal("44017.98") + Decimal(45) / Decimal(10**11))

PICKED_OCT_INDICES = (0, 1, 2, 3, 5, 6, 7, 8, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21)
COUNTERLEG_INDICES = {3: "out_of_other_bank", 13: "in_to_other_bank"}
NON_TI_BY_INDEX = {7: (None, 2), 10: ("Owner statement 17-Nov-2026", 17), 12: (NON_TI_SOURCES[2], 431), 15: ("Statement Adjustments v139", 2)}


@dataclass
class LedgerFixtureBundle:
    root: Path
    clean_xlsx: Path
    float_reject_xlsx: Path
    ti_empty_xlsx: Path
    ti_date_xlsx: Path
    ti_amount_xlsx: Path
    ti_direction_xlsx: Path
    tb_mismatch_xlsx: Path
    g36_config_json: Path
    expected_oct_count: int
    empty_ti_row: int
    counterleg_dates: tuple[str, str]
    float_ok_raw: str
    float_bad_raw: str


def _dt(iso_date: str) -> datetime:
    return datetime.fromisoformat(iso_date)


def _net_to_tb(net: Decimal) -> tuple[float, float]:
    net = net.quantize(Decimal("0.01"))
    if net >= 0:
        return float(net), 0.0
    return 0.0, float(-net)


def build_ledger_workbook(
    path: Path,
    *,
    oct_rows: list[Any],
    opening: Decimal,
    variant: str = "clean",
    gl_code: str = GL_CODE,
    other_bank_code: str = OTHER_BANK_CODE,
) -> dict[str, Any]:
    bank_code = int(gl_code)
    other_code = int(other_bank_code)
    wb = Workbook()
    gl = wb.active
    gl.title = "General Ledger"
    ti = wb.create_sheet("Transaction Input")
    tb = wb.create_sheet("Trial Balance")
    decoy1 = wb.create_sheet("Decoy Summary")
    decoy2 = wb.create_sheet("Decoy Archive")

    gl.append(GL_HEADERS)
    ti.append(TI_HEADERS_RAW)
    ti.append([None] * len(TI_HEADERS_RAW))
    empty_ti_row = 2
    tb.append(TB_HEADERS)
    decoy1.append(["Metric", "Value"])
    decoy1.append(["Synthetic decoy", 1])
    decoy2.append(["Note"])
    decoy2.append(["Synthetic archive decoy; never read by stage 03"])

    def add_ti(
        *,
        iso_date: str,
        description: str,
        amount: float,
        direction: str,
        account: str,
        counterparty: str,
        evidence: str,
        code: int | None,
    ) -> int:
        ti.append(
            [
                _dt(iso_date),
                description,
                amount,
                direction,
                account,
                "Farm",
                "Farm",
                counterparty,
                evidence,
                "Posted",
                None,
                code,
            ]
        )
        return ti.max_row

    opening_debits = [Decimal("50000.00"), Decimal(str(FLOAT_OK_VALUE)), opening - Decimal("94017.98")]
    opening_dates = ["2026-07-01", "2026-08-15", "2026-09-20"]
    for i, (day, amount) in enumerate(zip(opening_dates, opening_debits)):
        src_sheet = NON_TI_SOURCES[i] if i > 0 else None
        src_row = (139, 431)[i - 1] if i > 0 else None
        gl.append(
            [
                _dt(day),
                f"SYN-OPEN-{i + 1:03d}",
                f"SYNTHETIC OPENING {i + 1}",
                bank_code,
                "HMB Synthetic",
                "Farm",
                float(amount),
                None,
                src_sheet,
                src_row,
                None,
                None,
                None,
            ]
        )

    gl.append([_dt("2026-07-01"), "SYN-ALF-OPEN", "SYNTHETIC ALFALAH OPENING", other_code, "Alfalah Synthetic", "Farm", 20000.0, None, None, None, None, None, None])
    gl.append([_dt("2026-07-01"), "SYN-EQ-001", "SYNTHETIC EQUITY", int(EQUITY_CODE), "Equity Synthetic", "Farm", None, 20000.0, None, None, None, None, None])

    alfalah_net = Decimal("20000.00")
    expense_net = Decimal("0.00")
    equity_net = Decimal("-20000.00")
    hmb_net = sum(opening_debits, Decimal("0.00"))

    for idx in PICKED_OCT_INDICES:
        src = oct_rows[idx]
        debit = src.debit
        credit = src.credit
        amount = debit if debit > 0 else credit
        direction = "Money In" if debit > 0 else "Money Out"
        account = "HMB Synthetic"
        code = bank_code
        if idx in COUNTERLEG_INDICES:
            direction = "Money Out" if debit > 0 else "Money In"
            account = "Bank Alfalah Synthetic"
            code = other_code
            alfalah_net += amount if credit > 0 else -amount
        if idx == 1:
            account = "HMB Synthetic branch walk-in deposit with an intentionally long free text account label for structure testing"
        evidence = f"EV-{1000 + idx}"
        if idx == 2:
            evidence = f"EV RRN {10**11 + 77} synthetic"
        ti_row = add_ti(
            iso_date=src.posting_date,
            description=f"TI {src.segments[0]}",
            amount=float(amount),
            direction=direction,
            account=account,
            counterparty=f"SYNTHETIC PARTY {idx:02d}",
            evidence=evidence,
            code=code,
        )
        gl_debit: Any = float(debit) if debit > 0 else None
        gl_credit: Any = float(credit) if credit > 0 else None
        src_sheet: Any = "Transaction Input"
        src_row: Any = ti_row

        if idx in NON_TI_BY_INDEX:
            src_sheet, src_row = NON_TI_BY_INDEX[idx]
            if src_sheet is not None and variant == "float_reject" and idx == 15:
                gl_debit = 100.004
                gl_credit = None
                amount = Decimal("100.004")

        if variant == "ti_date" and idx == 6:
            gl_row_date = _dt("2026-10-09")
        else:
            gl_row_date = _dt(src.posting_date)

        if variant == "ti_amount" and idx == 8:
            if gl_debit is not None:
                gl_debit = float(debit + Decimal("1.00"))
            else:
                gl_credit = float(credit + Decimal("1.00"))

        if variant == "ti_direction" and idx == 11:
            gl_debit, gl_credit = gl_credit, gl_debit

        if variant == "ti_empty" and idx == 17:
            src_row = empty_ti_row

        effective_debit = Decimal(str(gl_debit)) if gl_debit is not None else Decimal("0.00")
        effective_credit = Decimal(str(gl_credit)) if gl_credit is not None else Decimal("0.00")
        hmb_net += effective_debit - effective_credit

        gl.append(
            [
                gl_row_date,
                f"SYN-J-{idx:04d}",
                f"GL {src.segments[0]}",
                bank_code,
                "HMB Synthetic",
                "Farm",
                gl_debit,
                gl_credit,
                src_sheet,
                src_row,
                None,
                None,
                None,
            ]
        )

        if idx in COUNTERLEG_INDICES:
            gl.append(
                [
                    _dt(src.posting_date),
                    f"SYN-ALF-{idx:04d}",
                    f"ALFALAH SIDE {idx}",
                    other_code,
                    "Alfalah Synthetic",
                    "Farm",
                    float(amount) if credit > 0 else None,
                    float(amount) if debit > 0 else None,
                    "Transaction Input",
                    ti_row,
                    None,
                    None,
                    None,
                ]
            )

    nov_specs = [
        ("2026-11-03", Decimal("0.00"), Decimal("2500.00")),
        ("2026-11-10", Decimal("750.25"), Decimal("0.00")),
    ]
    for day, debit, credit in nov_specs:
        amount = debit if debit > 0 else credit
        ti_row = add_ti(
            iso_date=day,
            description=f"TI NOV {day}",
            amount=float(amount),
            direction="Money In" if credit > 0 else "Money Out",
            account="HMB Synthetic",
            counterparty="SYNTHETIC NOV PARTY",
            evidence=f"EV-NOV-{day[-2:]}",
            code=bank_code,
        )
        gl.append(
            [
                _dt(day),
                f"SYN-NOV-{day[-2:]}",
                f"GL NOV {day}",
                bank_code,
                "HMB Synthetic",
                "Farm",
                float(debit) if debit > 0 else None,
                float(credit) if credit > 0 else None,
                "Transaction Input",
                ti_row,
                None,
                None,
                None,
            ]
        )
        hmb_net += debit - credit

    exp_ti = add_ti(
        iso_date="2026-10-05",
        description="TI FARM EXPENSE",
        amount=3000.0,
        direction="Money Out",
        account="Cash Synthetic",
        counterparty="SYNTHETIC SUPPLIER",
        evidence="EV-EXP-1",
        code=int(EXPENSE_CODE),
    )
    gl.append([_dt("2026-10-05"), "SYN-EXP-001", "SYNTHETIC FARM EXPENSE", int(EXPENSE_CODE), "Farm Expense Synthetic", "Farm", 3000.0, None, "Transaction Input", exp_ti, None, None, None])
    expense_net += Decimal("3000.00")

    for code, net in (
        (bank_code, hmb_net),
        (other_code, alfalah_net),
        (int(EXPENSE_CODE), expense_net),
        (int(EQUITY_CODE), equity_net),
    ):
        if variant == "tb_mismatch" and code == bank_code and net >= 0:
            net = net + Decimal("250.00")
        d_bal, c_bal = _net_to_tb(net)
        tb.append([code, f"SYNTHETIC CODE {code}", d_bal, c_bal])

    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return {
        "empty_ti_row": empty_ti_row,
        "counterleg_dates": (oct_rows[3].posting_date, oct_rows[13].posting_date),
        "expected_oct_count": len(PICKED_OCT_INDICES),
    }


def generate_ledger_fixtures(root: Path, *, oct_rows: list[Any], opening: Decimal) -> LedgerFixtureBundle:
    root.mkdir(parents=True, exist_ok=True)
    clean = root / "ledger_clean.xlsx"
    meta = build_ledger_workbook(clean, oct_rows=oct_rows, opening=opening, variant="clean")

    variants: dict[str, Path] = {}
    for name in ("float_reject", "ti_empty", "ti_date", "ti_amount", "ti_direction", "tb_mismatch"):
        target = root / f"ledger_{name}.xlsx"
        build_ledger_workbook(target, oct_rows=oct_rows, opening=opening, variant=name)
        variants[name] = target

    g36_path = root / "g36_journal_ref_config.json"
    write_text(
        g36_path,
        json.dumps(
            {"ledger_reference_rule": {"source_field": "Journal ID", "rule_id": "SYN-BAD-JOURNAL-REF"}},
            indent=2,
        )
        + "\n",
    )

    return LedgerFixtureBundle(
        root=root,
        clean_xlsx=clean,
        float_reject_xlsx=variants["float_reject"],
        ti_empty_xlsx=variants["ti_empty"],
        ti_date_xlsx=variants["ti_date"],
        ti_amount_xlsx=variants["ti_amount"],
        ti_direction_xlsx=variants["ti_direction"],
        tb_mismatch_xlsx=variants["tb_mismatch"],
        g36_config_json=g36_path,
        expected_oct_count=meta["expected_oct_count"],
        empty_ti_row=meta["empty_ti_row"],
        counterleg_dates=meta["counterleg_dates"],
        float_ok_raw=str(FLOAT_OK_VALUE),
        float_bad_raw="100.004",
    )
