from __future__ import annotations

import csv
import json
import re
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from .extract import DocumentExtraction
from .ledger import LedgerResult, load_and_validate_ledger, make_log_entry
from .profiles import BankProfile
from .util import format_decimal, mask_narration, write_csv, write_json

VALID_TI_RULES = ("counterleg", "strict")
INTERNAL_LEDGER_COMPACT_NAMES = frozenset(
    {
        "journalid",
        "journalidraw",
        "sourcerow",
        "glsheetrow",
        "rowno",
        "accountcode",
    }
)

REFERENCE_COLUMNS = (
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
)

LEDGER_BANK_COLUMNS = [
    "row_no",
    "gl_sheet_row",
    "journal_id_raw",
    "txn_date_raw",
    "txn_date",
    "description_raw",
    "description_masked",
    "account_code",
    "debit_raw",
    "debit",
    "credit_raw",
    "credit",
    "source_sheet",
    "source_row",
    "ti_sheet_row",
    "ti_account_code",
    "ti_description_raw",
    "ti_money_in_out_raw",
    "ti_counterparty_raw",
    "evidence_raw",
    "evidence_masked",
    *REFERENCE_COLUMNS,
    "link_type",
    "link_tag",
    "row_status",
    "reject_reasons",
]

LEDGER_CANONICAL_COLUMNS = [
    "row_no",
    "gl_sheet_row",
    "journal_id_raw",
    "txn_date_raw",
    "txn_date",
    "description_raw",
    "description_masked",
    "account_code",
    "debit_raw",
    "debit",
    "credit_raw",
    "credit",
    "canonical_amount",
    "source_sheet",
    "source_row",
    "ti_sheet_row",
    "ti_account_code",
    *REFERENCE_COLUMNS,
    "link_type",
    "link_tag",
    "row_status",
    "reject_reasons",
]

BANK_CANONICAL_COLUMNS = [
    "row_no",
    "source_page",
    "source_line",
    "txn_date_raw",
    "txn_date",
    "value_date_raw",
    "value_date",
    "description_raw",
    "description_masked",
    *REFERENCE_COLUMNS,
    "debit_raw",
    "debit",
    "credit_raw",
    "credit",
    "balance_raw",
    "balance",
    "computed_balance",
    "canonical_amount",
    "orig_currency_raw",
    "orig_amount_raw",
    "fx_flag",
    "row_status",
]

LEDGER_META_COLUMNS = [
    "workbook_file",
    "workbook_sha256",
    "account_code",
    "period_start",
    "period_end",
    "opening_balance",
    "closing_balance",
    "gl_rows_in_period",
]

CONVERSION_LOG_COLUMNS = [
    "seq",
    "side",
    "row_no",
    "source_locator",
    "field",
    "change_type",
    "raw_value",
    "parsed_value",
    "raw_masked",
    "parsed_masked",
    "difference",
    "status",
]


class ConfigInvalidError(Exception):
    code = "CONFIG_INVALID"

    def __init__(self, detail: str) -> None:
        super().__init__(f"{self.code}: {detail}")
        self.detail = detail


@dataclass(frozen=True)
class ConversionConfig:
    ti_rule: str = "counterleg"
    ledger_reference_source_field: str = ""
    ledger_reference_rule_id: str = ""
    ledger_reference_pattern: str = ""


def _is_internal_ledger_identifier(field_name: str) -> bool:
    compact = re.sub(r"[\s_\-]+", "", field_name.strip().lower())
    return compact in INTERNAL_LEDGER_COMPACT_NAMES


