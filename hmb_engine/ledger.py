from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from openpyxl import load_workbook

from .profiles import BANK_GL_CODES, BankProfile
from .util import format_decimal, mask_narration, sha256_file

GL_SHEET = "General Ledger"
TI_SHEET = "Transaction Input"
TB_SHEET = "Trial Balance"
OBC_SHEET = "Opening Balance Control"

GL_HEADERS = [
    "Date",
    "Journal ID",
    "Description",
    "Account Code",
    "Account Name",
    "Business Segment",
    "Debit",
    "Credit",
    "Source Sheet",
    "Source Row",
    "Notes",
    "Column1",
    "check",
]
TI_HEADERS_RAW = [
    "Date ",
    " Description ",
    " Amount (PKR) ",
    " Money In/Out ",
    " Account ",
    " Category ",
    " Farm/Personal ",
    " Counterparty ",
    " Supporting Evidence ",
    " Status/Notes",
    "Column1",
    "Account Code",
]
TI_HEADERS = [h.strip() for h in TI_HEADERS_RAW]
TB_HEADERS = ["Account Code", "Account Name", "Debit Balance", "Credit Balance"]

TOLERANCE = Decimal("0.000001")
CENT = Decimal("0.01")
ZERO = Decimal("0.00")


@dataclass
class LedgerRow:
    row_no: int
    gl_sheet_row: int
    journal_id_raw: str
    txn_date_raw: str
    txn_date: str
    description_raw: str
    account_code: str
    debit_raw: str
    debit: Decimal
    credit_raw: str
    credit: Decimal
    source_sheet: str
    source_row: str
    ti_sheet_row: str = ""
    ti_account_code: str = ""
    ti_description_raw: str = ""
    ti_money_in_out_raw: str = ""
    ti_counterparty_raw: str = ""
    evidence_raw: str = ""
    link_type: str = "NON_TI"
    link_tag: str = ""
    row_status: str = "OK"
    reject_reasons: list[str] = field(default_factory=list)
    rule_reasons: dict[str, list[str]] = field(default_factory=dict)

    @property
    def movement(self) -> Decimal:
        return self.debit - self.credit


@dataclass
class LedgerResult:
    status: str
    rows: list[LedgerRow]
    log_entries: list[dict[str, Any]]
    checks: dict[str, dict[str, Any]]
    rejections_by_reason: dict[str, int]
    rejected_rows: list[dict[str, Any]]
    opening_balance: Decimal
    closing_balance: Decimal
    movement: Decimal
    sum_debits: Decimal
    sum_credits: Decimal
    all_rows_net: Decimal
    workbook_file: str
    workbook_sha256: str
    sheets_present: list[str]
    transfer_counterlegs: int
    non_ti_rows: int
    rule_counts: dict[str, dict[str, Any]]


def raw_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def make_log_entry(
    *,
    side: str,
    row_no: int | str,
    source_locator: str,
    field_name: str,
    change_type: str,
    raw_value: str,
    parsed_value: str,
    difference: str = "",
    status: str = "LOGGED",
) -> dict[str, Any]:
    return {
        "side": side,
        "row_no": str(row_no),
        "source_locator": source_locator,
        "field": field_name,
        "change_type": change_type,
        "raw_value": raw_value,
        "parsed_value": parsed_value,
        "raw_masked": mask_narration(raw_value),
        "parsed_masked": mask_narration(parsed_value),
        "difference": difference,
        "status": status,
    }


def parse_iso_date_value(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str) and value.strip():
        try:
            return date.fromisoformat(value.strip()[:10]).isoformat()
        except ValueError:
            return None
    return None


