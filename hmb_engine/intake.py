from __future__ import annotations

import csv
import os
import stat
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from string import hexdigits
from typing import Any

import pdfplumber
from pdfminer.pdfdocument import PDFEncryptionError, PDFPasswordIncorrect

from .util import format_decimal, parse_decimal, sha256_file, write_json

REQUIRED_CONTROL_FIELDS = (
    "period_start",
    "period_end",
    "opening_balance",
    "closing_balance",
    "row_count",
    "debit_row_count",
    "credit_row_count",
    "total_debits",
    "total_credits",
    "source_sha256",
    "signed_by",
    "signed_on",
)

DECIMAL_CONTROL_FIELDS = ("opening_balance", "closing_balance", "total_debits", "total_credits")
INTEGER_CONTROL_FIELDS = ("row_count", "debit_row_count", "credit_row_count")
DATE_CONTROL_FIELDS = ("period_start", "period_end")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def detect_source_type(path: Path) -> str:
    with path.open("rb") as handle:
        head = handle.read(8)
    if head.startswith(b"%PDF-"):
        return "PDF"
    if head.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
        return "XLSX"
    return "CSV"


def check_pdf(path: Path) -> dict[str, Any]:
    try:
        with pdfplumber.open(path) as pdf:
            if getattr(pdf.doc, "is_encrypted", False):
                return {"ok": False, "code": "ENCRYPTED", "pages": 0, "chars": 0}
            pages = len(pdf.pages)
            char_count = sum(len(page.chars) for page in pdf.pages)
    except (PDFPasswordIncorrect, PDFEncryptionError):
        return {"ok": False, "code": "ENCRYPTED", "pages": 0, "chars": 0}
    except Exception as exc:
        chain = [exc, exc.__cause__, exc.__context__, *getattr(exc, "args", ())]
        if any(isinstance(item, PDFEncryptionError) for item in chain) or any(
            "encrypt" in type(item).__name__.lower() or "password" in type(item).__name__.lower()
            for item in chain
            if item is not None
        ):
            return {"ok": False, "code": "ENCRYPTED", "pages": 0, "chars": 0}
        return {"ok": False, "code": "UNREADABLE_PDF", "pages": 0, "chars": 0, "detail": type(exc).__name__}
    if char_count == 0:
        return {"ok": False, "code": "NO_TEXT_LAYER", "pages": pages, "chars": 0}
    return {"ok": True, "code": None, "pages": pages, "chars": char_count}


