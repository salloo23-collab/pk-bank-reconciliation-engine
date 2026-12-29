"""Synthetic PDF renderers for the four Task L bank layouts (BP-2..BP-5).

All facts (column positions, date shapes, wrap behaviour) imitate the owner's
measured November 2026 layouts; every name and number is synthetic. The row
content reuses the shared October fixture rows so one synthetic ledger
workbook serves every profile's full-pipeline test.

Task M geometry (owner's remeasurement of the real November PDFs): every
amount is right-aligned and may start left of its column header, so column
and zone assignment must key on the word's right edge. Wrap lines sit
10.5pt below their row's anchor and the next row's anchor can be only
12.5pt below that (BP-2), so renderers keep wrap lines strictly between
their own anchor and the following anchor, and the BP-2 extractor attaches
wraps to the nearest row above.
"""
from __future__ import annotations

import io
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from reportlab.lib.pagesizes import A4, letter
from reportlab.pdfgen import canvas

from tests.fixtures_gen import EXTRA_PHRASES, OPENING, SyntheticRow

LETTER_W, LETTER_H = letter
A4_W, A4_H = A4


def _wrap(text: str, width: int) -> list[str]:
    words = text.split()
    lines: list[str] = []
    current = ""
    for word in words:
        if current and len(current) + 1 + len(word) > width:
            lines.append(current)
            current = word
        else:
            current = f"{current} {word}".strip()
    if current:
        lines.append(current)
    return lines or [""]


def _fmt(amount: Decimal) -> str:
    return f"{amount:,.2f}"


def _pkr(amount: Decimal) -> str:
    return f"PKR{amount:,.2f}"


def _signed(amount: Decimal, *, debit: bool) -> str:
    return f"{amount:,.2f}DB" if debit else f"{amount:,.2f}"


def _words_date(iso: str) -> list[str]:
    day = date.fromisoformat(iso)
    return [f"{day.day:02d}", day.strftime("%b"), str(day.year)]


def _dash_date(iso: str) -> str:
    return date.fromisoformat(iso).strftime("%d-%b-%Y")


def _compact_date(iso: str) -> str:
    return date.fromisoformat(iso).strftime("%d%b%y")


@dataclass
class ProfileFixtures:
    root: Path
    pdfs: dict[str, Path]
    controls: dict[str, Path]
    declarations: dict[str, Path]
    ledgers: dict[str, Path]
    rows: list[SyntheticRow]
    opening: Decimal
    closing: Decimal
    bp2_long_description_index: int
    bp3_negative_pdf: Path
    bp3_negative_control: Path
    bp3_negative_rows: list[SyntheticRow]
    bp3_broken_midday_pdf: Path
    bp3_broken_midday_control: Path
    bp5_single_pdf: Path
    bp5_single_control: Path


# ---------------------------------------------------------------------------
# BP-2 Bank Alfalah: monthly layout, 3-word dates, balance on every row.
# Amounts right-aligned: Debit ends 449, Credit 499, Balance 569; wide debits
# start as far left as x0~396, left of the Debit header. Rows start on a date
# line at x~28; wraps sit 10.5pt below the anchor and the next row's anchor
# can be only 12.5pt below the anchor. Page 1 runs down to y~760. The last
# page repeats the header block, then the closing balance, then a notice
# beginning "Please notify your branch of any discrepancies" (footer).
# ---------------------------------------------------------------------------

BP2 = dict(
    date_x=(28.0, 41.0, 56.0),
    desc_x=106.0,
    ref_x=286.0,
    debit_end=449.0,
    credit_end=499.0,
    balance_end=569.0,
    header_y=245.0,
    first_row_y=268.0,
    anchor_limit=760.0,
    content_limit=770.0,
    row_gap=12.5,
    wrap_step=10.5,
)

_BP2_NOTICES = (
    "Please notify your branch of any discrepancies within 30 days of the statement date.",
    "This statement is computer generated and requires no signature.",
)