def build_conversion_config(
    *,
    ti_rule: str | None = None,
    config_path: Path | None = None,
    profile: BankProfile,
) -> ConversionConfig:
    raw: dict[str, Any] = {}
    if config_path is not None:
        if not config_path.is_file():
            raise ConfigInvalidError(f"Configuration file not found: {config_path.name}")
        try:
            loaded = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ConfigInvalidError("Configuration file is not valid UTF-8 JSON") from exc
        if not isinstance(loaded, dict):
            raise ConfigInvalidError("Configuration root must be a JSON object")
        raw = loaded

    rule_cfg = raw.get("ledger_reference_rule")
    if rule_cfg is not None and not isinstance(rule_cfg, dict):
        raise ConfigInvalidError("ledger_reference_rule must be an object")

    ref_field = str(
        raw.get(
            "ledger_reference_source_field",
            raw.get("reference_source_field", (rule_cfg or {}).get("source_field", profile.ledger_reference_source_field)),
        )
        or ""
    ).strip()
    ref_rule_id = str(
        raw.get("ledger_reference_rule_id", (rule_cfg or {}).get("rule_id", profile.ledger_reference_rule_id)) or ""
    ).strip()
    ref_pattern = str(raw.get("ledger_reference_pattern", (rule_cfg or {}).get("pattern", "")) or "")

    resolved_ti_rule = ti_rule or str(raw.get("ti_rule") or "counterleg")
    if resolved_ti_rule not in VALID_TI_RULES:
        raise ConfigInvalidError(f"Unknown ti_rule {resolved_ti_rule!r}; expected one of {VALID_TI_RULES}")

    if ref_field:
        if _is_internal_ledger_identifier(ref_field):
            raise ConfigInvalidError(
                f"internal ledger identifier used as a reference ({ref_field}); nothing extracted or matched"
            )
        raise ConfigInvalidError(
            "PD-16 ledger reference rules are not approved in this build (option A: no references)"
        )
    if ref_pattern:
        try:
            re.compile(ref_pattern)
        except re.error as exc:
            raise ConfigInvalidError(f"Invalid ledger reference pattern: {exc}") from exc

    return ConversionConfig(
        ti_rule=resolved_ti_rule,
        ledger_reference_source_field=ref_field,
        ledger_reference_rule_id=ref_rule_id,
        ledger_reference_pattern=ref_pattern,
    )


def _blank_references(row: dict[str, str]) -> dict[str, str]:
    for col in REFERENCE_COLUMNS:
        row[col] = ""
    return row