def copy_readonly(src: Path, dst: Path) -> str:
    src_hash = sha256_file(src)
    dst.parent.mkdir(parents=True, exist_ok=True)
    with src.open("rb") as reader, dst.open("wb") as writer:
        for chunk in iter(lambda: reader.read(1024 * 1024), b""):
            writer.write(chunk)
    if sha256_file(dst) != src_hash:
        raise OSError(f"Copy hash mismatch for {src.name}")
    os.chmod(dst, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
    return src_hash


def load_control_sheet(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    try:
        with path.open("r", encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            headers = reader.fieldnames or []
            if not {"field", "value", "source"}.issubset(set(headers)):
                return None, "CONTROL_INVALID_HEADER"
            raw: dict[str, str] = {}
            for row in reader:
                if row.get("field") is None:
                    continue
                key = row["field"].strip()
                if not key:
                    continue
                if key in raw:
                    return None, "CONTROL_DUPLICATE_FIELD"
                raw[key] = (row.get("value") or "").strip()
    except (OSError, UnicodeDecodeError, csv.Error):
        return None, "CONTROL_UNREADABLE"

    missing = [field for field in REQUIRED_CONTROL_FIELDS if field not in raw]
    if missing:
        return None, "CONTROL_MISSING_FIELD"

    if not raw["signed_by"] or not raw["signed_on"]:
        return None, "CONTROL_UNSIGNED"

    control: dict[str, Any] = {}
    try:
        for field in DATE_CONTROL_FIELDS:
            control[field] = date.fromisoformat(raw[field]).isoformat()
        if control["period_start"] > control["period_end"]:
            return None, "CONTROL_INVALID_PERIOD"
        for field in DECIMAL_CONTROL_FIELDS:
            control[field] = parse_decimal(raw[field], allow_commas=True)
        for field in INTEGER_CONTROL_FIELDS:
            if not raw[field].isdigit():
                return None, "CONTROL_INVALID"
            control[field] = int(raw[field])
    except ValueError:
        return None, "CONTROL_INVALID"

    source_hash = raw["source_sha256"].lower()
    if len(source_hash) != 64 or any(ch not in set(hexdigits.lower()) for ch in source_hash):
        return None, "CONTROL_INVALID"
    control["source_sha256"] = source_hash
    control["signed_by"] = raw["signed_by"]
    control["signed_on"] = raw["signed_on"]
    return control, None


def control_to_json(control: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in control.items():
        if isinstance(value, Decimal):
            out[key] = format_decimal(value)
        else:
            out[key] = value
    return out


def _file_record(role: str, original: Path, copy_path: Path, run_dir: Path, detected_type: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    record: dict[str, Any] = {
        "role": role,
        "original_path": str(original.resolve()),
        "copy_path": copy_path.relative_to(run_dir).as_posix(),
        "sha256": sha256_file(original),
        "size_bytes": original.stat().st_size,
        "detected_type": detected_type,
    }
    if extra:
        record.update(extra)
    return record


def run_intake(
    run_dir: Path,
    source_path: Path,
    control_path: Path,
    *,
    overlap_path: Path | None = None,
    ledger_path: Path | None = None,
    ack_path: Path | None = None,
    currency_decl_path: Path | None = None,
    decisions_path: Path | None = None,
    prior_findings_path: Path | None = None,
    carried_forward_path: Path | None = None,
) -> dict[str, Any]:
    inputs_dir = run_dir / "01_intake" / "inputs"
    inputs_dir.mkdir(parents=True, exist_ok=True)
    failures: list[str] = []
    records: list[dict[str, Any]] = []

    if not source_path.is_file():
        failures.append("MISSING_SOURCE")
        source_copy = inputs_dir / "source"
        source_hash = None
        source_type = None
    else:
        source_type = detect_source_type(source_path)
        suffix = {"PDF": ".pdf", "XLSX": ".xlsx", "CSV": ".csv"}[source_type]
        source_copy = inputs_dir / f"source{suffix}"
        source_hash = copy_readonly(source_path, source_copy)

    control_copy = inputs_dir / "control_sheet.csv"
    if not control_path.is_file():
        failures.append("MISSING_CONTROL")
        control_hash = None
    else:
        control_hash = copy_readonly(control_path, control_copy)

    overlap_copy: Path | None = None
    overlap_type: str | None = None
    if overlap_path is not None:
        if not overlap_path.is_file():
            failures.append("MISSING_OVERLAP")
        else:
            overlap_type = detect_source_type(overlap_path)
            overlap_suffix = {"PDF": ".pdf", "XLSX": ".xlsx", "CSV": ".csv"}[overlap_type]
            overlap_copy = inputs_dir / f"overlap{overlap_suffix}"
            copy_readonly(overlap_path, overlap_copy)

    ledger_copy: Path | None = None
    ledger_type: str | None = None
    if ledger_path is not None:
        if not ledger_path.is_file():
            failures.append("MISSING_LEDGER")
        else:
            ledger_type = detect_source_type(ledger_path)
            ledger_suffix = {"PDF": ".pdf", "XLSX": ".xlsx", "CSV": ".csv"}[ledger_type]
            ledger_copy = inputs_dir / f"ledger{ledger_suffix}"
            copy_readonly(ledger_path, ledger_copy)

    ack_copy: Path | None = None
    if ack_path is not None:
        if not ack_path.is_file():
            failures.append("MISSING_ACKNOWLEDGEMENTS")
        else:
            ack_copy = inputs_dir / "acknowledgements.csv"
            copy_readonly(ack_path, ack_copy)

    currency_decl_copy: Path | None = None
    currency_decl_hash: str | None = None
    if currency_decl_path is not None:
        if not currency_decl_path.is_file():
            failures.append("MISSING_CURRENCY_DECL")
        else:
            currency_decl_copy = inputs_dir / "currency_declaration.csv"
            currency_decl_hash = copy_readonly(currency_decl_path, currency_decl_copy)

    decisions_copy: Path | None = None
    if decisions_path is not None:
        if not decisions_path.is_file():
            failures.append("MISSING_DECISIONS")
        else:
            decisions_copy = inputs_dir / "decisions.csv"
            copy_readonly(decisions_path, decisions_copy)

    prior_findings_copy: Path | None = None
    if prior_findings_path is not None:
        if not prior_findings_path.is_file():
            failures.append("MISSING_PRIOR_FINDINGS")
        else:
            prior_findings_copy = inputs_dir / "prior_findings.csv"
            copy_readonly(prior_findings_path, prior_findings_copy)

    carried_forward_copy: Path | None = None
    if carried_forward_path is not None:
        if not carried_forward_path.is_file():
            failures.append("MISSING_CARRIED_FORWARD")
        else:
            carried_forward_copy = inputs_dir / "carried_forward.csv"
            copy_readonly(carried_forward_path, carried_forward_copy)

    pdf_checks: dict[str, Any] = {}
    if source_copy is not None and source_copy.exists() and source_type == "PDF":
        pdf_checks["source"] = check_pdf(source_copy)
        if not pdf_checks["source"]["ok"]:
            failures.append(pdf_checks["source"]["code"])
    if overlap_copy is not None and overlap_copy.exists() and overlap_type == "PDF":
        pdf_checks["overlap"] = check_pdf(overlap_copy)
        if not pdf_checks["overlap"]["ok"]:
            failures.append(pdf_checks["overlap"]["code"])

    control: dict[str, Any] | None = None
    if control_copy.exists():
        control, control_error = load_control_sheet(control_copy)
        if control_error:
            failures.append(control_error)
        elif control is not None and source_hash is not None and control["source_sha256"] != source_hash:
            failures.append("CONTROL_SOURCE_MISMATCH")

    if source_copy is not None and source_copy.exists() and source_type is not None and source_hash is not None:
        records.append(_file_record("bank_source", source_path, source_copy, run_dir, source_type, pdf_checks.get("source")))
    if control_copy.exists() and control_hash is not None:
        records.append(_file_record("control_sheet", control_path, control_copy, run_dir, "CSV"))
    if overlap_copy is not None and overlap_copy.exists() and overlap_type is not None:
        records.append(_file_record("overlap_statement", overlap_path, overlap_copy, run_dir, overlap_type, pdf_checks.get("overlap")))  # type: ignore[arg-type]
    if ledger_copy is not None and ledger_copy.exists() and ledger_type is not None:
        records.append(_file_record("ledger_workbook", ledger_path, ledger_copy, run_dir, ledger_type))  # type: ignore[arg-type]
    if ack_copy is not None and ack_copy.exists():
        records.append(_file_record("acknowledgements", ack_path, ack_copy, run_dir, "CSV"))  # type: ignore[arg-type]
    if currency_decl_copy is not None and currency_decl_hash is not None:
        records.append(_file_record("currency_declaration", currency_decl_path, currency_decl_copy, run_dir, "CSV"))  # type: ignore[arg-type]
    if decisions_copy is not None and decisions_copy.exists():
        records.append(_file_record("owner_decisions", decisions_path, decisions_copy, run_dir, "CSV"))  # type: ignore[arg-type]
    if prior_findings_copy is not None and prior_findings_copy.exists():
        records.append(_file_record("prior_findings", prior_findings_path, prior_findings_copy, run_dir, "CSV"))  # type: ignore[arg-type]
    if carried_forward_copy is not None and carried_forward_copy.exists():
        records.append(_file_record("carried_forward", carried_forward_path, carried_forward_copy, run_dir, "CSV"))  # type: ignore[arg-type]

    status = "FAIL" if failures else "PASS"
    manifest: dict[str, Any] = {
        "stage": "01_intake",
        "status": status,
        "failure_codes": failures,
        "created_utc": utc_now_iso(),
        "files": records,
        "source_type": source_type,
        "control": control_to_json(control) if control is not None else None,
        "ledger_parsed": False,
    }
    write_json(run_dir / "01_intake" / "manifest.json", manifest)
    return manifest


def line_acknowledgements(path: Path | None) -> dict[tuple[int, int, str], str]:
    if path is None or not path.is_file():
        return {}
    acks: dict[tuple[int, int, str], str] = {}
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            try:
                page = int((row.get("page") or "").strip())
                line = int((row.get("line") or "").strip())
            except ValueError:
                continue
            digest = (row.get("text_sha256") or "").strip().lower()
            by = (row.get("acknowledged_by") or "").strip()
            if by and len(digest) == 64:
                acks[(page, line, digest)] = by
    return acks
