from __future__ import annotations

import io
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from hmb_engine.util import format_decimal, sha256_file, write_text

PAGE_WIDTH, PAGE_HEIGHT = A4
OPENING = Decimal("100000.00")

X_DATE = 40
X_PARTICULARS = 115
X_DEBIT_RIGHT = 385
X_CREDIT_RIGHT = 470
X_BALANCE_RIGHT = 555
HEADER_TOP = 140
FIRST_ROW_TOP = 165
CONT_FIRST_ROW_TOP = 185
ROW_PITCH = 40
LINE_STEP = 9.0
FOOTER_TOP = 795

PARTIES = (
    "ALPHA TRADERS",
    "BETA STORES",
    "GAMMA SUPPLIES",
    "DELTA FARMS",
    "EPSILON MART",
    "ZETA AGENCIES",
)

EXTRA_PHRASES = (
    "Settlement against invoice series",
    "Transfer reference confirmation",
    "Branch clearing batch item",
    "Authorized signature verified",
    "Standing instruction schedule",
)


@dataclass
class SyntheticRow:
    posting_date: str
    txn_date_in_narration: str
    segments: list[str]
    cross_page_tail: list[str]
    debit: Decimal
    credit: Decimal
    stated_balance: Decimal | None
    stan: str
    kind: str


@dataclass
class FixtureBundle:
    root: Path
    good_pdf: Path
    good_control: Path
    currency_decl: Path
    expected_rows: list[SyntheticRow]
    opening: Decimal
    closing: Decimal
    image_only_pdf: Path
    encrypted_pdf: Path
    broken_balance_pdf: Path
    broken_balance_control: Path
    unsigned_control: Path
    wrong_total_control: Path
    wrong_source_control: Path
    pdf_named_csv: Path
    xlsx_named_pdf: Path
    bank_csv: Path
    bank_csv_control: Path
    xlsx_control: Path
    ledger_xlsx: Path
    overlap_pdf: Path
    overlap_changed_pdf: Path
    overlap_changed_line: int
    unknown_line_pdf: Path
    unknown_line_control: Path
    printed_closing_mismatch_pdf: Path
    printed_closing_mismatch_control: Path
    ref_pdf: Path
    ref_control: Path
    fx_missing_pdf: Path
    fx_missing_control: Path


def _fake_account(index: int) -> str:
    return str(7 * 10**13 + index * 137)


def _fake_iban(index: int) -> str:
    return "PK36HMBL" + _fake_account(index)


def _fake_rrn(index: int) -> str:
    return str(10**11 + index * 1009)


def _fake_stan(index: int) -> str:
    return str(10**5 + (index % 89999))


def _date_label(iso_date: str) -> str:
    return date.fromisoformat(iso_date).strftime("%d-%b-%Y")


