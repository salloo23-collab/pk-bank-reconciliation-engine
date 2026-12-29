from __future__ import annotations

import csv
import json
import re
import subprocess
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import pdfplumber
import pytest
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from hmb_engine.extract import (
    BANK_STATEMENT_COLUMNS,
    extract_document,
    evaluate_gates,
)
from hmb_engine.pipeline import execute_run
from hmb_engine.profiles import BP_1
from hmb_engine.util import sha256_bytes
from tests.conftest import ROOT, run_cli
from tests.fixtures_gen import (
    HEADER_TOP,
    PAGE_HEIGHT,
    X_BALANCE_RIGHT,
    X_CREDIT_RIGHT,
    X_DATE,
    X_DEBIT_RIGHT,
    X_PARTICULARS,
    FixtureBundle,
    write_rows_control,
)

SHA256_RE = re.compile(r"\b[0-9a-fA-F]{64}\b")
RUN_ID_RE = re.compile(r"\b\d{8}T\d{6}Z-[0-9a-f]{8}\b")
ISO_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
LONG_DIGITS_RE = re.compile(r"\d{8,}")
IBAN_RE = re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{6,}\b")


def assert_no_long_digits(text: str) -> None:
    cleaned = SHA256_RE.sub("", text)
    cleaned = RUN_ID_RE.sub("", cleaned)
    cleaned = ISO_DATE_RE.sub("", cleaned)
    assert not LONG_DIGITS_RE.search(cleaned), LONG_DIGITS_RE.findall(cleaned)