def render_bp2_pdf(
    path: Path,
    rows: list[SyntheticRow],
    opening: Decimal,
    closing: Decimal,
    *,
    drop_index: int | None = None,
    unknown_line: bool = False,
    tight_wrap_pair: bool = False,
) -> None:
    balance = opening
    kept: list[tuple[int, SyntheticRow, Decimal]] = []
    for idx, row in enumerate(rows):
        if idx == drop_index:
            continue
        balance = balance + row.credit - row.debit
        kept.append((idx, row, balance))

    def row_lines(idx: int, row: SyntheticRow) -> list[str]:
        description = " ".join(row.segments)
        if idx == 5:
            description = description + " " + " ".join(EXTRA_PHRASES[:2])
        return _wrap(description, 36)

    def row_pitch(line_count: int) -> float:
        # Single-line rows sit only 12.5pt apart (the owner's measured
        # minimum); wrapped rows keep their last wrap clear of the next
        # anchor so wrap attachment by distance is unambiguous.
        return max(BP2["row_gap"], BP2["wrap_step"] * (line_count - 1) + 4.0)

    # Pass 1: pack whole rows into pages. Page 1 leaves room for the opening
    # line; every page lets anchors run to ~760 with wraps down to ~770.
    pages: list[list[tuple[int, SyntheticRow, Decimal, float, list[str]]]] = []
    current: list[tuple[int, SyntheticRow, Decimal, float, list[str]]] = []
    top = BP2["first_row_y"] + 18.0
    for idx, row, running in kept:
        lines = row_lines(idx, row)
        extent = (len(lines) - 1) * BP2["wrap_step"]
        if current and (top > BP2["anchor_limit"] or top + extent > BP2["content_limit"]):
            pages.append(current)
            current = []
            top = BP2["first_row_y"]
        current.append((idx, row, running, top, lines))
        if tight_wrap_pair and len(current) == 2:
            # The second anchor prints only 2pt below the first row's last
            # wrap line (the owner's measured minimum on page 1).
            first_lines = current[0][4]
            top = current[0][3] + BP2["wrap_step"] * (len(first_lines) - 1) + 2.0
        else:
            top += row_pitch(len(lines))
    pages.append(current)
    total_pages = len(pages) + 1  # the closing/notices page

    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=letter, invariant=1)

    def header(page_no: int) -> None:
        c.setFont("Helvetica-Bold", 11)
        c.drawString(27, LETTER_H - 50, "SYNTHETIC BANK ALFALAH STATEMENT")
        c.setFont("Helvetica", 8.5)
        c.drawRightString(588, LETTER_H - 64, f"Page {page_no} of {total_pages}")
        c.drawString(27, LETTER_H - 78, "From Date:01/11/2026 To Date:30/11/2026")
        c.setFont("Helvetica-Bold", 9)
        y = LETTER_H - BP2["header_y"]
        c.drawString(27, y, "Date")
        c.drawString(BP2["desc_x"], y, "Description")
        c.drawString(BP2["ref_x"], y, "Cheq/Inst#")
        c.drawRightString(BP2["debit_end"], y, "Debit")
        c.drawRightString(BP2["credit_end"], y, "Credit")
        c.drawRightString(BP2["balance_end"], y, "Balance")
        c.setFont("Helvetica", 8)

    def draw_row(idx: int, row: SyntheticRow, running: Decimal, y: float, lines: list[str]) -> None:
        for word, x in zip(_words_date(row.posting_date), BP2["date_x"]):
            c.drawString(x, LETTER_H - y, word)
        c.drawString(BP2["desc_x"], LETTER_H - y, lines[0])
        for extra, line in enumerate(lines[1:]):
            c.drawString(BP2["desc_x"], LETTER_H - (y + (extra + 1) * BP2["wrap_step"]), line)
        if idx % 4 == 0:
            c.drawString(BP2["ref_x"], LETTER_H - y, f"CHQ{1000 + idx}")
        if row.debit > 0:
            c.drawRightString(BP2["debit_end"], LETTER_H - y, _fmt(row.debit))
        if row.credit > 0:
            c.drawRightString(BP2["credit_end"], LETTER_H - y, _fmt(row.credit))
        c.drawRightString(BP2["balance_end"], LETTER_H - y, _fmt(running))

    for page_no, page_rows in enumerate(pages, start=1):
        header(page_no)
        if page_no == 1:
            c.drawString(BP2["desc_x"], LETTER_H - BP2["first_row_y"], "Opening Balance")
            c.drawRightString(BP2["balance_end"], LETTER_H - BP2["first_row_y"], _fmt(opening))
        for idx, row, running, y, lines in page_rows:
            draw_row(idx, row, running, y, lines)
        c.showPage()

    # Final page: repeated header block, closing balance (the amount prints
    # 2pt above its label; the extractor pairs label and amount explicitly),
    # footer notices.
    header(total_pages)
    c.drawRightString(BP2["balance_end"], LETTER_H - (BP2["first_row_y"] - 2), _fmt(closing))
    c.drawString(BP2["desc_x"], LETTER_H - BP2["first_row_y"], "Closing Balance")
    if unknown_line:
        # A stray amount with no date: unplaceable, fails closed (UNKNOWN).
        c.drawString(BP2["desc_x"], LETTER_H - (BP2["first_row_y"] + 22), "UNRECOGNISED ADVICE ITEM")
        c.drawRightString(BP2["debit_end"], LETTER_H - (BP2["first_row_y"] + 22), "9,999.99")
    for i, notice in enumerate(_BP2_NOTICES):
        c.drawString(27, LETTER_H - (BP2["first_row_y"] + 40 + i * 12), notice)
    c.save()
    path.write_bytes(buffer.getvalue())


# ---------------------------------------------------------------------------
# BP-3 Askari: amount-anchored rows, inherited dates, end-of-day balances.
# Amount right edge ~495 for plain credits and ~505 for DB-suffixed debits
# (x0 as far left as ~459, left of the Amount header at 466); Balance ends
# ~585. Ins#/Time tokens (x~287-345) and Value Date tokens are never
# amounts. Full pages run down to y~746. The opening line, the closing block
# (Closing Balance, Uncollected Fund, Closing Available Balance) and the
# one-line TOTAL (withdrawal and deposit counts and sums) all carry dates;
# each date prints 2pt above its label, the Closing Balance amount sits on
# the label line, and the summary amounts print alone 1.7pt below their
# labels (paired explicitly by the extractor). The final page repeats the
# header band but has no column header: the band is page header, everything
# below is footer.
# ---------------------------------------------------------------------------

