from __future__ import annotations

import csv
import io
import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from .profiles import BankProfile
from .util import sha256_bytes, write_csv, write_json

UTF8_BOM = b"\xef\xbb\xbf"
ZERO = Decimal("0.00")
UNSIGNED_AMOUNT_BODY_RE = re.compile(r"\d+(?:\.\d+)?")
ISO_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")

REJECT_REPORT_COLUMNS = ["file", "row_number", "reason_code", "raw_row_text"]
DECLARATION_COLUMNS = ("profile_id", "currency", "declared_by", "declared_on", "evidence")
PER_ROW_CURRENCY_COLUMNS = ("row_currency", "posted_currency", "txn_currency", "amount_currency", "currency")

BANK_CANONICAL_FILE = "03_convert/bank_canonical.csv"
LEDGER_BANK_FILE = "03_convert/ledger_bank.csv"
LEDGER_CANONICAL_FILE = "03_convert/ledger_canonical.csv"
LEDGER_META_FILE = "03_convert/ledger_meta.csv"
BANK_META_FILE = "02_extract/bank_meta.csv"

SPEC_BANK_CANONICAL_COLUMNS = [
    "row_no",
    "source_page",
    "source_line",
    "txn_date_raw",
    "txn_date",
    "value_date_raw",
    "value_date",
    "description_raw",
    "reference_raw",
    "reference_type",
    "ref_compare_key",
    "reference_origin",
    "reference_rule_id",
    "reference_source_field",
    "reference_start",
    "reference_end",
    "reference_context",
    "reference_relation",
    "orig_currency_raw",
    "orig_amount_raw",
    "fx_flag",
    "debit_raw",
    "debit",
    "credit_raw",
    "credit",
    "balance_raw",
    "balance",
    "canonical_amount",
]

SPEC_LEDGER_COMMON_COLUMNS = [
    "row_no",
    "gl_sheet_row",
    "journal_id_raw",
    "txn_date_raw",
    "txn_date",
    "description_raw",
    "account_code",
    "debit_raw",
    "debit",
    "credit_raw",
    "credit",
    "source_sheet",
    "source_row",
    "reference_raw",
    "reference_type",
    "reference_origin",
    "reference_rule_id",
    "reference_source_field",
    "reference_start",
    "reference_end",
    "reference_context",
    "reference_relation",
]

SPEC_LEDGER_BANK_COLUMNS = [
    *SPEC_LEDGER_COMMON_COLUMNS,
    "ti_description_raw",
    "ti_money_in_out_raw",
    "ti_counterparty_raw",
    "evidence_raw",
]

SPEC_LEDGER_CANONICAL_COLUMNS = [
    *SPEC_LEDGER_COMMON_COLUMNS,
    "canonical_amount",
]

SPEC_BANK_META_COLUMNS = [
    "profile_id",
    "account_label",
    "currency",
    "period_start",
    "period_end",
    "opening_balance",
    "closing_balance",
    "statement_total_in",
    "statement_total_out",
    "source_file_sha256",
]

SPEC_LEDGER_META_COLUMNS = [
    "workbook_file",
    "workbook_sha256",
    "account_code",
    "period_start",
    "period_end",
    "opening_balance",
    "closing_balance",
    "gl_rows_in_period",
]

REQUIRED_COLUMNS: dict[str, list[str]] = {
    BANK_CANONICAL_FILE: SPEC_BANK_CANONICAL_COLUMNS,
    LEDGER_BANK_FILE: SPEC_LEDGER_BANK_COLUMNS,
    LEDGER_CANONICAL_FILE: SPEC_LEDGER_CANONICAL_COLUMNS,
    LEDGER_META_FILE: SPEC_LEDGER_META_COLUMNS,
    BANK_META_FILE: SPEC_BANK_META_COLUMNS,
}