def build_october_rows() -> tuple[list[SyntheticRow], Decimal]:
    days = [
        "2026-10-01",
        "2026-10-02",
        "2026-10-03",
        "2026-10-05",
        "2026-10-06",
        "2026-10-07",
        "2026-10-08",
        "2026-10-09",
        "2026-10-10",
        "2026-10-12",
        "2026-10-13",
        "2026-10-14",
        "2026-10-15",
        "2026-10-16",
        "2026-10-17",
        "2026-10-19",
        "2026-10-20",
        "2026-10-21",
        "2026-10-22",
        "2026-10-23",
    ]
    rows: list[SyntheticRow] = []
    balance = OPENING
    shared_stan = _fake_stan(480)

    for day_index, day in enumerate(days):
        for slot in range(3):
            idx = len(rows)
            stan = _fake_stan(idx)
            acct = _fake_account(idx)
            iban = _fake_iban(idx)
            rrn = _fake_rrn(idx)
            party = PARTIES[idx % len(PARTIES)]
            extra = EXTRA_PHRASES[(idx // 2) % len(EXTRA_PHRASES)]
            txn_day = "2026-09-30" if idx == 0 else day
            kind = "normal"
            cross_tail: list[str] = []

            if idx in (14, 44):
                cross_tail = [
                    f"Continued settlement ref {rrn} {party}",
                    f"Batch confirmation {acct}",
                ]
                kind = "cross_page_source"

            if idx == 13:
                txn_day = "2026-10-05"
                debit = Decimal("4260.83")
                credit = Decimal("0.00")
                stan = shared_stan
                main = f"Purchase Upwork Amount :15.0 USD STAN {stan} Txn {_date_label(txn_day)}"
                segments = [main, f"Card {acct} {extra}", f"IBAN {iban} RRN {rrn}"]
                kind = "fx_purchase"
            elif idx == 14:
                debit = Decimal("170.43")
                credit = Decimal("0.00")
                stan = shared_stan
                main = f"Flat Fee Amount :15.0 USD STAN {stan}"
                segments = [main, f"Same reference fee {party}"]
                kind = "fx_fee"
            elif idx == 15:
                debit = Decimal("26.00")
                credit = Decimal("0.00")
                main = f"WHT on FX STAN {_fake_stan(idx)}"
                segments = [main, f"Tax ref {rrn}"]
                kind = "wht"
            elif idx == 16:
                debit = Decimal("21.00")
                credit = Decimal("0.00")
                main = f"SOC Charges STAN {_fake_stan(idx)}"
                segments = [main]
                kind = "soc"
            elif idx % 5 == 0:
                debit = Decimal("0.00")
                credit = Decimal(15000 + day_index * 250 + slot * 125) + Decimal("0.50")
                main = f"RAAST {party} {acct}"
                segments = [main, f"IBAN {iban} RRN {rrn}", f"{extra} Txn {_date_label(txn_day)}"]
            elif idx % 5 == 1:
                debit = Decimal(1200 + idx * 37) + Decimal("0.25")
                credit = Decimal("0.00")
                main = f"EFT {party} A/C {acct}"
                segments = [main, f"ReqNo {rrn} {extra}"]
            elif idx % 5 == 2:
                debit = Decimal(300 + idx * 11) + Decimal("0.75")
                credit = Decimal("0.00")
                main = f"Switch ATM withdrawal {acct}"
                segments = [main, f"STAN {stan} Auth {rrn}", f"{extra}"]
            elif idx % 5 == 3:
                debit = Decimal("0.00")
                credit = Decimal(8200 + idx * 53) + Decimal("0.00")
                main = f"RAAST Inward {party} {iban}"
                segments = [main, f"Ref {rrn} Txn {_date_label(txn_day)}", f"{extra} {acct}"]
            else:
                debit = Decimal(450 + idx * 19) + Decimal("0.10")
                credit = Decimal("0.00")
                main = f"Purchase POS {party} STAN {stan}"
                segments = [main, f"Card {acct} RRN {rrn}"]

            balance = balance + credit - debit
            stated = balance if slot == 2 else None
            rows.append(
                SyntheticRow(
                    posting_date=day,
                    txn_date_in_narration=txn_day,
                    segments=segments,
                    cross_page_tail=cross_tail,
                    debit=debit,
                    credit=credit,
                    stated_balance=stated,
                    stan=stan,
                    kind=kind,
                )
            )
    return rows, balance


def _draw_header(c: canvas.Canvas, opening: Decimal, closing: Decimal) -> None:
    c.setFont("Helvetica-Bold", 11)
    c.drawString(X_DATE, PAGE_HEIGHT - 50, "SYNTHETIC HABIB METROPOLITAN BANK")
    c.setFont("Helvetica", 8.5)
    c.drawString(X_DATE, PAGE_HEIGHT - 68, "Statement of Account - TEST FIXTURE ONLY")
    c.drawString(X_DATE, PAGE_HEIGHT - 90, f"Opening Balance : {opening:,.2f}")
    c.drawString(X_DATE, PAGE_HEIGHT - 108, f"Closing Balance : {closing:,.2f}")
    c.setFont("Helvetica-Bold", 9)
    c.drawString(X_DATE, PAGE_HEIGHT - HEADER_TOP, "Date")
    c.drawString(X_PARTICULARS, PAGE_HEIGHT - HEADER_TOP, "Particulars")
    c.drawRightString(X_DEBIT_RIGHT, PAGE_HEIGHT - HEADER_TOP, "Debit")
    c.drawRightString(X_CREDIT_RIGHT, PAGE_HEIGHT - HEADER_TOP, "Credit")
    c.drawRightString(X_BALANCE_RIGHT, PAGE_HEIGHT - HEADER_TOP, "Balance")


def _draw_footer(c: canvas.Canvas, page_no: int, total_pages: int, *, last_page: bool) -> None:
    c.setFont("Helvetica", 8)
    if last_page:
        c.drawString(X_DATE, 62.0, "Please report any discrepancy within 15 days; items")
        c.drawString(X_DATE, 52.0, "which remain unresolved beyond 30 days are treated as accepted.")
        c.drawString(X_DATE, 42.0, "Fixed Deposit Balance: 0.00")
    else:
        c.drawString(X_DATE, 30.0, "Please report any discrepancy within 15 days to your branch.")
    c.drawRightString(X_BALANCE_RIGHT + 30.0, 30.0, f"Page {page_no} of {total_pages}")


def _draw_amounts(
    c: canvas.Canvas,
    top: float,
    debit: Decimal,
    credit: Decimal,
    stated_balance: Decimal | None,
    *,
    offset_index: int = 0,
) -> None:
    debit_right = X_DEBIT_RIGHT + 25.0 + (offset_index % 6)
    credit_right = X_CREDIT_RIGHT + 25.0 + ((offset_index + 2) % 6)
    balance_right = X_BALANCE_RIGHT + 25.0 + ((offset_index + 4) % 6)
    if debit > 0:
        c.drawRightString(debit_right, PAGE_HEIGHT - top, f"{debit:,.2f}")
    if credit > 0:
        c.drawRightString(credit_right, PAGE_HEIGHT - top, f"{credit:,.2f}")
    if stated_balance is not None:
        c.drawRightString(balance_right, PAGE_HEIGHT - top, f"{stated_balance:,.2f}")


def render_bp1_pdf(
    path: Path,
    rows: list[SyntheticRow],
    opening: Decimal,
    closing: Decimal,
    *,
    broken_balance_index: int | None = None,
    unknown_line: bool = False,
    override_printed_closing: Decimal | None = None,
) -> None:
    pages: list[tuple[list[tuple[float, str]], list[tuple[int, float, SyntheticRow | None, list[tuple[float, str]]]]]] = []
    current_page: list[tuple[int, float, SyntheticRow | None, list[tuple[float, str]]]] = []
    page_no = 1
    page_tails: list[tuple[float, str]] = []

    for idx, row in enumerate(rows):
        per_page = 15
        slot = idx % per_page
        if slot == 0 and idx > 0:
            pages.append((page_tails, current_page))
            current_page = []
            page_no += 1
            page_tails = [(155.0 + j * LINE_STEP, text) for j, text in enumerate(rows[idx - 1].cross_page_tail)]

        low_last_row = slot == per_page - 1 and page_no in (2, 3)
        if low_last_row:
            base_top = PAGE_HEIGHT - 50.0
        else:
            base_top = (FIRST_ROW_TOP if page_no == 1 else CONT_FIRST_ROW_TOP) + slot * ROW_PITCH
        extras = row.segments[1:]
        placed: list[tuple[float, str]] = []
        if slot == 0 and page_no > 1:
            for j, text in enumerate(extras):
                placed.append((base_top + (j + 1) * LINE_STEP, text))
        elif low_last_row:
            for j, text in enumerate(extras):
                placed.append((base_top - (j + 1) * LINE_STEP, text))
        else:
            if extras:
                placed.append((base_top - LINE_STEP, extras[0]))
            if len(extras) >= 2:
                placed.append((base_top - 2 * LINE_STEP, extras[1]))
            if len(extras) >= 3:
                placed.append((base_top + LINE_STEP, extras[2]))
        current_page.append((idx, base_top, row, placed))

    if current_page:
        pages.append((page_tails, current_page))

    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=A4)
    total_pages = len(pages)
    printed_closing = override_printed_closing if override_printed_closing is not None else closing

    for p_idx, (tails, page_items) in enumerate(pages, start=1):
        _draw_header(c, opening, printed_closing)
        if p_idx > 1:
            for top, text in tails:
                c.drawString(X_PARTICULARS, PAGE_HEIGHT - top, text)
            if p_idx == 2:
                c.drawString(X_PARTICULARS, PAGE_HEIGHT - 172.0, "RAAST Above-wrap keyword trap")

        if unknown_line and p_idx == 1:
            c.drawString(X_PARTICULARS, PAGE_HEIGHT - 760.0, "UNRECOGNISED BANK ADVICE LINE")

        for idx, base_top, row, placed in page_items:
            assert row is not None
            c.setFont("Helvetica", 8)
            c.drawString(X_DATE, PAGE_HEIGHT - base_top, _date_label(row.posting_date))
            c.drawString(X_PARTICULARS, PAGE_HEIGHT - base_top, row.segments[0])
            for seg_top, text in placed:
                c.drawString(X_PARTICULARS, PAGE_HEIGHT - seg_top, text)
            stated = row.stated_balance
            if broken_balance_index is not None and idx == broken_balance_index and stated is not None:
                stated = stated + Decimal("10.00")
            _draw_amounts(c, base_top, row.debit, row.credit, stated, offset_index=idx)
        _draw_footer(c, p_idx, total_pages, last_page=(p_idx == total_pages))
        c.showPage()

    c.save()
    path.write_bytes(buffer.getvalue())


def write_control_sheet(
    path: Path,
    source_pdf: Path,
    rows: list[SyntheticRow],
    opening: Decimal,
    closing: Decimal,
    *,
    signed_by: str = "SYNTHETIC",
    signed_on: str = "2026-12-11",
    override_total_debits: Decimal | None = None,
    override_source_sha256: str | None = None,
    period_start: str = "2026-10-01",
    period_end: str = "2026-10-31",
) -> None:
    total_debits = override_total_debits if override_total_debits is not None else sum((r.debit for r in rows), Decimal("0.00"))
    total_credits = sum((r.credit for r in rows), Decimal("0.00"))
    debit_rows = sum(1 for r in rows if r.debit > 0)
    credit_rows = sum(1 for r in rows if r.credit > 0)
    fields: list[tuple[str, str, str]] = [
        ("period_start", period_start, "synthetic fixture"),
        ("period_end", period_end, "synthetic fixture"),
        ("opening_balance", format_decimal(opening), "synthetic fixture"),
        ("closing_balance", format_decimal(closing), "synthetic fixture"),
        ("row_count", str(len(rows)), "synthetic fixture"),
        ("debit_row_count", str(debit_rows), "synthetic fixture"),
        ("credit_row_count", str(credit_rows), "synthetic fixture"),
        ("total_debits", format_decimal(total_debits), "synthetic fixture"),
        ("total_credits", format_decimal(total_credits), "synthetic fixture"),
        ("source_sha256", override_source_sha256 or sha256_file(source_pdf), "synthetic fixture"),
        ("signed_by", signed_by, "synthetic fixture"),
        ("signed_on", signed_on, "synthetic fixture"),
    ]
    text = "field,value,source\n" + "".join(f"{k},{v},{s}\n" for k, v, s in fields)
    write_text(path, text)


def write_currency_declaration(
    path: Path,
    *,
    profile_id: str = "BP-1",
    currency: str = "PKR",
    declared_by: str = "SYNTHETIC_OWNER",
    declared_on: str = "2026-12-11",
    evidence: str = "Synthetic statement header currency label",
) -> None:
    text = (
        "profile_id,currency,declared_by,declared_on,evidence\n"
        f"{profile_id},{currency},{declared_by},{declared_on},{evidence}\n"
    )
    write_text(path, text)


def write_simple_control(
    path: Path,
    source_file: Path,
    row_count: int,
    debit_rows: int,
    credit_rows: int,
    total_debits: Decimal,
    total_credits: Decimal,
    opening: Decimal,
    closing: Decimal,
) -> None:
    fields = [
        ("period_start", "2026-10-01"),
        ("period_end", "2026-10-31"),
        ("opening_balance", format_decimal(opening)),
        ("closing_balance", format_decimal(closing)),
        ("row_count", str(row_count)),
        ("debit_row_count", str(debit_rows)),
        ("credit_row_count", str(credit_rows)),
        ("total_debits", format_decimal(total_debits)),
        ("total_credits", format_decimal(total_credits)),
        ("source_sha256", sha256_file(source_file)),
        ("signed_by", "SYNTHETIC"),
        ("signed_on", "2026-12-11"),
    ]
    write_text(path, "field,value,source\n" + "".join(f"{k},{v},synthetic\n" for k, v in fields))


def render_five_month_pdf(path: Path, oct_rows: list[SyntheticRow], *, changed_index: int | None = None) -> None:
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=A4)
    c.setFont("Helvetica-Bold", 11)
    c.drawString(X_DATE, PAGE_HEIGHT - 50, "SYNTHETIC FIVE MONTH STATEMENT JUL-NOV")
    c.setFont("Helvetica", 8.5)
    c.drawString(X_DATE, PAGE_HEIGHT - 90, f"Opening Balance : {OPENING:,.2f}")
    c.setFont("Helvetica-Bold", 9)
    c.drawString(X_DATE, PAGE_HEIGHT - HEADER_TOP, "Date")
    c.drawString(X_PARTICULARS, PAGE_HEIGHT - HEADER_TOP, "Particulars")
    c.drawRightString(X_DEBIT_RIGHT, PAGE_HEIGHT - HEADER_TOP, "Debit")
    c.drawRightString(X_CREDIT_RIGHT, PAGE_HEIGHT - HEADER_TOP, "Credit")
    c.drawRightString(X_BALANCE_RIGHT, PAGE_HEIGHT - HEADER_TOP, "Balance")

    top = FIRST_ROW_TOP
    page_no = 1
    total_pages = 6

    def new_page() -> float:
        nonlocal page_no
        c.drawString(X_DATE, PAGE_HEIGHT - FOOTER_TOP, "Please report any discrepancy within 15 days.")
        c.drawRightString(X_BALANCE_RIGHT, PAGE_HEIGHT - FOOTER_TOP, f"Page {page_no} of {total_pages}")
        c.showPage()
        page_no += 1
        c.setFont("Helvetica-Bold", 9)
        c.drawString(X_DATE, PAGE_HEIGHT - HEADER_TOP, "Date")
        c.drawString(X_PARTICULARS, PAGE_HEIGHT - HEADER_TOP, "Particulars")
        c.drawRightString(X_DEBIT_RIGHT, PAGE_HEIGHT - HEADER_TOP, "Debit")
        c.drawRightString(X_CREDIT_RIGHT, PAGE_HEIGHT - HEADER_TOP, "Credit")
        c.drawRightString(X_BALANCE_RIGHT, PAGE_HEIGHT - HEADER_TOP, "Balance")
        c.setFont("Helvetica", 8)
        return FIRST_ROW_TOP

    c.setFont("Helvetica", 8)
    for month, days_in_month in ((7, 10), (8, 10), (9, 10)):
        for d in range(1, days_in_month + 1):
            if top > 720:
                top = new_page()
            day_str = f"2026-{month:02d}-{d:02d}"
            c.drawString(X_DATE, PAGE_HEIGHT - top, _date_label(day_str))
            c.drawString(X_PARTICULARS, PAGE_HEIGHT - top, f"RAAST Suspense in {_fake_account(d)}")
            _draw_amounts(c, top, Decimal("0.00"), Decimal("500.00"), None)
            top += ROW_PITCH
            if top > 720:
                top = new_page()
            c.drawString(X_DATE, PAGE_HEIGHT - top, _date_label(day_str))
            c.drawString(X_PARTICULARS, PAGE_HEIGHT - top, f"RAAST Suspense out {_fake_account(d)}")
            _draw_amounts(c, top, Decimal("500.00"), Decimal("0.00"), OPENING)
            top += ROW_PITCH

    for idx, row in enumerate(oct_rows):
        if top > 720:
            top = new_page()
        debit = row.debit
        if changed_index is not None and idx == changed_index:
            debit = debit + Decimal("0.01") if debit > 0 else Decimal("0.01")
        c.drawString(X_DATE, PAGE_HEIGHT - top, _date_label(row.posting_date))
        c.drawString(X_PARTICULARS, PAGE_HEIGHT - top, row.segments[0])
        _draw_amounts(c, top, debit, row.credit, row.stated_balance)
        top += ROW_PITCH

    for d in range(1, 11):
        if top > 720:
            top = new_page()
        day_str = f"2026-11-{d:02d}"
        c.drawString(X_DATE, PAGE_HEIGHT - top, _date_label(day_str))
        c.drawString(X_PARTICULARS, PAGE_HEIGHT - top, f"ATM November {_fake_account(d)}")
        _draw_amounts(c, top, Decimal("100.00"), Decimal("0.00"), None)
        top += ROW_PITCH

    c.drawString(X_DATE, PAGE_HEIGHT - FOOTER_TOP, "Please report any discrepancy within 15 days.")
    c.drawRightString(X_BALANCE_RIGHT, PAGE_HEIGHT - FOOTER_TOP, f"Page {page_no} of {total_pages}")
    c.showPage()
    c.save()
    path.write_bytes(buffer.getvalue())


