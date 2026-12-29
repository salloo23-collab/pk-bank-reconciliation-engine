from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from itertools import zip_longest
from pathlib import Path
from random import Random
from typing import Any

import pdfplumber

from .profiles import BankProfile
from .util import (
    csv_bytes,
    format_decimal,
    mask_narration,
    parse_decimal,
    sha256_bytes,
    write_csv,
    write_json,
)

BANK_STATEMENT_COLUMNS = [
    "line",
    "page",
    "date",
    "debit_raw",
    "credit_raw",
    "balance_raw",
    "debit",
    "credit",
    "stated_balance",
    "computed_balance",
    "narration_raw",
    "narration_masked",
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
]

UNPARSED_COLUMNS = ["page", "line", "line_class", "text_masked", "text_sha256", "acknowledged_by"]

X7_COLUMNS = [
    "sample_index",
    "row_no",
    "line",
    "page",
    "date",
    "debit",
    "credit",
    "stated_balance",
    "computed_balance",
    "narration_masked",
]

BANK_META_COLUMNS = [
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

FX_RE = re.compile(r"\bAmount\s*:\s*(\d+(?:\.\d+)?)\s+([A-Z]{3})\b")


@dataclass
class VisualLine:
    page: int
    line_no: int
    top: float
    bottom: float
    x0: float
    x1: float
    words: list[dict[str, Any]]
    chars: list[dict[str, Any]]
    text: str
    kind: str = "UNKNOWN"


@dataclass
class ExtractedRow:
    row_no: int
    line: int
    page: int
    source_line: int
    txn_date_raw: str
    txn_date: str
    top: float = 0.0
    debit_raw: str = ""
    credit_raw: str = ""
    balance_raw: str = ""
    debit: Decimal = Decimal("0.00")
    credit: Decimal = Decimal("0.00")
    stated_balance: Decimal | None = None
    computed_balance: Decimal | None = None
    narration_segments: list[tuple[int, float, str]] = field(default_factory=list)
    narration_raw: str = ""
    narration_masked: str = ""
    reference_raw: str = ""
    reference_type: str = ""
    reference_origin: str = ""
    reference_rule_id: str = ""
    reference_source_field: str = ""
    reference_start: str = ""
    reference_end: str = ""
    reference_context: str = ""
    reference_relation: str = ""
    orig_currency_raw: str = ""
    orig_amount_raw: str = ""
    fx_flag: str = "0"
    errors: list[str] = field(default_factory=list)

    def to_csv_row(self) -> dict[str, str]:
        return {
            "line": str(self.line),
            "page": str(self.page),
            "date": self.txn_date,
            "debit_raw": self.debit_raw,
            "credit_raw": self.credit_raw,
            "balance_raw": self.balance_raw,
            "debit": format_decimal(self.debit),
            "credit": format_decimal(self.credit),
            "stated_balance": format_decimal(self.stated_balance),
            "computed_balance": format_decimal(self.computed_balance),
            "narration_raw": self.narration_raw,
            "narration_masked": self.narration_masked,
            "row_no": str(self.row_no),
            "source_page": str(self.page),
            "source_line": str(self.source_line),
            "txn_date_raw": self.txn_date_raw,
            "txn_date": self.txn_date,
            "value_date_raw": "",
            "value_date": "",
            "description_raw": self.narration_raw,
            "reference_raw": self.reference_raw,
            "reference_type": self.reference_type,
            "ref_compare_key": "",
            "reference_origin": self.reference_origin,
            "reference_rule_id": self.reference_rule_id,
            "reference_source_field": self.reference_source_field,
            "reference_start": self.reference_start,
            "reference_end": self.reference_end,
            "reference_context": self.reference_context,
            "reference_relation": self.reference_relation,
            "orig_currency_raw": self.orig_currency_raw,
            "orig_amount_raw": self.orig_amount_raw,
            "fx_flag": self.fx_flag,
        }


@dataclass
class DocumentExtraction:
    rows: list[ExtractedRow]
    opening_balance: Decimal | None
    closing_balance: Decimal | None
    printed_total_in: Decimal | None
    printed_total_out: Decimal | None
    carry_forwards: dict[int, Decimal]
    brought_forwards: dict[int, Decimal]
    unparsed: list[dict[str, Any]]
    line_class_counts: dict[str, int]
    joins: list[dict[str, Any]]
    meta_errors: list[str]
    closing_source: str = "printed"

    @property
    def sum_debits(self) -> Decimal:
        return sum((r.debit for r in self.rows), Decimal("0.00"))

    @property
    def sum_credits(self) -> Decimal:
        return sum((r.credit for r in self.rows), Decimal("0.00"))

    @property
    def debit_row_count(self) -> int:
        return sum(1 for r in self.rows if r.debit > 0)

    @property
    def credit_row_count(self) -> int:
        return sum(1 for r in self.rows if r.credit > 0)

    def statement_csv_bytes(self) -> bytes:
        return csv_bytes(BANK_STATEMENT_COLUMNS, [r.to_csv_row() for r in self.rows])


def _line_cy(top: float, bottom: float) -> float:
    return (top + bottom) / 2.0


def _reglue_amount_markers(words: list[dict[str, Any]], profile: BankProfile) -> list[dict[str, Any]]:
    """Re-attach a debit/credit marker word (DB/CR) that the PDF prints as a
    separate word just right of its amount (a real Askari layout): the
    marker may not share the amount's exact baseline, so word extraction
    can split "1,234.00DB" into two words. Glued tokens are single words and
    pass through unchanged."""
    markers = profile.amount_debit_markers + profile.amount_credit_markers
    if not markers:
        return words
    marker_re = re.compile(rf"^(?:{'|'.join(re.escape(m) for m in markers)})$")
    amount_re = re.compile(profile.amount_pattern)
    marker_indices = [i for i, w in enumerate(words) if marker_re.match(w["text"])]
    if not marker_indices:
        return words
    absorbed: set[int] = set()
    merged: dict[int, dict[str, Any]] = {}
    for index in marker_indices:
        marker = words[index]
        best: int | None = None
        best_gap = 3.0
        for j, candidate in enumerate(words):
            if j == index or j in absorbed or j in merged:
                continue
            if not amount_re.match(_strip_amount_prefix(candidate["text"], profile)):
                continue
            gap = float(marker["x0"]) - float(candidate["x1"])
            if not -1.0 <= gap <= 3.0:
                continue
            if abs(_line_cy(candidate["top"], candidate["bottom"]) - _line_cy(marker["top"], marker["bottom"])) > 2.0:
                continue
            if gap < best_gap:
                best, best_gap = j, gap
        if best is None:
            continue
        base = dict(words[best])
        base["text"] = base["text"] + marker["text"]
        base["x1"] = max(float(base["x1"]), float(marker["x1"]))
        base["top"] = min(float(base["top"]), float(marker["top"]))
        base["bottom"] = max(float(base["bottom"]), float(marker["bottom"]))
        merged[best] = base
        absorbed.add(index)
    if not absorbed:
        return words
    return [merged[i] if i in merged else w for i, w in enumerate(words) if i not in absorbed]


def _build_visual_lines(page: Any, page_no: int, profile: BankProfile) -> list[VisualLine]:
    words = page.extract_words(
        x_tolerance=1.5,
        y_tolerance=profile.word_y_tolerance,
        keep_blank_chars=False,
        use_text_flow=False,
    )
    words.sort(key=lambda w: (w["top"], w["x0"]))
    words = _reglue_amount_markers(words, profile)
    words.sort(key=lambda w: (w["top"], w["x0"]))
    clusters: list[dict[str, Any]] = []
    for word in words:
        cy = _line_cy(word["top"], word["bottom"])
        placed = False
        for cluster in reversed(clusters[-4:]):
            if abs(cy - cluster["cy"]) <= profile.line_y_tolerance:
                cluster["words"].append(word)
                placed = True
                break
        if not placed:
            clusters.append({"cy": cy, "words": [word]})

    chars = sorted(page.chars, key=lambda c: (c["top"], c["x0"]))
    lines: list[VisualLine] = []
    for idx, cluster in enumerate(clusters, start=1):
        cluster_words = sorted(cluster["words"], key=lambda w: w["x0"])
        top = min(w["top"] for w in cluster_words)
        bottom = max(w["bottom"] for w in cluster_words)
        cy = _line_cy(top, bottom)
        line_chars = [
            ch for ch in chars if abs(_line_cy(ch["top"], ch["bottom"]) - cy) <= profile.line_y_tolerance
        ]
        lines.append(
            VisualLine(
                page=page_no,
                line_no=idx,
                top=top,
                bottom=bottom,
                x0=cluster_words[0]["x0"],
                x1=max(w["x1"] for w in cluster_words),
                words=cluster_words,
                chars=line_chars,
                text=" ".join(w["text"] for w in cluster_words),
            )
        )
    return lines


def _find_table_header(lines: list[VisualLine], profile: BankProfile) -> tuple[VisualLine, dict[str, dict[str, Any]]] | None:
    required = set(profile.header_columns)
    anchor = profile.header_anchor_column.lower()
    for line in lines:
        for word in line.words:
            if word["text"].lower() != anchor:
                continue
            debit_cy = _line_cy(word["top"], word["bottom"])
            same_band = [
                w for w in line.words if abs(_line_cy(w["top"], w["bottom"]) - debit_cy) <= profile.header_y_tolerance
            ]
            same_band.sort(key=lambda w: w["x0"])
            positions: dict[str, dict[str, Any]] = {}
            for col_name in profile.header_columns:
                parts = col_name.lower().split()
                count = len(parts)
                for start in range(len(same_band) - count + 1):
                    if all(same_band[start + j]["text"].lower() == parts[j] for j in range(count)):
                        merged = dict(same_band[start])
                        merged["x1"] = same_band[start + count - 1]["x1"]
                        positions[col_name] = merged
                        break
            if required.issubset(positions.keys()):
                return line, positions
    return None


def _starts_with_keyword(text: str, keywords: tuple[str, ...]) -> bool:
    for keyword in keywords:
        if re.match(rf"^{re.escape(keyword)}(?=\s|$)", text):
            return True
    return False


def _compact_label(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _in_skip_x_ranges(word: dict[str, Any], ranges: tuple[tuple[float, float], ...]) -> bool:
    return any(x0 <= word["x0"] < x1 for x0, x1 in ranges)


def _in_amount_zone(word: dict[str, Any], profile: BankProfile, amount_zone_left: float) -> bool:
    """Amounts are right-aligned: a wide amount may start left of the zone
    boundary (even left of its column header). Profiles that set
    amount_zone_uses_right_edge therefore test the word's right edge."""
    edge = word["x1"] if profile.amount_zone_uses_right_edge else word["x0"]
    return edge >= amount_zone_left


def _match_multiword_date(words: list[dict[str, Any]], formats: tuple[str, ...]) -> tuple[str, int] | None:
    """A date at the start of a line, possibly spanning up to 3 words
    (`02 Nov 2026`, `01Nov26`). Returns (raw, consumed_word_count)."""
    for count in range(1, min(3, len(words)) + 1):
        raw = " ".join(w["text"] for w in words[:count])
        for fmt in formats:
            try:
                datetime.strptime(raw, fmt)
            except ValueError:
                continue
            return raw, count
    return None


def _parse_date_raw(raw: str, profile: BankProfile) -> str:
    formats = profile.date_formats or (profile.date_format,)
    for fmt in formats:
        try:
            return datetime.strptime(raw, fmt).date().isoformat()
        except ValueError:
            continue
    raise ValueError(f"Unparseable date: {raw!r}")


def _strip_amount_prefix(token: str, profile: BankProfile) -> str:
    if profile.amount_prefix and token.startswith(profile.amount_prefix):
        return token[len(profile.amount_prefix) :]
    return token


def _parse_marked_amount(token: str, profile: BankProfile, pattern: str) -> Decimal | None:
    """Parse an amount token that may carry a currency prefix, a leading sign
    and a DB/CR balance marker. Returns None when the token does not match."""
    if not re.match(pattern, token):
        return None
    text = _strip_amount_prefix(token, profile)
    negative = False
    if text.startswith("-"):
        negative = True
        text = text[1:]
    if text.endswith("DB"):
        negative = True
        text = text[:-2]
    elif text.endswith("CR"):
        text = text[:-2]
    try:
        value = parse_decimal(text)
    except ValueError:
        return None
    return -value if negative else value


def _balance_column_amount(
    line: VisualLine,
    col_positions: dict[str, dict[str, Any]],
    profile: BankProfile,
) -> Decimal | None:
    """The parsed amount sitting in the balance column (label-style opening
    and closing lines)."""
    edges = {
        name: float(col_positions[name]["x1"])
        for name in profile.amount_columns
        if name in col_positions
    }
    if profile.balance_column not in edges:
        return None
    pattern = profile.balance_pattern or profile.amount_pattern
    best: tuple[float, Decimal] | None = None
    for word in line.words:
        value = _parse_marked_amount(word["text"], profile, pattern)
        if value is None:
            continue
        column = min(edges, key=lambda c: abs(edges[c] - word["x1"]))
        distance = abs(edges[column] - word["x1"])
        if column != profile.balance_column or distance > profile.column_x_tolerance:
            continue
        if best is None or distance < best[0]:
            best = (distance, value)
    return best[1] if best is not None else None


def _pair_summary_amounts(
    lines: list[VisualLine],
    col_positions: dict[str, dict[str, Any]],
    profile: BankProfile,
) -> list[VisualLine]:
    """Rule 0 (Task N §0): a balance/summary label line and an amount-only
    line within 3pt of it (above or below), the amount right edge in the
    Balance column, form one summary line. Only known labels pair, and only
    with amount-only lines — a wrap line never merges into a date row."""
    if profile.balance_column not in col_positions:
        return lines
    balance_edge = float(col_positions[profile.balance_column]["x1"])
    pattern = profile.balance_pattern or profile.amount_pattern
    labels = tuple(
        _compact_label(label)
        for label in (
            profile.opening_column_label,
            profile.closing_column_label,
            *profile.summary_labels,
            profile.closing_available_label,
        )
        if label is not None
    )
    if not labels:
        return lines
    absorbed: set[int] = set()
    for line in lines:
        if not any(label in _compact_label(line.text) for label in labels):
            continue
        if _balance_column_amount(line, col_positions, profile) is not None:
            continue
        for other in lines:
            if other.line_no == line.line_no or other.line_no in absorbed:
                continue
            # Distance baseline-to-baseline (line bottoms): a date printed
            # ~2pt above its label anchors the label line's cluster, so a
            # top-to-top measure overstates the gap to a nearby amount-only
            # line (a real Askari closing block: amount 1.7pt below the
            # label reads as ~3.7pt from the date's top).
            if abs(other.bottom - line.bottom) > 3.0:
                continue
            amount_words = [
                w
                for w in other.words
                if _parse_marked_amount(w["text"], profile, pattern) is not None
                and abs(w["x1"] - balance_edge) <= profile.column_x_tolerance
            ]
            if not amount_words or len(amount_words) != len(other.words):
                continue  # pair only with amount-only lines
            line.words = sorted([*line.words, *amount_words], key=lambda w: w["x0"])
            line.text = " ".join(w["text"] for w in line.words)
            absorbed.add(other.line_no)
            break
    if not absorbed:
        return lines
    return [line for line in lines if line.line_no not in absorbed]


def _label_value_from_next_line(
    line: VisualLine,
    page_lines: list[VisualLine],
    profile: BankProfile,
) -> Decimal | None:
    """The value for a header-box label sits on the following line (~8pt
    below), in the word whose left edge starts within 5pt of the label's
    left edge, possibly with a currency prefix."""
    if profile.opening_column_label is None:
        return None
    label = profile.opening_column_label if line.kind == "OPENING_BALANCE" else profile.closing_column_label
    if label is None:
        return None
    first_word = label.split()[0].lower()
    label_x = next((w["x0"] for w in line.words if w["text"].lower() == first_word), None)
    if label_x is None:
        return None
    pattern = profile.balance_pattern or profile.amount_pattern
    for other in page_lines:
        if other.line_no == line.line_no or not (0 < other.top - line.top <= 12.0):
            continue
        for word in other.words:
            if abs(word["x0"] - label_x) <= 5.0:
                value = _parse_marked_amount(_strip_amount_prefix(word["text"], profile), profile, pattern)
                if value is not None:
                    return value
    return None


def _extract_reference_from_column(line: VisualLine, profile: BankProfile, row: ExtractedRow) -> None:
    if profile.reference_column is None:
        return
    rx0, rx1 = profile.reference_column
    cell_chars = sorted(
        (ch for ch in line.chars if rx0 <= ch["x0"] and ch["x1"] <= rx1),
        key=lambda ch: ch["x0"],
    )
    raw = "".join(ch["text"] for ch in cell_chars)
    if not raw:
        return
    row.reference_raw = raw
    row.reference_type = profile.reference_type
    row.reference_origin = "STRUCTURED"
    row.reference_rule_id = profile.reference_rule_id
    row.reference_source_field = "reference_column"
    row.reference_start = "0"
    row.reference_end = str(len(raw))
    row.reference_context = raw


def _extract_reference_from_narration(profile: BankProfile, row: ExtractedRow) -> None:
    if not profile.extract_narration_references or not profile.reference_pattern:
        return
    matches = list(re.finditer(profile.reference_pattern, row.narration_raw))
    row.reference_origin = "EXTRACTED"
    row.reference_rule_id = profile.reference_rule_id
    row.reference_source_field = "narration_raw"
    row.reference_type = profile.reference_type
    if len(matches) > 1:
        row.reference_relation = "AMBIGUOUS"
        return
    if len(matches) == 1:
        match = matches[0]
        raw = match.group(1)
        start, end = match.start(1), match.end(1)
        prefix = row.narration_raw[max(0, start - 40) : start].lower()
        row.reference_raw = raw
        row.reference_start = str(start)
        row.reference_end = str(end)
        row.reference_context = row.narration_raw[max(0, start - 40) : min(len(row.narration_raw), end + 40)]
        if any(phrase in prefix for phrase in profile.quoted_other_phrases):
            row.reference_relation = "QUOTED_OTHER"
        else:
            row.reference_relation = "OWN_UNCONFIRMED"


def extract_document(
    pdf_path: Path,
    profile: BankProfile,
    *,
    date_from: str | None = None,
    date_to: str | None = None,
) -> DocumentExtraction:
    date_re = re.compile(profile.date_pattern)
    amount_re = re.compile(profile.amount_pattern)
    opening_re = re.compile(profile.opening_pattern)
    closing_re = re.compile(profile.closing_pattern)
    footer_res = [re.compile(p) for p in profile.footer_patterns]
    totals_in_re = re.compile(profile.totals_in_pattern) if profile.totals_in_pattern else None
    totals_out_re = re.compile(profile.totals_out_pattern) if profile.totals_out_pattern else None
    totals_line_re = re.compile(profile.totals_line_pattern) if profile.totals_line_pattern else None
    cf_re = re.compile(profile.carry_forward_pattern) if profile.carry_forward_pattern else None
    bf_re = re.compile(profile.brought_forward_pattern) if profile.brought_forward_pattern else None

    rows: list[ExtractedRow] = []
    unparsed: list[dict[str, Any]] = []
    joins: list[dict[str, Any]] = []
    meta_errors: list[str] = []
    line_class_counts: dict[str, int] = {}
    opening_balance: Decimal | None = None
    closing_balance: Decimal | None = None
    printed_total_in: Decimal | None = None
    printed_total_out: Decimal | None = None
    carry_forwards: dict[int, Decimal] = {}
    brought_forwards: dict[int, Decimal] = {}
    closing_available_values: list[Decimal] = []
    summary_compacts = tuple(_compact_label(label) for label in profile.summary_labels)
    closing_available_compact = (
        _compact_label(profile.closing_available_label) if profile.closing_available_label is not None else None
    )
    closing_source = "printed"

    def count_kind(kind: str) -> None:
        line_class_counts[kind] = line_class_counts.get(kind, 0) + 1

    def apply_opening_closing(
        line: VisualLine,
        col_positions: dict[str, dict[str, Any]] | None,
        opening: bool,
        page_lines: list[VisualLine],
    ) -> None:
        kind = "OPENING_BALANCE" if opening else "CLOSING_BALANCE"
        line.kind = kind
        count_kind(kind)
        match = (opening_re if opening else closing_re).match(line.text.strip())
        try:
            if match:
                value: Decimal | None = parse_decimal(_strip_amount_prefix(match.group(1), profile))
            elif col_positions is not None:
                value = _balance_column_amount(line, col_positions, profile)
            else:
                value = None
            if value is None and profile.label_value_next_line:
                # The label prints in a header box and its value on the next
                # line, starting at the same x as the label (BP-4).
                value = _label_value_from_next_line(line, page_lines, profile)
            if value is None:
                raise ValueError("format")
        except ValueError:
            meta_errors.append(f"INVALID_{kind}:page {line.page} line {line.line_no}")
            return
        nonlocal_opening_set(opening, value)

    def nonlocal_opening_set(opening: bool, value: Decimal) -> None:
        nonlocal opening_balance, closing_balance
        if opening:
            if opening_balance is not None and opening_balance != value:
                meta_errors.append("CONFLICTING_OPENING_BALANCE")
            opening_balance = value
        else:
            if closing_balance is not None and closing_balance != value:
                meta_errors.append("CONFLICTING_CLOSING_BALANCE")
            closing_balance = value

    with pdfplumber.open(pdf_path) as pdf:
        col_positions: dict[str, dict[str, Any]] | None = None
        for page_no, page in enumerate(pdf.pages, start=1):
            page_height = float(page.height)
            lines = _build_visual_lines(page, page_no, profile)
            header_info = _find_table_header(lines, profile)
            header_line: VisualLine | None = None
            header_found = header_info is not None
            if header_found:
                header_line, col_positions = header_info
            if not header_found:
                if (
                    page_no > 1
                    and col_positions is not None
                    and profile.headerless_page_header_below is not None
                ):
                    # A trailing notices page repeats the header band but has
                    # no column header: the band is PAGE_HEADER, everything
                    # below it is FOOTER, never rows or unknown lines.
                    for line in lines:
                        if line.top < profile.headerless_page_header_below - profile.line_y_tolerance:
                            line.kind = "PAGE_HEADER"
                            count_kind("PAGE_HEADER")
                        else:
                            line.kind = "FOOTER"
                            count_kind("FOOTER")
                    continue
                meta_errors.append(f"TABLE_HEADER_NOT_FOUND:page {page_no}")
                for line in lines:
                    line.kind = "UNKNOWN"
                    unparsed.append(
                        {
                            "page": page_no,
                            "line": line.line_no,
                            "line_class": "UNKNOWN",
                            "text_masked": mask_narration(line.text),
                            "text_sha256": sha256_bytes(line.text.encode("utf-8")),
                            "acknowledged_by": "",
                        }
                    )
                    count_kind("UNKNOWN")
                continue

            col_edges = {name: float(col_positions[name]["x1"]) for name in profile.amount_columns}
            if profile.amount_column_edges is not None:
                # Data cells do not sit under their headers (measured right
                # edges); use the cell edges for column assignment instead.
                col_edges.update({name: float(edge) for name, edge in profile.amount_column_edges.items()})
            amount_zone_left = min(float(col_positions[name]["x0"]) for name in profile.amount_columns) - profile.amount_zone_buffer
            lines = _pair_summary_amounts(lines, col_positions, profile)

            page_date_rows: list[ExtractedRow] = []
            body_lines: list[tuple[VisualLine, str, int]] = []
            footer_reached = False

            for line in lines:
                if header_line is not None and line.line_no == header_line.line_no:
                    line.kind = "TABLE_HEADER"
                    count_kind("TABLE_HEADER")
                    continue

                stripped = line.text.strip()
                compact_stripped = _compact_label(stripped)
                label_opening = (
                    profile.opening_column_label is not None
                    and _compact_label(profile.opening_column_label) in compact_stripped
                )
                label_closing = (
                    profile.closing_column_label is not None
                    and _compact_label(profile.closing_column_label) in compact_stripped
                )
                is_opening = (
                    bool(opening_re.match(stripped))
                    or stripped.startswith("Opening Balance")
                    or label_opening
                )
                is_closing = (
                    bool(closing_re.match(stripped))
                    or stripped.startswith("Closing Balance")
                    or label_closing
                )

                if header_line is not None and line.top < header_line.top - profile.line_y_tolerance:
                    if is_opening:
                        apply_opening_closing(line, col_positions, True, lines)
                    if is_closing:
                        apply_opening_closing(line, col_positions, False, lines)
                    if not (is_opening or is_closing):
                        line.kind = "PAGE_HEADER"
                        count_kind("PAGE_HEADER")
                    continue

                if (
                    footer_reached
                    or line.top >= page_height - profile.table_bottom_margin
                    or (profile.footer_below_y is not None and line.top >= profile.footer_below_y)
                    or any(r.match(stripped) for r in footer_res)
                ):
                    footer_reached = True
                    line.kind = "FOOTER"
                    count_kind("FOOTER")
                    continue

                if is_opening:
                    apply_opening_closing(line, col_positions, True, lines)
                    continue
                if is_closing:
                    apply_opening_closing(line, col_positions, False, lines)
                    continue

                summary_label = next(
                    (
                        label
                        for label in (*summary_compacts, closing_available_compact)
                        if label is not None and label in compact_stripped
                    ),
                    None,
                )
                if summary_label is not None:
                    line.kind = "SUMMARY"
                    count_kind("SUMMARY")
                    value = _balance_column_amount(line, col_positions, profile) if col_positions is not None else None
                    if value is None:
                        meta_errors.append(f"INVALID_SUMMARY:page {page_no} line {line.line_no}")
                    elif closing_available_compact is not None and summary_label == closing_available_compact:
                        closing_available_values.append(value)
                    continue

                if totals_line_re and totals_line_re.match(stripped):
                    line.kind = "PRINTED_TOTAL"
                    count_kind(line.kind)
                    match = totals_line_re.match(stripped)
                    try:
                        printed_total_out = parse_decimal(match.group(2))  # type: ignore[union-attr]
                        printed_total_in = parse_decimal(match.group(4))  # type: ignore[union-attr]
                    except ValueError:
                        meta_errors.append(f"INVALID_TOTAL_LINE:page {page_no} line {line.line_no}")
                    continue

                if totals_in_re and totals_in_re.match(stripped):
                    line.kind = "PRINTED_TOTAL_IN"
                    count_kind(line.kind)
                    try:
                        printed_total_in = parse_decimal(totals_in_re.match(stripped).group(1))  # type: ignore[union-attr]
                    except ValueError:
                        meta_errors.append(f"INVALID_TOTAL_IN:page {page_no} line {line.line_no}")
                    continue
                if totals_out_re and totals_out_re.match(stripped):
                    line.kind = "PRINTED_TOTAL_OUT"
                    count_kind(line.kind)
                    try:
                        printed_total_out = parse_decimal(totals_out_re.match(stripped).group(1))  # type: ignore[union-attr]
                    except ValueError:
                        meta_errors.append(f"INVALID_TOTAL_OUT:page {page_no} line {line.line_no}")
                    continue
                if cf_re and cf_re.match(stripped):
                    line.kind = "CARRY_FORWARD"
                    count_kind(line.kind)
                    try:
                        carry_forwards[page_no] = parse_decimal(cf_re.match(stripped).group(1))  # type: ignore[union-attr]
                    except ValueError:
                        meta_errors.append(f"INVALID_CARRY_FORWARD:page {page_no} line {line.line_no}")
                    continue
                if bf_re and bf_re.match(stripped):
                    line.kind = "BROUGHT_FORWARD"
                    count_kind(line.kind)
                    try:
                        brought_forwards[page_no] = parse_decimal(bf_re.match(stripped).group(1))  # type: ignore[union-attr]
                    except ValueError:
                        meta_errors.append(f"INVALID_BROUGHT_FORWARD:page {page_no} line {line.line_no}")
                    continue

                if profile.row_anchor == "amount":
                    date_match = _match_multiword_date(line.words, profile.date_formats)
                    date_raw = date_match[0] if date_match else ""
                    consumed = date_match[1] if date_match else 0
                    zone_words = [
                        w
                        for w in line.words[consumed:]
                        if _in_amount_zone(w, profile, amount_zone_left) and not _in_skip_x_ranges(w, profile.skip_x_ranges)
                    ]
                    if zone_words and not date_raw and closing_balance is not None:
                        # A dateless amount line after the closing block is
                        # not a same-day row: it fails closed as an unknown
                        # line (nothing legitimate follows the closing).
                        body_lines.append((line, date_raw, 0))
                        continue
                    if not zone_words:
                        # A date on a narration line marks the day but stays in
                        # the narration; it is used only if the nearest row has
                        # no date of its own.
                        body_lines.append((line, date_raw, 0))
                        continue
                    line.kind = "DATE_ROW"
                    count_kind("DATE_ROW")
                    iso_date = ""
                    if date_raw:
                        try:
                            iso_date = _parse_date_raw(date_raw, profile)
                        except ValueError:
                            meta_errors.append(f"INVALID_DATE:page {page_no} line {line.line_no}")
                    row_no = len(rows) + 1
                    row = ExtractedRow(
                        row_no=row_no,
                        line=row_no,
                        page=page_no,
                        source_line=line.line_no,
                        txn_date_raw=date_raw,
                        txn_date=iso_date,
                        top=line.top,
                        narration_segments=[(page_no, line.top, "")],
                    )
                    amount_seen: set[str] = set()
                    narration_words = [
                        w
                        for w in line.words[consumed:]
                        if not _in_amount_zone(w, profile, amount_zone_left) and not _in_skip_x_ranges(w, profile.skip_x_ranges)
                    ]
                    for word in zone_words:
                        token = word["text"]
                        col = min(col_edges, key=lambda c: abs(col_edges[c] - word["x1"]))
                        if abs(col_edges[col] - word["x1"]) > profile.column_x_tolerance:
                            row.errors.append(f"MISALIGNED_AMOUNT:{col}")
                            continue
                        if col in amount_seen:
                            row.errors.append(f"DUPLICATE_AMOUNT_IN_COLUMN:{col}")
                            continue
                        if col == profile.balance_column:
                            value = _parse_marked_amount(token, profile, profile.balance_pattern or profile.amount_pattern)
                            if value is None:
                                row.errors.append("INVALID_AMOUNT_TOKEN")
                                continue
                            amount_seen.add(col)
                            row.balance_raw = token
                            row.stated_balance = value
                            continue
                        core = _strip_amount_prefix(token, profile)
                        if not amount_re.match(core):
                            row.errors.append("INVALID_AMOUNT_TOKEN")
                            continue
                        amount_seen.add(col)
                        try:
                            value = parse_decimal(core[:-2] if core.endswith(("DB", "CR")) else core)
                        except ValueError:
                            row.errors.append(f"INVALID_AMOUNT:{col}")
                            continue
                        if profile.signed_amount_column and col == profile.signed_amount_column:
                            if token.endswith("DB"):
                                row.debit_raw = token
                                row.debit = value
                            else:
                                row.credit_raw = token
                                row.credit = value
                        elif col == profile.debit_column:
                            row.debit_raw = token
                            row.debit = value
                        elif col == profile.credit_column:
                            row.credit_raw = token
                            row.credit = value
                        else:
                            row.errors.append(f"UNMAPPED_COLUMN:{col}")

                    row.narration_segments[0] = (page_no, line.top, " ".join(w["text"] for w in narration_words))
                    rows.append(row)
                    page_date_rows.append(row)
                    continue

                date_match: tuple[str, int] | None = None
                if profile.date_formats:
                    date_match = _match_multiword_date(line.words, profile.date_formats)
                elif line.words and date_re.match(line.words[0]["text"]):
                    date_match = (line.words[0]["text"], 1)
                if date_match is not None:
                    line.kind = "DATE_ROW"
                    count_kind("DATE_ROW")
                    date_raw, consumed = date_match
                    try:
                        iso_date = _parse_date_raw(date_raw, profile)
                    except ValueError:
                        meta_errors.append(f"INVALID_DATE:page {page_no} line {line.line_no}")
                        iso_date = ""
                    row_no = len(rows) + 1
                    row = ExtractedRow(
                        row_no=row_no,
                        line=row_no,
                        page=page_no,
                        source_line=line.line_no,
                        txn_date_raw=date_raw,
                        txn_date=iso_date,
                        top=line.top,
                        narration_segments=[(page_no, line.top, "")],
                    )
                    amount_seen: set[str] = set()
                    narration_words: list[dict[str, Any]] = []
                    rx_range = profile.reference_column
                    for word in line.words[consumed:]:
                        if rx_range is not None and rx_range[0] <= word["x0"] and word["x1"] <= rx_range[1]:
                            continue
                        if _in_skip_x_ranges(word, profile.skip_x_ranges):
                            continue
                        if not _in_amount_zone(word, profile, amount_zone_left):
                            narration_words.append(word)
                            continue
                        token = word["text"]
                        if profile.empty_amount_placeholder is not None and token == profile.empty_amount_placeholder:
                            placeholder_col = min(col_edges, key=lambda c: abs(col_edges[c] - word["x1"]))
                            if abs(col_edges[placeholder_col] - word["x1"]) <= profile.column_x_tolerance:
                                amount_seen.add(placeholder_col)
                            continue
                        core = _strip_amount_prefix(token, profile)
                        if not amount_re.match(core):
                            row.errors.append("INVALID_AMOUNT_TOKEN")
                            continue
                        col = min(col_edges, key=lambda c: abs(col_edges[c] - word["x1"]))
                        if abs(col_edges[col] - word["x1"]) > profile.column_x_tolerance:
                            row.errors.append(f"MISALIGNED_AMOUNT:{col}")
                            continue
                        if col in amount_seen:
                            row.errors.append(f"DUPLICATE_AMOUNT_IN_COLUMN:{col}")
                            continue
                        amount_seen.add(col)
                        try:
                            value = parse_decimal(core)
                        except ValueError:
                            row.errors.append(f"INVALID_AMOUNT:{col}")
                            continue
                        if col == profile.balance_column:
                            row.balance_raw = token
                            row.stated_balance = value
                        elif profile.signed_amount_column and col == profile.signed_amount_column:
                            if token.endswith("DB"):
                                row.debit_raw = token
                                row.debit = value
                            else:
                                row.credit_raw = token
                                row.credit = value
                        elif col == profile.debit_column:
                            row.debit_raw = token
                            row.debit = value
                        elif col == profile.credit_column:
                            row.credit_raw = token
                            row.credit = value

                    row.narration_segments[0] = (page_no, line.top, " ".join(w["text"] for w in narration_words))
                    _extract_reference_from_column(line, profile, row)
                    rows.append(row)
                    page_date_rows.append(row)
                else:
                    body_lines.append((line, "", 0))

            rows_on_prior_pages = [r for r in rows if r.page < page_no]
            for line, body_date_raw, body_date_consumed in body_lines:
                rx_range = profile.reference_column
                narration_words = [
                    w
                    for w in line.words[body_date_consumed:]
                    if not _in_amount_zone(w, profile, amount_zone_left)
                    and not (rx_range is not None and rx_range[0] <= w["x0"] and w["x1"] <= rx_range[1])
                    and not _in_skip_x_ranges(w, profile.skip_x_ranges)
                ]
                stray_amount_words = [
                    w
                    for w in line.words[body_date_consumed:]
                    if not _in_skip_x_ranges(w, profile.skip_x_ranges)
                    and (
                        _in_amount_zone(w, profile, amount_zone_left)
                        or (rx_range is not None and rx_range[0] <= w["x0"] and w["x1"] <= rx_range[1])
                    )
                ]
                target: ExtractedRow | None = None
                is_cross_page = False

                if not narration_words or stray_amount_words:
                    line.kind = "UNKNOWN"
                    count_kind("UNKNOWN")
                    unparsed.append(
                        {
                            "page": page_no,
                            "line": line.line_no,
                            "line_class": "UNKNOWN",
                            "text_masked": mask_narration(line.text),
                            "text_sha256": sha256_bytes(line.text.encode("utf-8")),
                            "acknowledged_by": "",
                        }
                    )
                    continue

                segment_text = " ".join(w["text"] for w in narration_words)
                above_first_date = bool(page_date_rows) and line.top < page_date_rows[0].top - profile.line_y_tolerance

                if page_no > 1 and (not page_date_rows or above_first_date):
                    if profile.row_anchor == "amount":
                        if rows_on_prior_pages:
                            target = rows_on_prior_pages[-1]
                            is_cross_page = True
                    elif _starts_with_keyword(segment_text, profile.row_start_keywords):
                        target = page_date_rows[0] if page_date_rows else None
                    elif rows_on_prior_pages:
                        target = rows_on_prior_pages[-1]
                        is_cross_page = True
                elif page_date_rows:
                    pool = page_date_rows
                    if profile.wrap_attachment == "above":
                        # Wrapped description lines belong to the nearest row
                        # above them: the next row's date line can sit only
                        # ~2pt below the wrap line, closer than the wrap's
                        # own anchor is above it.
                        pool = [r for r in page_date_rows if r.top <= line.top + 0.5]
                    if body_date_raw:
                        # A date marks a row start: give it to the nearest
                        # dateless row (its own amount line may sit below a
                        # nearer, already-dated row) — but only when that
                        # dateless row is closer than the plain attach
                        # candidate, otherwise the line is a wrap that merely
                        # contains date-like text and belongs to its own row.
                        dateless = [
                            r
                            for r in pool
                            if not r.txn_date and abs(line.top - r.top) <= profile.max_wrap_distance
                        ]
                        if dateless:
                            best_dateless = min(dateless, key=lambda r: (abs(line.top - r.top), r.row_no))
                            plain = min(pool, key=lambda r: (abs(line.top - r.top), r.row_no))
                            if abs(line.top - best_dateless.top) < abs(line.top - plain.top):
                                target = best_dateless
                    if target is None and pool:
                        candidate = min(pool, key=lambda r: (abs(line.top - r.top), r.row_no))
                        if abs(line.top - candidate.top) <= profile.max_wrap_distance:
                            target = candidate

                if target is None:
                    line.kind = "UNKNOWN"
                    count_kind("UNKNOWN")
                    unparsed.append(
                        {
                            "page": page_no,
                            "line": line.line_no,
                            "line_class": "UNKNOWN",
                            "text_masked": mask_narration(line.text),
                            "text_sha256": sha256_bytes(line.text.encode("utf-8")),
                            "acknowledged_by": "",
                        }
                    )
                    continue

                if body_date_raw and not target.txn_date:
                    try:
                        target.txn_date = _parse_date_raw(body_date_raw, profile)
                        target.txn_date_raw = body_date_raw
                    except ValueError:
                        meta_errors.append(f"INVALID_DATE:page {page_no} line {line.line_no}")

                line.kind = "NARRATION_WRAP"
                count_kind("NARRATION_WRAP")
                target.narration_segments.append((page_no, line.top, segment_text))
                joins.append(
                    {
                        "row_no": target.row_no,
                        "from_page": page_no,
                        "from_line": line.line_no,
                        "to_page": target.page,
                        "to_line": target.source_line,
                        "cross_page": is_cross_page,
                    }
                )

    rows.sort(key=lambda r: (r.page, r.source_line))
    if closing_available_values and closing_balance is not None:
        # Closing Available Balance must equal the Closing Balance.
        if any(value != closing_balance for value in closing_available_values):
            meta_errors.append("CLOSING_AVAILABLE_MISMATCH")
    if profile.closing_source == "last_row_balance" and closing_balance is None and rows:
        # SC prints no closing line: the closing balance is the printed
        # balance of the last transaction row, and the report says so.
        if rows[-1].stated_balance is not None:
            closing_balance = rows[-1].stated_balance
            closing_source = "last_row_balance"
        else:
            meta_errors.append("LAST_ROW_BALANCE_MISSING")
    if profile.inherit_date:
        previous_iso = ""
        previous_raw = ""
        for row in rows:
            if row.txn_date:
                previous_iso = row.txn_date
                previous_raw = row.txn_date_raw
            elif previous_iso:
                row.txn_date = previous_iso
                row.txn_date_raw = previous_raw
            else:
                row.errors.append("MISSING_DATE")
    for index, row in enumerate(rows, start=1):
        row.row_no = index
        row.line = index
        ordered_segments = sorted(row.narration_segments, key=lambda seg: (seg[0], seg[1]))
        row.narration_raw = " ".join(text for _, _, text in ordered_segments if text)
        row.narration_masked = mask_narration(row.narration_raw)

        if row.debit > 0 and row.credit > 0:
            row.errors.append("BOTH_DEBIT_AND_CREDIT")
        if not row.debit_raw and not row.credit_raw:
            row.errors.append("MISSING_POSTED_AMOUNT")

        fx_match = FX_RE.search(row.narration_raw)
        if fx_match:
            row.orig_amount_raw = fx_match.group(1)
            row.orig_currency_raw = fx_match.group(2)
            row.fx_flag = "1"

        _extract_reference_from_narration(profile, row)

    running = opening_balance
    for row in rows:
        if running is not None:
            running = running + row.credit - row.debit
            row.computed_balance = running

    return DocumentExtraction(
        rows=rows,
        opening_balance=opening_balance,
        closing_balance=closing_balance,
        printed_total_in=printed_total_in,
        printed_total_out=printed_total_out,
        carry_forwards=carry_forwards,
        brought_forwards=brought_forwards,
        unparsed=unparsed,
        line_class_counts=line_class_counts,
        joins=joins,
        meta_errors=meta_errors,
        closing_source=closing_source,
    )


def filter_rows_in_period(doc: DocumentExtraction, period_start: str, period_end: str) -> list[ExtractedRow]:
    return [r for r in doc.rows if r.txn_date and period_start <= r.txn_date <= period_end]


def evaluate_gates(
    doc: DocumentExtraction,
    control: dict[str, Any],
    acks: dict[tuple[int, int, str], str],
    *,
    rerun_csv_sha256: str,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    gates: dict[str, dict[str, Any]] = {}

    amount_errors = [r.line for r in doc.rows if r.errors]
    x1_reasons: list[str] = []
    if doc.opening_balance is None:
        x1_reasons.append("OPENING_MISSING")
    if doc.closing_balance is None:
        x1_reasons.append("CLOSING_MISSING")
    computed_closing: Decimal | None = None
    footing_diff: Decimal | None = None
    if doc.opening_balance is not None:
        computed_closing = doc.opening_balance + doc.sum_credits - doc.sum_debits
        if doc.closing_balance is not None:
            footing_diff = computed_closing - doc.closing_balance
            if footing_diff != Decimal("0.00"):
                x1_reasons.append("FOOTING_MISMATCH")
    if amount_errors:
        x1_reasons.append("ROW_AMOUNT_ERRORS")
    if doc.meta_errors:
        x1_reasons.extend(doc.meta_errors)
    gates["X1"] = {
        "status": "FAIL" if x1_reasons else "PASS",
        "opening": format_decimal(doc.opening_balance),
        "printed_closing": format_decimal(doc.closing_balance),
        "computed_closing": format_decimal(computed_closing),
        "difference": format_decimal(footing_diff),
        "reasons": x1_reasons,
    }

    printed_balance_rows = [r for r in doc.rows if r.stated_balance is not None]
    balance_mismatches = [
        {
            "line": r.line,
            "page": r.page,
            "difference": format_decimal((r.computed_balance - r.stated_balance) if r.computed_balance is not None else None),
        }
        for r in printed_balance_rows
        if r.computed_balance is None or r.computed_balance != r.stated_balance
    ]
    if balance_mismatches:
        x2_status = "FAIL"
    elif not printed_balance_rows:
        x2_status = "NOT_PRINTED"
    else:
        x2_status = "PASS"
    gates["X2"] = {
        "status": x2_status,
        "printed_balance_points": len(printed_balance_rows),
        "mismatches": balance_mismatches,
    }

    if doc.printed_total_in is None and doc.printed_total_out is None:
        gates["X3"] = {"status": "NOT_PRINTED", "reason": "Statement prints no totals"}
    else:
        x3_ok = doc.printed_total_in == doc.sum_credits and doc.printed_total_out == doc.sum_debits
        gates["X3"] = {
            "status": "PASS" if x3_ok else "FAIL",
            "printed_total_in": format_decimal(doc.printed_total_in),
            "printed_total_out": format_decimal(doc.printed_total_out),
            "computed_total_in": format_decimal(doc.sum_credits),
            "computed_total_out": format_decimal(doc.sum_debits),
        }

    if not doc.carry_forwards and not doc.brought_forwards:
        gates["X4"] = {"status": "NOT_PRINTED", "reason": "Statement prints no page carry-forward balances"}
    else:
        x4_breaks = []
        for page_no, cf_value in sorted(doc.carry_forwards.items()):
            bf_value = doc.brought_forwards.get(page_no + 1)
            if bf_value is None or bf_value != cf_value:
                x4_breaks.append({"from_page": page_no, "to_page": page_no + 1})
        gates["X4"] = {"status": "FAIL" if x4_breaks else "PASS", "breaks": x4_breaks}

    unparsed_out: list[dict[str, Any]] = []
    unacknowledged = 0
    acknowledged_count = 0
    for item in doc.unparsed:
        key = (item["page"], item["line"], item["text_sha256"])
        ack_by = acks.get(key, "")
        if ack_by:
            acknowledged_count += 1
        else:
            unacknowledged += 1
        unparsed_out.append({**item, "acknowledged_by": ack_by})

    if unacknowledged or amount_errors:
        x5_status = "FAIL"
    else:
        x5_status = "PASS"
    gates["X5"] = {
        "status": x5_status,
        "unknown_lines": len(unparsed_out),
        "unacknowledged_unknown_lines": unacknowledged,
        "acknowledged_unknown_lines": acknowledged_count,
        "row_extraction_error_lines": amount_errors,
    }

    control_diffs: list[str] = []
    comparisons = {
        "row_count": len(doc.rows),
        "debit_row_count": doc.debit_row_count,
        "credit_row_count": doc.credit_row_count,
        "total_debits": doc.sum_debits,
        "total_credits": doc.sum_credits,
        "opening_balance": doc.opening_balance,
        "closing_balance": doc.closing_balance,
    }
    for field_name, actual in comparisons.items():
        expected = control[field_name]
        if actual != expected:
            control_diffs.append(field_name)
    gates["X6"] = {
        "status": "FAIL" if control_diffs else "PASS",
        "mismatched_fields": control_diffs,
        "extracted": {
            k: (format_decimal(v) if isinstance(v, Decimal) else v) for k, v in comparisons.items()
        },
    }

    gates["X8"] = {
        "status": "PASS" if rerun_csv_sha256 == sha256_bytes(doc.statement_csv_bytes()) else "FAIL",
        "bank_statement_sha256": sha256_bytes(doc.statement_csv_bytes()),
        "rerun_sha256": rerun_csv_sha256,
    }
    return gates, unparsed_out


def build_spotcheck(
    rows: list[ExtractedRow],
    profile: BankProfile,
    source_sha256: str,
) -> tuple[list[dict[str, str]], dict[str, Any]]:
    seed_hex = sha256_bytes(f"{source_sha256}:{profile.profile_id}:X7".encode("utf-8"))[:16]
    rng = Random(int(seed_hex, 16))
    if len(rows) < profile.spotcheck_threshold:
        chosen = list(range(len(rows)))
    else:
        chosen = sorted(rng.sample(range(len(rows)), min(profile.spotcheck_size, len(rows))))
    sample_rows: list[dict[str, str]] = []
    for sample_index, row_index in enumerate(chosen, start=1):
        row = rows[row_index]
        sample_rows.append(
            {
                "sample_index": str(sample_index),
                "row_no": str(row.row_no),
                "line": str(row.line),
                "page": str(row.page),
                "date": row.txn_date,
                "debit": format_decimal(row.debit),
                "credit": format_decimal(row.credit),
                "stated_balance": format_decimal(row.stated_balance),
                "computed_balance": format_decimal(row.computed_balance),
                "narration_masked": row.narration_masked,
            }
        )
    meta = {
        "status": "PENDING_OWNER",
        # The seed is grouped so no 8+ digit run can appear in any output
        # (K13); the owner strips the dashes to recompute the draw.
        "seed": "-".join(seed_hex[i : i + 4] for i in range(0, len(seed_hex), 4)),
        "population": len(rows),
        "drawn_count": len(sample_rows),
        "rule": "all rows if fewer than 30, else 10 seeded random rows; strip '-' from the seed to reproduce the draw",
    }
    return sample_rows, meta


def compare_overlap(
    main_rows: list[ExtractedRow],
    overlap_doc: DocumentExtraction,
    *,
    overlap_source_sha256: str,
    period_start: str,
    period_end: str,
) -> dict[str, Any]:
    overlap_rows = filter_rows_in_period(overlap_doc, period_start, period_end)
    differences: list[dict[str, Any]] = []
    equal_count = 0
    for index, (main_row, overlap_row) in enumerate(zip_longest(main_rows, overlap_rows), start=1):
        if main_row is None or overlap_row is None:
            differences.append(
                {
                    "index": index,
                    "main_line": main_row.line if main_row else None,
                    "overlap_line": overlap_row.line if overlap_row else None,
                    "fields": ["ROW_COUNT"],
                }
            )
            continue
        fields: list[str] = []
        if main_row.txn_date != overlap_row.txn_date:
            fields.append("date")
        if main_row.debit != overlap_row.debit:
            fields.append("debit")
        if main_row.credit != overlap_row.credit:
            fields.append("credit")
        if main_row.stated_balance != overlap_row.stated_balance:
            fields.append("stated_balance")
        if fields:
            differences.append(
                {
                    "index": index,
                    "main_line": main_row.line,
                    "overlap_line": overlap_row.line,
                    "fields": fields,
                }
            )
        else:
            equal_count += 1

    out_of_period_main = [r.line for r in main_rows if not (period_start <= r.txn_date <= period_end)]
    status = "PASS" if not differences and not out_of_period_main and not overlap_doc.meta_errors else "FAIL"
    return {
        "status": status,
        "overlap_source_sha256": overlap_source_sha256,
        "period_start": period_start,
        "period_end": period_end,
        "main_rows": len(main_rows),
        "overlap_rows_in_period": len(overlap_rows),
        "equal_count": equal_count,
        "difference_count": len(differences),
        "differences": differences,
        "main_out_of_period_lines": out_of_period_main,
    }


def write_extraction_outputs(
    out_dir: Path,
    doc: DocumentExtraction,
    profile: BankProfile,
    control: dict[str, Any],
    source_sha256: str,
    unparsed_rows: list[dict[str, Any]],
    spotcheck_rows: list[dict[str, str]],
    report: dict[str, Any],
    *,
    currency_override: str | None = None,
) -> dict[str, str]:
    hashes: dict[str, str] = {}
    hashes["02_extract/bank_statement.csv"] = write_csv(
        out_dir / "bank_statement.csv", BANK_STATEMENT_COLUMNS, [r.to_csv_row() for r in doc.rows]
    )
    meta_row = {
        "profile_id": profile.profile_id,
        "account_label": profile.account_label,
        "currency": profile.currency if currency_override is None else currency_override,
        "period_start": control["period_start"],
        "period_end": control["period_end"],
        "opening_balance": format_decimal(doc.opening_balance),
        "closing_balance": format_decimal(doc.closing_balance),
        "statement_total_in": format_decimal(doc.printed_total_in),
        "statement_total_out": format_decimal(doc.printed_total_out),
        "source_file_sha256": source_sha256,
    }
    hashes["02_extract/bank_meta.csv"] = write_csv(out_dir / "bank_meta.csv", BANK_META_COLUMNS, [meta_row])
    hashes["02_extract/unparsed_lines.csv"] = write_csv(out_dir / "unparsed_lines.csv", UNPARSED_COLUMNS, unparsed_rows)
    hashes["02_extract/x7_spotcheck.csv"] = write_csv(out_dir / "x7_spotcheck.csv", X7_COLUMNS, spotcheck_rows)
    hashes["02_extract/extraction_report.json"] = write_json(out_dir / "extraction_report.json", report)
    return hashes
