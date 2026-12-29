from __future__ import annotations

import io
import json
import re
import tempfile
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from .gate import verify_log_chain
from .pipeline import execute_run
from .util import sha256_file, write_text

PACKAGE_DIR = Path("00_reference/package_v7.1")
MANIFEST_NAME = "Phase1_Package_Manifest_v7.1.md"


def verify_package_hashes(package_dir: Path = PACKAGE_DIR) -> tuple[bool, list[str]]:
    manifest_path = package_dir / MANIFEST_NAME
    if not manifest_path.is_file():
        return False, [f"MISSING:{MANIFEST_NAME}"]
    text = manifest_path.read_text(encoding="utf-8")
    expected: dict[str, str] = {}
    for match in re.finditer(r"\|\s*`([^`]+)`\s*\|\s*[\d,]+\s*\|\s*`([0-9a-f]{64})`\s*\|", text):
        expected[match.group(1)] = match.group(2)
    problems: list[str] = []
    if len(expected) != 7:
        problems.append(f"EXPECTED_7_HASHES_FOUND_{len(expected)}")
    for name, digest in expected.items():
        target = package_dir / name
        if not target.is_file():
            problems.append(f"MISSING:{name}")
        elif sha256_file(target) != digest:
            problems.append(f"MISMATCH:{name}")
    return not problems, problems


def _write_selftest_fixture(folder: Path) -> tuple[Path, Path]:
    pdf_path = folder / "selftest_statement.pdf"
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=A4)
    _, height = A4
    c.setFont("Helvetica", 10)
    c.drawString(40, height - 50, "SYNTHETIC BANK STATEMENT")
    c.drawString(40, height - 80, "Opening Balance : 10,000.00")
    c.drawString(40, height - 100, "Closing Balance : 11,250.00")
    c.drawString(40, height - 140, "Date")
    c.drawString(115, height - 140, "Particulars")
    c.drawRightString(465, height - 140, "Debit")
    c.drawRightString(545, height - 140, "Credit")
    c.drawRightString(635, height - 140, "Balance")
    acct = str(7 * 10**13 + 42)
    c.drawString(40, height - 170, "02-Oct-2026")
    c.drawString(115, height - 170, f"RAAST ALPHA TRADERS {acct}")
    c.drawRightString(545, height - 170, "2,000.00")
    c.drawString(40, height - 200, "03-Oct-2026")
    c.drawString(115, height - 200, "Purchase BETA STORES")
    c.drawRightString(465, height - 200, "750.00")
    c.drawRightString(635, height - 200, "11,250.00")
    c.drawString(40, height - 800, "Page 1 of 1")
    c.showPage()
    c.save()
    pdf_path.write_bytes(buffer.getvalue())

    source_hash = sha256_file(pdf_path)
    control_path = folder / "control_sheet.csv"
    rows = [
        ("period_start", "2026-10-01", "selftest"),
        ("period_end", "2026-10-31", "selftest"),
        ("opening_balance", "10000.00", "selftest"),
        ("closing_balance", "11250.00", "selftest"),
        ("row_count", "2", "selftest"),
        ("debit_row_count", "1", "selftest"),
        ("credit_row_count", "1", "selftest"),
        ("total_debits", "750.00", "selftest"),
        ("total_credits", "2000.00", "selftest"),
        ("source_sha256", source_hash, "selftest"),
        ("signed_by", "SYNTHETIC", "selftest"),
        ("signed_on", datetime.now(timezone.utc).date().isoformat(), "selftest"),
    ]
    write_text(control_path, "field,value,source\n" + "".join(f"{k},{v},{s}\n" for k, v, s in rows))
    return pdf_path, control_path


def run_selftest() -> int:
    checks: list[tuple[str, bool, str]] = []
    pkg_ok, pkg_problems = verify_package_hashes()
    checks.append(("package_hashes", pkg_ok, "7/7 matched" if pkg_ok else ",".join(pkg_problems)))

    temp_parent = Path("runs_selftest")
    temp_parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=temp_parent) as tmp:
        folder = Path(tmp)
        pdf_path, control_path = _write_selftest_fixture(folder)
        exit_code, manifest = execute_run(source=pdf_path, control=control_path, out_root=folder / "runs")
        run_dir = folder / "runs" / manifest["run_id"]
        report = json.loads((run_dir / "02_extract" / "extraction_report.json").read_text(encoding="utf-8"))
        gates = {k: v["status"] for k, v in report["gates"].items()}
        expected_gates = {
            "X1": "PASS",
            "X2": "PASS",
            "X3": "NOT_PRINTED",
            "X4": "NOT_PRINTED",
            "X5": "PASS",
            "X6": "PASS",
            "X7": "PENDING_OWNER",
            "X8": "PASS",
        }
        checks.append(("run_exit_code", exit_code == 0, str(exit_code)))
        checks.append(("gates", gates == expected_gates, json.dumps(gates, sort_keys=True)))
        chain_ok, chain_msg, count, _ = verify_log_chain(run_dir)
        checks.append(("log_chain", chain_ok and count >= 4, chain_msg))

        log_copy = folder / "tampered_log.jsonl"
        raw_lines = (run_dir / "run_log.jsonl").read_bytes().split(b"\n")
        entry = json.loads(raw_lines[1].decode("utf-8"))
        entry["data"]["row_count"] = 999
        raw_lines[1] = json.dumps(entry, sort_keys=True, separators=(",", ":")).encode("utf-8")
        log_copy.write_bytes(b"\n".join(raw_lines))
        tamper_ok, _, _, _ = verify_log_chain(log_copy)
        checks.append(("tamper_detection", not tamper_ok, "chain break detected" if not tamper_ok else "NOT DETECTED"))

    for name, ok, detail in checks:
        print(f"{name}: {'PASS' if ok else 'FAIL'} ({detail})")
    all_ok = all(ok for _, ok, _ in checks)
    print(f"selftest: {'PASS' if all_ok else 'FAIL'} ({sum(1 for _, ok, _ in checks if ok)}/{len(checks)})")
    return 0 if all_ok else 1