BP3 = dict(
    date_x=20.0,
    desc_x=76.0,
    ins_x=287.0,
    value_x=362.0,
    credit_end=495.0,
    debit_end=505.0,
    balance_end=585.0,
    header_y=201.0,
    first_row_y=224.0,
    content_limit=756.0,
)

_BP3_NOTICES = (
    "Notice: This is a synthetic notices page.",
    "All names, amounts and references are generated by test code.",
    "No real account holder information appears in this document.",
)


def _bp3_page(c: canvas.Canvas, first: bool, table_header: bool = True) -> float:
    c.setFont("Helvetica-Bold", 11)
    c.drawString(20, LETTER_H - 50, "SYNTHETIC ASKARI RUNNING FINANCE STATEMENT")
    c.setFont("Helvetica", 8.5)
    c.drawString(20, LETTER_H - 68, "Statement Period From 01-Oct-2026 To 31-Oct-2026")
    c.drawRightString(401.0, LETTER_H - 60, "Issued On 27-Dec-2026")
    if table_header:
        c.setFont("Helvetica-Bold", 9)
        c.drawString(20, LETTER_H - BP3["header_y"], "Date")
        c.drawString(BP3["desc_x"], LETTER_H - BP3["header_y"], "Particulars")
        c.drawString(BP3["ins_x"], LETTER_H - BP3["header_y"], "Ins # / Time")
        c.drawString(BP3["value_x"], LETTER_H - BP3["header_y"], "Value Date")
        c.drawString(466.0, LETTER_H - BP3["header_y"], "Amount")
        c.drawString(556.0, LETTER_H - BP3["header_y"], "Balance")
    c.setFont("Helvetica", 8)
    return BP3["first_row_y"]


def _bp3_balance_text(running: Decimal) -> str:
    return f"{abs(running):,.2f}DB" if running < 0 else _fmt(running)


def _bp3_amount_ends(debit: bool) -> tuple[float, float]:
    return (BP3["debit_end"], BP3["balance_end"]) if debit else (BP3["credit_end"], BP3["balance_end"])


