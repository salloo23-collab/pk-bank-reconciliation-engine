from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable

AMOUNT_RE = re.compile(r"^-?\d{1,3}(?:,\d{3})*\.\d{2}$|^-?\d+\.\d{2}$")
PLAIN_AMOUNT_RE = re.compile(r"^-?\d+\.\d{2}$")
IBAN_RE = re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{6,}\b")
LONG_DIGITS_RE = re.compile(r"\d{8,}")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_bytes(path: Path, data: bytes) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as handle:
        handle.write(data)
    return sha256_bytes(data)


def write_text(path: Path, text: str) -> str:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    return write_bytes(path, normalized.encode("utf-8"))


def canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def write_json(path: Path, obj: Any) -> str:
    text = json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    return write_text(path, text)


def write_csv(path: Path, fieldnames: list[str], rows: Iterable[dict[str, Any]]) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, lineterminator="\n", extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
    return sha256_file(path)


def csv_bytes(fieldnames: list[str], rows: Iterable[dict[str, Any]]) -> bytes:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=fieldnames, lineterminator="\n", extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    return buffer.getvalue().encode("utf-8")


def parse_decimal(raw: str, *, allow_commas: bool = True) -> Decimal:
    text = raw.strip()
    pattern = AMOUNT_RE if allow_commas else PLAIN_AMOUNT_RE
    if not pattern.match(text):
        raise ValueError(f"Invalid amount format: {raw!r}")
    try:
        value = Decimal(text.replace(",", ""))
    except InvalidOperation as exc:
        raise ValueError(f"Invalid decimal: {raw!r}") from exc
    if value.as_tuple().exponent != -2:
        raise ValueError(f"Amount must have exactly 2 decimals: {raw!r}")
    return value


def format_decimal(value: Decimal | None) -> str:
    if value is None:
        return ""
    text = f"{value:.2f}"
    return "0.00" if text == "-0.00" else text


def format_console_decimal(value: Decimal | None) -> str:
    if value is None:
        return ""
    return f"{value:,.2f}"


def mask_narration(text: str) -> str:
    masked = IBAN_RE.sub("[#]", text)
    return LONG_DIGITS_RE.sub("[#]", masked)