def render_image_only_pdf(path: Path) -> None:
    img = Image.new("RGB", (600, 400), "white")
    draw = ImageDraw.Draw(img)
    for y in range(40, 380, 30):
        draw.line([(30, y), (570, y)], fill="black", width=1)
    draw.text((40, 15), "SYNTHETIC SCANNED STATEMENT IMAGE", fill="black")
    img_buf = io.BytesIO()
    img.save(img_buf, format="PNG")
    img_buf.seek(0)

    c = canvas.Canvas(str(path), pagesize=A4)
    c.drawImage(ImageReader(img_buf), 20, 200, width=550, height=366)
    c.showPage()
    c.save()


def render_encrypted_pdf(path: Path) -> None:
    c = canvas.Canvas(str(path), pagesize=A4, encrypt="synthetic-owner-pass")
    c.drawString(40, 750, "SYNTHETIC ENCRYPTED STATEMENT")
    c.showPage()
    c.save()


def render_unknown_line_pdf(path: Path, rows: list[SyntheticRow], opening: Decimal, closing: Decimal) -> None:
    render_bp1_pdf(path, rows, opening, closing, unknown_line=True)


def render_ref_fixture(path: Path) -> tuple[list[dict[str, Any]], Decimal, Decimal]:
    opening = Decimal("5000.00")
    balance = opening
    specs = [
        ("02-Oct-2026", "Deposit cheque ALPHA", "000481", Decimal("0.00"), Decimal("1500.00")),
        ("03-Oct-2026", "Cheque payment BETA STORES", "CHQ102  ", Decimal("2000.00"), Decimal("0.00")),
        ("04-Oct-2026", "RAAST GAMMA SUPPLIES", "R778899", Decimal("0.00"), Decimal("250.50")),
    ]
    c = canvas.Canvas(str(path), pagesize=A4)
    c.setFont("Helvetica-Bold", 11)
    c.drawString(40, PAGE_HEIGHT - 50, "SYNTHETIC BP-SYN REFERENCE FIXTURE")
    c.setFont("Helvetica", 8.5)
    c.drawString(40, PAGE_HEIGHT - 90, f"Opening Balance : {opening:,.2f}")
    c.setFont("Helvetica-Bold", 9)
    c.drawString(X_DATE, PAGE_HEIGHT - HEADER_TOP, "Date")
    c.drawString(X_PARTICULARS, PAGE_HEIGHT - HEADER_TOP, "Particulars")
    c.drawRightString(X_DEBIT_RIGHT, PAGE_HEIGHT - HEADER_TOP, "Debit")
    c.drawRightString(X_CREDIT_RIGHT, PAGE_HEIGHT - HEADER_TOP, "Credit")
    c.drawRightString(X_BALANCE_RIGHT, PAGE_HEIGHT - HEADER_TOP, "Balance")
    c.setFont("Helvetica", 8)
    out_rows: list[dict[str, Any]] = []
    top = FIRST_ROW_TOP
    for date_str, desc, ref, debit, credit in specs:
        balance = balance + credit - debit
        c.drawString(X_DATE, PAGE_HEIGHT - top, date_str)
        c.drawString(X_PARTICULARS, PAGE_HEIGHT - top, desc)
        c.drawString(305, PAGE_HEIGHT - top, ref)
        full_desc = desc
        if ref == "000481":
            c.drawString(X_PARTICULARS, PAGE_HEIGHT - (top + LINE_STEP), "TRADERS settlement")
            full_desc = desc + " TRADERS settlement"
        _draw_amounts(c, top, debit, credit, balance)
        out_rows.append(
            {
                "date": datetime_str_to_iso(date_str),
                "reference_raw": ref,
                "debit": debit,
                "credit": credit,
                "balance": balance,
                "description": full_desc,
            }
        )
        top += ROW_PITCH
    c.setFont("Helvetica", 8.5)
    c.drawString(X_DATE, PAGE_HEIGHT - top - 20, f"Closing Balance : {balance:,.2f}")
    c.drawString(X_DATE, PAGE_HEIGHT - FOOTER_TOP, "Please report any discrepancy. Page 1 of 1")
    c.showPage()
    c.save()
    return out_rows, opening, balance