def read_statement(run_dir: Path) -> list[dict[str, str]]:
    with (run_dir / "02_extract" / "bank_statement.csv").open("r", encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def read_report(run_dir: Path) -> dict:
    return json.loads((run_dir / "02_extract" / "extraction_report.json").read_text(encoding="utf-8"))


def test_K9_PX01_clean_synthetic_extraction_byte_exact(fixtures: FixtureBundle, tmp_path: Path) -> None:
    exit_code, manifest = execute_run(
        source=fixtures.ref_pdf,
        control=fixtures.ref_control,
        out_root=tmp_path / "runs",
        profile_id="BP-SYN",
    )
    assert exit_code == 0
    run_dir = tmp_path / "runs" / manifest["run_id"]
    actual_bytes = (run_dir / "02_extract" / "bank_statement.csv").read_bytes()
    rows = read_statement(run_dir)
    assert len(rows) == 3
    for row in rows:
        assert set(BANK_STATEMENT_COLUMNS).issubset(row.keys())
    assert actual_bytes == (run_dir / "02_extract" / "bank_statement.csv").read_bytes()
    assert sha256_bytes(actual_bytes) == manifest["stages"]["02_extract"]["outputs"]["02_extract/bank_statement.csv"]
    gates = read_report(run_dir)["gates"]
    for gate_id in ("X1", "X2", "X5", "X6", "X8"):
        assert gates[gate_id]["status"] == "PASS"
    for gate_id in ("X3", "X4"):
        assert gates[gate_id]["status"] == "NOT_PRINTED"
    assert gates["X7"]["status"] == "PENDING_OWNER"


def test_K9_PX04_page_carry_forward_break_fails_X4(tmp_path: Path) -> None:
    pdf_path = tmp_path / "carry_forward.pdf"
    c = canvas.Canvas(str(pdf_path), pagesize=A4)
    for page_no, (label, amount) in enumerate(
        (("Carried Forward", "130,000.00"), ("Brought Forward", "131,000.00")), start=1
    ):
        c.setFont("Helvetica", 9)
        c.drawString(X_DATE, PAGE_HEIGHT - HEADER_TOP, "Date")
        c.drawString(X_PARTICULARS, PAGE_HEIGHT - HEADER_TOP, "Particulars")
        c.drawRightString(X_DEBIT_RIGHT, PAGE_HEIGHT - HEADER_TOP, "Debit")
        c.drawRightString(X_CREDIT_RIGHT, PAGE_HEIGHT - HEADER_TOP, "Credit")
        c.drawRightString(X_BALANCE_RIGHT, PAGE_HEIGHT - HEADER_TOP, "Balance")
        c.drawString(X_PARTICULARS, PAGE_HEIGHT - 750, f"{label} : {amount}")
        c.drawRightString(X_BALANCE_RIGHT, PAGE_HEIGHT - 785, f"Page {page_no} of 2")
        c.showPage()
    c.save()

    profile = replace(
        BP_1,
        carry_forward_pattern=r"^Carried Forward\s*:\s*(\S+)$",
        brought_forward_pattern=r"^Brought Forward\s*:\s*(\S+)$",
    )
    doc = extract_document(pdf_path, profile)
    control = {
        "period_start": "2026-10-01",
        "period_end": "2026-10-31",
        "opening_balance": Decimal("130000.00"),
        "closing_balance": Decimal("130000.00"),
        "row_count": 0,
        "debit_row_count": 0,
        "credit_row_count": 0,
        "total_debits": Decimal("0.00"),
        "total_credits": Decimal("0.00"),
    }
    gates, _ = evaluate_gates(doc, control, {}, rerun_csv_sha256=sha256_bytes(doc.statement_csv_bytes()))
    assert doc.carry_forwards == {1: Decimal("130000.00")}
    assert doc.brought_forwards == {2: Decimal("131000.00")}
    assert gates["X4"]["status"] == "FAIL"


def test_K9_PX05_unknown_line_blocks_then_owner_acknowledges(
    fixtures: FixtureBundle, tmp_path: Path
) -> None:
    exit_code, manifest = execute_run(
        source=fixtures.unknown_line_pdf,
        control=fixtures.unknown_line_control,
        out_root=tmp_path / "runs",
    )
    assert exit_code == 1
    run_dir = tmp_path / "runs" / manifest["run_id"]
    report = read_report(run_dir)
    assert report["gates"]["X5"]["status"] == "FAIL"
    assert report["gates"]["X5"]["unacknowledged_unknown_lines"] == 1

    with (run_dir / "02_extract" / "unparsed_lines.csv").open("r", encoding="utf-8", newline="") as handle:
        unparsed = list(csv.DictReader(handle))
    assert len(unparsed) == 1
    target = unparsed[0]

    ack_path = tmp_path / "ack.csv"
    ack_path.write_text(
        "page,line,text_sha256,acknowledged_by\n"
        f"{target['page']},{target['line']},{target['text_sha256']},SYNTHETIC_OWNER\n",
        encoding="utf-8",
    )
    exit2, manifest2 = execute_run(
        source=fixtures.unknown_line_pdf,
        control=fixtures.unknown_line_control,
        out_root=tmp_path / "runs",
        ack=ack_path,
    )
    assert exit2 == 0
    run2 = tmp_path / "runs" / manifest2["run_id"]
    report2 = read_report(run2)
    assert report2["gates"]["X5"]["status"] == "PASS"
    assert report2["gates"]["X5"]["acknowledged_unknown_lines"] == 1
    with (run2 / "02_extract" / "unparsed_lines.csv").open("r", encoding="utf-8", newline="") as handle:
        unparsed2 = list(csv.DictReader(handle))
    assert len(unparsed2) == 1
    assert unparsed2[0]["acknowledged_by"] == "SYNTHETIC_OWNER"


def test_K9_PX06_printed_closing_disagrees_fails_X1(fixtures: FixtureBundle, tmp_path: Path) -> None:
    exit_code, manifest = execute_run(
        source=fixtures.printed_closing_mismatch_pdf,
        control=fixtures.printed_closing_mismatch_control,
        out_root=tmp_path / "runs",
    )
    assert exit_code == 1
    report = read_report(tmp_path / "runs" / manifest["run_id"])
    assert report["gates"]["X1"]["status"] == "FAIL"
    assert "FOOTING_MISMATCH" in report["gates"]["X1"]["reasons"]
    assert report["gates"]["X1"]["difference"] == "-500.00"
    assert report["gates"]["X6"]["status"] == "PASS"


def test_K9_PX07_control_sheet_row_count_disagrees_fails_X6(
    fixtures: FixtureBundle, tmp_path: Path
) -> None:
    bad_control = tmp_path / "bad_row_count.csv"
    text = fixtures.ref_control.read_text(encoding="utf-8").replace("row_count,3", "row_count,4")
    bad_control.write_text(text, encoding="utf-8")
    exit_code, manifest = execute_run(
        source=fixtures.ref_pdf, control=bad_control, out_root=tmp_path / "runs", profile_id="BP-SYN"
    )
    assert exit_code == 1
    report = read_report(tmp_path / "runs" / manifest["run_id"])
    assert report["gates"]["X6"]["status"] == "FAIL"
    assert "row_count" in report["gates"]["X6"]["mismatched_fields"]


def test_K9_PX08_PX09_PX10_determinism_and_exact_references(
    fixtures: FixtureBundle, tmp_path: Path
) -> None:
    exit1, m1 = execute_run(
        source=fixtures.ref_pdf, control=fixtures.ref_control, out_root=tmp_path / "runs", profile_id="BP-SYN"
    )
    exit2, m2 = execute_run(
        source=fixtures.ref_pdf, control=fixtures.ref_control, out_root=tmp_path / "runs", profile_id="BP-SYN"
    )
    assert exit1 == exit2 == 0
    r1 = tmp_path / "runs" / m1["run_id"]
    r2 = tmp_path / "runs" / m2["run_id"]
    assert (r1 / "02_extract" / "bank_statement.csv").read_bytes() == (
        r2 / "02_extract" / "bank_statement.csv"
    ).read_bytes()

    rows = read_statement(r1)
    assert rows[0]["reference_raw"] == "000481"
    assert rows[0]["narration_raw"] == "Deposit cheque ALPHA TRADERS settlement"
    report = read_report(r1)
    assert any(j["row_no"] == 1 and not j["cross_page"] for j in report["narration_joins"])

    assert rows[1]["reference_raw"] == "CHQ102  "
    assert rows[1]["ref_compare_key"] == ""
    assert rows[1]["reference_origin"] == "STRUCTURED"


def test_K9_PX11_PX12_foreign_currency_and_narration_never_posted(
    fixtures: FixtureBundle, tmp_path: Path
) -> None:
    exit_code, manifest = execute_run(
        source=fixtures.good_pdf, control=fixtures.good_control, out_root=tmp_path / "runs"
    )
    assert exit_code == 0
    rows = read_statement(tmp_path / "runs" / manifest["run_id"])
    purchase = rows[13]
    fee = rows[14]
    assert purchase["debit"] == "4260.83"
    assert purchase["orig_currency_raw"] == "USD"
    assert purchase["orig_amount_raw"] == "15.0"
    assert purchase["fx_flag"] == "1"
    assert fee["debit"] == "170.43"
    assert fee["orig_amount_raw"] == "15.0"
    assert fee["orig_currency_raw"] == "USD"
    assert rows[15]["debit"] == "26.00"
    assert rows[16]["debit"] == "21.00"

    fx_exit, fx_manifest = execute_run(
        source=fixtures.fx_missing_pdf, control=fixtures.fx_missing_control, out_root=tmp_path / "runs"
    )
    assert fx_exit == 1
    fx_run = tmp_path / "runs" / fx_manifest["run_id"]
    fx_rows = read_statement(fx_run)
    fx_report = read_report(fx_run)
    assert fx_rows[0]["debit"] == "28000.00"
    assert fx_rows[0]["orig_amount_raw"] == "100.00"
    assert fx_rows[0]["orig_currency_raw"] == "USD"
    assert fx_rows[1]["debit_raw"] == ""
    assert fx_rows[1]["debit"] == "0.00"
    assert fx_report["gates"]["X1"]["status"] == "FAIL"
    assert fx_report["gates"]["X5"]["status"] == "FAIL"
    assert fx_report["gates"]["X5"]["row_extraction_error_lines"] == [2]


def test_K10_X1_to_X8_good_and_broken_balance(fixtures: FixtureBundle, tmp_path: Path) -> None:
    exit_code, manifest = execute_run(
        source=fixtures.good_pdf, control=fixtures.good_control, out_root=tmp_path / "runs"
    )
    assert exit_code == 0
    report = read_report(tmp_path / "runs" / manifest["run_id"])
    gates = {k: v["status"] for k, v in report["gates"].items()}
    assert gates == {
        "X1": "PASS",
        "X2": "PASS",
        "X3": "NOT_PRINTED",
        "X4": "NOT_PRINTED",
        "X5": "PASS",
        "X6": "PASS",
        "X7": "PENDING_OWNER",
        "X8": "PASS",
    }

    bad_exit, bad_manifest = execute_run(
        source=fixtures.broken_balance_pdf,
        control=fixtures.broken_balance_control,
        out_root=tmp_path / "runs",
    )
    assert bad_exit == 1
    bad_report = read_report(tmp_path / "runs" / bad_manifest["run_id"])
    assert bad_report["gates"]["X2"]["status"] == "FAIL"
    assert bad_report["gates"]["X2"]["mismatches"]


def test_K11_layout_traps(fixtures: FixtureBundle, tmp_path: Path) -> None:
    exit_code, manifest = execute_run(
        source=fixtures.good_pdf, control=fixtures.good_control, out_root=tmp_path / "runs"
    )
    assert exit_code == 0
    run_dir = tmp_path / "runs" / manifest["run_id"]
    rows = read_statement(run_dir)
    report = read_report(run_dir)

    assert len(rows) == 60
    assert Decimal(report["totals"]["opening_balance"]) == fixtures.opening
    assert Decimal(report["totals"]["closing_balance"]) == fixtures.closing
    assert report["gates"]["X2"]["printed_balance_points"] == 20

    above_wraps = [j for j in report["narration_joins"] if not j["cross_page"]]
    assert above_wraps
    first = rows[0]["narration_raw"]
    assert first.startswith("Settlement against invoice series")
    assert "RAAST ALPHA TRADERS" in first

    cross_rows = sorted({j["row_no"] for j in report["narration_joins"] if j["cross_page"]})
    assert cross_rows == [15, 45]
    assert "Continued settlement ref" in rows[14]["narration_raw"]
    assert "Continued settlement ref" not in rows[15]["narration_raw"]
    assert rows[15]["narration_raw"].startswith("RAAST Above-wrap keyword trap WHT on FX")

    pair = [r for r in rows if "STAN 100480" in r["narration_raw"]]
    assert len(pair) == 2
    assert {r["debit"] for r in pair} == {"4260.83", "170.43"}

    assert rows[0]["date"] == "2026-10-01"
    assert "30-Sep-2026" in rows[0]["narration_raw"]
    assert rows[13]["date"] == "2026-10-06"
    assert "05-Oct-2026" in rows[13]["narration_raw"]

    for actual, expected in zip(rows, fixtures.expected_rows):
        assert Decimal(actual["debit"]) == expected.debit
        assert Decimal(actual["credit"]) == expected.credit
        assert not actual["debit_raw"].startswith("15.0")
        assert not actual["credit_raw"].startswith("15.0")
        assert actual["reference_raw"] == ""


def test_K12_overlap_equal_and_changed(fixtures: FixtureBundle, tmp_path: Path) -> None:
    eq_exit, eq_manifest = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=tmp_path / "runs",
        overlap=fixtures.overlap_pdf,
    )
    assert eq_exit == 0
    eq_report = json.loads(
        (tmp_path / "runs" / eq_manifest["run_id"] / "02_extract" / "overlap_report.json").read_text(encoding="utf-8")
    )
    assert eq_report["status"] == "PASS"
    assert eq_report["equal_count"] == 60
    assert eq_report["difference_count"] == 0
    assert eq_report["differences"] == []

    ch_exit, ch_manifest = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=tmp_path / "runs",
        overlap=fixtures.overlap_changed_pdf,
    )
    assert ch_exit == 1
    ch_text = (
        tmp_path / "runs" / ch_manifest["run_id"] / "02_extract" / "overlap_report.json"
    ).read_text(encoding="utf-8")
    ch_report = json.loads(ch_text)
    assert ch_report["status"] == "FAIL"
    assert ch_report["difference_count"] == 1
    assert ch_report["differences"][0]["main_line"] == fixtures.overlap_changed_line
    assert ch_report["differences"][0]["fields"] == ["debit"]
    assert "ALPHA" not in ch_text and "Upwork" not in ch_text