def render_bp3_pdf(
    path: Path,
    rows: list[SyntheticRow],
    opening: Decimal,
    closing: Decimal,
    *,
    drop_index: int | None = None,
    unknown_line: bool = False,
    broken_midday_index: int | None = None,
    closing_available: Decimal | None = None,
    uncollected: Decimal = Decimal("500.00"),
    split_db_marker: bool = False,
) -> Decimal:
    """Rows are anchored on their amount line. The first row of a day prints
    its date on the amount line; same-day rows print no date and their
    particulars line and amount/time line sit 1pt apart (within the line
    tolerance they form one visual line). With `broken_midday_index` the printed amount is perturbed
    while balances keep the original chain, so the end-of-day balance check
    (X2) catches the wrong amount. `closing_available` overrides the Closing
    Available Balance (defaults to the closing balance).
    `split_db_marker` draws each debit as two words (`1,234.00` and `DB`
    ~2pt apart), imitating the real statement when word extraction splits
    the glued marker."""
    balance = opening
    kept: list[tuple[int, SyntheticRow, Decimal]] = []
    for idx, row in enumerate(rows):
        if idx == drop_index:
            continue
        balance = balance + row.credit - row.debit
        shown = row
        if idx == broken_midday_index:
            shown = SyntheticRow(
                posting_date=row.posting_date,
                txn_date_in_narration=row.txn_date_in_narration,
                segments=row.segments,
                cross_page_tail=row.cross_page_tail,
                debit=row.debit + Decimal("10.00") if row.debit > 0 else row.debit,
                credit=row.credit,
                stated_balance=row.stated_balance,
                stan=row.stan,
                kind=row.kind,
            )
        kept.append((idx, shown, balance))

    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=letter, invariant=1)
    top = _bp3_page(c, True)
    page_no = 1

    def footer() -> None:
        c.setFont("Helvetica", 8)
        c.drawRightString(BP3["balance_end"], 30, f"Page {page_no}")
        c.showPage()

    def need_page(extra: float) -> None:
        # `extra` is how far the row's printed content extends below its
        # anchor line; the anchor itself may sit at ~756 (the page-1 cut is
        # 757 with the default bottom margin).
        nonlocal top, page_no
        if top + extra > BP3["content_limit"]:
            footer()
            page_no += 1
            top = _bp3_page(c, False)

    # Opening: a date at x~20, the label, and the balance on one line.
    c.drawString(BP3["date_x"], LETTER_H - top, _dash_date(rows[0].posting_date))
    c.drawString(BP3["desc_x"], LETTER_H - top, "** Opening Balance **")
    c.drawRightString(BP3["balance_end"], LETTER_H - top, _fmt(opening))
    top += 18

    for idx, row, running in kept:
        first_of_day = idx % 3 == 0
        value_day = date.fromisoformat(row.posting_date) + timedelta(days=1)
        description = " ".join(row.segments)
        lines = _wrap(description, 40)
        amount_text = _signed(row.debit if row.debit > 0 else row.credit, debit=row.debit > 0)
        balance_text = _bp3_balance_text(running)
        ins_text = f"FT{26000 + idx}"
        value_text = value_day.strftime("%d-%b-%Y")
        time_text = f"{9 + idx % 8}:1{idx % 10}"
        amount_end, balance_end = _bp3_amount_ends(row.debit > 0)

        def draw_amount(x_end: float, baseline_y: float) -> None:
            if split_db_marker and row.debit > 0:
                # The real statement's word extraction can split the glued
                # debit marker: draw the amount and "DB" as two words ~2pt
                # apart, the marker ending at the debit edge.
                core = f"{row.debit:,.2f}"
                c.drawRightString(x_end, LETTER_H - baseline_y, core)
                c.drawString(x_end + 2.0, LETTER_H - baseline_y, "DB")
            else:
                c.drawRightString(x_end, LETTER_H - baseline_y, amount_text)

        # The closing block stays on the last statement page: reserve its
        # 60pt when packing the final row.
        reserve = 60.0 if idx == kept[-1][0] else 0.0

        if first_of_day:
            content_below = (len(lines) - 1) * 10
            need_page(content_below + reserve)
            y = top
            c.drawString(BP3["date_x"], LETTER_H - y, _dash_date(row.posting_date))
            c.drawString(BP3["desc_x"], LETTER_H - y, lines[0])
            c.drawString(BP3["ins_x"], LETTER_H - y, ins_text)
            c.drawString(BP3["value_x"], LETTER_H - y, value_text)
            draw_amount(amount_end, y)
            if row.stated_balance is not None:
                c.drawRightString(balance_end, LETTER_H - y, balance_text)
            for extra, line in enumerate(lines[1:]):
                c.drawString(BP3["desc_x"], LETTER_H - (y + (extra + 1) * 10), line)
            top = y + max(14.0, content_below + 5.0)
        else:
            # Same-day row: particulars line and amount/time line 1pt apart.
            content_below = 1 + (len(lines) - 1) * 10
            need_page(content_below + reserve)
            y = top
            c.drawString(BP3["desc_x"], LETTER_H - y, lines[0])
            c.drawString(BP3["ins_x"], LETTER_H - y, ins_text)
            c.drawString(BP3["value_x"], LETTER_H - y, value_text)
            ay = y + 1.0
            c.drawString(BP3["ins_x"], LETTER_H - ay, time_text)
            draw_amount(amount_end, ay)
            if row.stated_balance is not None:
                c.drawRightString(balance_end, LETTER_H - ay, balance_text)
            for extra, line in enumerate(lines[1:]):
                c.drawString(BP3["desc_x"], LETTER_H - (ay + (extra + 1) * 10), line)
            top = y + max(14.0, content_below + 5.0)

    total_out = sum((r.debit for _, r, _ in kept), Decimal("0.00"))
    total_in = sum((r.credit for _, r, _ in kept), Decimal("0.00"))
    out_count = sum(1 for _, r, _ in kept if r.debit > 0)
    in_count = sum(1 for _, r, _ in kept if r.credit > 0)
    # Closing block (the owner's measured layout): each date prints ~2pt
    # above its label; the Closing Balance amount sits on the label line,
    # the Uncollected Fund and Closing Available amounts print alone 1.7pt
    # below their labels. Then the one-line TOTAL with withdrawal and
    # deposit counts and sums.
    need_page(60)
    closing_day = _dash_date(kept[-1][1].posting_date) if kept else "31-Oct-2026"
    available = closing if closing_available is None else closing_available
    c.drawString(BP3["date_x"], LETTER_H - top, closing_day)
    c.drawString(BP3["desc_x"], LETTER_H - (top + 2), "** Closing Balance **")
    c.drawRightString(BP3["balance_end"], LETTER_H - (top + 2), _fmt(closing))
    c.drawString(BP3["date_x"], LETTER_H - (top + 14), closing_day)
    c.drawString(BP3["desc_x"], LETTER_H - (top + 16), "** Uncollected Fund **")
    c.drawRightString(BP3["balance_end"], LETTER_H - (top + 17.7), _fmt(uncollected))
    c.drawString(BP3["date_x"], LETTER_H - (top + 26), closing_day)
    c.drawString(BP3["desc_x"], LETTER_H - (top + 28), "** Closing Available Balance **")
    c.drawRightString(BP3["balance_end"], LETTER_H - (top + 29.7), _fmt(available))
    if unknown_line:
        # A stray amount with no date: unplaceable, fails closed (UNKNOWN).
        c.drawString(BP3["desc_x"], LETTER_H - (top + 42), "UNRECOGNISED RUNNING FINANCE ADVICE TEXT")
        c.drawRightString(BP3["debit_end"], LETTER_H - (top + 42), "9,999.99DB")
    ty = top + 56
    c.drawString(20, LETTER_H - ty, "TOTAL WITHDRAWALS")
    c.drawString(122.0, LETTER_H - ty, str(out_count))
    c.drawRightString(265.0, LETTER_H - ty, _fmt(total_out))
    c.drawString(340.0, LETTER_H - ty, "TOTAL DEPOSITS")
    c.drawString(483.0, LETTER_H - ty, str(in_count))
    c.drawRightString(579.0, LETTER_H - ty, _fmt(total_in))
    footer()

    # Final page: header band but no column header; notices only (footer).
    page_no += 1
    _bp3_page(c, False, table_header=False)
    for i, notice in enumerate(_BP3_NOTICES):
        c.drawString(20, LETTER_H - (BP3["first_row_y"] + i * 12), notice)
    c.setFont("Helvetica", 8)
    c.drawRightString(BP3["balance_end"], 30, f"Page {page_no}")
    c.showPage()
    c.save()
    path.write_bytes(buffer.getvalue())
    return balance