def datetime_str_to_iso(date_str: str) -> str:
    return datetime.strptime(date_str, "%d-%b-%Y").date().isoformat()


def write_rows_control(
    path: Path,
    source_pdf: Path,
    rows: list[dict[str, Any]],
    opening: Decimal,
    closing: Decimal,
) -> None:
    total_debits = sum((r["debit"] for r in rows), Decimal("0.00"))
    total_credits = sum((r["credit"] for r in rows), Decimal("0.00"))
    debit_rows = sum(1 for r in rows if r["debit"] > 0)
    credit_rows = sum(1 for r in rows if r["credit"] > 0)
    dates = sorted(r["date"] for r in rows)
    fields = [
        ("period_start", dates[0]),
        ("period_end", dates[-1]),
        ("opening_balance", format_decimal(opening)),
        ("closing_balance", format_decimal(closing)),
        ("row_count", str(len(rows))),
        ("debit_row_count", str(debit_rows)),
        ("credit_row_count", str(credit_rows)),
        ("total_debits", format_decimal(total_debits)),
        ("total_credits", format_decimal(total_credits)),
        ("source_sha256", sha256_file(source_pdf)),
        ("signed_by", "SYNTHETIC"),
        ("signed_on", "2026-12-11"),
    ]
    write_text(path, "field,value,source\n" + "".join(f"{k},{v},synthetic\n" for k, v in fields))