def _read_csv_rows(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def build_bank_canonical(
    bank_rows: list[dict[str, str]],
    doc: DocumentExtraction | None,
) -> tuple[list[dict[str, str]], list[dict[str, Any]], dict[str, Decimal]]:
    canonical: list[dict[str, str]] = []
    log: list[dict[str, Any]] = []
    sum_debits = Decimal("0.00")
    sum_credits = Decimal("0.00")

    doc_by_row = {r.row_no: r for r in doc.rows} if doc is not None else {}

    for index, src in enumerate(bank_rows, start=1):
        row_no = int(src.get("row_no") or index)
        debit = Decimal(src["debit"] or "0.00")
        credit = Decimal(src["credit"] or "0.00")
        canonical_amount = credit - debit
        sum_debits += debit
        sum_credits += credit

        out = _blank_references(
            {
                "row_no": str(row_no),
                "source_page": src.get("source_page") or src.get("page", ""),
                "source_line": src.get("source_line") or src.get("line", ""),
                "txn_date_raw": src.get("txn_date_raw", ""),
                "txn_date": src.get("txn_date") or src.get("date", ""),
                "value_date_raw": src.get("value_date_raw", ""),
                "value_date": src.get("value_date", ""),
                "description_raw": src.get("description_raw", ""),
                "description_masked": mask_narration(src.get("description_raw", "")),
                "debit_raw": src.get("debit_raw", ""),
                "debit": format_decimal(debit),
                "credit_raw": src.get("credit_raw", ""),
                "credit": format_decimal(credit),
                "balance_raw": src.get("balance_raw", ""),
                "balance": src.get("stated_balance", ""),
                "computed_balance": src.get("computed_balance", ""),
                "canonical_amount": format_decimal(canonical_amount),
                "orig_currency_raw": src.get("orig_currency_raw", ""),
                "orig_amount_raw": src.get("orig_amount_raw", ""),
                "fx_flag": src.get("fx_flag", "0"),
                "row_status": "OK" if not src.get("errors") else "REJECTED",
            }
        )
        canonical.append(out)

        ext_row = doc_by_row.get(row_no)
        if ext_row is not None and len(ext_row.narration_segments) > 1:
            segments = sorted(ext_row.narration_segments, key=lambda seg: (seg[0], seg[1]))
            for seg_index, (seg_page, _seg_top, seg_text) in enumerate(segments[1:], start=2):
                if not seg_text:
                    continue
                cross_page = seg_page != ext_row.page
                log.append(
                    make_log_entry(
                        side="bank",
                        row_no=row_no,
                        source_locator=(
                            f"page {seg_page} -> page {ext_row.page} line {ext_row.source_line} "
                            f"(segment {seg_index}/{len(segments)}, cross_page={cross_page})"
                        ),
                        field_name="description_raw",
                        change_type="NARRATION_JOIN_CROSS_PAGE" if cross_page else "NARRATION_JOIN",
                        raw_value=seg_text,
                        parsed_value=ext_row.narration_raw,
                    )
                )

    totals = {
        "sum_debits": sum_debits,
        "sum_credits": sum_credits,
        "movement": sum_credits - sum_debits,
        "canonical_sum": sum((Decimal(r["canonical_amount"]) for r in canonical), Decimal("0.00")),
    }
    return canonical, log, totals


def _ledger_bank_row(row: Any) -> dict[str, str]:
    return _blank_references(
        {
            "row_no": str(row.row_no),
            "gl_sheet_row": str(row.gl_sheet_row),
            "journal_id_raw": row.journal_id_raw,
            "txn_date_raw": row.txn_date_raw,
            "txn_date": row.txn_date,
            "description_raw": row.description_raw,
            "description_masked": mask_narration(row.description_raw),
            "account_code": row.account_code,
            "debit_raw": row.debit_raw,
            "debit": format_decimal(row.debit),
            "credit_raw": row.credit_raw,
            "credit": format_decimal(row.credit),
            "source_sheet": row.source_sheet,
            "source_row": row.source_row,
            "ti_sheet_row": row.ti_sheet_row,
            "ti_account_code": row.ti_account_code,
            "ti_description_raw": row.ti_description_raw,
            "ti_money_in_out_raw": row.ti_money_in_out_raw,
            "ti_counterparty_raw": row.ti_counterparty_raw,
            "evidence_raw": row.evidence_raw,
            "evidence_masked": mask_narration(row.evidence_raw),
            "link_type": row.link_type,
            "link_tag": row.link_tag,
            "row_status": row.row_status,
            "reject_reasons": ";".join(row.reject_reasons),
        }
    )


def _ledger_canonical_row(row: Any) -> dict[str, str]:
    return _blank_references(
        {
            "row_no": str(row.row_no),
            "gl_sheet_row": str(row.gl_sheet_row),
            "journal_id_raw": row.journal_id_raw,
            "txn_date_raw": row.txn_date_raw,
            "txn_date": row.txn_date,
            "description_raw": row.description_raw,
            "description_masked": mask_narration(row.description_raw),
            "account_code": row.account_code,
            "debit_raw": row.debit_raw,
            "debit": format_decimal(row.debit),
            "credit_raw": row.credit_raw,
            "credit": format_decimal(row.credit),
            "canonical_amount": format_decimal(row.movement),
            "source_sheet": row.source_sheet,
            "source_row": row.source_row,
            "ti_sheet_row": row.ti_sheet_row,
            "ti_account_code": row.ti_account_code,
            "link_type": row.link_type,
            "link_tag": row.link_tag,
            "row_status": row.row_status,
            "reject_reasons": ";".join(row.reject_reasons),
        }
    )


def run_conversion(
    *,
    run_dir: Path,
    ledger_copy: Path,
    ledger_original_name: str,
    ledger_sha256: str,
    bank_statement_csv: Path | None,
    bank_meta_csv: Path | None,
    bank_doc: DocumentExtraction | None,
    profile: BankProfile,
    period_start: str,
    period_end: str,
    config: ConversionConfig,
) -> tuple[str, dict[str, str], dict[str, Any]]:
    out_dir = run_dir / "03_convert"
    out_dir.mkdir(parents=True, exist_ok=True)

    ledger: LedgerResult = load_and_validate_ledger(
        ledger_copy,
        original_name=ledger_original_name,
        expected_sha256=ledger_sha256,
        profile=profile,
        period_start=period_start,
        period_end=period_end,
        active_ti_rule=config.ti_rule,
    )

    if bank_statement_csv is not None and bank_statement_csv.is_file():
        stage2_rows = _read_csv_rows(bank_statement_csv)
        bank_canonical, bank_log, bank_totals = build_bank_canonical(stage2_rows, bank_doc)
        bank_rows_in = len(stage2_rows)
    else:
        bank_canonical, bank_log, bank_totals = build_bank_canonical([], None)
        bank_rows_in = 0

    bank_opening: Decimal | None = None
    bank_closing: Decimal | None = None
    if bank_meta_csv is not None and bank_meta_csv.is_file():
        meta_rows = _read_csv_rows(bank_meta_csv)
        if meta_rows:
            bank_opening = Decimal(meta_rows[0]["opening_balance"]) if meta_rows[0]["opening_balance"] else None
            bank_closing = Decimal(meta_rows[0]["closing_balance"]) if meta_rows[0]["closing_balance"] else None

    ledger_bank_rows = [_ledger_bank_row(r) for r in ledger.rows]
    ledger_canonical_rows = [_ledger_canonical_row(r) for r in ledger.rows]
    ledger_canonical_sum = sum((Decimal(r["canonical_amount"]) for r in ledger_canonical_rows), Decimal("0.00"))

    bank_footing_ok = (
        bank_opening is None
        or bank_closing is None
        or (bank_opening + bank_totals["movement"] == bank_closing and bank_totals["canonical_sum"] == bank_totals["movement"])
    )
    ledger_footing_ok = (
        ledger.opening_balance + ledger.movement == ledger.closing_balance
        and ledger_canonical_sum == ledger.movement
    )
    signs_ok = bank_footing_ok and ledger_footing_ok
    checks = dict(ledger.checks)
    checks["CANONICAL_SIGNS"] = {
        "status": "PASS" if signs_ok else "FAIL",
        "bank_movement": format_decimal(bank_totals["movement"]),
        "bank_canonical_sum": format_decimal(bank_totals["canonical_sum"]),
        "ledger_movement": format_decimal(ledger.movement),
        "ledger_canonical_sum": format_decimal(ledger_canonical_sum),
    }

    completeness_ok = (
        len(ledger.rows) == len(ledger_bank_rows) == len(ledger_canonical_rows)
        and len(ledger_bank_rows) == int(checks["L02_EXTRACTION"].get("pass1", {}).get("row_count", -1))
        and len(bank_canonical) == bank_rows_in
        and ledger.sum_debits == sum((Decimal(r["debit"]) for r in ledger_bank_rows), Decimal("0.00"))
        and ledger.sum_credits == sum((Decimal(r["credit"]) for r in ledger_bank_rows), Decimal("0.00"))
    )
    checks["COMPLETENESS"] = {
        "status": "PASS" if completeness_ok else "FAIL",
        "ledger_rows_in": int(checks["L02_EXTRACTION"].get("pass1", {}).get("row_count", 0)),
        "ledger_bank_rows_out": len(ledger_bank_rows),
        "ledger_canonical_rows_out": len(ledger_canonical_rows),
        "bank_rows_in": bank_rows_in,
        "bank_canonical_rows_out": len(bank_canonical),
    }

    opening_info: dict[str, Any] = {"gate": False, "note": "Information only; opening agreement is a stage 07 control"}
    if bank_opening is not None:
        opening_info = {
            **opening_info,
            "bank_opening_balance": format_decimal(bank_opening),
            "ledger_opening_balance": format_decimal(ledger.opening_balance),
            "difference": format_decimal(ledger.opening_balance - bank_opening),
            "equal": ledger.opening_balance == bank_opening,
        }
    checks["L03_OPENING_TB"]["bank_opening_comparison_info"] = opening_info

    combined_log = [*bank_log, *ledger.log_entries]
    for seq, entry in enumerate(combined_log, start=1):
        entry["seq"] = str(seq)

    status = "PASS" if all(c["status"] == "PASS" for c in checks.values()) else "FAIL"
    report = {
        "stage": "03_convert",
        "status": status,
        "profile_id": profile.profile_id,
        "gl_code": profile.gl_code,
        "ti_rule": config.ti_rule,
        "reference_policy": "PD-16_OPTION_A_NONE",
        "workbook": {
            "file": ledger.workbook_file,
            "sha256": ledger.workbook_sha256,
            "sheets_present": ledger.sheets_present,
            "opening_balance_control_sheet": "PRESENT" if "Opening Balance Control" in ledger.sheets_present else "ABSENT",
        },
        "counts": {
            "bank_rows": len(bank_canonical),
            "ledger_rows": len(ledger.rows),
            "transfer_counterlegs": ledger.transfer_counterlegs,
            "non_ti_rows": ledger.non_ti_rows,
        },
        "totals": {
            "bank": {
                "opening_balance": format_decimal(bank_opening),
                "closing_balance": format_decimal(bank_closing),
                "total_debits": format_decimal(bank_totals["sum_debits"]),
                "total_credits": format_decimal(bank_totals["sum_credits"]),
                "movement": format_decimal(bank_totals["movement"]),
            },
            "ledger": {
                "opening_balance": format_decimal(ledger.opening_balance),
                "closing_balance": format_decimal(ledger.closing_balance),
                "total_debits": format_decimal(ledger.sum_debits),
                "total_credits": format_decimal(ledger.sum_credits),
                "movement": format_decimal(ledger.movement),
                "trial_balance_net": checks["L03_OPENING_TB"]["trial_balance_net"],
                "trial_balance_difference": checks["L03_OPENING_TB"]["difference"],
            },
        },
        "checks": checks,
        "rejections": {
            "total_rows_rejected": len(ledger.rejected_rows),
            "by_reason": ledger.rejections_by_reason,
            "rows": ledger.rejected_rows,
        },
        "conversion_log_entries": len(combined_log),
    }

    hashes: dict[str, str] = {}
    hashes["03_convert/ledger_bank.csv"] = write_csv(out_dir / "ledger_bank.csv", LEDGER_BANK_COLUMNS, ledger_bank_rows)
    meta_row = {
        "workbook_file": ledger.workbook_file,
        "workbook_sha256": ledger.workbook_sha256,
        "account_code": profile.gl_code,
        "period_start": period_start,
        "period_end": period_end,
        "opening_balance": format_decimal(ledger.opening_balance),
        "closing_balance": format_decimal(ledger.closing_balance),
        "gl_rows_in_period": str(len(ledger.rows)),
    }
    hashes["03_convert/ledger_meta.csv"] = write_csv(out_dir / "ledger_meta.csv", LEDGER_META_COLUMNS, [meta_row])
    hashes["03_convert/bank_canonical.csv"] = write_csv(
        out_dir / "bank_canonical.csv", BANK_CANONICAL_COLUMNS, bank_canonical
    )
    hashes["03_convert/ledger_canonical.csv"] = write_csv(
        out_dir / "ledger_canonical.csv", LEDGER_CANONICAL_COLUMNS, ledger_canonical_rows
    )
    hashes["03_convert/conversion_log.csv"] = write_csv(
        out_dir / "conversion_log.csv", CONVERSION_LOG_COLUMNS, combined_log
    )
    hashes["03_convert/convert_report.json"] = write_json(out_dir / "convert_report.json", report)
    return status, hashes, report