def render_bp3_negative_pdf(path: Path) -> tuple[list[SyntheticRow], Decimal, Decimal]:
    """Small running-finance month whose balance goes below zero."""
    opening = Decimal("2000.00")
    specs = [
        ("2026-11-02", Decimal("500.00"), Decimal("0.00")),
        ("2026-11-03", Decimal("2500.00"), Decimal("0.00")),
        ("2026-11-03", Decimal("100.00"), Decimal("0.00")),
        ("2026-11-05", Decimal("0.00"), Decimal("800.00")),
    ]
    rows = [
        SyntheticRow(
            posting_date=iso,
            txn_date_in_narration=iso,
            segments=[f"SYNTHETIC RUNNING FINANCE ACTIVITY {n}"],
            cross_page_tail=[],
            debit=debit,
            credit=credit,
            stated_balance=None,
            stan="",
            kind="normal",
        )
        for n, (iso, debit, credit) in enumerate(specs)
    ]
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=letter, invariant=1)
    top = _bp3_page(c, True)
    c.drawString(BP3["desc_x"], LETTER_H - top, "** Opening Balance **")
    c.drawRightString(BP3["balance_end"], LETTER_H - top, _fmt(opening))
    top += 18
    balance = opening
    seen_days: set[str] = set()
    for idx, row in enumerate(rows):
        iso, debit, credit = row.posting_date, row.debit, row.credit
        balance = balance + credit - debit
        if iso not in seen_days:
            c.drawString(BP3["date_x"], LETTER_H - top, _dash_date(iso))
            seen_days.add(iso)
        c.drawString(BP3["desc_x"], LETTER_H - top, row.segments[0])
        c.drawString(BP3["ins_x"], LETTER_H - top, "FT90001")
        c.drawString(BP3["value_x"], LETTER_H - top, _dash_date(iso))
        amount = debit if debit > 0 else credit
        amount_end, balance_end = _bp3_amount_ends(debit > 0)
        c.drawRightString(amount_end, LETTER_H - top, _signed(amount, debit=debit > 0))
        c.drawRightString(balance_end, LETTER_H - top, _bp3_balance_text(balance))
        top += 14
    top += 10
    c.drawString(BP3["desc_x"], LETTER_H - top, "** Closing Balance **")
    c.drawRightString(BP3["balance_end"], LETTER_H - top, _bp3_balance_text(balance))
    c.setFont("Helvetica", 8)
    c.drawRightString(BP3["balance_end"], 30, "Page 1")
    c.showPage()
    c.save()
    path.write_bytes(buffer.getvalue())
    return rows, opening, balance


# ---------------------------------------------------------------------------
# BP-4 Meezan: A4, PKR-prefixed amounts, "-" placeholder, Credit before Debit.
# Cell right edges do not sit under their headers: Credit cells end ~395
# (often "-"), Debit cells ~440, Available Balance ~530-540, while the
# headers stay at 307/408/483. Rows can be ~70pt apart because descriptions
# wrap. Column assignment uses the measured cell edges.
# ---------------------------------------------------------------------------

BP4 = dict(
    date_x=(48.0, 62.0, 76.0),
    desc_x=169.0,
    credit_end=395.0,
    debit_end=440.0,
    balance_end=535.0,
    header_y=279.0,
    first_row_y=302.0,
    wrap_step=16.0,
    row_gap=26.0,
)


def _bp4_header(c: canvas.Canvas, first: bool, opening: Decimal, closing: Decimal) -> None:
    c.setFont("Helvetica-Bold", 11)
    c.drawString(45, A4_H - 50, "SYNTHETIC MEEZAN MONTHLY STATEMENT (TASK L FIXTURE)")
    c.setFont("Helvetica", 8.5)
    if first:
        c.drawString(45, A4_H - 70, "From Date 01 Oct 2026")
        c.drawString(45, A4_H - 84, "To Date 31 Oct 2026")
        # Header box: both labels on one line, each value on the next line
        # (~8pt below) starting at the same x as its label, PKR-prefixed.
        c.drawString(28.0, A4_H - 154, "Opening Balance")
        c.drawString(156.0, A4_H - 154, "Closing Balance")
        c.drawString(28.0, A4_H - 162, _pkr(opening))
        c.drawString(156.0, A4_H - 162, _pkr(closing))
    c.setFont("Helvetica-Bold", 9)
    y = A4_H - BP4["header_y"]
    c.drawString(45, y, "Booking Date")
    c.drawString(BP4["desc_x"], y, "Description")
    c.drawString(307.0, y, "Credit")
    c.drawString(408.0, y, "Debit")
    c.drawString(483.0, y, "Available Balance")
    c.setFont("Helvetica", 8)