CHECK_IDS = (
    "V_ENCODING",
    "V_STRUCTURE",
    "V_AMOUNTS",
    "V_SINGLE_SIDED",
    "V_DATES",
    "V_CURRENCY",
    "V_BALANCES_PRESENT",
    "V_CONSISTENCY",
)

REASON_TO_CHECK = {
    "NOT_UTF8": "V_ENCODING",
    "MALFORMED_QUOTING": "V_STRUCTURE",
    "RAGGED_ROW": "V_STRUCTURE",
    "DUPLICATE_HEADER": "V_STRUCTURE",
    "MISSING_COLUMN": "V_STRUCTURE",
    "INVALID_AMOUNT_FORMAT": "V_AMOUNTS",
    "EXCESS_DECIMALS": "V_AMOUNTS",
    "NEGATIVE_AMOUNT": "V_AMOUNTS",
    "BOTH_SIDES_POPULATED": "V_SINGLE_SIDED",
    "NO_SIDE_POPULATED": "V_SINGLE_SIDED",
    "IMPOSSIBLE_DATE": "V_DATES",
    "OUT_OF_PERIOD": "V_DATES",
    "CURRENCY_MISSING": "V_CURRENCY",
    "CURRENCY_NOT_PKR": "V_CURRENCY",
    "CURRENCY_DECL_MISMATCH": "V_CURRENCY",
    "CURRENCY_UNDECLARED": "V_CURRENCY",
    "ROW_CURRENCY_NOT_PKR": "V_CURRENCY",
    "MISSING_OPENING": "V_BALANCES_PRESENT",
    "MISSING_CLOSING": "V_BALANCES_PRESENT",
    "COUNT_MISMATCH": "V_CONSISTENCY",
}


@dataclass
class ParsedRow:
    line_number: int
    fields: list[str]
    raw_text: str


@dataclass
class Reject:
    file: str
    row_number: int
    reason_code: str
    raw_row_text: str
    column: str = ""


def scan_strict_quoting(text: str) -> tuple[int, str] | None:
    start, unquoted, quoted, after_quote = range(4)
    state = start
    line = 1
    quote_start_line = 1
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch == "\n":
            line += 1
            if state != quoted:
                state = start
            i += 1
            continue
        if state == quoted:
            if ch == '"':
                if i + 1 < n and text[i + 1] == '"':
                    i += 2
                    continue
                state = after_quote
            i += 1
            continue
        if state == after_quote:
            if ch == ",":
                state = start
                i += 1
                continue
            if ch in ("\r", "\n"):
                if ch == "\r" and i + 1 < n and text[i + 1] == "\n":
                    i += 1
                state = start
                i += 1
                continue
            return line, "CHARACTERS_AFTER_CLOSING_QUOTE"
        if ch == '"':
            if state == unquoted:
                return line, "QUOTE_IN_UNQUOTED_FIELD"
            state = quoted
            quote_start_line = line
            i += 1
            continue
        if ch == ",":
            state = start
        elif ch == "\r":
            if i + 1 < n and text[i + 1] == "\n":
                i += 1
            state = start
        else:
            state = unquoted
        i += 1
    if state == quoted:
        return quote_start_line, "UNCLOSED_QUOTE"
    return None


def parse_csv_with_lines(text: str) -> tuple[list[ParsedRow], tuple[int, str] | None]:
    quoting_error = scan_strict_quoting(text)
    if quoting_error is not None:
        return [], quoting_error
    raw_lines = text.splitlines(keepends=True)
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    rows: list[ParsedRow] = []
    while True:
        start_line = reader.line_num
        try:
            fields = next(reader)
        except StopIteration:
            break
        except csv.Error as exc:
            return [], (start_line + 1, type(exc).__name__)
        end_line = reader.line_num
        raw_text = "".join(raw_lines[start_line:end_line]).rstrip("\r\n")
        rows.append(ParsedRow(line_number=start_line + 1, fields=fields, raw_text=raw_text))
    return rows, None