def parse_int_value(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return None


def _parse_amount(
    value: Any,
    *,
    row_no: int | str,
    source_locator: str,
    field_name: str,
    log: list[dict[str, Any]],
) -> tuple[Decimal, bool]:
    if value is None or (isinstance(value, str) and not value.strip()):
        log.append(
            make_log_entry(
                side="ledger",
                row_no=row_no,
                source_locator=source_locator,
                field_name=field_name,
                change_type="EMPTY_TO_ZERO",
                raw_value="",
                parsed_value="0.00",
            )
        )
        return ZERO, True
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        log.append(
            make_log_entry(
                side="ledger",
                row_no=row_no,
                source_locator=source_locator,
                field_name=field_name,
                change_type="INVALID_NUMBER",
                raw_value=raw_text(value),
                parsed_value="",
                status="REJECTED",
            )
        )
        return ZERO, False
    dec = Decimal(str(value))
    rounded = dec.quantize(CENT, rounding=ROUND_HALF_UP)
    diff = abs(dec - rounded)
    raw = str(value)
    if diff > TOLERANCE:
        log.append(
            make_log_entry(
                side="ledger",
                row_no=row_no,
                source_locator=source_locator,
                field_name=field_name,
                change_type="FLOAT_REJECT_BEYOND_TOLERANCE",
                raw_value=raw,
                parsed_value="",
                difference=format(diff, "f"),
                status="REJECTED",
            )
        )
        return rounded, False
    change_type = "FLOAT_ROUND_2DP" if diff > 0 else "FORMAT_2DP"
    log.append(
        make_log_entry(
            side="ledger",
            row_no=row_no,
            source_locator=source_locator,
            field_name=field_name,
            change_type=change_type,
            raw_value=raw,
            parsed_value=format_decimal(rounded),
            difference=format(diff, "f"),
        )
    )
    return rounded, True


def _parse_date(
    value: Any,
    *,
    row_no: int | str,
    source_locator: str,
    field_name: str,
    log: list[dict[str, Any]],
) -> tuple[str, bool]:
    iso = parse_iso_date_value(value)
    if iso is None:
        log.append(
            make_log_entry(
                side="ledger",
                row_no=row_no,
                source_locator=source_locator,
                field_name=field_name,
                change_type="INVALID_DATE",
                raw_value=raw_text(value),
                parsed_value="",
                status="REJECTED",
            )
        )
        return "", False
    raw = raw_text(value)
    if raw != iso:
        log.append(
            make_log_entry(
                side="ledger",
                row_no=row_no,
                source_locator=source_locator,
                field_name=field_name,
                change_type="DATE_TO_ISO",
                raw_value=raw,
                parsed_value=iso,
            )
        )
    return iso, True


def _header_names(row: tuple[Any, ...]) -> list[str]:
    return ["" if v is None else str(v) for v in row]


def _is_empty_record(record: dict[str, Any] | None) -> bool:
    if record is None:
        return True
    return all(v is None or (isinstance(v, str) and not v.strip()) for v in record.values())


def evaluate_ti_consistency(
    *,
    gl_debit: Decimal,
    gl_credit: Decimal,
    ti_code: str,
    ti_direction: str,
    ti_date: str | None,
    ti_amount: Decimal | None,
    gl_date: str,
    gl_code: str,
    ti_rule: str,
) -> tuple[list[str], bool]:
    reasons: list[str] = []
    if ti_date is None or ti_date != gl_date:
        reasons.append("TI_DATE")

    single_sided = (gl_debit > 0 and gl_credit == 0) or (gl_credit > 0 and gl_debit == 0)
    gl_amount = gl_debit if gl_debit > 0 else gl_credit
    if not single_sided:
        reasons.append("TI_AMOUNT")
    elif ti_amount is None or ti_amount != gl_amount:
        reasons.append("TI_AMOUNT")

    direction = ti_direction.strip()
    is_counterleg = False
    if direction not in ("Money In", "Money Out") or not single_sided:
        reasons.append("TI_DIRECTION")
    else:
        gl_money_in = gl_debit > 0
        ti_money_in = direction == "Money In"
        if ti_code == gl_code:
            if ti_money_in != gl_money_in:
                reasons.append("TI_DIRECTION")
        elif ti_code in BANK_GL_CODES:
            if ti_rule == "strict":
                reasons.append("TI_BANK")
            elif ti_money_in == gl_money_in:
                reasons.append("TI_DIRECTION")
            else:
                is_counterleg = True
        else:
            reasons.append("TI_BANK")
    return reasons, is_counterleg


def _independent_period_filter(
    raw_gl_rows: list[tuple[int, tuple[Any, ...]]],
    *,
    gl_code: str,
    period_start: str,
    period_end: str,
) -> dict[str, Any]:
    count = 0
    sum_debit = ZERO
    sum_credit = ZERO
    for _, raw in raw_gl_rows:
        iso = parse_iso_date_value(raw[0])
        code = parse_int_value(raw[3])
        if iso is None or code is None:
            continue
        if str(code) == gl_code and period_start <= iso <= period_end:
            count += 1
            debit_val = Decimal(str(raw[6])).quantize(CENT, rounding=ROUND_HALF_UP) if raw[6] is not None else ZERO
            credit_val = Decimal(str(raw[7])).quantize(CENT, rounding=ROUND_HALF_UP) if raw[7] is not None else ZERO
            sum_debit += debit_val
            sum_credit += credit_val
    return {"row_count": count, "sum_debit": format_decimal(sum_debit), "sum_credit": format_decimal(sum_credit)}


def load_and_validate_ledger(
    copy_path: Path,
    *,
    original_name: str,
    expected_sha256: str,
    profile: BankProfile,
    period_start: str,
    period_end: str,
    active_ti_rule: str,
) -> LedgerResult:
    log: list[dict[str, Any]] = []
    checks: dict[str, dict[str, Any]] = {}
    gl_code = profile.gl_code

    copy_sha = sha256_file(copy_path)
    checks["L01_WORKBOOK_UNTOUCHED"] = {
        "status": "PASS" if copy_sha == expected_sha256 else "FAIL",
        "workbook_sha256": copy_sha,
        "expected_sha256": expected_sha256,
        "opened_read_only": True,
    }

    wb = load_workbook(copy_path, read_only=True, data_only=True)
    try:
        sheets_present = list(wb.sheetnames)
        missing_sheets = [name for name in (GL_SHEET, TI_SHEET, TB_SHEET) if name not in sheets_present]
        obc_present = OBC_SHEET in sheets_present

        if missing_sheets:
            checks["L02_EXTRACTION"] = {
                "status": "FAIL",
                "reasons": [f"WORKBOOK_SHEET_MISSING:{name}" for name in missing_sheets],
            }
            return LedgerResult(
                status="FAIL",
                rows=[],
                log_entries=log,
                checks=checks,
                rejections_by_reason={"WORKBOOK_SHEET_MISSING": len(missing_sheets)},
                rejected_rows=[],
                opening_balance=ZERO,
                closing_balance=ZERO,
                movement=ZERO,
                sum_debits=ZERO,
                sum_credits=ZERO,
                all_rows_net=ZERO,
                workbook_file=original_name,
                workbook_sha256=copy_sha,
                sheets_present=sheets_present,
                transfer_counterlegs=0,
                non_ti_rows=0,
                rule_counts={},
            )

        gl_ws = wb[GL_SHEET]
        ti_ws = wb[TI_SHEET]
        tb_ws = wb[TB_SHEET]

        gl_iter = gl_ws.iter_rows(min_row=1, max_col=len(GL_HEADERS), values_only=True)
        gl_header = _header_names(next(gl_iter, ()))
        ti_iter = ti_ws.iter_rows(min_row=1, max_col=len(TI_HEADERS), values_only=True)
        ti_header_raw = _header_names(next(ti_iter, ()))
        ti_header = [h.strip() for h in ti_header_raw]
        tb_iter = tb_ws.iter_rows(min_row=1, max_col=len(TB_HEADERS), values_only=True)
        tb_header = _header_names(next(tb_iter, ()))

        header_errors: list[str] = []
        if gl_header != GL_HEADERS:
            header_errors.append("GL_HEADER_MISMATCH")
        if ti_header != TI_HEADERS:
            header_errors.append("TI_HEADER_MISMATCH")
        if tb_header != TB_HEADERS:
            header_errors.append("TB_HEADER_MISMATCH")

        raw_gl_rows: list[tuple[int, tuple[Any, ...]]] = [
            (row_idx, tuple(row)) for row_idx, row in enumerate(gl_iter, start=2)
        ]

        ti_by_row: dict[int, dict[str, Any]] = {}
        if ti_header == TI_HEADERS:
            for row_idx, row in enumerate(ti_iter, start=2):
                ti_by_row[row_idx] = dict(zip(TI_HEADERS, row))

        tb_by_code: dict[str, dict[str, Any]] = {}
        if tb_header == TB_HEADERS:
            for row_idx, row in enumerate(tb_iter, start=2):
                record = dict(zip(TB_HEADERS, row))
                code = parse_int_value(record.get("Account Code"))
                if code is not None:
                    tb_by_code[str(code)] = {"row": row_idx, **record}

        in_period_raw = [
            (row_idx, row)
            for row_idx, row in raw_gl_rows
            if parse_int_value(row[3]) is not None
            and str(parse_int_value(row[3])) == gl_code
            and parse_iso_date_value(row[0]) is not None
            and period_start <= (parse_iso_date_value(row[0]) or "") <= period_end
        ]
        row_no_by_sheet_row = {row_idx: idx for idx, (row_idx, _) in enumerate(in_period_raw, start=1)}

        parsed_gl: dict[int, dict[str, Any]] = {}
        for row_idx, raw in raw_gl_rows:
            code = parse_int_value(raw[3])
            if code is None or str(code) != gl_code:
                continue
            locator = f"{GL_SHEET} row {row_idx}"
            log_row_no: int | str = row_no_by_sheet_row.get(row_idx, f"gl:{row_idx}")
            txn_date, date_ok = _parse_date(
                raw[0], row_no=log_row_no, source_locator=locator, field_name="txn_date", log=log
            )
            debit, d_ok = _parse_amount(
                raw[6], row_no=log_row_no, source_locator=locator, field_name="debit", log=log
            )
            credit, c_ok = _parse_amount(
                raw[7], row_no=log_row_no, source_locator=locator, field_name="credit", log=log
            )
            parsed_gl[row_idx] = {
                "txn_date": txn_date,
                "date_ok": date_ok,
                "debit": debit,
                "credit": credit,
                "amounts_ok": d_ok and c_ok,
            }

        all_code_rows = [
            (row_idx, raw) for row_idx, raw in raw_gl_rows if row_idx in parsed_gl
        ]
        opening = sum(
            (
                parsed_gl[row_idx]["debit"] - parsed_gl[row_idx]["credit"]
                for row_idx, raw in all_code_rows
                if (parse_iso_date_value(raw[0]) or "") < period_start
            ),
            ZERO,
        )
        opening_ok = all(parsed_gl[row_idx]["amounts_ok"] for row_idx, raw in all_code_rows if (parse_iso_date_value(raw[0]) or "") < period_start)
        all_rows_net = sum((parsed_gl[row_idx]["debit"] - parsed_gl[row_idx]["credit"] for row_idx, _ in all_code_rows), ZERO)
        all_rows_ok = all(item["amounts_ok"] for item in parsed_gl.values())

        rows: list[LedgerRow] = []
        extraction_errors: list[str] = list(header_errors)
        rule_reasons_acc: dict[str, dict[str, int]] = {
            "counterleg": {},
            "strict": {},
        }
        rule_accepted: dict[str, int] = {"counterleg": 0, "strict": 0}
        rule_counterlegs: dict[str, int] = {"counterleg": 0, "strict": 0}

        for row_idx, raw in in_period_raw:
            row_no = row_no_by_sheet_row[row_idx]
            parsed = parsed_gl[row_idx]
            txn_date = parsed["txn_date"]
            debit = parsed["debit"]
            credit = parsed["credit"]
            code = parse_int_value(raw[3])
            assert code is not None

            reasons: list[str] = []
            if header_errors:
                reasons.extend(header_errors)
            if not parsed["date_ok"]:
                reasons.append("GL_DATE_INVALID")
            if not parsed["amounts_ok"]:
                reasons.append("FLOAT_PRECISION")

            source_sheet = raw_text(raw[8])
            source_row_raw = raw_text(raw[9])
            ledger_row = LedgerRow(
                row_no=row_no,
                gl_sheet_row=row_idx,
                journal_id_raw=raw_text(raw[1]),
                txn_date_raw=raw_text(raw[0]),
                txn_date=txn_date,
                description_raw=raw_text(raw[2]),
                account_code=str(code),
                debit_raw=raw_text(raw[6]),
                debit=debit,
                credit_raw=raw_text(raw[7]),
                credit=credit,
                source_sheet=source_sheet,
                source_row=source_row_raw,
            )

            per_rule: dict[str, list[str]] = {}
            counterleg_flags: dict[str, bool] = {}
            if source_sheet.strip() == TI_SHEET:
                ledger_row.link_type = "TI"
                source_row_int = parse_int_value(raw[9])
                ti_record = ti_by_row.get(source_row_int) if source_row_int is not None else None
                if _is_empty_record(ti_record):
                    for rule in ("counterleg", "strict"):
                        per_rule[rule] = [*reasons, "TI_EMPTY"]
                        counterleg_flags[rule] = False
                else:
                    assert ti_record is not None
                    ledger_row.ti_sheet_row = str(source_row_int)
                    ti_code_int = parse_int_value(ti_record.get("Account Code"))
                    ledger_row.ti_account_code = "" if ti_code_int is None else str(ti_code_int)
                    ledger_row.ti_description_raw = raw_text(ti_record.get("Description"))
                    ledger_row.ti_money_in_out_raw = raw_text(ti_record.get("Money In/Out"))
                    ledger_row.ti_counterparty_raw = raw_text(ti_record.get("Counterparty"))
                    ledger_row.evidence_raw = raw_text(ti_record.get("Supporting Evidence"))

                    ti_locator = f"{TI_SHEET} row {source_row_int}"
                    ti_date_raw = ti_record.get("Date")
                    ti_date = parse_iso_date_value(ti_date_raw)
                    if ti_date is not None and raw_text(ti_date_raw) != ti_date:
                        log.append(
                            make_log_entry(
                                side="ledger",
                                row_no=row_no,
                                source_locator=ti_locator,
                                field_name="ti_date",
                                change_type="DATE_TO_ISO",
                                raw_value=raw_text(ti_date_raw),
                                parsed_value=ti_date,
                            )
                        )
                    ti_amount, ti_amt_ok = _parse_amount(
                        ti_record.get("Amount (PKR)"),
                        row_no=row_no,
                        source_locator=ti_locator,
                        field_name="ti_amount",
                        log=log,
                    )
                    if not ti_amt_ok:
                        reasons.append("FLOAT_PRECISION")

                    for rule in ("counterleg", "strict"):
                        ti_reasons, is_counter = evaluate_ti_consistency(
                            gl_debit=debit,
                            gl_credit=credit,
                            ti_code=ledger_row.ti_account_code,
                            ti_direction=ledger_row.ti_money_in_out_raw,
                            ti_date=ti_date,
                            ti_amount=ti_amount,
                            gl_date=txn_date,
                            gl_code=gl_code,
                            ti_rule=rule,
                        )
                        combined = list(dict.fromkeys([*reasons, *ti_reasons]))
                        per_rule[rule] = combined
                        counterleg_flags[rule] = is_counter and not combined
            else:
                for rule in ("counterleg", "strict"):
                    per_rule[rule] = list(reasons)
                    counterleg_flags[rule] = False

            ledger_row.rule_reasons = per_rule
            ledger_row.reject_reasons = per_rule[active_ti_rule]
            ledger_row.row_status = "REJECTED" if ledger_row.reject_reasons else "OK"
            if ledger_row.row_status == "OK" and counterleg_flags[active_ti_rule]:
                ledger_row.link_tag = "TRANSFER_COUNTERLEG"
            rows.append(ledger_row)

            for rule in ("counterleg", "strict"):
                r_reasons = per_rule[rule]
                if r_reasons:
                    for reason in r_reasons:
                        rule_reasons_acc[rule][reason] = rule_reasons_acc[rule].get(reason, 0) + 1
                else:
                    rule_accepted[rule] += 1
                    if counterleg_flags[rule]:
                        rule_counterlegs[rule] += 1

        pass1 = {
            "row_count": len(rows),
            "sum_debit": format_decimal(sum((r.debit for r in rows), ZERO)),
            "sum_credit": format_decimal(sum((r.credit for r in rows), ZERO)),
        }
        pass2 = _independent_period_filter(
            raw_gl_rows, gl_code=gl_code, period_start=period_start, period_end=period_end
        )
        extraction_ok = not extraction_errors and pass1 == pass2
        checks["L02_EXTRACTION"] = {
            "status": "PASS" if extraction_ok else "FAIL",
            "pass1": pass1,
            "independent_pass2": pass2,
            "reasons": extraction_errors,
        }

        movement = sum((r.movement for r in rows), ZERO)
        closing = opening + movement
        sum_debits = sum((r.debit for r in rows), ZERO)
        sum_credits = sum((r.credit for r in rows), ZERO)

        tb_record = tb_by_code.get(gl_code)
        tb_reasons: list[str] = []
        tb_net: Decimal | None = None
        tb_diff: Decimal | None = None
        if not all_rows_ok or not opening_ok:
            tb_reasons.append("FLOAT_PRECISION")
        if tb_record is None:
            tb_reasons.append("TB_CODE_MISSING")
        else:
            tb_locator = f"{TB_SHEET} row {tb_record['row']}"
            tb_debit, tbd_ok = _parse_amount(
                tb_record.get("Debit Balance"), row_no="TB", source_locator=tb_locator, field_name="tb_debit_balance", log=log
            )
            tb_credit, tbc_ok = _parse_amount(
                tb_record.get("Credit Balance"), row_no="TB", source_locator=tb_locator, field_name="tb_credit_balance", log=log
            )
            if not (tbd_ok and tbc_ok):
                tb_reasons.append("TB_FLOAT_PRECISION")
            tb_net = tb_debit - tb_credit
            tb_diff = all_rows_net - tb_net
            if tb_diff != ZERO:
                tb_reasons.append("TB_MISMATCH")

        checks["L03_OPENING_TB"] = {
            "status": "FAIL" if tb_reasons else "PASS",
            "opening_balance": format_decimal(opening),
            "movement": format_decimal(movement),
            "closing_balance": format_decimal(closing),
            "all_rows_net": format_decimal(all_rows_net),
            "trial_balance_net": format_decimal(tb_net),
            "difference": format_decimal(tb_diff),
            "opening_balance_control_sheet": "PRESENT" if obc_present else "ABSENT",
            "reasons": tb_reasons,
        }

        float_rejects = sum(1 for entry in log if entry["status"] == "REJECTED" and entry["change_type"].startswith("FLOAT_"))
        float_rounds = sum(1 for entry in log if entry["change_type"] == "FLOAT_ROUND_2DP")
        checks["L08_FLOATS"] = {
            "status": "FAIL" if float_rejects else "PASS",
            "rounded_count": float_rounds,
            "rejected_count": float_rejects,
            "tolerance": str(TOLERANCE),
        }

        rule_counts: dict[str, dict[str, Any]] = {}
        for rule in ("counterleg", "strict"):
            rule_counts[rule] = {
                "accepted": rule_accepted[rule],
                "transfer_counterleg": rule_counterlegs[rule],
                "rejected": len(rows) - rule_accepted[rule],
                "rejections_by_reason": rule_reasons_acc[rule],
            }
        active_counterlegs = rule_counterlegs[active_ti_rule]
        checks["L09_TI_CONSISTENCY"] = {
            "status": "FAIL" if rule_counts[active_ti_rule]["rejected"] else "PASS",
            "active_rule": active_ti_rule,
            "counts_by_rule": rule_counts,
        }

        rejections_by_reason: dict[str, int] = {}
        rejected_rows: list[dict[str, Any]] = []
        for row in rows:
            if row.row_status == "REJECTED":
                rejected_rows.append(
                    {
                        "row_no": row.row_no,
                        "gl_sheet_row": row.gl_sheet_row,
                        "ti_sheet_row": row.ti_sheet_row or None,
                        "reasons": list(row.reject_reasons),
                    }
                )
                for reason in row.reject_reasons:
                    rejections_by_reason[reason] = rejections_by_reason.get(reason, 0) + 1

        status = "PASS" if all(c["status"] == "PASS" for c in checks.values()) else "FAIL"
        return LedgerResult(
            status=status,
            rows=rows,
            log_entries=log,
            checks=checks,
            rejections_by_reason=rejections_by_reason,
            rejected_rows=rejected_rows,
            opening_balance=opening,
            closing_balance=closing,
            movement=movement,
            sum_debits=sum_debits,
            sum_credits=sum_credits,
            all_rows_net=all_rows_net,
            workbook_file=original_name,
            workbook_sha256=copy_sha,
            sheets_present=sheets_present,
            transfer_counterlegs=active_counterlegs,
            non_ti_rows=sum(1 for r in rows if r.link_type == "NON_TI"),
            rule_counts=rule_counts,
        )
    finally:
        wb.close()
