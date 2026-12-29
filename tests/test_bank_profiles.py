"""Task L: four new bank profiles (BP-2..BP-5) for stage 02, synthetic only.

Layout facts imitate the owner's measured November 2026 statements; all data
is synthetic. BP-1 behaviour must stay byte-for-byte identical (L9).
"""
from __future__ import annotations

import csv
import json
import re
from collections import Counter
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from hmb_engine import pipeline as pipeline_module
from hmb_engine.extract import extract_document, evaluate_gates
from hmb_engine.pipeline import execute_run
from hmb_engine.profiles import BP_1, PROFILES, get_profile
from hmb_engine.util import sha256_bytes
from tests.fixtures_gen import (
    FixtureBundle,
    SyntheticRow,
    build_october_rows,
    write_control_sheet,
    write_currency_declaration,
)
from tests.fixtures_profiles import (
    ProfileFixtures,
    generate_profile_fixtures,
    render_bp2_pdf,
    render_bp3_pdf,
    render_bp4_offset_cells_pdf,
    render_bp4_pdf,
    render_bp5_pdf,
)

PROFILE_IDS = ("BP-2", "BP-3", "BP-4", "BP-5")

SHA256_RE = re.compile(r"\b[0-9a-fA-F]{64}\b")
RUN_ID_RE = re.compile(r"\b\d{8}T\d{6}Z-[0-9a-f]{8}\b")
ISO_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
LONG_DIGITS_RE = re.compile(r"\d{8,}")

BP1_STATEMENT_SHA256 = (
    "8810373" + "303e59b" + "3753132" + "021d7b2" + "ab7007a" + "c21e97f" + "a513664" + "d4dc5de" + "af44bfe3"
)


def assert_no_long_digits(text: str) -> None:
    cleaned = SHA256_RE.sub("", text)
    cleaned = RUN_ID_RE.sub("", cleaned)
    cleaned = ISO_DATE_RE.sub("", cleaned)
    assert not LONG_DIGITS_RE.search(cleaned), LONG_DIGITS_RE.findall(cleaned)


@pytest.fixture(scope="session")
def profile_fixtures(tmp_path_factory: pytest.TempPathFactory) -> ProfileFixtures:
    rows, closing = build_october_rows()
    return generate_profile_fixtures(tmp_path_factory.mktemp("profile_fixtures"), rows, closing)


