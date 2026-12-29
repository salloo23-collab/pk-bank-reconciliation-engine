from __future__ import annotations

import csv
import io
from pathlib import Path
from typing import Any, Callable

from hmb_engine.convert import (
    BANK_CANONICAL_COLUMNS,
    LEDGER_BANK_COLUMNS,
    LEDGER_CANONICAL_COLUMNS,
    LEDGER_META_COLUMNS,
    REFERENCE_COLUMNS,
)
from hmb_engine.extract import BANK_META_COLUMNS
from hmb_engine.gate import RunLog, load_run_manifest, save_run_manifest
from hmb_engine.util import csv_bytes, sha256_bytes, sha256_file, write_bytes, write_json, write_text
from tests.fixtures_gen import write_currency_declaration

PERIOD_START = "2026-11-01"
PERIOD_END = "2026-11-30"

REGISTER_CASES: dict[str, tuple[str, str]] = {
    "G16": ("INVALID_AMOUNT_FORMAT", "03_convert/bank_canonical.csv"),
    "G17": ("CURRENCY_NOT_PKR", "02_extract/bank_meta.csv"),
    "G18": ("INVALID_AMOUNT_FORMAT", "03_convert/ledger_bank.csv"),
    "G19": ("DUPLICATE_HEADER", "03_convert/bank_canonical.csv"),
    "G20": ("BOTH_SIDES_POPULATED", "03_convert/bank_canonical.csv"),
    "G25": ("CURRENCY_MISSING", "02_extract/bank_meta.csv"),
    "V01": ("MALFORMED_QUOTING", "03_convert/bank_canonical.csv"),
    "V02": ("RAGGED_ROW", "03_convert/bank_canonical.csv"),
    "V03": ("IMPOSSIBLE_DATE", "03_convert/bank_canonical.csv"),
    "V04": ("EXCESS_DECIMALS", "03_convert/bank_canonical.csv"),
    "V05": ("OUT_OF_PERIOD", "03_convert/bank_canonical.csv"),
    "V06": ("NEGATIVE_AMOUNT", "03_convert/bank_canonical.csv"),
    "V07": ("NOT_UTF8", "03_convert/bank_canonical.csv"),
    "V08": ("MISSING_OPENING", "02_extract/bank_meta.csv"),
    "V09": ("MISSING_COLUMN", "03_convert/bank_canonical.csv"),
    "V10": ("ROW_CURRENCY_NOT_PKR", "03_convert/bank_canonical.csv"),
}


def blank_references() -> dict[str, str]:
    return {col: "" for col in REFERENCE_COLUMNS}


def base_bank_rows() -> list[dict[str, str]]:
    specs = [
        ("1", "03-Nov-2026", "2026-11-03", "SYNTHETIC DEPOSIT", "DEP001", "DEPOSIT_REF", "0.00", "50000.00", "150000.00", "50000.00"),
        ("2", "10-Nov-2026", "2026-11-10", "SYNTHETIC CHEQUE PAYMENT", "CHQ101", "CHEQUE", "20000.00", "0.00", "130000.00", "-20000.00"),
        ("3", "15-Nov-2026", "2026-11-15", "SYNTHETIC SECOND CHEQUE", "CHQ102", "CHEQUE", "5000.00", "0.00", "125000.00", "-5000.00"),
    ]
    rows: list[dict[str, str]] = []
    for row_no, raw_date, iso_date, desc, ref, ref_type, debit, credit, balance, canonical in specs:
        row = {col: "" for col in BANK_CANONICAL_COLUMNS}
        row.update(blank_references())
        row.update(
            {
                "row_no": row_no,
                "source_page": "1",
                "source_line": str(int(row_no) + 1),
                "txn_date_raw": raw_date,
                "txn_date": iso_date,
                "description_raw": desc,
                "description_masked": desc,
                "reference_raw": ref,
                "reference_type": ref_type,
                "reference_origin": "STRUCTURED",
                "reference_rule_id": "SYN-BASE-B-STRUCTURED",
                "reference_source_field": "reference",
                "debit_raw": "" if debit == "0.00" else f"{int(debit):,}.00" if "." not in debit else debit,
                "debit": debit,
                "credit_raw": "" if credit == "0.00" else f"{int(credit):,}.00" if "." not in credit else credit,
                "credit": credit,
                "balance_raw": balance,
                "balance": balance,
                "computed_balance": balance,
                "canonical_amount": canonical,
                "fx_flag": "0",
                "row_status": "OK",
            }
        )
        rows.append(row)
    return rows