def render_bp4_pdf(
    path: Path,
    rows: list[SyntheticRow],
    opening: Decimal,
    closing: Decimal,
    *,
    drop_index: int | None = None,
    unknown_line: bool = False,
) -> None:
    balance = opening
    kept: list[tuple[int, SyntheticRow, Decimal]] = []
    for idx, row in enumerate(rows):
        if idx == drop_index:
            continue
        balance = balance + row.credit - row.debit
        kept.append((idx, row, balance))

    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=A4, invariant=1)
    top = 0.0
    page_no = 1

    def new_page(first: bool) -> None:
        nonlocal top
        _bp4_header(c, first, opening, closing)
        top = BP4["first_row_y"]

    def footer() -> None:
        c.setFont("Helvetica", 8)
        c.drawRightString(BP4["balance_end"], 30, f"Page {page_no}")
        c.showPage()

    new_page(True)
    for idx, row, running in kept:
        description = " ".join(row.segments)
        lines = _wrap(description, 24)
        extent = (len(lines) - 1) * BP4["wrap_step"]
        if top + BP4["row_gap"] + extent > 790:
            footer()
            page_no += 1
            new_page(False)
        for word, x in zip(_words_date(row.posting_date), BP4["date_x"]):
            c.drawString(x, A4_H - top, word)
        c.drawString(BP4["desc_x"], A4_H - top, lines[0])
        for extra, line in enumerate(lines[1:]):
            c.drawString(BP4["desc_x"], A4_H - (top + (extra + 1) * BP4["wrap_step"]), line)
        # The "-" placeholder sits at the left edge of the credit cell: the
        # engine ignores an unplaceable placeholder, and wide PKR amounts
        # fill their cells almost completely, so anything drawn inside the
        # cell would merge with them into one word.
        c.drawString(307.0, A4_H - top, "-")
        if row.credit > 0:
            c.drawRightString(BP4["credit_end"], A4_H - top, _pkr(row.credit))
        else:
            c.drawRightString(BP4["debit_end"], A4_H - top, _pkr(row.debit))
        c.drawRightString(BP4["balance_end"], A4_H - top, _pkr(running))
        top += BP4["row_gap"] + extent

    if unknown_line:
        top += 40
        c.drawString(BP4["desc_x"], A4_H - top, "UNRECOGNISED MEEZAN ADVICE ITEM")
        c.drawRightString(BP4["debit_end"], A4_H - top, "PKR9,999.99")

    footer()
    c.save()
    path.write_bytes(buffer.getvalue())


def render_bp4_offset_cells_pdf(path: Path) -> list[Decimal]:
    """Three rows whose amount cells end at the measured edges (Credit ~395,
    Debit ~440, Balance 530-540) instead of under their headers."""
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=A4, invariant=1)
    _bp4_header(c, True, Decimal("1000.00"), Decimal("3350.00"))
    rows = [
        ("Synthetic credit row alpha", None, Decimal("1500.00"), Decimal("530.0")),
        ("Synthetic debit row beta", Decimal("250.00"), None, Decimal("540.0")),
        ("Synthetic credit row gamma", None, Decimal("1100.00"), Decimal("535.0")),
    ]
    running = Decimal("1000.00")
    top = BP4["first_row_y"]
    for description, debit, credit, balance_end in rows:
        running = running + (credit or Decimal("0.00")) - (debit or Decimal("0.00"))
        for word, x in zip(("05", "Oct", "2026"), (48.0, 62.0, 76.0)):
            c.drawString(x, A4_H - top, word)
        c.drawString(BP4["desc_x"], A4_H - top, description)
        c.drawString(307.0, A4_H - top, "-")
        if credit is not None:
            c.drawRightString(BP4["credit_end"], A4_H - top, _pkr(credit))
        else:
            c.drawRightString(BP4["debit_end"], A4_H - top, _pkr(debit))
        c.drawRightString(float(balance_end), A4_H - top, _pkr(running))
        top += 40
    c.setFont("Helvetica", 8)
    c.drawRightString(BP4["balance_end"], 30, "Page 1")
    c.showPage()
    c.save()
    path.write_bytes(buffer.getvalue())
    return [Decimal("1500.00"), Decimal("250.00"), Decimal("1100.00")]


# ---------------------------------------------------------------------------
# BP-5 Standard Chartered: desc above the row line, long footer notices.
# Deposit right edge ~480 (x0 ~447, left of the Deposit header at 449);
# Balance ends ~572; the B/F opening line carries a date. SC prints no
# closing line: the closing balance is the last row's printed balance. The
# footer starts at y~620 ("This is an electronic statement").
# ---------------------------------------------------------------------------