def classify_amount(raw: str, *, allow_blank: bool, allow_negative: bool) -> tuple[Decimal | None, str | None]:
    if raw == "":
        return (ZERO, None) if allow_blank else (None, "INVALID_AMOUNT_FORMAT")
    if raw != raw.strip() or any(ch.isspace() for ch in raw):
        return None, "INVALID_AMOUNT_FORMAT"
    body = raw
    negative = body.startswith("-")
    if negative:
        body = body[1:]
    elif body.startswith("+"):
        return None, "INVALID_AMOUNT_FORMAT"
    if not UNSIGNED_AMOUNT_BODY_RE.fullmatch(body) or "." not in body:
        return None, "INVALID_AMOUNT_FORMAT"
    decimals = len(body.split(".", 1)[1])
    if decimals > 2:
        return None, "EXCESS_DECIMALS"
    if decimals < 2:
        return None, "INVALID_AMOUNT_FORMAT"
    if negative and not allow_negative:
        return None, "NEGATIVE_AMOUNT"
    try:
        value = Decimal(raw)
    except InvalidOperation:
        return None, "INVALID_AMOUNT_FORMAT"
    if not value.is_finite() or value.as_tuple().exponent != -2:
        return None, "INVALID_AMOUNT_FORMAT"
    return value, None