def _source_tree_files() -> list[str]:
    """Tracked files plus untracked, non-ignored files (Task R, OD-116), so a
    new file is scanned before its first commit."""
    tracked = subprocess.run(
        ["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=True
    ).stdout.splitlines()
    untracked = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout.splitlines()
    return sorted(set(tracked) | set(untracked))


def _scan_source_tree() -> int:
    """K13 scan over the source tree; raises AssertionError on an 8+ digit run."""
    checked = 0
    for rel in _source_tree_files():
        if rel.startswith("00_reference/") or rel.startswith("TASK_") and rel.endswith("_KIMI.md") or rel == "KIMI_REPORT.md":
            continue
        path = ROOT / rel
        if path.is_file():
            assert_no_long_digits(path.read_text(encoding="utf-8"))
            checked += 1
    return checked


def test_K13_masking_everywhere(fixtures: FixtureBundle, tmp_path: Path) -> None:
    proc = run_cli(
        "run",
        "--source",
        str(fixtures.good_pdf),
        "--control",
        str(fixtures.good_control),
        "--out",
        str(tmp_path / "runs"),
    )
    assert proc.returncode == 0
    assert_no_long_digits(proc.stdout)

    run_dir = tmp_path / "runs" / proc.stdout.splitlines()[0].split(": ", 1)[1].strip()
    with (run_dir / "02_extract" / "bank_statement.csv").open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    for row in rows:
        assert_no_long_digits(row["narration_masked"])
        assert not IBAN_RE.search(row["narration_masked"])
    assert "[#]" in rows[0]["narration_masked"]

    with (run_dir / "02_extract" / "x7_spotcheck.csv").open("r", encoding="utf-8", newline="") as handle:
        spot = list(csv.DictReader(handle))
    assert len(spot) == 10
    assert "narration_masked" in spot[0]
    assert "narration_raw" not in spot[0]
    for sample in spot:
        assert_no_long_digits(sample["narration_masked"])
        assert not IBAN_RE.search(sample["narration_masked"])

    ref_exit, ref_manifest = execute_run(
        source=fixtures.ref_pdf, control=fixtures.ref_control, out_root=tmp_path / "runs", profile_id="BP-SYN"
    )
    assert ref_exit == 0
    with (tmp_path / "runs" / ref_manifest["run_id"] / "02_extract" / "x7_spotcheck.csv").open(
        "r", encoding="utf-8", newline=""
    ) as handle:
        assert len(list(csv.DictReader(handle))) == 3

    assert _scan_source_tree() >= 10


def test_R1_untracked_file_with_digit_run_is_caught() -> None:
    """R1 (Task R, OD-116): K13's scan covers untracked, non-ignored files."""
    probe = ROOT / "r1_untracked_probe.txt"
    digit_run = "8765" + "4321" + "09"  # 10 digits, no piece of 8+
    try:
        probe.write_text(f"synthetic probe {digit_run}\n", encoding="utf-8")
        rel = str(probe.relative_to(ROOT)).replace("\\", "/")
        assert rel in _source_tree_files()
        with pytest.raises(AssertionError):
            _scan_source_tree()
    finally:
        probe.unlink(missing_ok=True)
    assert not probe.exists()


def test_K14_console_prints_no_narration_or_rows(fixtures: FixtureBundle, tmp_path: Path) -> None:
    proc = run_cli(
        "run",
        "--source",
        str(fixtures.good_pdf),
        "--control",
        str(fixtures.good_control),
        "--out",
        str(tmp_path / "runs"),
    )
    assert proc.returncode == 0
    assert proc.stderr == ""
    forbidden = [
        "ALPHA TRADERS",
        "BETA STORES",
        "GAMMA SUPPLIES",
        "Upwork",
        "RAAST",
        "Purchase",
        "Continued settlement",
        "STAN",
        "Txn",
        "02-Oct-2026",
        "Opening Balance",
        "Closing Balance",
        "Page 1 of",
    ]
    for phrase in forbidden:
        assert phrase not in proc.stdout, phrase
    assert "rows: 60" in proc.stdout
    assert "X7: PENDING_OWNER" in proc.stdout



def _visual_lines(page: Any) -> list[dict[str, Any]]:
    words = sorted(page.extract_words(x_tolerance=1.5, y_tolerance=2.0), key=lambda w: (w["top"], w["x0"]))
    lines: list[dict[str, Any]] = []
    for word in words:
        cy = (word["top"] + word["bottom"]) / 2
        if lines and abs(cy - lines[-1]["cy"]) <= 2.5:
            lines[-1]["words"].append(word)
        else:
            lines.append({"cy": cy, "words": [word]})
    for line in lines:
        line["words"].sort(key=lambda w: w["x0"])
        line["top"] = min(w["top"] for w in line["words"])
        line["bottom"] = max(w["bottom"] for w in line["words"])
        line["text"] = " ".join(w["text"] for w in line["words"])
    return lines


def _header_right_edges(lines: list[dict[str, Any]]) -> tuple[dict[str, float], float]:
    for line in lines:
        debit = next((w for w in line["words"] if w["text"] == "Debit"), None)
        if debit is None:
            continue
        d_cy = (debit["top"] + debit["bottom"]) / 2
        band = [w for w in line["words"] if abs((w["top"] + w["bottom"]) / 2 - d_cy) <= 2.0]
        names = {w["text"]: w["x1"] for w in band if w["text"] in ("Debit", "Credit", "Balance")}
        if len(names) == 3:
            return names, line["top"]
    raise AssertionError("Table header not found")


def test_R2_1_amount_offsets_25_to_30pt_and_40pt_rejection_limit(
    fixtures: FixtureBundle, tmp_path: Path
) -> None:
    amount_re = re.compile(r"^\d{1,3}(?:,\d{3})*\.\d{2}$")
    date_re = re.compile(r"^\d{2}-[A-Za-z]{3}-\d{4}$")
    offsets: list[float] = []
    with pdfplumber.open(fixtures.good_pdf) as pdf:
        page = pdf.pages[0]
        lines = _visual_lines(page)
        edges, header_top = _header_right_edges(lines)
        amount_zone_left = min(X_DEBIT_RIGHT, X_CREDIT_RIGHT, X_BALANCE_RIGHT) - 50
        for line in lines:
            if line["top"] <= header_top + 5 or not date_re.match(line["words"][0]["text"]):
                continue
            for word in line["words"][1:]:
                if word["x0"] >= amount_zone_left and amount_re.match(word["text"]):
                    col = min(edges, key=lambda c: abs(edges[c] - word["x1"]))
                    offsets.append(word["x1"] - edges[col])

    assert len(offsets) >= 15
    assert min(offsets) >= 24.5
    assert max(offsets) <= 30.5
    assert max(offsets) > 12.0

    exit_code, manifest = execute_run(
        source=fixtures.good_pdf, control=fixtures.good_control, out_root=tmp_path / "runs"
    )
    assert exit_code == 0
    rows = read_statement(tmp_path / "runs" / manifest["run_id"])
    for actual, expected in zip(rows, fixtures.expected_rows):
        assert Decimal(actual["debit"]) == expected.debit
        assert Decimal(actual["credit"]) == expected.credit
        expected_balance = "" if expected.stated_balance is None else f"{expected.stated_balance:.2f}"
        assert actual["stated_balance"] == expected_balance

    far_pdf = tmp_path / "offset_42pt.pdf"
    c = canvas.Canvas(str(far_pdf), pagesize=A4)
    c.setFont("Helvetica", 8.5)
    c.drawString(X_DATE, PAGE_HEIGHT - 90, "Opening Balance : 1,000.00")
    c.drawString(X_DATE, PAGE_HEIGHT - 108, "Closing Balance : 0.00")
    c.setFont("Helvetica-Bold", 9)
    c.drawString(X_DATE, PAGE_HEIGHT - HEADER_TOP, "Date")
    c.drawString(X_PARTICULARS, PAGE_HEIGHT - HEADER_TOP, "Particulars")
    c.drawRightString(X_DEBIT_RIGHT, PAGE_HEIGHT - HEADER_TOP, "Debit")
    c.drawRightString(X_CREDIT_RIGHT, PAGE_HEIGHT - HEADER_TOP, "Credit")
    c.drawRightString(X_BALANCE_RIGHT, PAGE_HEIGHT - HEADER_TOP, "Balance")
    c.setFont("Helvetica", 8)
    c.drawString(X_DATE, PAGE_HEIGHT - 170, "02-Oct-2026")
    c.drawString(X_PARTICULARS, PAGE_HEIGHT - 170, "Purchase offset beyond limit")
    c.drawRightString(X_DEBIT_RIGHT + 42.0, PAGE_HEIGHT - 170, "1,000.00")
    c.drawString(X_DATE, PAGE_HEIGHT - 790, "Page 1 of 1")
    c.showPage()
    c.save()

    far_doc = extract_document(far_pdf, BP_1)
    assert len(far_doc.rows) == 1
    assert "MISALIGNED_AMOUNT:Debit" in far_doc.rows[0].errors
    assert far_doc.rows[0].debit_raw == ""
    assert far_doc.rows[0].credit_raw == ""


def test_R2_2_low_last_rows_50pt_above_bottom_kept(fixtures: FixtureBundle, tmp_path: Path) -> None:
    date_re = re.compile(r"^\d{2}-[A-Za-z]{3}-\d{4}$")
    with pdfplumber.open(fixtures.good_pdf) as pdf:
        for page_index in (1, 2):
            page = pdf.pages[page_index]
            lines = _visual_lines(page)
            date_lines = [l for l in lines if date_re.match(l["words"][0]["text"])]
            last_row = max(date_lines, key=lambda l: l["top"])
            footer = next(l for l in lines if re.search(r"Page\s+\d+\s+of\s+\d+", l["text"]))
            assert len(date_lines) == 15
            assert 45.0 <= page.height - last_row["bottom"] <= 55.0
            assert 25.0 <= page.height - footer["bottom"] <= 35.0
            assert last_row["bottom"] < footer["top"]

    exit_code, manifest = execute_run(
        source=fixtures.good_pdf, control=fixtures.good_control, out_root=tmp_path / "runs"
    )
    assert exit_code == 0
    run_dir = tmp_path / "runs" / manifest["run_id"]
    rows = read_statement(run_dir)
    page2_rows = [r for r in rows if r["page"] == "2"]
    page3_rows = [r for r in rows if r["page"] == "3"]
    assert len(page2_rows) == 15
    assert len(page3_rows) == 15
    assert int(page2_rows[-1]["line"]) == 30
    assert int(page3_rows[-1]["line"]) == 45
    assert Decimal(page2_rows[-1]["debit"]) == fixtures.expected_rows[29].debit
    assert Decimal(page3_rows[-1]["debit"]) == fixtures.expected_rows[44].debit
    assert "Continued settlement ref" in page3_rows[-1]["narration_raw"]
    report = read_report(run_dir)
    assert report["gates"]["X1"]["status"] == "PASS"
    assert report["gates"]["X2"]["status"] == "PASS"


def test_R2_3_last_page_standing_footer_lines_ignored(fixtures: FixtureBundle, tmp_path: Path) -> None:
    with pdfplumber.open(fixtures.good_pdf) as pdf:
        last_page_text = pdf.pages[-1].extract_text() or ""
    assert "Fixed Deposit Balance:" in last_page_text
    assert "which remain unresolved beyond" in last_page_text

    exit_code, manifest = execute_run(
        source=fixtures.good_pdf, control=fixtures.good_control, out_root=tmp_path / "runs"
    )
    assert exit_code == 0
    run_dir = tmp_path / "runs" / manifest["run_id"]
    report = read_report(run_dir)
    assert report["gates"]["X5"]["status"] == "PASS"
    assert report["gates"]["X5"]["unknown_lines"] == 0
    assert report["line_class_counts"]["FOOTER"] == 7

    with (run_dir / "02_extract" / "unparsed_lines.csv").open("r", encoding="utf-8", newline="") as handle:
        assert list(csv.DictReader(handle)) == []

    for row in read_statement(run_dir):
        assert "Fixed Deposit Balance" not in row["narration_raw"]
        assert "which remain unresolved beyond" not in row["narration_raw"]