def base_ledger_pairs() -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    specs = [
        ("1", "5", "03-Nov-2026", "2026-11-03", "SYNTHETIC LEDGER DEPOSIT", "DEP001", "DEPOSIT_REF", "50000.00", "0.00", "50000.00"),
        ("2", "6", "10-Nov-2026", "2026-11-10", "SYNTHETIC LEDGER CHEQUE", "CHQ101", "CHEQUE", "0.00", "20000.00", "-20000.00"),
        ("3", "7", "15-Nov-2026", "2026-11-15", "SYNTHETIC LEDGER SECOND CHEQUE", "CHQ102", "CHEQUE", "0.00", "5000.00", "-5000.00"),
    ]
    bank_rows: list[dict[str, str]] = []
    canonical_rows: list[dict[str, str]] = []
    for row_no, gl_row, raw_date, iso_date, desc, ref, ref_type, debit, credit, canonical in specs:
        common = {col: "" for col in LEDGER_BANK_COLUMNS}
        common.update(blank_references())
        common.update(
            {
                "row_no": row_no,
                "gl_sheet_row": gl_row,
                "journal_id_raw": f"SYN-B-{int(row_no):03d}",
                "txn_date_raw": f"{iso_date}T00:00:00",
                "txn_date": iso_date,
                "description_raw": desc,
                "description_masked": desc,
                "account_code": "1004",
                "debit_raw": debit if debit != "0.00" else "",
                "debit": debit,
                "credit_raw": credit if credit != "0.00" else "",
                "credit": credit,
                "source_sheet": "Transaction Input",
                "source_row": str(int(gl_row) - 2),
                "ti_sheet_row": str(int(gl_row) - 2),
                "ti_account_code": "1004",
                "ti_description_raw": desc,
                "ti_money_in_out_raw": "Money In" if debit != "0.00" else "Money Out",
                "ti_counterparty_raw": "SYNTHETIC COUNTERPARTY",
                "evidence_raw": ref,
                "evidence_masked": ref,
                "reference_raw": ref,
                "reference_type": ref_type,
                "reference_origin": "STRUCTURED",
                "reference_rule_id": "SYN-BASE-B-STRUCTURED",
                "reference_source_field": "reference",
                "link_type": "TI",
                "row_status": "OK",
            }
        )
        bank_rows.append(common)
        canon = {col: common.get(col, "") for col in LEDGER_CANONICAL_COLUMNS}
        canon["canonical_amount"] = canonical
        canonical_rows.append(canon)
    return bank_rows, canonical_rows


def write_csv_rows(path: Path, fieldnames: list[str], rows: list[dict[str, Any]]) -> None:
    write_bytes(path, csv_bytes(fieldnames, rows))