def render_fx_missing_debit_pdf(path: Path) -> tuple[list[dict[str, Any]], Decimal, Decimal]:
    opening = Decimal("50000.00")
    specs = [
        ("05-Oct-2026", "Purchase Upwork Amount :100.00 USD STAN 000481", Decimal("28000.00")),
        ("06-Oct-2026", "Amount :100.00 USD Missing Debit Column", None),
    ]
    c = canvas.Canvas(str(path), pagesize=A4)
    c.setFont("Helvetica-Bold", 11)
    c.drawString(40, PAGE_HEIGHT - 50, "SYNTHETIC ADVERSARIAL FX FIXTURE")
    c.setFont("Helvetica", 8.5)
    c.drawString(40, PAGE_HEIGHT - 90, f"Opening Balance : {opening:,.2f}")
    c.drawString(40, PAGE_HEIGHT - 108, f"Closing Balance : {opening - Decimal('28000.00'):,.2f}")
    c.setFont("Helvetica-Bold", 9)
    c.drawString(X_DATE, PAGE_HEIGHT - HEADER_TOP, "Date")
    c.drawString(X_PARTICULARS, PAGE_HEIGHT - HEADER_TOP, "Particulars")
    c.drawRightString(X_DEBIT_RIGHT, PAGE_HEIGHT - HEADER_TOP, "Debit")
    c.drawRightString(X_CREDIT_RIGHT, PAGE_HEIGHT - HEADER_TOP, "Credit")
    c.drawRightString(X_BALANCE_RIGHT, PAGE_HEIGHT - HEADER_TOP, "Balance")
    c.setFont("Helvetica", 8)
    balance = opening
    rows: list[dict[str, Any]] = []
    top = FIRST_ROW_TOP
    for date_str, narration, debit in specs:
        if debit is not None:
            balance -= debit
        c.drawString(X_DATE, PAGE_HEIGHT - top, date_str)
        c.drawString(X_PARTICULARS, PAGE_HEIGHT - top, narration)
        if debit is not None:
            c.drawRightString(X_DEBIT_RIGHT, PAGE_HEIGHT - top, f"{debit:,.2f}")
        c.drawRightString(X_BALANCE_RIGHT, PAGE_HEIGHT - top, f"{balance:,.2f}")
        rows.append({"date": datetime_str_to_iso(date_str), "debit": debit or Decimal("0.00"), "credit": Decimal("0.00")})
        top += ROW_PITCH
    c.drawString(X_DATE, PAGE_HEIGHT - FOOTER_TOP, "Please report any discrepancy. Page 1 of 1")
    c.showPage()
    c.save()
    return rows, opening, opening - Decimal("28000.00")