BP5 = dict(
    date_x=43.0,
    desc_x=97.0,
    withdrawal_end=411.0,
    deposit_end=480.0,
    balance_end=572.0,
    header_y=227.0,
    first_row_y=250.0,
)

_NOTICE_LINES = (
    "This is an electronic statement.",
    "Please retain this statement for your records.",
    "Deposits are insured up to the applicable limit.",
    "For queries visit your nearest branch.",
    "Regulatory notice text follows for the account holder.",
)


def _bp5_page(c: canvas.Canvas, first: bool) -> float:
    c.setFont("Helvetica-Bold", 11)
    c.drawString(43, LETTER_H - 50, "SYNTHETIC STANDARD CHARTERED DEPOSITS STATEMENT")
    c.setFont("Helvetica", 8.5)
    c.drawString(43, LETTER_H - 68, "From Date: 01/11/2026")
    c.drawString(43, LETTER_H - 82, "To Date: 30/11/2026")
    c.setFont("Helvetica-Bold", 9)
    c.drawString(BP5["date_x"], LETTER_H - BP5["header_y"], "Date")
    c.drawString(BP5["desc_x"], LETTER_H - BP5["header_y"], "Description")
    c.drawString(366.0, LETTER_H - BP5["header_y"], "Withdrawal")
    c.drawString(449.0, LETTER_H - BP5["header_y"], "Deposit")
    c.drawString(541.0, LETTER_H - BP5["header_y"], "Balance")
    c.setFont("Helvetica", 7.5)
    for i, line in enumerate(_NOTICE_LINES):
        c.drawString(BP5["date_x"], LETTER_H - (630 + i * 12), line)
    c.setFont("Helvetica", 8)
    return BP5["first_row_y"]


def render_bp5_pdf(
    path: Path,
    rows: list[SyntheticRow],
    opening: Decimal,
    closing: Decimal,
    *,
    drop_index: int | None = None,
    unknown_line: bool = False,
) -> None:
    balance = opening
    kept: list[tuple[int, SyntheticRow, Decimal]] = []
    for idx, row in enumerate(rows):
        # Running balances always follow the FULL month: a dropped row stays
        # out of the drawing but its effect remains in every printed balance,
        # so the footing break is visible (as on a real statement).
        balance = balance + row.credit - row.debit
        if idx == drop_index:
            continue
        kept.append((idx, row, balance))

    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=letter, invariant=1)
    top = _bp5_page(c, True)
    page_no = 1

    def footer() -> None:
        c.setFont("Helvetica", 8)
        c.drawRightString(BP5["balance_end"], 30, f"Page {page_no}")
        c.showPage()

    bf_day = _compact_date(rows[0].posting_date) if rows else "01Nov26"
    c.drawString(BP5["date_x"], LETTER_H - top, bf_day)
    c.drawString(BP5["desc_x"], LETTER_H - top, "BALANCE B/F")
    c.drawRightString(BP5["balance_end"], LETTER_H - top, _fmt(opening))
    top += 18
    for idx, row, running in kept:
        description = " ".join(row.segments)
        lines = _wrap(description, 45)
        above = idx % 4 == 2
        if top + 16 + (len(lines) - 1) * 20 + (8 if above else 0) > 560:
            footer()
            page_no += 1
            top = _bp5_page(c, False)
        row_top = top + 8 if above else top
        if above:
            c.drawString(BP5["desc_x"], LETTER_H - (row_top - 8), lines[0])
        else:
            c.drawString(BP5["desc_x"], LETTER_H - row_top, lines[0])
        c.drawString(BP5["date_x"], LETTER_H - row_top, _compact_date(row.posting_date))
        for extra, line in enumerate(lines[1:]):
            c.drawString(BP5["desc_x"], LETTER_H - (row_top + (extra + 1) * 10), line)
        if row.debit > 0:
            c.drawRightString(BP5["withdrawal_end"], LETTER_H - row_top, _fmt(row.debit))
        if row.credit > 0:
            c.drawRightString(BP5["deposit_end"], LETTER_H - row_top, _fmt(row.credit))
        c.drawRightString(BP5["balance_end"], LETTER_H - row_top, _fmt(running))
        top = row_top + 16 + (len(lines) - 1) * 20

    if unknown_line:
        top += 26
        # A non-amount token inside the amount zone: unplaceable, fails closed.
        c.drawRightString(BP5["withdrawal_end"], LETTER_H - top, "UNRECOGNISED")

    footer()
    c.save()
    path.write_bytes(buffer.getvalue())


def render_bp5_single_txn_pdf(path: Path) -> tuple[Decimal, Decimal]:
    opening = Decimal("75000.00")
    closing = opening - Decimal("12500.00")
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=letter, invariant=1)
    top = _bp5_page(c, True)
    c.drawString(BP5["date_x"], LETTER_H - top, "15Nov26")
    c.drawString(BP5["desc_x"], LETTER_H - top, "BALANCE B/F")
    c.drawRightString(BP5["balance_end"], LETTER_H - top, _fmt(opening))
    top += 18
    c.drawString(BP5["desc_x"], LETTER_H - (top - 8), "SYNTHETIC SINGLE WITHDRAWAL ABOVE LINE")
    c.drawString(BP5["date_x"], LETTER_H - top, "15Nov26")
    c.drawRightString(BP5["withdrawal_end"], LETTER_H - top, "12,500.00")
    c.drawRightString(BP5["balance_end"], LETTER_H - top, _fmt(closing))
    top += 16
    c.setFont("Helvetica", 8)
    c.drawRightString(BP5["balance_end"], 30, "Page 1")
    c.showPage()
    c.save()
    path.write_bytes(buffer.getvalue())
    return opening, closing