def read_csv_rows(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        header = list(reader.fieldnames or [])
        return header, list(reader)


def rehash_in_manifest(run_dir: Path, rel_path: str) -> None:
    manifest = load_run_manifest(run_dir)
    for stage in manifest["stages"].values():
        if rel_path in stage.get("outputs", {}):
            stage["outputs"][rel_path] = sha256_file(run_dir / rel_path)
    save_run_manifest(run_dir, manifest)


def create_base_run(
    root: Path,
    case_id: str,
    *,
    mutate: Callable[[Path], None] | None = None,
    with_declaration: bool = True,
    declaration_kwargs: dict[str, str] | None = None,
) -> Path:
    run_dir = root / case_id
    inputs_dir = run_dir / "01_intake" / "inputs"
    inputs_dir.mkdir(parents=True, exist_ok=False)

    source_copy = inputs_dir / "source.pdf"
    write_bytes(source_copy, b"%PDF-1.4\nsynthetic base B placeholder\n")
    source_sha = sha256_file(source_copy)
    control_copy = inputs_dir / "control_sheet.csv"
    write_text(
        control_copy,
        "field,value,source\n"
        f"period_start,{PERIOD_START},synthetic\n"
        f"period_end,{PERIOD_END},synthetic\n"
        "opening_balance,100000.00,synthetic\n"
        "closing_balance,125000.00,synthetic\n"
        "row_count,3,synthetic\n"
        "debit_row_count,2,synthetic\n"
        "credit_row_count,1,synthetic\n"
        "total_debits,25000.00,synthetic\n"
        "total_credits,50000.00,synthetic\n"
        f"source_sha256,{source_sha},synthetic\n"
        "signed_by,SYNTHETIC_OWNER,synthetic\n"
        "signed_on,2026-12-11,synthetic\n",
    )

    files: list[dict[str, Any]] = [
        {
            "role": "bank_source",
            "original_path": str(source_copy),
            "copy_path": "01_intake/inputs/source.pdf",
            "sha256": source_sha,
            "size_bytes": source_copy.stat().st_size,
            "detected_type": "PDF",
        },
        {
            "role": "control_sheet",
            "original_path": str(control_copy),
            "copy_path": "01_intake/inputs/control_sheet.csv",
            "sha256": sha256_file(control_copy),
            "size_bytes": control_copy.stat().st_size,
            "detected_type": "CSV",
        },
    ]
    if with_declaration:
        decl_copy = inputs_dir / "currency_declaration.csv"
        write_currency_declaration(decl_copy, **(declaration_kwargs or {}))
        files.append(
            {
                "role": "currency_declaration",
                "original_path": str(decl_copy),
                "copy_path": "01_intake/inputs/currency_declaration.csv",
                "sha256": sha256_file(decl_copy),
                "size_bytes": decl_copy.stat().st_size,
                "detected_type": "CSV",
            }
        )

    control = {
        "period_start": PERIOD_START,
        "period_end": PERIOD_END,
        "opening_balance": "100000.00",
        "closing_balance": "125000.00",
        "row_count": 3,
        "debit_row_count": 2,
        "credit_row_count": 1,
        "total_debits": "25000.00",
        "total_credits": "50000.00",
        "source_sha256": source_sha,
        "signed_by": "SYNTHETIC_OWNER",
        "signed_on": "2026-12-11",
    }
    intake_manifest = {
        "stage": "01_intake",
        "status": "PASS",
        "failure_codes": [],
        "files": files,
        "source_type": "PDF",
        "control": control,
        "ledger_parsed": False,
    }
    write_json(run_dir / "01_intake" / "manifest.json", intake_manifest)

    extract_dir = run_dir / "02_extract"
    bank_meta = {
        "profile_id": "BP-1",
        "account_label": "BP-1-PKR",
        "currency": "PKR",
        "period_start": PERIOD_START,
        "period_end": PERIOD_END,
        "opening_balance": "100000.00",
        "closing_balance": "125000.00",
        "statement_total_in": "",
        "statement_total_out": "",
        "source_file_sha256": source_sha,
    }
    write_csv_rows(extract_dir / "bank_meta.csv", BANK_META_COLUMNS, [bank_meta])
    write_json(
        extract_dir / "extraction_report.json",
        {"stage": "02_extract", "status": "PASS_PENDING_X7", "counts": {"rows": 3, "debit_rows": 2, "credit_rows": 1}},
    )

    convert_dir = run_dir / "03_convert"
    ledger_bank_rows, ledger_canonical_rows = base_ledger_pairs()
    write_csv_rows(convert_dir / "bank_canonical.csv", BANK_CANONICAL_COLUMNS, base_bank_rows())
    write_csv_rows(convert_dir / "ledger_bank.csv", LEDGER_BANK_COLUMNS, ledger_bank_rows)
    write_csv_rows(convert_dir / "ledger_canonical.csv", LEDGER_CANONICAL_COLUMNS, ledger_canonical_rows)
    ledger_meta = {
        "workbook_file": "synthetic_base_b.xlsx",
        "workbook_sha256": sha256_bytes(b"synthetic base b workbook"),
        "account_code": "1004",
        "period_start": PERIOD_START,
        "period_end": PERIOD_END,
        "opening_balance": "100000.00",
        "closing_balance": "125000.00",
        "gl_rows_in_period": "3",
    }
    write_csv_rows(convert_dir / "ledger_meta.csv", LEDGER_META_COLUMNS, [ledger_meta])
    write_json(
        convert_dir / "convert_report.json",
        {
            "stage": "03_convert",
            "status": "PASS",
            "counts": {"bank_rows": 3, "ledger_rows": 3, "transfer_counterlegs": 0, "non_ti_rows": 0},
        },
    )

    if mutate is not None:
        mutate(run_dir)

    intake_manifest_sha = sha256_file(run_dir / "01_intake" / "manifest.json")
    intake_outputs = {"01_intake/manifest.json": intake_manifest_sha}
    for item in files:
        intake_outputs[item["copy_path"]] = sha256_file(run_dir / item["copy_path"])

    extract_outputs = {
        f"02_extract/{name}": sha256_file(extract_dir / name)
        for name in ("bank_meta.csv", "extraction_report.json")
    }
    convert_outputs = {
        f"03_convert/{name}": sha256_file(convert_dir / name)
        for name in (
            "bank_canonical.csv",
            "ledger_bank.csv",
            "ledger_canonical.csv",
            "ledger_meta.csv",
            "convert_report.json",
        )
    }
    manifest = {
        "run_id": f"{PERIOD_END.replace('-', '')}T000000Z-{source_sha[:8]}",
        "engine_version": "0.3.0",
        "profile_id": "BP-1",
        "status": "PASS_PENDING_X7",
        "stages": {
            "01_intake": {"status": "PASS", "failure_codes": [], "manifest_sha256": intake_manifest_sha, "outputs": intake_outputs},
            "02_extract": {
                "status": "PASS_PENDING_X7",
                "gates": {
                    "X1": "PASS",
                    "X2": "PASS",
                    "X3": "NOT_PRINTED",
                    "X4": "NOT_PRINTED",
                    "X5": "PASS",
                    "X6": "PASS",
                    "X7": "PENDING_OWNER",
                    "X8": "PASS",
                },
                "outputs": extract_outputs,
            },
            "03_convert": {"status": "PASS", "ti_rule": "counterleg", "outputs": convert_outputs},
        },
    }
    save_run_manifest(run_dir, manifest)

    log = RunLog(run_dir)
    log.append("RUN_CREATED", {"run_id": manifest["run_id"], "profile_id": "BP-1"})
    log.append("STAGE_COMPLETE", {"stage": "01_intake", "status": "PASS"})
    log.append("STAGE_COMPLETE", {"stage": "02_extract", "status": "PASS_PENDING_X7"})
    log.append("STAGE_COMPLETE", {"stage": "03_convert", "status": "PASS"})
    return run_dir


def _mutate_dict_rows(path: Path, fn: Callable[[list[str], list[dict[str, str]]], tuple[list[str], list[dict[str, str]]]]) -> None:
    header, rows = read_csv_rows(path)
    new_header, new_rows = fn(header, rows)
    write_csv_rows(path, new_header, new_rows)


def build_register_case(root: Path, test_id: str) -> Path:
    rel_target = REGISTER_CASES[test_id][1]

    def mutate(run_dir: Path) -> None:
        target = run_dir / rel_target
        if test_id == "G16":
            def g16(header: list[str], rows: list[dict[str, str]]) -> tuple[list[str], list[dict[str, str]]]:
                rows[2]["debit"] = "$5,000.00"
                return header, rows
            _mutate_dict_rows(target, g16)
        elif test_id == "G17":
            def g17(header: list[str], rows: list[dict[str, str]]) -> tuple[list[str], list[dict[str, str]]]:
                rows[0]["currency"] = "USD"
                return header, rows
            _mutate_dict_rows(target, g17)
        elif test_id == "G18":
            def g18(header: list[str], rows: list[dict[str, str]]) -> tuple[list[str], list[dict[str, str]]]:
                rows[1]["credit"] = "12.5%"
                return header, rows
            _mutate_dict_rows(target, g18)
            canon_path = run_dir / "03_convert" / "ledger_canonical.csv"
            _mutate_dict_rows(canon_path, g18)
        elif test_id == "G19":
            def g19(header: list[str], rows: list[dict[str, str]]) -> tuple[list[str], list[dict[str, str]]]:
                idx = header.index("debit")
                new_header = [*header[: idx + 1], "debit", *header[idx + 1 :]]
                buffer = io.StringIO()
                writer = csv.writer(buffer, lineterminator="\n")
                writer.writerow(new_header)
                for row in rows:
                    values = [row[col] for col in header]
                    writer.writerow([*values[: idx + 1], "0.00", *values[idx + 1 :]])
                write_text(target, buffer.getvalue())
                return new_header, rows
            header, rows = read_csv_rows(target)
            g19(header, rows)
        elif test_id == "G20":
            def g20(header: list[str], rows: list[dict[str, str]]) -> tuple[list[str], list[dict[str, str]]]:
                rows[2]["debit"] = "1000.00"
                rows[2]["credit"] = "1000.00"
                return header, rows
            _mutate_dict_rows(target, g20)
        elif test_id == "G25":
            def g25(header: list[str], rows: list[dict[str, str]]) -> tuple[list[str], list[dict[str, str]]]:
                rows[0]["currency"] = ""
                return header, rows
            _mutate_dict_rows(target, g25)
        elif test_id == "V01":
            text = target.read_text(encoding="utf-8")
            write_text(target, text.replace('"SYNTHETIC CHEQUE PAYMENT"', '"UNCLOSED SYNTHETIC CHEQUE PAYMENT'))
            text2 = target.read_text(encoding="utf-8")
            if "UNCLOSED" not in text2:
                write_text(target, text.replace("SYNTHETIC CHEQUE PAYMENT", '"UNCLOSED SYNTHETIC CHEQUE PAYMENT'))
        elif test_id == "V02":
            header, rows = read_csv_rows(target)
            buffer = io.StringIO()
            writer = csv.writer(buffer, lineterminator="\n")
            writer.writerow(header)
            for idx, row in enumerate(rows):
                values = [row[col] for col in header]
                writer.writerow(values[:-3] if idx == 1 else values)
            write_text(target, buffer.getvalue())
        elif test_id == "V03":
            def v03(header: list[str], rows: list[dict[str, str]]) -> tuple[list[str], list[dict[str, str]]]:
                rows[1]["txn_date"] = "2026-11-31"
                return header, rows
            _mutate_dict_rows(target, v03)
        elif test_id == "V04":
            def v04(header: list[str], rows: list[dict[str, str]]) -> tuple[list[str], list[dict[str, str]]]:
                rows[1]["debit"] = "1000.123"
                return header, rows
            _mutate_dict_rows(target, v04)
        elif test_id == "V05":
            def v05(header: list[str], rows: list[dict[str, str]]) -> tuple[list[str], list[dict[str, str]]]:
                rows[1]["txn_date"] = "2026-12-02"
                return header, rows
            _mutate_dict_rows(target, v05)
        elif test_id == "V06":
            def v06(header: list[str], rows: list[dict[str, str]]) -> tuple[list[str], list[dict[str, str]]]:
                rows[1]["debit"] = "-500.00"
                return header, rows
            _mutate_dict_rows(target, v06)
        elif test_id == "V07":
            text = target.read_text(encoding="utf-8").replace("SYNTHETIC CHEQUE PAYMENT", "SYNTHETIC CAF\u00c9 PAYMENT")
            write_bytes(target, text.encode("latin-1"))
        elif test_id == "V08":
            def v08(header: list[str], rows: list[dict[str, str]]) -> tuple[list[str], list[dict[str, str]]]:
                rows[0]["opening_balance"] = ""
                return header, rows
            _mutate_dict_rows(target, v08)
        elif test_id == "V09":
            def v09(header: list[str], rows: list[dict[str, str]]) -> tuple[list[str], list[dict[str, str]]]:
                return [c for c in header if c != "txn_date"], rows
            _mutate_dict_rows(target, v09)
        elif test_id == "V10":
            def v10(header: list[str], rows: list[dict[str, str]]) -> tuple[list[str], list[dict[str, str]]]:
                for idx, row in enumerate(rows):
                    row["row_currency"] = "USD" if idx == 1 else "PKR"
                return [*header, "row_currency"], rows
            _mutate_dict_rows(target, v10)
        else:
            raise ValueError(f"Unknown register case: {test_id}")

    return create_base_run(root, test_id, mutate=mutate)