def _control_dict(path: Path) -> dict[str, Any]:
    fields: dict[str, str] = {}
    with path.open("r", encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            fields[row["field"]] = row["value"]
    return {
        "period_start": fields["period_start"],
        "period_end": fields["period_end"],
        "opening_balance": Decimal(fields["opening_balance"]),
        "closing_balance": Decimal(fields["closing_balance"]),
        "row_count": int(fields["row_count"]),
        "debit_row_count": int(fields["debit_row_count"]),
        "credit_row_count": int(fields["credit_row_count"]),
        "total_debits": Decimal(fields["total_debits"]),
        "total_credits": Decimal(fields["total_credits"]),
    }


def _gates(doc: Any, control_path: Path) -> dict[str, dict[str, Any]]:
    control = _control_dict(control_path)
    gates, _ = evaluate_gates(
        doc,
        control,
        {},
        rerun_csv_sha256=sha256_bytes(doc.statement_csv_bytes()),
    )
    return gates


def _extract(pid: str, fx: ProfileFixtures) -> Any:
    return extract_document(fx.pdfs[pid], get_profile(pid))


# L1 -------------------------------------------------------------------------


@pytest.mark.parametrize("pid", PROFILE_IDS)
def test_L1_clean_month_extracts_every_row(pid: str, profile_fixtures: ProfileFixtures) -> None:
    doc = _extract(pid, profile_fixtures)
    rows = profile_fixtures.rows
    assert len(doc.rows) == len(rows)
    assert not doc.unparsed
    assert not doc.meta_errors
    assert not [r for r in doc.rows if r.errors]
    assert doc.opening_balance == profile_fixtures.opening
    assert doc.closing_balance == profile_fixtures.closing
    assert doc.opening_balance + doc.sum_credits - doc.sum_debits == doc.closing_balance

    if pid == "BP-3":
        # Amount-anchored rows follow visual order (a row's amount may print on
        # the same line as the previous row's wrap); compare as a multiset and
        # check the running chain at every printed balance.
        got = Counter((r.txn_date, r.debit, r.credit) for r in doc.rows)
        expected = Counter((r.posting_date, r.debit, r.credit) for r in rows)
        assert got == expected
        per_day = Counter(r.txn_date for r in doc.rows)
        assert set(per_day.values()) == {3}
        running = doc.opening_balance
        checked = 0
        for row in doc.rows:
            running += row.credit - row.debit
            if row.stated_balance is not None:
                assert row.stated_balance == running
                checked += 1
        assert checked == sum(1 for r in rows if r.stated_balance is not None)
    else:
        for extracted, expected in zip(doc.rows, rows):
            assert extracted.txn_date == expected.posting_date
            assert extracted.debit == expected.debit
            assert extracted.credit == expected.credit
            assert extracted.stated_balance is not None

    gates = _gates(doc, profile_fixtures.controls[pid])
    assert gates["X1"]["status"] == "PASS"
    assert gates["X2"]["status"] == "PASS"
    assert gates["X5"]["status"] == "PASS"
    assert gates["X6"]["status"] == "PASS"
    assert gates["X8"]["status"] == "PASS"
    if pid == "BP-3":
        assert gates["X3"]["status"] == "PASS"  # printed totals checked
    else:
        assert gates["X3"]["status"] == "NOT_PRINTED"
    assert gates["X4"]["status"] == "NOT_PRINTED"


# L2 / L3 --------------------------------------------------------------------


@pytest.mark.parametrize("pid", PROFILE_IDS)
def test_L2_missing_row_breaks_gates(pid: str, profile_fixtures: ProfileFixtures, tmp_path: Path) -> None:
    rows = profile_fixtures.rows
    pdf = tmp_path / f"{pid}_missing.pdf"
    renderers = {"BP-2": render_bp2_pdf, "BP-3": render_bp3_pdf, "BP-4": render_bp4_pdf, "BP-5": render_bp5_pdf}
    renderers[pid](pdf, rows, profile_fixtures.opening, profile_fixtures.closing, drop_index=10)
    control = tmp_path / f"{pid}_missing_control.csv"
    # Control sheet still describes the full month: the run must fail closed.
    write_control_sheet(control, pdf, rows, profile_fixtures.opening, profile_fixtures.closing)
    decl = tmp_path / f"{pid}_decl.csv"
    write_currency_declaration(decl, profile_id=pid)

    exit_code, manifest = execute_run(
        source=pdf,
        control=control,
        out_root=tmp_path / "runs",
        currency_decl=decl,
        profile_id=pid,
    )
    # Gate failures exit 1, matching every prior stage-02 gate test.
    assert exit_code == 1
    run_dir = tmp_path / "runs" / manifest["run_id"]
    report = json.loads((run_dir / "02_extract/extraction_report.json").read_text(encoding="utf-8"))
    gates = {k: v["status"] for k, v in report["gates"].items()}
    assert gates["X6"] == "FAIL"
    assert gates["X1"] == "FAIL" or gates["X2"] == "FAIL"


@pytest.mark.parametrize("pid", PROFILE_IDS)
def test_L3_unplaceable_line_fails_closed(pid: str, profile_fixtures: ProfileFixtures, tmp_path: Path) -> None:
    rows = profile_fixtures.rows
    pdf = tmp_path / f"{pid}_unknown.pdf"
    renderers = {"BP-2": render_bp2_pdf, "BP-3": render_bp3_pdf, "BP-4": render_bp4_pdf, "BP-5": render_bp5_pdf}
    renderers[pid](pdf, rows, profile_fixtures.opening, profile_fixtures.closing, unknown_line=True)
    doc = extract_document(pdf, get_profile(pid))
    assert doc.unparsed, "the stray line must land in unparsed_lines.csv"
    gates = _gates(doc, profile_fixtures.controls[pid])
    assert gates["X5"]["status"] == "FAIL"
    assert gates["X5"]["unacknowledged_unknown_lines"] == len(doc.unparsed)


# L4 / L5 (BP-3) -------------------------------------------------------------


def test_L4_bp3_inherit_value_date_and_end_of_day_check(profile_fixtures: ProfileFixtures) -> None:
    doc = _extract("BP-3", profile_fixtures)
    rows = profile_fixtures.rows
    # Rows without a printed date inherited their day's date: exactly three
    # rows per day, all equal to the fixture's posting dates (the statement
    # prints a value date one day later on every row; it is never the posting
    # date because per-day counts would break).
    per_day = Counter(r.txn_date for r in doc.rows)
    assert set(per_day.values()) == {3}
    # Posting dates only: the printed value date (posting date + 1) never wins.
    assert set(per_day) == {r.posting_date for r in rows}

    # A wrong amount mid-day is caught by the end-of-day balance check (X2).
    broken = extract_document(profile_fixtures.bp3_broken_midday_pdf, get_profile("BP-3"))
    gates = _gates(broken, profile_fixtures.bp3_broken_midday_control)
    assert gates["X2"]["status"] == "FAIL"
    assert gates["X2"]["mismatches"]


def test_L5_bp3_db_suffix_and_negative_balance(profile_fixtures: ProfileFixtures) -> None:
    doc = extract_document(profile_fixtures.bp3_negative_pdf, get_profile("BP-3"))
    assert len(doc.rows) == 4
    assert not doc.unparsed
    assert not [r for r in doc.rows if r.errors]
    # DB suffix -> debit; plain -> credit.
    assert [r.debit for r in doc.rows] == [Decimal("500.00"), Decimal("2500.00"), Decimal("100.00"), Decimal("0.00")]
    assert [r.credit for r in doc.rows] == [Decimal("0.00"), Decimal("0.00"), Decimal("0.00"), Decimal("800.00")]
    # Running-finance balance goes negative and is checked, not rejected.
    assert doc.rows[2].stated_balance == Decimal("-1100.00")
    assert doc.rows[2].balance_raw.endswith("DB")
    assert doc.rows[3].stated_balance == Decimal("-300.00")
    gates = _gates(doc, profile_fixtures.bp3_negative_control)
    assert gates["X1"]["status"] == "PASS"
    assert gates["X2"]["status"] == "PASS"
    assert gates["X6"]["status"] == "PASS"


# L6 (BP-4) ------------------------------------------------------------------


def test_L6_bp4_prefix_placeholder_column_order(profile_fixtures: ProfileFixtures) -> None:
    doc = _extract("BP-4", profile_fixtures)
    assert doc.opening_balance == profile_fixtures.opening
    assert doc.closing_balance == profile_fixtures.closing
    credits = [r for r in doc.rows if r.credit > 0]
    debits = [r for r in doc.rows if r.debit > 0]
    assert credits and debits
    # PKR prefix is stripped for the value and kept in the raw field.
    for row in credits:
        assert row.credit_raw.startswith("PKR")
        assert row.debit == 0 and row.debit_raw == ""
    for row in debits:
        assert row.debit_raw.startswith("PKR")
        assert row.credit == 0 and row.credit_raw == ""
    # "-" placeholder: never appears as an amount and never errors.
    assert all(row.debit_raw != "-" and row.credit_raw != "-" for row in doc.rows)
    # Credit column sits left of the Debit column and both assign correctly.
    gates = _gates(doc, profile_fixtures.controls["BP-4"])
    assert gates["X6"]["status"] == "PASS"


# L7 (BP-5) ------------------------------------------------------------------


def test_L7_bp5_wrapping_footer_and_single_txn(profile_fixtures: ProfileFixtures) -> None:
    doc = _extract("BP-5", profile_fixtures)
    assert len(doc.rows) == 60
    # A description printed above its date/amount line attaches to its own row.
    above = doc.rows[2]
    assert above.narration_raw.startswith("Switch ATM withdrawal")
    assert above.txn_date == "2026-10-01"
    # Footer notices never become rows.
    assert all("Regulatory" not in r.narration_raw and "insured" not in r.narration_raw for r in doc.rows)

    single = extract_document(profile_fixtures.bp5_single_pdf, get_profile("BP-5"))
    assert len(single.rows) == 1
    assert single.rows[0].debit == Decimal("12500.00")
    assert single.rows[0].narration_raw.startswith("SYNTHETIC SINGLE WITHDRAWAL")
    assert single.opening_balance == Decimal("75000.00")
    gates = _gates(single, profile_fixtures.bp5_single_control)
    assert gates["X1"]["status"] == "PASS"
    assert gates["X2"]["status"] == "PASS"
    assert gates["X6"]["status"] == "PASS"


# L8 (BP-2) ------------------------------------------------------------------


def test_L8_bp2_three_word_dates_and_wrapping(profile_fixtures: ProfileFixtures) -> None:
    doc = _extract("BP-2", profile_fixtures)
    assert doc.rows[0].txn_date_raw == "01 Oct 2026"
    assert doc.rows[0].txn_date == "2026-10-01"
    # Opening read from the Balance column of the opening line.
    assert doc.opening_balance == profile_fixtures.opening
    # The long description (five lines) is attached whole to its own row.
    idx = profile_fixtures.bp2_long_description_index
    row = doc.rows[idx]
    for word in ("RAAST", "ZETA", "AGENCIES", "Settlement", "invoice", "Transfer", "confirmation"):
        assert word in row.narration_raw
    assert row.credit > 0
    assert row.stated_balance is not None


# L9 (BP-1 unchanged) --------------------------------------------------------


def test_L9_bp1_byte_identical(fixtures: FixtureBundle) -> None:
    doc = extract_document(fixtures.good_pdf, BP_1)
    assert sha256_bytes(doc.statement_csv_bytes()) == BP1_STATEMENT_SHA256
    assert PROFILES["BP-1"] is BP_1
    for pid in PROFILE_IDS:
        assert pid in PROFILES


# L10 ------------------------------------------------------------------------


@pytest.mark.parametrize("pid", PROFILE_IDS)
def test_L10_full_pipeline_per_profile(
    pid: str, profile_fixtures: ProfileFixtures, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    exit_code, manifest = execute_run(
        source=profile_fixtures.pdfs[pid],
        control=profile_fixtures.controls[pid],
        out_root=tmp_path / "runs",
        ledger=profile_fixtures.ledgers[pid],
        currency_decl=profile_fixtures.declarations[pid],
        profile_id=pid,
    )
    assert manifest["stages"]["08_independent_validation"]["status"] == "PASS"
    run_dir = tmp_path / "runs" / manifest["run_id"]
    convert_report = json.loads((run_dir / "03_convert/convert_report.json").read_text(encoding="utf-8"))
    # Statement identity: the profile's GL code drives ledger row selection.
    assert convert_report["gl_code"] == get_profile(pid).gl_code
    assert convert_report["profile_id"] == pid
    bank_meta = list(csv.DictReader((run_dir / "02_extract/bank_meta.csv").open("r", encoding="utf-8", newline="")))[0]
    assert bank_meta["profile_id"] == pid
    # L11: no row content or long digit runs on the console; masked columns
    # are masked (raw columns keep text exactly as extracted, per spec §6.3).
    for line in pipeline_module.build_console_lines(run_dir, manifest):
        print(line)
    out = capsys.readouterr().out
    assert "RAAST" not in out and "TRADERS" not in out and "PKR" not in out
    assert_no_long_digits(out)
    for path in sorted(run_dir.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix == ".csv":
            with path.open("r", encoding="utf-8", newline="") as handle:
                for row in csv.DictReader(handle):
                    for column, value in row.items():
                        if "masked" in column and value:
                            assert_no_long_digits(value)
        elif path.suffix in (".json", ".md"):
            assert_no_long_digits(path.read_text(encoding="utf-8"))


# Task M: real-layout fixes from the owner's measured November PDFs --------


def _m_row(iso: str, description: str, debit: Decimal, credit: Decimal) -> SyntheticRow:
    return SyntheticRow(
        posting_date=iso,
        txn_date_in_narration=iso,
        segments=[description],
        cross_page_tail=[],
        debit=debit,
        credit=credit,
        stated_balance=None,
        stan="",
        kind="normal",
    )


def _m_closing(opening: Decimal, rows: list[SyntheticRow]) -> Decimal:
    return opening + sum((r.credit - r.debit for r in rows), Decimal("0.00"))


def test_M1_bp2_wide_debit_assigned_by_right_edge(tmp_path: Path) -> None:
    # A wide debit starts left of the Debit header (x0 ~396 < header ~429)
    # but still ends at the Debit edge (449); only the right edge places it.
    opening = Decimal("5000000.00")
    rows = [
        _m_row("2026-10-01", "SYNTHETIC CREDIT ONE", Decimal("0.00"), Decimal("5000.00")),
        _m_row("2026-10-02", "SYNTHETIC WIDE DEBIT TWO", Decimal("1234567.89"), Decimal("0.00")),
        _m_row("2026-10-03", "SYNTHETIC SMALL DEBIT THREE", Decimal("250.00"), Decimal("0.00")),
    ]
    pdf = tmp_path / "bp2_wide.pdf"
    render_bp2_pdf(pdf, rows, opening, _m_closing(opening, rows))
    doc = extract_document(pdf, get_profile("BP-2"))
    assert len(doc.rows) == 3
    assert not doc.unparsed
    assert not [r for r in doc.rows if r.errors]
    assert doc.rows[1].debit == Decimal("1234567.89")
    assert doc.rows[1].debit_raw == "1,234,567.89"
    assert "WIDE DEBIT" in doc.rows[1].narration_raw
    assert doc.opening_balance == opening
    assert doc.closing_balance == _m_closing(opening, rows)


def test_M2_bp2_rows_12_5_apart_wrap_stays_above(tmp_path: Path) -> None:
    # The wrap line ("FOUR") sits 10.5pt below the first anchor and only 2pt
    # above the second anchor: nearest-anchor attachment would steal it, the
    # wrap must stay with the row above it.
    opening = Decimal("100000.00")
    rows = [
        _m_row("2026-10-01", "SYNTHETIC WIDE DEBIT ONE TWO THREE FOUR", Decimal("100.00"), Decimal("0.00")),
        _m_row("2026-10-02", "SYNTHETIC SECOND ROW", Decimal("50.00"), Decimal("0.00")),
    ]
    pdf = tmp_path / "bp2_close.pdf"
    render_bp2_pdf(pdf, rows, opening, _m_closing(opening, rows))
    doc = extract_document(pdf, get_profile("BP-2"))
    assert len(doc.rows) == 2
    first, second = doc.rows
    assert "THREE" in first.narration_raw
    assert "FOUR" in first.narration_raw
    assert "FOUR" not in second.narration_raw
    assert second.narration_raw == "SYNTHETIC SECOND ROW"
    assert first.debit == Decimal("100.00")
    assert second.debit == Decimal("50.00")
    assert not [r for r in doc.rows if r.errors] and not doc.unparsed


def test_M3_bp2_page1_bottom_row_and_wrap_kept(tmp_path: Path) -> None:
    # Page 1 runs down to ~760: the last anchor sits at ~748 with its wrap
    # at ~759, below the old 35pt cut-off, and must not be dropped.
    opening = Decimal("100000.00")
    rows = [
        _m_row(
            f"2026-10-{(idx % 27) + 1:02d}",
            f"SYNTHETIC PACKED ROW {idx} ALPHA BRAVO CHARLIE",
            Decimal("10.00"),
            Decimal("0.00"),
        )
        for idx in range(38)
    ]
    pdf = tmp_path / "bp2_bottom.pdf"
    render_bp2_pdf(pdf, rows, opening, _m_closing(opening, rows))
    doc = extract_document(pdf, get_profile("BP-2"))
    assert len(doc.rows) == 38
    assert not doc.unparsed
    assert not [r for r in doc.rows if r.errors]
    # The deepest page-1 anchor sits just inside the 760 limit with its wrap
    # below the old cut-off; both survive with their full narration.
    bottom = max((r for r in doc.rows if r.page == 1), key=lambda r: r.top)
    assert bottom.row_no != 6  # fixture row index 5 carries extra phrases
    assert 740.0 <= bottom.top <= 754.0
    assert "CHARLIE" in bottom.narration_raw  # the wrap below y~757 survives
    assert doc.closing_balance == _m_closing(opening, rows)


def test_M4_bp2_last_page_closing_then_footer_notice(profile_fixtures: ProfileFixtures) -> None:
    doc = _extract("BP-2", profile_fixtures)
    assert doc.opening_balance == profile_fixtures.opening
    assert doc.closing_balance == profile_fixtures.closing
    assert not doc.unparsed
    assert not doc.meta_errors
    # The "Please notify your branch of any discrepancies" notice and the
    # rest of the last page are footer, never rows or unknown lines.
    assert all("discrepancies" not in r.narration_raw for r in doc.rows)
    assert doc.line_class_counts.get("FOOTER", 0) >= 2


def test_M5_bp3_wide_db_and_plain_amounts_by_right_edge(tmp_path: Path) -> None:
    # DB-suffixed debits end at ~505 and plain credits at ~495, both with x0
    # left of the Amount header at 466; the right edge assigns the column.
    opening = Decimal("2000.00")
    rows = [
        _m_row("2026-11-02", "SYNTHETIC ASKARI CREDIT", Decimal("0.00"), Decimal("4500.00")),
        _m_row("2026-11-03", "SYNTHETIC ASKARI WIDE DEBIT", Decimal("2500.00"), Decimal("0.00")),
        _m_row("2026-11-03", "SYNTHETIC ASKARI SMALL DEBIT", Decimal("75.00"), Decimal("0.00")),
    ]
    pdf = tmp_path / "bp3_wide.pdf"
    printed = render_bp3_pdf(pdf, rows, opening, _m_closing(opening, rows))
    assert printed == _m_closing(opening, rows)
    doc = extract_document(pdf, get_profile("BP-3"))
    assert len(doc.rows) == 3
    assert not doc.unparsed
    assert not [r for r in doc.rows if r.errors]
    assert [r.debit for r in doc.rows] == [Decimal("0.00"), Decimal("2500.00"), Decimal("75.00")]
    assert doc.rows[0].credit == Decimal("4500.00")
    assert doc.rows[1].debit_raw.endswith("DB")


def test_M6_bp3_ins_and_value_columns_are_never_amounts(profile_fixtures: ProfileFixtures) -> None:
    doc = _extract("BP-3", profile_fixtures)
    assert not doc.unparsed
    assert not [r for r in doc.rows if r.errors]
    # Ins#/Time tokens never leak into narration or act as amounts.
    assert all("FT26" not in r.narration_raw for r in doc.rows)


def test_M7_bp3_rows_run_to_746_on_full_pages(tmp_path: Path) -> None:
    opening = Decimal("2000.00")
    count = 38
    rows = [
        _m_row(
            "2026-11-02",
            f"SYNTHETIC DENSE ROW {idx}",
            Decimal("25.00") if idx % 2 else Decimal("0.00"),
            Decimal("0.00") if idx % 2 else Decimal("40.00"),
        )
        for idx in range(count)
    ]
    pdf = tmp_path / "bp3_dense.pdf"
    render_bp3_pdf(pdf, rows, opening, _m_closing(opening, rows))
    doc = extract_document(pdf, get_profile("BP-3"))
    assert len(doc.rows) == count
    assert not doc.unparsed
    assert not [r for r in doc.rows if r.errors]
    # Full pages run down to ~746: the deepest page-1 anchor sits near it.
    bottom = max((r for r in doc.rows if r.page == 1), key=lambda r: r.top)
    assert 735.0 <= bottom.top <= 753.0
    assert doc.opening_balance == opening
    assert doc.closing_balance == _m_closing(opening, rows)


def test_M8_bp3_printed_totals_and_notices_page(profile_fixtures: ProfileFixtures) -> None:
    doc = _extract("BP-3", profile_fixtures)
    rows = profile_fixtures.rows
    # The TOTAL lines after the closing lines feed the printed-totals gate.
    assert doc.printed_total_in == sum((r.credit for r in rows), Decimal("0.00"))
    assert doc.printed_total_out == sum((r.debit for r in rows), Decimal("0.00"))
    # The final page is notices only: none become rows or unknown lines.
    assert all("Notice" not in r.narration_raw for r in doc.rows)
    assert not doc.unparsed


def test_M9_bp4_offset_cells_assign_by_measured_edges(tmp_path: Path) -> None:
    # Credit cells end ~395, Debit ~440, Balance 530-540: none sit under
    # their headers, so assignment must use the measured cell edges.
    pdf = tmp_path / "bp4_offset.pdf"
    amounts = render_bp4_offset_cells_pdf(pdf)
    doc = extract_document(pdf, get_profile("BP-4"))
    assert len(doc.rows) == 3
    assert not doc.unparsed
    assert not [r for r in doc.rows if r.errors]
    assert [r.credit for r in doc.rows] == [amounts[0], Decimal("0.00"), amounts[2]]
    assert [r.debit for r in doc.rows] == [Decimal("0.00"), amounts[1], Decimal("0.00")]
    assert [r.balance_raw for r in doc.rows] == ["PKR2,500.00", "PKR2,250.00", "PKR3,350.00"]


def test_M10_bp4_rows_70pt_apart_from_wrapping(tmp_path: Path) -> None:
    opening = Decimal("10000.00")
    rows = [
        _m_row(
            "2026-10-05",
            "Synthetic Meezan row with a long description that wraps over several lines here",
            Decimal("0.00"),
            Decimal("1500.00"),
        ),
        _m_row("2026-10-06", "Synthetic next row", Decimal("200.00"), Decimal("0.00")),
    ]
    pdf = tmp_path / "bp4_gap.pdf"
    render_bp4_pdf(pdf, rows, opening, _m_closing(opening, rows))
    doc = extract_document(pdf, get_profile("BP-4"))
    assert len(doc.rows) == 2
    first, second = doc.rows
    assert "wraps" in first.narration_raw
    assert "here" in first.narration_raw
    assert second.narration_raw == "Synthetic next row"
    assert second.debit == Decimal("200.00")
    assert second.top - first.top >= 65.0  # wrapped rows stand ~70pt apart
    assert not [r for r in doc.rows if r.errors] and not doc.unparsed


def test_M11_bp5_wide_deposit_by_right_edge(tmp_path: Path) -> None:
    # A wide deposit starts at x0 ~447, left of the Deposit header at 449,
    # but ends at the Deposit edge (480); the right edge assigns the column.
    opening = Decimal("50000.00")
    rows = [
        _m_row("2026-11-02", "SYNTHETIC SC WITHDRAWAL", Decimal("1200.00"), Decimal("0.00")),
        _m_row("2026-11-03", "SYNTHETIC SC WIDE DEPOSIT", Decimal("0.00"), Decimal("1234567.89")),
        _m_row("2026-11-04", "SYNTHETIC SC SMALL DEPOSIT", Decimal("0.00"), Decimal("300.00")),
    ]
    pdf = tmp_path / "bp5_wide.pdf"
    render_bp5_pdf(pdf, rows, opening, _m_closing(opening, rows))
    doc = extract_document(pdf, get_profile("BP-5"))
    assert len(doc.rows) == 3
    assert not doc.unparsed
    assert not [r for r in doc.rows if r.errors]
    assert doc.rows[0].debit == Decimal("1200.00")
    assert doc.rows[1].credit == Decimal("1234567.89")
    assert doc.rows[2].credit == Decimal("300.00")
    assert doc.opening_balance == opening
    assert doc.closing_balance == _m_closing(opening, rows)


def test_M12_bp5_footer_starts_at_626(profile_fixtures: ProfileFixtures) -> None:
    doc = _extract("BP-5", profile_fixtures)
    assert len(doc.rows) == 60
    assert not doc.unparsed
    # "This is an electronic statement" and the notices below y~626 are all
    # footer; the withdrawal/deposit/balance columns above are rows.
    assert all("electronic statement" not in r.narration_raw for r in doc.rows)
    assert all("insured" not in r.narration_raw for r in doc.rows)
    assert doc.line_class_counts.get("FOOTER", 0) >= 5


# Task N: balance and summary lines from the owner's real November runs ----


def test_N1_bp2_closing_amount_two_pt_above_label(tmp_path: Path) -> None:
    # The page-2 closing amount prints 2pt above its "Closing Balance"
    # label; explicit pairing (rule 0) must still read the closing.
    opening = Decimal("100000.00")
    rows = [_m_row("2026-10-01", "SYNTHETIC CLOSING PAIR ROW", Decimal("75.00"), Decimal("0.00"))]
    pdf = tmp_path / "bp2_close_pair.pdf"
    render_bp2_pdf(pdf, rows, opening, _m_closing(opening, rows))
    doc = extract_document(pdf, get_profile("BP-2"))
    assert doc.closing_balance == _m_closing(opening, rows)
    assert doc.line_class_counts.get("CLOSING_BALANCE", 0) == 1
    assert not doc.unparsed
    assert not doc.meta_errors


def test_N2_bp2_wrap_two_pt_above_date_line_not_merged(tmp_path: Path) -> None:
    # Regression for rule 0: a wrap line 2pt above the next date line must
    # stay with the row above it, never merge into the new date row.
    opening = Decimal("100000.00")
    rows = [
        _m_row("2026-10-01", "SYNTHETIC WIDE DEBIT ONE TWO THREE FOUR", Decimal("100.00"), Decimal("0.00")),
        _m_row("2026-10-02", "SYNTHETIC SECOND ROW", Decimal("50.00"), Decimal("0.00")),
    ]
    pdf = tmp_path / "bp2_tight_wrap.pdf"
    render_bp2_pdf(pdf, rows, opening, _m_closing(opening, rows), tight_wrap_pair=True)
    doc = extract_document(pdf, get_profile("BP-2"))
    assert len(doc.rows) == 2
    first, second = doc.rows
    assert "FOUR" in first.narration_raw
    assert "FOUR" not in second.narration_raw
    assert second.narration_raw == "SYNTHETIC SECOND ROW"
    assert second.txn_date == "2026-10-02"
    assert first.debit == Decimal("100.00")
    assert second.debit == Decimal("50.00")
    assert not doc.unparsed
    assert not [r for r in doc.rows if r.errors]


def test_N3_bp3_opening_balance_line_with_date_is_not_a_row(tmp_path: Path) -> None:
    # A line with a date, "** Opening Balance **" and a balance is the
    # opening, never a transaction row.
    opening = Decimal("2000.00")
    rows = [
        _m_row("2026-10-02", "SYNTHETIC ASKARI FIRST", Decimal("0.00"), Decimal("4500.00")),
        _m_row("2026-10-03", "SYNTHETIC ASKARI SECOND", Decimal("250.00"), Decimal("0.00")),
    ]
    pdf = tmp_path / "bp3_opening.pdf"
    render_bp3_pdf(pdf, rows, opening, _m_closing(opening, rows))
    doc = extract_document(pdf, get_profile("BP-3"))
    assert doc.opening_balance == opening
    assert doc.line_class_counts.get("OPENING_BALANCE", 0) == 1
    assert len(doc.rows) == 2
    assert not doc.unparsed
    assert not doc.meta_errors


def test_N4_bp3_closing_block_summary_lines(tmp_path: Path) -> None:
    # Closing Balance is CLOSING_BALANCE; Uncollected Fund and Closing
    # Available Balance are SUMMARY lines, not rows.
    opening = Decimal("2000.00")
    rows = [_m_row("2026-10-02", "SYNTHETIC ASKARI FIRST", Decimal("0.00"), Decimal("4500.00"))]
    pdf = tmp_path / "bp3_block.pdf"
    render_bp3_pdf(pdf, rows, opening, _m_closing(opening, rows))
    doc = extract_document(pdf, get_profile("BP-3"))
    assert doc.closing_balance == _m_closing(opening, rows)
    assert doc.line_class_counts.get("CLOSING_BALANCE", 0) == 1
    assert doc.line_class_counts.get("SUMMARY", 0) == 2
    assert not doc.meta_errors


def test_N4b_bp3_closing_available_mismatch_flagged(tmp_path: Path) -> None:
    # Closing Available Balance different from Closing Balance is flagged.
    opening = Decimal("2000.00")
    rows = [_m_row("2026-10-02", "SYNTHETIC ASKARI FIRST", Decimal("0.00"), Decimal("4500.00"))]
    closing = _m_closing(opening, rows)
    pdf = tmp_path / "bp3_block_mismatch.pdf"
    render_bp3_pdf(pdf, rows, opening, closing, closing_available=closing + Decimal("100.00"))
    doc = extract_document(pdf, get_profile("BP-3"))
    assert "CLOSING_AVAILABLE_MISMATCH" in doc.meta_errors


def test_N5_bp3_total_line_feeds_printed_totals_gate(tmp_path: Path) -> None:
    # "TOTAL WITHDRAWALS <count> <sum> TOTAL DEPOSITS <count> <sum>" feeds
    # the X3 printed-totals gate, not a row with the deposit sum as balance.
    opening = Decimal("2000.00")
    rows = [
        _m_row("2026-10-02", "SYNTHETIC ASKARI CREDIT", Decimal("0.00"), Decimal("4500.00")),
        _m_row("2026-10-03", "SYNTHETIC ASKARI DEBIT", Decimal("1200.00"), Decimal("0.00")),
    ]
    pdf = tmp_path / "bp3_total.pdf"
    render_bp3_pdf(pdf, rows, opening, _m_closing(opening, rows))
    doc = extract_document(pdf, get_profile("BP-3"))
    assert doc.printed_total_in == Decimal("4500.00")
    assert doc.printed_total_out == Decimal("1200.00")
    assert len(doc.rows) == 2
    control = tmp_path / "control.csv"
    write_control_sheet(control, pdf, rows, opening, _m_closing(opening, rows))
    gates = _gates(doc, control)
    assert gates["X3"]["status"] == "PASS"


def test_N6_bp3_last_page_header_band_is_page_header(profile_fixtures: ProfileFixtures) -> None:
    # The notices page repeats the header band (Issued On + print date):
    # the band is PAGE_HEADER on every page, the notices below it FOOTER.
    doc = _extract("BP-3", profile_fixtures)
    assert doc.line_class_counts.get("PAGE_HEADER", 0) >= 2
    assert doc.line_class_counts.get("FOOTER", 0) >= 5
    assert not doc.unparsed


def test_N7_bp3_same_day_rows_no_date_each_with_wrap(tmp_path: Path) -> None:
    # Two same-day rows carry no date of their own (they inherit the day's
    # first date); each has a one-line wrap that must stay with its own row.
    opening = Decimal("2000.00")
    rows = [
        _m_row("2026-10-02", "SYNTHETIC ASKARI DAY START", Decimal("0.00"), Decimal("100.00")),
        _m_row("2026-10-02", "SYNTHETIC ASKARI TAIL ONE ALPHA BRAVO CHARLIE", Decimal("20.00"), Decimal("0.00")),
        _m_row("2026-10-02", "SYNTHETIC ASKARI TAIL TWO DELTA ECHO FOXTROT", Decimal("30.00"), Decimal("0.00")),
    ]
    pdf = tmp_path / "bp3_sameday.pdf"
    render_bp3_pdf(pdf, rows, opening, _m_closing(opening, rows))
    doc = extract_document(pdf, get_profile("BP-3"))
    assert len(doc.rows) == 3
    first, second, third = doc.rows
    assert [r.txn_date for r in doc.rows] == ["2026-10-02"] * 3
    assert "BRAVO" in second.narration_raw
    assert "CHARLIE" in second.narration_raw
    assert "FOXTROT" in third.narration_raw
    assert "BRAVO" not in third.narration_raw
    assert "FOXTROT" not in second.narration_raw
    assert second.debit == Decimal("20.00")
    assert third.debit == Decimal("30.00")
    assert not doc.unparsed
    assert not [r for r in doc.rows if r.errors]


def test_N8_bp4_header_box_opening_and_closing_values(tmp_path: Path) -> None:
    # Opening and Closing Balance print in the header box, each value on the
    # line below its label, PKR-prefixed, starting at the label's x.
    opening = Decimal("10000.00")
    rows = [_m_row("2026-10-05", "Synthetic Meezan row", Decimal("0.00"), Decimal("1500.00"))]
    pdf = tmp_path / "bp4_box.pdf"
    render_bp4_pdf(pdf, rows, opening, _m_closing(opening, rows))
    doc = extract_document(pdf, get_profile("BP-4"))
    assert doc.opening_balance == opening
    assert doc.closing_balance == _m_closing(opening, rows)
    assert doc.line_class_counts.get("OPENING_BALANCE", 0) == 1
    assert doc.line_class_counts.get("CLOSING_BALANCE", 0) == 1
    assert not doc.meta_errors


def test_N9_bp5_balance_bf_is_opening(tmp_path: Path) -> None:
    # "<date> BALANCE B/F <balance>" is the opening balance, not a row.
    opening = Decimal("50000.00")
    rows = [_m_row("2026-10-02", "SYNTHETIC SC ROW", Decimal("1200.00"), Decimal("0.00"))]
    pdf = tmp_path / "bp5_bf.pdf"
    render_bp5_pdf(pdf, rows, opening, _m_closing(opening, rows))
    doc = extract_document(pdf, get_profile("BP-5"))
    assert doc.opening_balance == opening
    assert doc.line_class_counts.get("OPENING_BALANCE", 0) == 1
    assert len(doc.rows) == 1
    assert not doc.unparsed


def test_N10_bp5_last_row_balance_closing_source(tmp_path: Path) -> None:
    # SC prints no closing line: the closing is the last row's printed
    # balance, the report records closing_source, and X1 still closes.
    opening = Decimal("50000.00")
    rows = [
        _m_row("2026-10-02", "SYNTHETIC SC WITHDRAWAL", Decimal("1200.00"), Decimal("0.00")),
        _m_row("2026-10-03", "SYNTHETIC SC DEPOSIT", Decimal("0.00"), Decimal("300.00")),
    ]
    closing = _m_closing(opening, rows)
    pdf = tmp_path / "bp5_lastrow.pdf"
    render_bp5_pdf(pdf, rows, opening, closing)
    doc = extract_document(pdf, get_profile("BP-5"))
    assert doc.rows[-1].stated_balance == closing
    assert doc.closing_balance == closing
    assert doc.closing_source == "last_row_balance"
    control = tmp_path / "control.csv"
    write_control_sheet(control, pdf, rows, opening, closing)
    gates = _gates(doc, control)
    assert gates["X1"]["status"] == "PASS"
    assert gates["X6"]["status"] == "PASS"


# Task O: BP-3 debit marker regression (owner's real rerun after Task N) ---


def test_O1_bp3_glued_db_gives_debit(tmp_path: Path) -> None:
    # The real statement glues the marker: one word "1,234.00DB" in the
    # Amount column is a debit.
    opening = Decimal("2000.00")
    rows = [
        _m_row("2026-10-02", "SYNTHETIC ASKARI DEBIT", Decimal("2500.00"), Decimal("0.00")),
        _m_row("2026-10-03", "SYNTHETIC ASKARI CREDIT", Decimal("0.00"), Decimal("4500.00")),
    ]
    pdf = tmp_path / "bp3_glued.pdf"
    render_bp3_pdf(pdf, rows, opening, _m_closing(opening, rows))
    doc = extract_document(pdf, get_profile("BP-3"))
    assert len(doc.rows) == 2
    assert doc.rows[0].debit == Decimal("2500.00")
    assert doc.rows[0].debit_raw == "2,500.00DB"
    assert doc.rows[0].credit == Decimal("0.00")
    assert doc.rows[1].credit == Decimal("4500.00")
    assert doc.rows[1].debit == Decimal("0.00")
    assert not doc.unparsed
    assert not [r for r in doc.rows if r.errors]


def test_O2_bp3_split_db_marker_gives_debit(tmp_path: Path) -> None:
    # Word extraction can split the glued marker ("1,234.00" + "DB" within
    # 3pt); the split form must still be a debit, never a credit.
    opening = Decimal("2000.00")
    rows = [
        _m_row("2026-10-02", "SYNTHETIC ASKARI SPLIT DEBIT", Decimal("2500.00"), Decimal("0.00")),
        _m_row("2026-10-03", "SYNTHETIC ASKARI CREDIT", Decimal("0.00"), Decimal("4500.00")),
    ]
    pdf = tmp_path / "bp3_split.pdf"
    render_bp3_pdf(pdf, rows, opening, _m_closing(opening, rows), split_db_marker=True)
    doc = extract_document(pdf, get_profile("BP-3"))
    assert len(doc.rows) == 2
    assert doc.rows[0].debit == Decimal("2500.00")
    assert doc.rows[0].debit_raw == "2,500.00DB"
    assert doc.rows[0].credit == Decimal("0.00")
    assert doc.rows[1].credit == Decimal("4500.00")
    assert doc.rows[1].debit == Decimal("0.00")
    assert not doc.unparsed
    assert not [r for r in doc.rows if r.errors]


def test_O3_bp3_plain_amount_gives_credit(tmp_path: Path) -> None:
    # A plain amount token in the Amount column is a credit.
    opening = Decimal("2000.00")
    rows = [_m_row("2026-10-02", "SYNTHETIC ASKARI PLAIN CREDIT", Decimal("0.00"), Decimal("4500.00"))]
    pdf = tmp_path / "bp3_plain.pdf"
    render_bp3_pdf(pdf, rows, opening, _m_closing(opening, rows))
    doc = extract_document(pdf, get_profile("BP-3"))
    assert len(doc.rows) == 1
    assert doc.rows[0].credit == Decimal("4500.00")
    assert doc.rows[0].debit == Decimal("0.00")
    assert not doc.unparsed
    assert not [r for r in doc.rows if r.errors]


def test_O4_bp3_44_6_mix_counts_totals_and_gates(tmp_path: Path) -> None:
    # A 50-row month with 44 debits / 6 credits (5 of them split-marker
    # debits) keeps the right counts, totals and gates — the real November
    # shape.
    opening = Decimal("100000.00")
    rows: list[SyntheticRow] = []
    for idx in range(50):
        day = f"2026-10-{(idx % 27) + 1:02d}"
        if idx in (5, 15, 25, 35, 45, 49):
            rows.append(_m_row(day, f"SYNTHETIC ASKARI CREDIT {idx}", Decimal("0.00"), Decimal("300.00") + idx))
        else:
            rows.append(_m_row(day, f"SYNTHETIC ASKARI DEBIT {idx}", Decimal("100.00") + idx, Decimal("0.00")))
    running = opening
    for row in rows:
        running += row.credit - row.debit
        row.stated_balance = running
    pdf = tmp_path / "bp3_mix.pdf"
    render_bp3_pdf(pdf, rows, opening, _m_closing(opening, rows), split_db_marker=True)
    doc = extract_document(pdf, get_profile("BP-3"))
    assert len(doc.rows) == 50
    assert sum(1 for r in doc.rows if r.debit > 0) == 44
    assert sum(1 for r in doc.rows if r.credit > 0) == 6
    assert sum((r.debit for r in doc.rows), Decimal("0.00")) == sum(
        (r.debit for r in rows), Decimal("0.00")
    )
    assert sum((r.credit for r in doc.rows), Decimal("0.00")) == sum(
        (r.credit for r in rows), Decimal("0.00")
    )
    assert not doc.unparsed
    assert not [r for r in doc.rows if r.errors]
    control = tmp_path / "control.csv"
    write_control_sheet(control, pdf, rows, opening, _m_closing(opening, rows))
    gates = _gates(doc, control)
    for gate in ("X1", "X2", "X3", "X5", "X6"):
        assert gates[gate]["status"] == "PASS", gate


# Task P: BP-3 summary-line pairing (owner's real rerun after Task O) -------


def test_P1_bp3_closing_block_exact_real_layout(tmp_path: Path) -> None:
    # The closing block exactly as measured on the real statement: each date
    # ~2pt above its label; the Closing Balance amount on the label line;
    # the Uncollected Fund and Closing Available amounts alone 1.7pt below
    # their labels. One CLOSING_BALANCE, two SUMMARY lines with amounts,
    # zero UNKNOWN, Closing Available equals Closing.
    opening = Decimal("2000.00")
    rows = [_m_row("2026-10-02", "SYNTHETIC ASKARI FIRST", Decimal("0.00"), Decimal("4500.00"))]
    closing = _m_closing(opening, rows)
    pdf = tmp_path / "bp3_real_block.pdf"
    render_bp3_pdf(pdf, rows, opening, closing)
    doc = extract_document(pdf, get_profile("BP-3"))
    assert doc.closing_balance == closing
    assert doc.line_class_counts.get("CLOSING_BALANCE", 0) == 1
    assert doc.line_class_counts.get("SUMMARY", 0) == 2
    assert doc.line_class_counts.get("UNKNOWN", 0) == 0
    assert not doc.unparsed
    assert not doc.meta_errors
    # Closing Available Balance equals Closing Balance: no mismatch flag.
    assert "CLOSING_AVAILABLE_MISMATCH" not in doc.meta_errors