def parse_iso_calendar_date(raw: str) -> date | None:
    if not ISO_DATE_RE.fullmatch(raw):
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _load_json_file(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        loaded = json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return loaded if isinstance(loaded, dict) else None


def load_currency_declaration(
    run_dir: Path,
    intake_manifest: dict[str, Any],
    profile_id: str,
) -> tuple[dict[str, str] | None, dict[str, Any]]:
    record = next(
        (item for item in intake_manifest.get("files", []) if item.get("role") == "currency_declaration"),
        None,
    )
    info: dict[str, Any] = {
        "supplied": record is not None,
        "sha256": record.get("sha256") if record else None,
        "signed": False,
        "declaration_currency": "",
        "error": None,
    }
    if record is None:
        info["error"] = "DECLARATION_NOT_SUPPLIED"
        return None, info

    copy_path = run_dir / str(record.get("copy_path", ""))
    if not copy_path.is_file():
        info["error"] = "DECLARATION_COPY_MISSING"
        return None, info
    raw = copy_path.read_bytes()
    if sha256_bytes(raw) != record.get("sha256"):
        info["error"] = "DECLARATION_HASH_MISMATCH"
        return None, info
    if raw.startswith(UTF8_BOM):
        info["error"] = "DECLARATION_BOM_NOT_ALLOWED"
        return None, info
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        info["error"] = "DECLARATION_NOT_UTF8"
        return None, info

    rows, error = parse_csv_with_lines(text)
    if error is not None or not rows:
        info["error"] = "DECLARATION_MALFORMED"
        return None, info
    header = rows[0].fields
    if len(set(header)) != len(header) or any(col not in header for col in DECLARATION_COLUMNS):
        info["error"] = "DECLARATION_HEADER_INVALID"
        return None, info

    matches: list[dict[str, str]] = []
    for parsed in rows[1:]:
        if len(parsed.fields) != len(header):
            info["error"] = "DECLARATION_RAGGED_ROW"
            return None, info
        row = dict(zip(header, parsed.fields))
        if row["profile_id"] == profile_id:
            matches.append(row)

    if len(matches) != 1:
        info["error"] = "DECLARATION_PROFILE_MISSING_OR_DUPLICATE"
        return None, info

    declared = matches[0]
    info["declaration_currency"] = declared["currency"]
    if (
        not declared["declared_by"].strip()
        or not declared["declared_on"].strip()
        or parse_iso_calendar_date(declared["declared_on"].strip()) is None
    ):
        info["error"] = "DECLARATION_UNSIGNED"
        return None, info

    info["signed"] = True
    info["error"] = None
    return declared, info


def run_validation(*, run_dir: Path, profile: BankProfile) -> tuple[str, dict[str, str], dict[str, Any]]:
    out_dir = run_dir / "04_validate"
    out_dir.mkdir(parents=True, exist_ok=True)

    checks: dict[str, dict[str, Any]] = {
        cid: {"status": "PASS", "reasons": [], "counts_by_reason": {}, "details": []} for cid in CHECK_IDS
    }
    rejects: list[Reject] = []

    def add_reject(
        rel_file: str,
        row_number: int,
        reason_code: str,
        raw_row_text: str,
        *,
        column: str = "",
    ) -> None:
        check_id = REASON_TO_CHECK[reason_code]
        rejects.append(
            Reject(
                file=rel_file,
                row_number=row_number,
                reason_code=reason_code,
                raw_row_text=raw_row_text,
                column=column,
            )
        )
        check = checks[check_id]
        check["status"] = "FAIL"
        check["counts_by_reason"][reason_code] = check["counts_by_reason"].get(reason_code, 0) + 1
        check["details"].append(
            {"file": rel_file, "row_number": row_number, "column": column, "reason_code": reason_code}
        )

    intake_manifest = _load_json_file(run_dir / "01_intake" / "manifest.json") or {}
    convert_report = _load_json_file(run_dir / "03_convert" / "convert_report.json")
    extraction_report = _load_json_file(run_dir / "02_extract" / "extraction_report.json")

    rows_by_file: dict[str, list[dict[str, str]]] = {}
    line_by_file: dict[str, list[int]] = {}
    raw_by_file: dict[str, list[str]] = {}
    parsed_ok: dict[str, bool] = {}
    input_info: dict[str, Any] = {}

    for rel_file, required in REQUIRED_COLUMNS.items():
        path = run_dir / rel_file
        parsed_ok[rel_file] = False
        if not path.is_file():
            input_info[rel_file] = {"present": False, "sha256": None, "rows": 0}
            for col in required:
                add_reject(rel_file, 1, "MISSING_COLUMN", "", column=col)
            rows_by_file[rel_file] = []
            line_by_file[rel_file] = []
            raw_by_file[rel_file] = []
            continue

        raw = path.read_bytes()
        info: dict[str, Any] = {"present": True, "sha256": sha256_bytes(raw), "rows": 0}
        input_info[rel_file] = info
        raw_lines = raw.split(b"\n")

        if raw.startswith(UTF8_BOM):
            add_reject(rel_file, 1, "NOT_UTF8", raw_lines[0].decode("utf-8", errors="replace"))
            rows_by_file[rel_file] = []
            line_by_file[rel_file] = []
            raw_by_file[rel_file] = []
            continue

        try:
            text = raw.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            line_no = raw[: exc.start].count(b"\n") + 1
            raw_line = raw_lines[line_no - 1].decode("utf-8", errors="replace") if line_no <= len(raw_lines) else ""
            add_reject(rel_file, line_no, "NOT_UTF8", raw_line)
            rows_by_file[rel_file] = []
            line_by_file[rel_file] = []
            raw_by_file[rel_file] = []
            continue

        parsed, quoting_error = parse_csv_with_lines(text)
        if quoting_error is not None:
            err_line, _ = quoting_error
            text_lines = text.splitlines()
            raw_line = text_lines[err_line - 1] if 0 < err_line <= len(text_lines) else ""
            add_reject(rel_file, err_line, "MALFORMED_QUOTING", raw_line)
            rows_by_file[rel_file] = []
            line_by_file[rel_file] = []
            raw_by_file[rel_file] = []
            continue

        if not parsed:
            for col in required:
                add_reject(rel_file, 1, "MISSING_COLUMN", "", column=col)
            rows_by_file[rel_file] = []
            line_by_file[rel_file] = []
            raw_by_file[rel_file] = []
            continue

        header = parsed[0].fields
        header_counts = Counter(header)
        for name, count in sorted(header_counts.items()):
            if count > 1:
                add_reject(rel_file, 1, "DUPLICATE_HEADER", parsed[0].raw_text, column=name)
        for col in required:
            if col not in header_counts:
                add_reject(rel_file, 1, "MISSING_COLUMN", parsed[0].raw_text, column=col)

        unique_index = {name: idx for idx, name in enumerate(header) if header_counts[name] == 1}
        dict_rows: list[dict[str, str]] = []
        line_numbers: list[int] = []
        raw_texts: list[str] = []
        for row in parsed[1:]:
            if len(row.fields) != len(header):
                add_reject(rel_file, row.line_number, "RAGGED_ROW", row.raw_text)
                continue
            dict_rows.append({name: row.fields[idx] for name, idx in unique_index.items()})
            line_numbers.append(row.line_number)
            raw_texts.append(row.raw_text)

        info["rows"] = len(dict_rows)
        rows_by_file[rel_file] = dict_rows
        line_by_file[rel_file] = line_numbers
        raw_by_file[rel_file] = raw_texts
        parsed_ok[rel_file] = True

    def row_at(rel_file: str, index: int) -> tuple[int, str]:
        lines = line_by_file.get(rel_file, [])
        raws = raw_by_file.get(rel_file, [])
        if index < len(lines):
            return lines[index], raws[index]
        if lines:
            return lines[-1], raws[-1]
        return 1, ""

    def meta_period(rel_file: str) -> tuple[date | None, date | None]:
        metas = rows_by_file.get(rel_file, [])
        if not metas:
            return None, None
        meta = metas[0]
        line_no, raw_text = row_at(rel_file, 0)
        start = parse_iso_calendar_date(meta.get("period_start", ""))
        end = parse_iso_calendar_date(meta.get("period_end", ""))
        if start is None:
            add_reject(rel_file, line_no, "IMPOSSIBLE_DATE", raw_text, column="period_start")
        if end is None:
            add_reject(rel_file, line_no, "IMPOSSIBLE_DATE", raw_text, column="period_end")
        if start is not None and end is not None and start > end:
            add_reject(rel_file, line_no, "IMPOSSIBLE_DATE", raw_text, column="period_start")
            return None, None
        return start, end

    bank_period = meta_period(BANK_META_FILE)
    ledger_period = meta_period(LEDGER_META_FILE)

    row_schemas = (
        (BANK_CANONICAL_FILE, True, bank_period),
        (LEDGER_BANK_FILE, False, ledger_period),
        (LEDGER_CANONICAL_FILE, False, ledger_period),
    )
    for rel_file, is_bank, (period_start, period_end) in row_schemas:
        for idx, row in enumerate(rows_by_file.get(rel_file, [])):
            line_no, raw_text = row_at(rel_file, idx)
            parsed_amounts: dict[str, Decimal | None] = {}
            for col, allow_blank, allow_negative in (
                ("debit", True, False),
                ("credit", True, False),
                ("canonical_amount", False, True),
                ("balance", True, True),
            ):
                if col not in row:
                    continue
                if col == "balance" and not is_bank:
                    continue
                value, error = classify_amount(row[col], allow_blank=allow_blank, allow_negative=allow_negative)
                if error is not None:
                    add_reject(rel_file, line_no, error, raw_text, column=col)
                parsed_amounts[col] = value

            debit = parsed_amounts.get("debit")
            credit = parsed_amounts.get("credit")
            if debit is not None and credit is not None:
                if debit != ZERO and credit != ZERO:
                    add_reject(rel_file, line_no, "BOTH_SIDES_POPULATED", raw_text)
                elif debit == ZERO and credit == ZERO:
                    add_reject(rel_file, line_no, "NO_SIDE_POPULATED", raw_text)

            txn_date = parse_iso_calendar_date(row.get("txn_date", ""))
            if txn_date is None:
                add_reject(rel_file, line_no, "IMPOSSIBLE_DATE", raw_text, column="txn_date")
            elif period_start is not None and period_end is not None:
                if txn_date < period_start or txn_date > period_end:
                    add_reject(rel_file, line_no, "OUT_OF_PERIOD", raw_text, column="txn_date")

            value_date_raw = row.get("value_date", "")
            if is_bank and value_date_raw and parse_iso_calendar_date(value_date_raw) is None:
                add_reject(rel_file, line_no, "IMPOSSIBLE_DATE", raw_text, column="value_date")

            if is_bank:
                for cur_col in PER_ROW_CURRENCY_COLUMNS:
                    if cur_col in row and row[cur_col] != "" and row[cur_col] != "PKR":
                        add_reject(rel_file, line_no, "ROW_CURRENCY_NOT_PKR", raw_text, column=cur_col)

    bank_metas = rows_by_file.get(BANK_META_FILE, [])
    ledger_metas = rows_by_file.get(LEDGER_META_FILE, [])

    for rel_file, metas in ((BANK_META_FILE, bank_metas), (LEDGER_META_FILE, ledger_metas)):
        if len(metas) > 1:
            add_reject(rel_file, row_at(rel_file, 1)[0], "COUNT_MISMATCH", row_at(rel_file, 1)[1])
        meta = metas[0] if metas else {}
        line_no, raw_text = row_at(rel_file, 0)
        for col, reason in (("opening_balance", "MISSING_OPENING"), ("closing_balance", "MISSING_CLOSING")):
            raw_val = meta.get(col, "")
            if raw_val.strip() == "":
                add_reject(rel_file, line_no, reason, raw_text, column=col)
            else:
                _, error = classify_amount(raw_val, allow_blank=False, allow_negative=True)
                if error is not None:
                    add_reject(rel_file, line_no, error, raw_text, column=col)

    if bank_metas:
        bank_meta = bank_metas[0]
        bank_line, bank_raw = row_at(BANK_META_FILE, 0)
        for col in ("statement_total_in", "statement_total_out"):
            if col in bank_meta:
                _, error = classify_amount(bank_meta[col], allow_blank=True, allow_negative=False)
                if error is not None:
                    add_reject(BANK_META_FILE, bank_line, error, bank_raw, column=col)
        meta_currency = bank_meta.get("currency", "")
        meta_profile_id = bank_meta.get("profile_id") or profile.profile_id
    else:
        bank_line, bank_raw = row_at(BANK_META_FILE, 0)
        meta_currency = ""
        meta_profile_id = profile.profile_id

    if meta_currency == "":
        add_reject(BANK_META_FILE, bank_line, "CURRENCY_MISSING", bank_raw, column="currency")
    elif meta_currency != "PKR":
        add_reject(BANK_META_FILE, bank_line, "CURRENCY_NOT_PKR", bank_raw, column="currency")

    declaration, decl_info = load_currency_declaration(run_dir, intake_manifest, meta_profile_id)
    decl_info["meta_currency"] = meta_currency
    if declaration is None:
        add_reject(BANK_META_FILE, bank_line, "CURRENCY_UNDECLARED", bank_raw, column="currency")
    elif meta_currency and declaration["currency"] != meta_currency:
        add_reject(BANK_META_FILE, bank_line, "CURRENCY_DECL_MISMATCH", bank_raw, column="currency")

    n_bank = len(rows_by_file.get(BANK_CANONICAL_FILE, []))
    n_ledger_bank = len(rows_by_file.get(LEDGER_BANK_FILE, []))
    n_ledger_canonical = len(rows_by_file.get(LEDGER_CANONICAL_FILE, []))

    if parsed_ok.get(LEDGER_BANK_FILE) and parsed_ok.get(LEDGER_CANONICAL_FILE):
        if n_ledger_bank != n_ledger_canonical:
            line_no, raw_text = row_at(LEDGER_CANONICAL_FILE, 0)
            add_reject(LEDGER_CANONICAL_FILE, line_no, "COUNT_MISMATCH", raw_text)

    if parsed_ok.get(LEDGER_META_FILE) and parsed_ok.get(LEDGER_BANK_FILE):
        if ledger_metas:
            line_no, raw_text = row_at(LEDGER_META_FILE, 0)
            gl_rows_raw = ledger_metas[0].get("gl_rows_in_period", "")
            if not gl_rows_raw.isdigit() or int(gl_rows_raw) != n_ledger_bank:
                add_reject(LEDGER_META_FILE, line_no, "COUNT_MISMATCH", raw_text, column="gl_rows_in_period")
        else:
            add_reject(LEDGER_META_FILE, 1, "COUNT_MISMATCH", "", column="gl_rows_in_period")

    if parsed_ok.get(BANK_CANONICAL_FILE) and parsed_ok.get(LEDGER_BANK_FILE):
        if convert_report is None or not isinstance(convert_report.get("counts"), dict):
            add_reject("03_convert/convert_report.json", 1, "COUNT_MISMATCH", "")
        else:
            counts = convert_report["counts"]
            if counts.get("bank_rows") != n_bank:
                add_reject(BANK_CANONICAL_FILE, 1, "COUNT_MISMATCH", "")
            if counts.get("ledger_rows") != n_ledger_bank:
                line_no, raw_text = row_at(LEDGER_BANK_FILE, 0)
                add_reject(LEDGER_BANK_FILE, line_no, "COUNT_MISMATCH", raw_text)

    if parsed_ok.get(BANK_CANONICAL_FILE) and extraction_report is not None:
        ext_counts = extraction_report.get("counts")
        if not isinstance(ext_counts, dict) or ext_counts.get("rows") != n_bank:
            add_reject(BANK_CANONICAL_FILE, 1, "COUNT_MISMATCH", "")

    control = intake_manifest.get("control")
    if parsed_ok.get(BANK_CANONICAL_FILE) and isinstance(control, dict) and "row_count" in control:
        if control["row_count"] != n_bank:
            add_reject(BANK_CANONICAL_FILE, 1, "COUNT_MISMATCH", "")

    for check in checks.values():
        check["reasons"] = sorted(check["counts_by_reason"])
        check["counts_by_reason"] = dict(sorted(check["counts_by_reason"].items()))

    rejects.sort(key=lambda r: (r.file, r.row_number, r.reason_code, r.column))
    by_reason: dict[str, int] = {}
    for reject in rejects:
        by_reason[reject.reason_code] = by_reason.get(reject.reason_code, 0) + 1

    status = "FAIL" if rejects else "PASS"
    headline = "REJECTED" if rejects else "READY_FOR_APPROVAL"
    report = {
        "stage": "04_validate",
        "status": status,
        "headline": headline,
        "exit_code": 2 if rejects else 0,
        "profile_id": profile.profile_id,
        "failure_returns_to": "03_convert" if rejects else None,
        "row_number_convention": "1-based physical line number in the CSV file (header = 1)",
        "inputs": input_info,
        "currency_declaration": decl_info,
        "counts": {
            "files_checked": len(REQUIRED_COLUMNS),
            "bank_rows": n_bank,
            "ledger_bank_rows": n_ledger_bank,
            "ledger_canonical_rows": n_ledger_canonical,
            "rejected_rows": len(rejects),
        },
        "checks": checks,
        "rejections": {
            "total": len(rejects),
            "by_reason": dict(sorted(by_reason.items())),
        },
    }

    hashes = {
        "04_validate/reject_report.csv": write_csv(
            out_dir / "reject_report.csv",
            REJECT_REPORT_COLUMNS,
            [
                {
                    "file": r.file,
                    "row_number": str(r.row_number),
                    "reason_code": r.reason_code,
                    "raw_row_text": r.raw_row_text,
                }
                for r in rejects
            ],
        ),
        "04_validate/validation_report.json": write_json(out_dir / "validation_report.json", report),
    }
    return status, hashes, report