# ---------------------------------------------------------------------------

OTHER_BANK_CODES = {"BP-2": "1001", "BP-3": "1002", "BP-4": "1005", "BP-5": "1003"}


def generate_profile_fixtures(root: Path, oct_rows: list[SyntheticRow], closing: Decimal) -> ProfileFixtures:
    from tests.fixtures_gen import write_control_sheet, write_currency_declaration
    from tests.fixtures_ledger import build_ledger_workbook
    from hmb_engine.profiles import get_profile

    root.mkdir(parents=True, exist_ok=True)
    pdfs: dict[str, Path] = {}
    controls: dict[str, Path] = {}
    declarations: dict[str, Path] = {}
    ledgers: dict[str, Path] = {}

    def finish(profile_id: str, pdf: Path, rows: list[SyntheticRow], *, opening: Decimal = OPENING, close: Decimal | None = None) -> None:
        control = root / f"{profile_id.lower().replace('-', '')}_control.csv"
        write_control_sheet(control, pdf, rows, opening, closing if close is None else close)
        pdfs[profile_id] = pdf
        controls[profile_id] = control
        decl = root / f"{profile_id.lower().replace('-', '')}_currency_declaration.csv"
        write_currency_declaration(decl, profile_id=profile_id)
        declarations[profile_id] = decl
        ledger = root / f"{profile_id.lower().replace('-', '')}_ledger.xlsx"
        build_ledger_workbook(
            ledger,
            oct_rows=rows,
            opening=opening,
            gl_code=get_profile(profile_id).gl_code,
            other_bank_code=OTHER_BANK_CODES[profile_id],
        )
        ledgers[profile_id] = ledger

    bp2 = root / "bp2_alfalah.pdf"
    render_bp2_pdf(bp2, oct_rows, OPENING, closing)
    finish("BP-2", bp2, oct_rows)

    bp3 = root / "bp3_askari.pdf"
    printed = render_bp3_pdf(bp3, oct_rows, OPENING, closing)
    assert printed == closing
    finish("BP-3", bp3, oct_rows)

    bp4 = root / "bp4_meezan.pdf"
    render_bp4_pdf(bp4, oct_rows, OPENING, closing)
    finish("BP-4", bp4, oct_rows)

    bp5 = root / "bp5_sc.pdf"
    render_bp5_pdf(bp5, oct_rows, OPENING, closing)
    finish("BP-5", bp5, oct_rows)

    bp3_neg = root / "bp3_negative.pdf"
    neg_rows, neg_opening, neg_closing = render_bp3_negative_pdf(bp3_neg)
    bp3_neg_control = root / "bp3_negative_control.csv"
    write_control_sheet(
        bp3_neg_control,
        bp3_neg,
        neg_rows,
        neg_opening,
        neg_closing,
        period_start="2026-11-01",
        period_end="2026-11-30",
    )

    bp3_broken = root / "bp3_broken_midday.pdf"
    render_bp3_pdf(bp3_broken, oct_rows, OPENING, closing, broken_midday_index=16)
    bp3_broken_control = root / "bp3_broken_midday_control.csv"
    write_control_sheet(bp3_broken_control, bp3_broken, oct_rows, OPENING, closing)

    bp5_single = root / "bp5_single_txn.pdf"
    single_opening, single_closing = render_bp5_single_txn_pdf(bp5_single)
    single_row = SyntheticRow(
        posting_date="2026-11-15",
        txn_date_in_narration="2026-11-15",
        segments=["SYNTHETIC SINGLE WITHDRAWAL ABOVE LINE"],
        cross_page_tail=[],
        debit=Decimal("12500.00"),
        credit=Decimal("0.00"),
        stated_balance=single_closing,
        stan="",
        kind="normal",
    )
    bp5_single_control = root / "bp5_single_control.csv"
    write_control_sheet(
        bp5_single_control,
        bp5_single,
        [single_row],
        single_opening,
        single_closing,
        period_start="2026-11-01",
        period_end="2026-11-30",
    )

    return ProfileFixtures(
        root=root,
        pdfs=pdfs,
        controls=controls,
        declarations=declarations,
        ledgers=ledgers,
        rows=oct_rows,
        opening=OPENING,
        closing=closing,
        bp2_long_description_index=5,
        bp3_negative_pdf=bp3_neg,
        bp3_negative_control=bp3_neg_control,
        bp3_negative_rows=neg_rows,
        bp3_broken_midday_pdf=bp3_broken,
        bp3_broken_midday_control=bp3_broken_control,
        bp5_single_pdf=bp5_single,
        bp5_single_control=bp5_single_control,
    )