def write_fx_missing_control(path: Path, source_pdf: Path, rows: list[dict[str, Any]], opening: Decimal, closing: Decimal) -> None:
    write_rows_control(path, source_pdf, rows, opening, closing)


def generate_all(root: Path) -> FixtureBundle:
    root.mkdir(parents=True, exist_ok=True)
    oct_rows, closing = build_october_rows()

    good_pdf = root / "synthetic_october.pdf"
    render_bp1_pdf(good_pdf, oct_rows, OPENING, closing)
    good_control = root / "control_sheet.csv"
    write_control_sheet(good_control, good_pdf, oct_rows, OPENING, closing)
    currency_decl = root / "currency_declaration.csv"
    write_currency_declaration(currency_decl)

    image_only_pdf = root / "image_only.pdf"
    render_image_only_pdf(image_only_pdf)

    encrypted_pdf = root / "encrypted.pdf"
    render_encrypted_pdf(encrypted_pdf)

    broken_balance_pdf = root / "broken_balance.pdf"
    render_bp1_pdf(broken_balance_pdf, oct_rows, OPENING, closing, broken_balance_index=14)
    broken_balance_control = root / "broken_balance_control.csv"
    write_control_sheet(broken_balance_control, broken_balance_pdf, oct_rows, OPENING, closing)

    unsigned_control = root / "unsigned_control.csv"
    write_control_sheet(unsigned_control, good_pdf, oct_rows, OPENING, closing, signed_by="")

    wrong_total_control = root / "wrong_total_control.csv"
    write_control_sheet(
        wrong_total_control,
        good_pdf,
        oct_rows,
        OPENING,
        closing,
        override_total_debits=sum((r.debit for r in oct_rows), Decimal("0.00")) + Decimal("1.00"),
    )

    wrong_source_control = root / "wrong_source_control.csv"
    write_control_sheet(
        wrong_source_control,
        good_pdf,
        oct_rows,
        OPENING,
        closing,
        override_source_sha256="0" * 64,
    )

    pdf_named_csv = root / "misleading_statement.csv"
    pdf_named_csv.write_bytes(good_pdf.read_bytes())

    from tests.fixtures_ledger import build_ledger_workbook

    ledger_xlsx = root / "synthetic_ledger.xlsx"
    build_ledger_workbook(ledger_xlsx, oct_rows=oct_rows, opening=OPENING, variant="clean")

    xlsx_named_pdf = root / "misleading_workbook.pdf"
    xlsx_named_pdf.write_bytes(ledger_xlsx.read_bytes())

    bank_csv = root / "bank_export.csv"
    write_text(
        bank_csv,
        "txn_date,description,debit,credit,balance\n"
        "2026-10-01,SYNTHETIC CSV ROW,0.00,1000.00,101000.00\n",
    )
    bank_csv_control = root / "bank_csv_control.csv"
    write_simple_control(
        bank_csv_control, bank_csv, 1, 0, 1, Decimal("0.00"), Decimal("1000.00"), OPENING, OPENING + Decimal("1000.00")
    )
    xlsx_control = root / "xlsx_control.csv"
    write_simple_control(
        xlsx_control, xlsx_named_pdf, 0, 0, 0, Decimal("0.00"), Decimal("0.00"), Decimal("0.00"), Decimal("0.00")
    )

    overlap_pdf = root / "overlap_five_month.pdf"
    render_five_month_pdf(overlap_pdf, oct_rows)
    overlap_changed_pdf = root / "overlap_five_month_changed.pdf"
    changed_index = 37
    render_five_month_pdf(overlap_changed_pdf, oct_rows, changed_index=changed_index)

    unknown_line_pdf = root / "unknown_line.pdf"
    render_unknown_line_pdf(unknown_line_pdf, oct_rows, OPENING, closing)
    unknown_line_control = root / "unknown_line_control.csv"
    write_control_sheet(unknown_line_control, unknown_line_pdf, oct_rows, OPENING, closing)

    printed_closing_mismatch_pdf = root / "printed_closing_mismatch.pdf"
    render_bp1_pdf(
        printed_closing_mismatch_pdf,
        oct_rows,
        OPENING,
        closing,
        override_printed_closing=closing + Decimal("500.00"),
    )
    printed_closing_mismatch_control = root / "printed_closing_mismatch_control.csv"
    write_control_sheet(
        printed_closing_mismatch_control,
        printed_closing_mismatch_pdf,
        oct_rows,
        OPENING,
        closing + Decimal("500.00"),
    )

    ref_pdf = root / "ref_fixture.pdf"
    ref_rows, ref_opening, ref_closing = render_ref_fixture(ref_pdf)
    ref_control = root / "ref_control.csv"
    write_rows_control(ref_control, ref_pdf, ref_rows, ref_opening, ref_closing)

    fx_missing_pdf = root / "fx_missing_debit.pdf"
    fx_rows, fx_opening, fx_closing = render_fx_missing_debit_pdf(fx_missing_pdf)
    fx_missing_control = root / "fx_missing_control.csv"
    write_fx_missing_control(fx_missing_control, fx_missing_pdf, fx_rows, fx_opening, fx_closing)

    return FixtureBundle(
        root=root,
        good_pdf=good_pdf,
        good_control=good_control,
        currency_decl=currency_decl,
        expected_rows=oct_rows,
        opening=OPENING,
        closing=closing,
        image_only_pdf=image_only_pdf,
        encrypted_pdf=encrypted_pdf,
        broken_balance_pdf=broken_balance_pdf,
        broken_balance_control=broken_balance_control,
        unsigned_control=unsigned_control,
        wrong_total_control=wrong_total_control,
        wrong_source_control=wrong_source_control,
        pdf_named_csv=pdf_named_csv,
        xlsx_named_pdf=xlsx_named_pdf,
        bank_csv=bank_csv,
        bank_csv_control=bank_csv_control,
        xlsx_control=xlsx_control,
        ledger_xlsx=ledger_xlsx,
        overlap_pdf=overlap_pdf,
        overlap_changed_pdf=overlap_changed_pdf,
        overlap_changed_line=changed_index + 1,
        unknown_line_pdf=unknown_line_pdf,
        unknown_line_control=unknown_line_control,
        printed_closing_mismatch_pdf=printed_closing_mismatch_pdf,
        printed_closing_mismatch_control=printed_closing_mismatch_control,
        ref_pdf=ref_pdf,
        ref_control=ref_control,
        fx_missing_pdf=fx_missing_pdf,
        fx_missing_control=fx_missing_control,
    )
