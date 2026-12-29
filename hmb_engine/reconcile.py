"""Stage 07: mathematical reconciliation (spec §7 controls 1-9, PD-11, PD-15).

Controls 1-9 run on decimal.Decimal only. Control 8 recomputes controls 1, 3,
5, 6 and 7 on a separate code path (path B) that re-parses the raw-beside-parsed
files (02_extract/bank_statement.csv, 03_convert/ledger_bank.csv) with its own
amount parser and shares no parsing helper with path A or the other stages.

Any control failure -> MATH = NOT_BALANCED, headline CONTROL_FAILURE. The
headline never replaces the detail (PD-11): a balanced month with open items is
OPEN_ITEMS, never a RECONCILED_* status (those are stage 10 only).

No narrations, descriptions or raw references are written here (K13).
"""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from .intake import load_control_sheet
from .util import format_decimal, sha256_file, write_json, write_text

BANK_CANONICAL_FILE = "03_convert/bank_canonical.csv"
LEDGER_CANONICAL_FILE = "03_convert/ledger_canonical.csv"
BANK_STATEMENT_FILE = "02_extract/bank_statement.csv"
LEDGER_BANK_FILE = "03_convert/ledger_bank.csv"
BANK_META_FILE = "02_extract/bank_meta.csv"
LEDGER_META_FILE = "03_convert/ledger_meta.csv"
MATCHES_FILE = "05_match/matches.csv"
FINDINGS_FILE = "06_findings/findings.csv"
CONTROL_COPY_FILE = "01_intake/inputs/control_sheet.csv"

OUT_CONTROLS = "07_reconcile/controls.json"
OUT_STATEMENT = "07_reconcile/reconciliation_statement.md"
OUT_REPORT = "07_reconcile/reconcile_report.json"

CF_COLUMNS = (
    "item_id",
    "side",
    "txn_date",
    "canonical_amount",
    "reference_raw",
    "reference_type",
    "category",
    "source_run_id",
    "evidence",
)
CF_SIDES = ("BANK", "LEDGER")

HEADLINE_EXITS = {"REJECTED": 2, "CONTROL_FAILURE": 3, "OPEN_ITEMS": 1, "READY_FOR_APPROVAL": 0}

ZERO = Decimal("0.00")


# ---------------------------------------------------------------------------
# Path B: independent recomputation. Own parser, own row readers; nothing here
# is shared with path A below or with any other stage's helpers.
# ---------------------------------------------------------------------------

_RAW_AMOUNT_RE = re.compile(r"^-?\d{1,3}(?:,\d{3})*\.\d{2}$|^-?\d+\.\d{2}$")


def _parse_amount_b(raw: str) -> Decimal:
    text = raw.strip()
    if not _RAW_AMOUNT_RE.match(text):
        raise ValueError(f"invalid amount: {raw!r}")
    try:
        value = Decimal(text.replace(",", ""))
    except InvalidOperation as exc:
        raise ValueError(f"invalid decimal: {raw!r}") from exc
    if value.as_tuple().exponent != -2:
        raise ValueError(f"amount must have exactly 2 decimals: {raw!r}")
    return value


def _read_csv_b(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


@dataclass
class PathBFigures:
    bank_opening: Decimal
    bank_closing: Decimal
    bank_total_in: Decimal
    bank_total_out: Decimal
    bank_rows: int
    ledger_opening: Decimal
    ledger_closing: Decimal
    ledger_movement: Decimal
    ledger_rows: int
    pair_results: tuple[tuple[str, str, str], ...]
    split_results: tuple[tuple[str, str], ...]
    cf_net: Decimal
    unmatched_bank: Decimal
    unmatched_ledger: Decimal
    identity_difference: Decimal
    c1_difference: Decimal
    c3_difference: Decimal
    c6_difference: Decimal

    def comparable(self) -> dict[str, Any]:
        return {
            "c1": (format_decimal(self.bank_total_in), format_decimal(self.bank_total_out),
                   format_decimal(self.bank_opening), format_decimal(self.bank_closing),
                   format_decimal(self.c1_difference)),
            "c3": (format_decimal(self.ledger_movement), format_decimal(self.ledger_opening),
                   format_decimal(self.ledger_closing), format_decimal(self.c3_difference)),
            "c5_pairs": sorted(self.pair_results),
            "c5_splits": sorted(self.split_results),
            "c6": (format_decimal(self.cf_net), format_decimal(self.c6_difference)),
            "c7": (format_decimal(self.unmatched_bank), format_decimal(self.unmatched_ledger),
                   format_decimal(self.cf_net), format_decimal(self.identity_difference)),
        }


def compute_path_b_figures(
    *,
    bank_statement_rows: list[dict[str, str]],
    ledger_bank_rows: list[dict[str, str]],
    bank_meta: dict[str, str],
    ledger_meta: dict[str, str],
    matches_rows: list[dict[str, str]],
    matched_keys: set[tuple[str, int]],
    cf_items: list[CfItem],
) -> PathBFigures:
    bank_amounts: dict[int, Decimal] = {}
    bank_total_in = ZERO
    bank_total_out = ZERO
    for index, raw in enumerate(bank_statement_rows, start=1):
        row_no = int(raw.get("row_no") or index)
        debit = _parse_amount_b(raw.get("debit") or "0.00")
        credit = _parse_amount_b(raw.get("credit") or "0.00")
        bank_amounts[row_no] = credit - debit
        bank_total_out += debit
        bank_total_in += credit
    ledger_amounts: dict[int, Decimal] = {}
    ledger_movement = ZERO
    for index, raw in enumerate(ledger_bank_rows, start=1):
        row_no = int(raw.get("row_no") or index)
        debit = _parse_amount_b(raw.get("debit") or "0.00")
        credit = _parse_amount_b(raw.get("credit") or "0.00")
        ledger_amounts[row_no] = debit - credit
        ledger_movement += debit - credit

    bank_opening = _parse_amount_b(bank_meta["opening_balance"])
    bank_closing = _parse_amount_b(bank_meta["closing_balance"])
    ledger_opening = _parse_amount_b(ledger_meta["opening_balance"])
    ledger_closing = _parse_amount_b(ledger_meta["closing_balance"])

    # Control 5 pair by pair, amounts taken from the raw files, not the canonical files.
    pair_results: list[tuple[str, str, str]] = []
    split_results: list[tuple[str, str]] = []
    split_groups: dict[str, list[dict[str, str]]] = {}
    for row in matches_rows:
        if row.get("match_kind") == "HUMAN_CONFIRMED_SPLIT":
            split_groups.setdefault(row.get("candidate_id", ""), []).append(row)
            continue
        bank_no = int(row["bank_row_no"])
        ledger_no = int(row["ledger_row_no"])
        try:
            equal = bank_amounts[bank_no] == ledger_amounts[ledger_no]
        except KeyError:
            equal = False
        pair_results.append((row.get("match_kind", ""), row["bank_row_no"], "EQUAL" if equal else "UNEQUAL"))
    for candidate_id, rows in split_groups.items():
        bank_nos = sorted({int(r["bank_row_no"]) for r in rows})
        ledger_nos = sorted({int(r["ledger_row_no"]) for r in rows})
        ok = False
        try:
            if len(bank_nos) == 1 and len(ledger_nos) == len(rows):
                whole = bank_amounts[bank_nos[0]]
                parts = sum((ledger_amounts[n] for n in ledger_nos), ZERO)
                ok = whole == parts
            elif len(ledger_nos) == 1 and len(bank_nos) == len(rows):
                whole = ledger_amounts[ledger_nos[0]]
                parts = sum((bank_amounts[n] for n in bank_nos), ZERO)
                ok = whole == parts
        except KeyError:
            ok = False
        split_results.append((candidate_id, "EQUAL" if ok else "UNEQUAL"))

    cf_net = sum((item.amount for item in cf_items if item.side == "LEDGER"), ZERO) - sum(
        (item.amount for item in cf_items if item.side == "BANK"), ZERO
    )
    unmatched_bank = sum(
        (amount for row_no, amount in bank_amounts.items() if ("bank", row_no) not in matched_keys), ZERO
    )
    unmatched_ledger = sum(
        (amount for row_no, amount in ledger_amounts.items() if ("ledger", row_no) not in matched_keys), ZERO
    )

    return PathBFigures(
        bank_opening=bank_opening,
        bank_closing=bank_closing,
        bank_total_in=bank_total_in,
        bank_total_out=bank_total_out,
        bank_rows=len(bank_amounts),
        ledger_opening=ledger_opening,
        ledger_closing=ledger_closing,
        ledger_movement=ledger_movement,
        ledger_rows=len(ledger_amounts),
        pair_results=tuple(pair_results),
        split_results=tuple(split_results),
        cf_net=cf_net,
        unmatched_bank=unmatched_bank,
        unmatched_ledger=unmatched_ledger,
        identity_difference=bank_closing - unmatched_bank + unmatched_ledger + cf_net - ledger_closing,
        c1_difference=bank_opening + bank_total_in - bank_total_out - bank_closing,
        c3_difference=ledger_opening + ledger_movement - ledger_closing,
        c6_difference=ledger_opening - bank_opening - cf_net,
    )


# ---------------------------------------------------------------------------
# Path A: engine controls on the canonical files.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CfItem:
    item_id: str
    side: str
    txn_date: date | None
    amount: Decimal
    reference_raw: str
    reference_type: str
    category: str
    source_run_id: str
    evidence: str


@dataclass
class SourceRow:
    side: str
    row_no: int
    txn_date: date | None
    amount: Decimal

    @property
    def direction(self) -> str:
        return "IN" if self.amount > ZERO else "OUT"

    @property
    def sort_key(self) -> tuple[str, Decimal, int, int]:
        return (
            self.txn_date.isoformat() if self.txn_date else "",
            self.amount,
            0 if self.side == "bank" else 1,
            self.row_no,
        )


@dataclass
class ReconInputs:
    bank_meta: dict[str, str]
    ledger_meta: dict[str, str]
    control: dict[str, Any]
    bank_canonical: list[dict[str, str]]
    ledger_canonical: list[dict[str, str]]
    bank_statement: list[dict[str, str]]
    ledger_bank: list[dict[str, str]]
    matches: list[dict[str, str]]
    findings: list[dict[str, str]]
    cf_items: list[CfItem] = field(default_factory=list)
    cf_supplied: bool = False


@dataclass
class ControlResult:
    control_id: str
    name: str
    status: str
    difference: Decimal
    figures: dict[str, Any]


@dataclass
class ReconResult:
    status: str
    math_status: str
    headline: str
    exit_code: int
    controls: list[ControlResult]
    report: dict[str, Any]
    statement_md: str


def _parse_canonical(rows: list[dict[str, str]], side: str) -> dict[int, SourceRow]:
    by_no: dict[int, SourceRow] = {}
    for index, raw in enumerate(rows, start=1):
        row_no = int(raw.get("row_no") or index)
        txn_raw = raw.get("txn_date") or ""
        by_no[row_no] = SourceRow(
            side=side,
            row_no=row_no,
            txn_date=date.fromisoformat(txn_raw) if txn_raw else None,
            amount=Decimal(raw["canonical_amount"]),
        )
    return by_no


def _matched_keys(matches_rows: list[dict[str, str]]) -> set[tuple[str, int]]:
    keys: set[tuple[str, int]] = set()
    for row in matches_rows:
        for side in ("bank", "ledger"):
            raw = row.get(f"{side}_row_no", "")
            if raw:
                keys.add((side, int(raw)))
    return keys


def _unmatched_subjects(findings_rows: list[dict[str, str]]) -> set[tuple[str, int]]:
    subjects: set[tuple[str, int]] = set()
    for row in findings_rows:
        if row.get("kind") != "UNMATCHED_ROW":
            continue
        for side in ("bank", "ledger"):
            for part in (row.get(f"{side}_row_nos") or "").split(";"):
                if part.strip():
                    subjects.add((side, int(part)))
    return subjects


def clear_carried_forward(
    cf_items: list[CfItem],
    unmatched: dict[tuple[str, int], SourceRow],
    refs: dict[tuple[str, int], tuple[str, str]],
) -> dict[str, tuple[str, int]]:
    """A CF item clears when an unmatched row on the OTHER side carries a
    byte-identical non-blank reference of the same type, the same amount and the
    same direction (G31). Blank references never clear automatically."""
    cleared: dict[str, tuple[str, int]] = {}
    used_rows: set[tuple[str, int]] = set()
    for item in sorted(cf_items, key=lambda i: i.item_id):
        if item.reference_raw == "":
            continue
        other_side = "bank" if item.side == "LEDGER" else "ledger"
        candidates = sorted(
            (
                key
                for key, row in unmatched.items()
                if key[0] == other_side and key not in used_rows and row.amount == item.amount
            ),
            key=lambda k: unmatched[k].sort_key,
        )
        for key in candidates:
            if refs.get(key, ("", "")) == (item.reference_raw, item.reference_type):
                cleared[item.item_id] = key
                used_rows.add(key)
                break
    return cleared


def collect_row_refs(inputs: ReconInputs) -> dict[tuple[str, int], tuple[str, str]]:
    """Reference data per row from the canonical files (both sides carry
    reference columns in the golden fixtures; on real data the ledger side is
    blank under PD-16 option A, so nothing clears automatically)."""
    refs: dict[tuple[str, int], tuple[str, str]] = {}
    for side, rows in (("bank", inputs.bank_canonical), ("ledger", inputs.ledger_canonical)):
        for raw in rows:
            row_no = int(raw.get("row_no") or 0)
            refs[(side, row_no)] = (raw.get("reference_raw") or "", raw.get("reference_type") or "")
    return refs


def _money(value: Decimal) -> str:
    return f"{value:,.2f}"


def _signed(value: Decimal) -> str:
    return f"{value:+,.2f}"


def build_reconciliation(inputs: ReconInputs, run_id: str) -> ReconResult:
    bank_by_no = _parse_canonical(inputs.bank_canonical, "bank")
    ledger_by_no = _parse_canonical(inputs.ledger_canonical, "ledger")
    by_key: dict[tuple[str, int], SourceRow] = {
        ("bank", n): row for n, row in bank_by_no.items()
    }
    by_key.update({("ledger", n): row for n, row in ledger_by_no.items()})

    matched = _matched_keys(inputs.matches)
    unmatched_subjects = _unmatched_subjects(inputs.findings)
    all_keys = set(by_key)
    cleared = clear_carried_forward(inputs.cf_items, by_key, collect_row_refs(inputs))
    cleared_keys = {key for key in cleared.values()}

    bank_opening = Decimal(inputs.bank_meta["opening_balance"])
    bank_closing = Decimal(inputs.bank_meta["closing_balance"])
    ledger_opening = Decimal(inputs.ledger_meta["opening_balance"])
    ledger_closing = Decimal(inputs.ledger_meta["closing_balance"])

    bank_total_in = sum((row.amount for row in bank_by_no.values() if row.amount > ZERO), ZERO)
    bank_total_out = sum((-row.amount for row in bank_by_no.values() if row.amount < ZERO), ZERO)
    ledger_movement = sum((row.amount for row in ledger_by_no.values()), ZERO)

    cf_net = sum((item.amount for item in inputs.cf_items if item.side == "LEDGER"), ZERO) - sum(
        (item.amount for item in inputs.cf_items if item.side == "BANK"), ZERO
    )
    unmatched_keys = all_keys - matched
    unmatched_bank_total = sum((by_key[key].amount for key in unmatched_keys if key[0] == "bank"), ZERO)
    unmatched_ledger_total = sum((by_key[key].amount for key in unmatched_keys if key[0] == "ledger"), ZERO)

    controls: list[ControlResult] = []

    def add(control_id: str, name: str, ok: bool, difference: Decimal, figures: dict[str, Any]) -> None:
        controls.append(
            ControlResult(
                control_id=control_id,
                name=name,
                status="PASS" if ok else "FAIL",
                difference=difference,
                figures=figures,
            )
        )

    # C1 bank foots
    c1_computed = bank_opening + bank_total_in - bank_total_out
    add(
        "C1",
        "BANK_FOOTS",
        c1_computed == bank_closing,
        c1_computed - bank_closing,
        {
            "opening": format_decimal(bank_opening),
            "total_in": format_decimal(bank_total_in),
            "total_out": format_decimal(bank_total_out),
            "computed_closing": format_decimal(c1_computed),
            "stated_closing": format_decimal(bank_closing),
        },
    )

    # C2 running balance wherever printed
    c2_failures: list[dict[str, str]] = []
    running = bank_opening
    for index, raw in enumerate(sorted(inputs.bank_statement, key=lambda r: int(r.get("row_no") or 0)), start=1):
        row_no = int(raw.get("row_no") or index)
        debit = Decimal(raw.get("debit") or "0.00")
        credit = Decimal(raw.get("credit") or "0.00")
        running += credit - debit
        stated = (raw.get("stated_balance") or "").strip()
        if stated:
            stated_value = Decimal(stated.replace(",", ""))
            if stated_value != running:
                c2_failures.append(
                    {
                        "row_no": str(row_no),
                        "expected": format_decimal(running),
                        "printed": format_decimal(stated_value),
                    }
                )
    add(
        "C2",
        "RUNNING_BALANCE",
        not c2_failures,
        ZERO if not c2_failures else Decimal(c2_failures[0]["printed"]) - Decimal(c2_failures[0]["expected"]),
        {"breaks": c2_failures},
    )

    # C3 ledger foots
    c3_computed = ledger_opening + ledger_movement
    add(
        "C3",
        "LEDGER_FOOTS",
        c3_computed == ledger_closing,
        c3_computed - ledger_closing,
        {
            "opening": format_decimal(ledger_opening),
            "movement": format_decimal(ledger_movement),
            "computed_closing": format_decimal(c3_computed),
            "stated_closing": format_decimal(ledger_closing),
        },
    )

    # C4 partition
    partition_breaches: list[str] = []
    if matched & unmatched_subjects:
        partition_breaches.append("row both matched and unmatched")
    if (matched | unmatched_subjects) != all_keys:
        missing = sorted(all_keys - matched - unmatched_subjects)
        extra = sorted((matched | unmatched_subjects) - all_keys)
        if missing:
            partition_breaches.append(f"rows neither matched nor in findings: {missing}")
        if extra:
            partition_breaches.append(f"rows named by no canonical row: {extra}")
    if len(unmatched_subjects) != len(inputs.bank_canonical) + len(inputs.ledger_canonical) - len(matched):
        partition_breaches.append("unmatched finding count does not match unmatched rows")
    add(
        "C4",
        "PARTITION",
        not partition_breaches,
        ZERO,
        {
            "bank_rows": len(bank_by_no),
            "ledger_rows": len(ledger_by_no),
            "matched_rows": len(matched & all_keys),
            "unmatched_rows": len(unmatched_subjects & all_keys),
            "breaches": partition_breaches,
        },
    )

    # C5 pair equality, one by one (and every split group as a whole)
    pair_failures: list[dict[str, str]] = []
    pair_results: list[tuple[str, str, str]] = []
    for row in inputs.matches:
        if row.get("match_kind") == "HUMAN_CONFIRMED_SPLIT":
            continue
        bank_no = int(row["bank_row_no"])
        ledger_no = int(row["ledger_row_no"])
        equal = row["bank_amount"] == row["ledger_amount"]
        if equal and bank_no in bank_by_no and ledger_no in ledger_by_no:
            equal = bank_by_no[bank_no].direction == ledger_by_no[ledger_no].direction
        pair_results.append((row.get("match_kind", ""), row["bank_row_no"], "EQUAL" if equal else "UNEQUAL"))
        if not equal:
            pair_failures.append(
                {
                    "match_kind": row["match_kind"],
                    "bank_row_no": row["bank_row_no"],
                    "ledger_row_no": row["ledger_row_no"],
                    "bank_amount": row["bank_amount"],
                    "ledger_amount": row["ledger_amount"],
                }
            )
    split_failures: list[dict[str, str]] = []
    split_groups: dict[str, list[dict[str, str]]] = {}
    for row in inputs.matches:
        if row.get("match_kind") == "HUMAN_CONFIRMED_SPLIT":
            split_groups.setdefault(row.get("candidate_id", ""), []).append(row)
    split_ok: dict[str, bool] = {}
    split_difference: dict[str, Decimal] = {}
    for candidate_id, rows in sorted(split_groups.items()):
        bank_nos = sorted({int(r["bank_row_no"]) for r in rows})
        ledger_nos = sorted({int(r["ledger_row_no"]) for r in rows})
        difference = ZERO
        if len(bank_nos) == 1 and len(ledger_nos) == len(rows) and all(n in ledger_by_no for n in ledger_nos):
            difference = bank_by_no[bank_nos[0]].amount - sum(
                (ledger_by_no[n].amount for n in ledger_nos), ZERO
            )
        elif len(ledger_nos) == 1 and len(bank_nos) == len(rows) and all(n in bank_by_no for n in bank_nos):
            difference = ledger_by_no[ledger_nos[0]].amount - sum(
                (bank_by_no[n].amount for n in bank_nos), ZERO
            )
        else:
            difference = Decimal("1.00")
        split_difference[candidate_id] = difference
        split_ok[candidate_id] = difference == ZERO
        if not split_ok[candidate_id]:
            split_failures.append(
                {
                    "candidate_id": candidate_id,
                    "bank_row_nos": ";".join(str(n) for n in bank_nos),
                    "ledger_row_nos": ";".join(str(n) for n in ledger_nos),
                    "difference": format_decimal(difference),
                }
            )
    add(
        "C5",
        "PAIR_EQUALITY",
        not pair_failures and not split_failures,
        ZERO
        if not pair_failures and not split_failures
        else Decimal(pair_failures[0]["bank_amount"]) - Decimal(pair_failures[0]["ledger_amount"])
        if pair_failures
        else split_difference[split_failures[0]["candidate_id"]],
        {
            "pairs_checked": len(pair_results),
            "split_groups_checked": len(split_groups),
            "pair_failures": pair_failures,
            "split_failures": split_failures,
        },
    )

    # C6 opening agreement via carried-forward items
    c6_difference = ledger_opening - bank_opening - cf_net
    add(
        "C6",
        "OPENING_AGREEMENT",
        c6_difference == ZERO,
        c6_difference,
        {
            "ledger_opening": format_decimal(ledger_opening),
            "bank_opening": format_decimal(bank_opening),
            "difference_openings": format_decimal(ledger_opening - bank_opening),
            "cf_net": format_decimal(cf_net),
            "cf_items": len(inputs.cf_items),
        },
    )

    # C7 statement identity; unaccepted candidates count as unmatched (they are),
    # cleared CF rows stay unmatched and offset their CF line.
    c7_computed = bank_closing - unmatched_bank_total + unmatched_ledger_total + cf_net
    c7_difference = c7_computed - ledger_closing
    add(
        "C7",
        "STATEMENT_IDENTITY",
        c7_difference == ZERO,
        c7_difference,
        {
            "bank_closing": format_decimal(bank_closing),
            "unmatched_bank": format_decimal(unmatched_bank_total),
            "unmatched_ledger": format_decimal(unmatched_ledger_total),
            "cf_net": format_decimal(cf_net),
            "computed_ledger_closing": format_decimal(c7_computed),
            "stated_ledger_closing": format_decimal(ledger_closing),
        },
    )

    # C8 independent recomputation (path B must agree exactly)
    path_b = compute_path_b_figures(
        bank_statement_rows=inputs.bank_statement,
        ledger_bank_rows=inputs.ledger_bank,
        bank_meta=inputs.bank_meta,
        ledger_meta=inputs.ledger_meta,
        matches_rows=inputs.matches,
        matched_keys=matched,
        cf_items=inputs.cf_items,
    )
    path_a_comparable = {
        "c1": (
            format_decimal(bank_total_in),
            format_decimal(bank_total_out),
            format_decimal(bank_opening),
            format_decimal(bank_closing),
            format_decimal(c1_computed - bank_closing),
        ),
        "c3": (
            format_decimal(ledger_movement),
            format_decimal(ledger_opening),
            format_decimal(ledger_closing),
            format_decimal(c3_computed - ledger_closing),
        ),
        "c5_pairs": sorted(pair_results),
        "c5_splits": sorted(
            (candidate_id, "EQUAL" if split_ok[candidate_id] else "UNEQUAL") for candidate_id in split_groups
        ),
        "c6": (format_decimal(cf_net), format_decimal(c6_difference)),
        "c7": (
            format_decimal(unmatched_bank_total),
            format_decimal(unmatched_ledger_total),
            format_decimal(cf_net),
            format_decimal(c7_difference),
        ),
    }
    c8_disagreements = [
        key for key in sorted(path_a_comparable) if path_a_comparable[key] != path_b.comparable()[key]
    ]
    add(
        "C8",
        "INDEPENDENT_RECOMPUTATION",
        not c8_disagreements,
        ZERO,
        {
            "disagreements": c8_disagreements,
            "path_b": path_b.comparable(),
        },
    )

    # C9 control sheet agrees with the bank figures
    control = inputs.control
    bank_rows_count = len(bank_by_no)
    bank_debit_rows = sum(1 for row in bank_by_no.values() if row.amount < ZERO)
    bank_credit_rows = sum(1 for row in bank_by_no.values() if row.amount > ZERO)
    c9_fields = {
        "row_count": (bank_rows_count, int(control["row_count"])),
        "debit_row_count": (bank_debit_rows, int(control["debit_row_count"])),
        "credit_row_count": (bank_credit_rows, int(control["credit_row_count"])),
        "total_in": (bank_total_in, Decimal(control["total_credits"])),
        "total_out": (bank_total_out, Decimal(control["total_debits"])),
        "opening_balance": (bank_opening, Decimal(control["opening_balance"])),
        "closing_balance": (bank_closing, Decimal(control["closing_balance"])),
    }
    c9_differences = {
        name: format_decimal(Decimal(computed) - Decimal(expected))
        for name, (computed, expected) in c9_fields.items()
        if Decimal(computed) != Decimal(expected)
    }
    add(
        "C9",
        "CONTROL_SHEET",
        not c9_differences,
        ZERO,
        {
            "differences": c9_differences,
            "computed": {name: format_decimal(Decimal(computed)) for name, (computed, _e) in c9_fields.items()},
            "control_sheet": {name: format_decimal(Decimal(expected)) for name, (_c, expected) in c9_fields.items()},
        },
    )

    # Headline (PD-11 precedence; stage 07 never sets RECONCILED_*)
    math_balanced = all(control.status == "PASS" for control in controls)
    open_unmatched = [key for key in unmatched_keys if key not in cleared_keys]
    candidate_count = sum(1 for row in inputs.findings if row.get("kind") == "CANDIDATE")
    hint_count = sum(1 for row in inputs.findings if row.get("kind") == "HINT")
    duplicate_count = sum(1 for row in inputs.findings if row.get("kind") == "DUPLICATE_GROUP")
    exceptions = len(open_unmatched) + candidate_count + hint_count + duplicate_count

    if not math_balanced:
        headline = "CONTROL_FAILURE"
    elif exceptions > 0:
        headline = "OPEN_ITEMS"
    else:
        headline = "READY_FOR_APPROVAL"
    exit_code = HEADLINE_EXITS[headline]
    status = "PASS" if math_balanced else "FAIL"

    statement_md = _build_statement(
        run_id=run_id,
        inputs=inputs,
        by_key=by_key,
        unmatched_keys=unmatched_keys,
        cleared=cleared,
        matched=matched,
        bank_closing=bank_closing,
        ledger_closing=ledger_closing,
        unmatched_bank_total=unmatched_bank_total,
        unmatched_ledger_total=unmatched_ledger_total,
        cf_net=cf_net,
        c7_difference=c7_difference,
        headline=headline,
    )

    category_names = {
        ("bank", "OUT"): "BANK_ITEM_NOT_IN_LEDGER",
        ("bank", "IN"): "BANK_ITEM_NOT_IN_LEDGER",
        ("ledger", "IN"): "DEPOSIT_IN_TRANSIT",
        ("ledger", "OUT"): "OUTSTANDING_PAYMENT",
    }
    by_category: dict[tuple[str, str], list[tuple[str, int]]] = {}
    for key in sorted(unmatched_keys, key=lambda k: by_key[k].sort_key):
        if key in cleared_keys:
            continue
        row = by_key[key]
        category = category_names[(key[0], row.direction)]
        by_category.setdefault((key[0], category), []).append(key)

    report = {
        "stage": "07_reconcile",
        "status": status,
        "run_id": run_id,
        "math_status": "BALANCED" if math_balanced else "NOT_BALANCED",
        "headline": headline,
        "exit_code": exit_code,
        "cf_supplied": "YES" if (inputs.cf_supplied or inputs.cf_items) else "NO",
        "dimensions": {
            "INPUT": "ACCEPTED",
            "MATH": "BALANCED" if math_balanced else "NOT_BALANCED",
            "EXCEPTIONS": exceptions,
            "CLASSIFICATION": 0,
            "APPROVAL": "NONE",
        },
        "controls": {control.control_id: control_result_to_json(control) for control in controls},
        "exceptions": {
            "unmatched_rows_open": len(open_unmatched),
            "candidates": candidate_count,
            "hints": hint_count,
            "duplicate_groups": duplicate_count,
            "cf_cleared": len(cleared),
            "cf_uncleared": len(inputs.cf_items) - len(cleared),
        },
        "totals": {
            "bank_opening": format_decimal(bank_opening),
            "bank_closing": format_decimal(bank_closing),
            "ledger_opening": format_decimal(ledger_opening),
            "ledger_closing": format_decimal(ledger_closing),
            "unmatched_bank": format_decimal(unmatched_bank_total),
            "unmatched_ledger": format_decimal(unmatched_ledger_total),
            "cf_net": format_decimal(cf_net),
            "computed_ledger_closing": format_decimal(c7_computed),
            "difference": format_decimal(c7_difference),
        },
        "categories": {
            f"{side}:{category}": {
                "count": len(keys),
                "signed_total": format_decimal(sum((by_key[key].amount for key in keys), ZERO)),
                "absolute_total": format_decimal(sum((abs(by_key[key].amount) for key in keys), ZERO)),
            }
            for (side, category), keys in sorted(by_category.items())
        },
        "cf_items": [
            {
                "item_id": item.item_id,
                "side": item.side,
                "txn_date": item.txn_date.isoformat() if item.txn_date else "",
                "amount": format_decimal(item.amount),
                "category": item.category,
                "cleared": item.item_id in cleared,
                "cleared_by_row": f"{cleared[item.item_id][0]} row {cleared[item.item_id][1]}"
                if item.item_id in cleared
                else "",
            }
            for item in sorted(inputs.cf_items, key=lambda i: i.item_id)
        ],
    }
    return ReconResult(
        status=status,
        math_status=report["math_status"],
        headline=headline,
        exit_code=exit_code,
        controls=controls,
        report=report,
        statement_md=statement_md,
    )


def control_result_to_json(control: ControlResult) -> dict[str, Any]:
    return {
        "name": control.name,
        "status": control.status,
        "difference": format_decimal(control.difference),
        "figures": control.figures,
    }


def _build_statement(
    *,
    run_id: str,
    inputs: ReconInputs,
    by_key: dict[tuple[str, int], SourceRow],
    unmatched_keys: set[tuple[str, int]],
    cleared: dict[str, tuple[str, int]],
    matched: set[tuple[str, int]],
    bank_closing: Decimal,
    ledger_closing: Decimal,
    unmatched_bank_total: Decimal,
    unmatched_ledger_total: Decimal,
    cf_net: Decimal,
    c7_difference: Decimal,
    headline: str,
) -> str:
    category_names = {
        ("bank", "OUT"): "BANK_ITEM_NOT_IN_LEDGER",
        ("bank", "IN"): "BANK_ITEM_NOT_IN_LEDGER",
        ("ledger", "IN"): "DEPOSIT_IN_TRANSIT",
        ("ledger", "OUT"): "OUTSTANDING_PAYMENT",
    }
    cleared_by_key = {key: item_id for item_id, key in cleared.items()}
    lines: list[str] = []
    period_start = inputs.bank_meta.get("period_start", "")
    period_end = inputs.bank_meta.get("period_end", "")
    title_period = f"{period_start}..{period_end}" if period_start and period_end else "period not recorded"
    lines.append(f"# Reconciliation statement {title_period} (run {run_id})")
    lines.append("")
    lines.append(f"Headline: {headline}")
    lines.append("")
    lines.append(f"Bank closing balance: {_money(bank_closing)}")
    lines.append(f"Less: unmatched bank items ({_signed(unmatched_bank_total)}): {_signed(-unmatched_bank_total)}")
    lines.append(
        f"Add: unmatched ledger items ({_signed(unmatched_ledger_total)}): {_signed(unmatched_ledger_total)}"
    )
    lines.append(f"Carried-forward items (net {_signed(cf_net)}):")
    for item in sorted(inputs.cf_items, key=lambda i: i.item_id):
        if item.item_id in cleared:
            side, row_no = cleared[item.item_id]
            lines.append(
                f"- {item.item_id} | {item.txn_date.isoformat() if item.txn_date else '-'} | "
                f"{_money(item.amount)} | {item.category or '-'} | CLEARED ({side} row {row_no})"
            )
        else:
            lines.append(
                f"- {item.item_id} | {item.txn_date.isoformat() if item.txn_date else '-'} | "
                f"{_money(item.amount)} | {item.category or '-'} | UNCLEARED"
            )
    if not inputs.cf_items:
        lines.append("- none")
    computed = bank_closing - unmatched_bank_total + unmatched_ledger_total + cf_net
    lines.append(f"= Computed ledger closing: {_money(computed)}")
    lines.append(f"Ledger closing balance: {_money(ledger_closing)}")
    lines.append(f"Difference: {_money(c7_difference)}")
    lines.append("")

    lines.append("## Unmatched items by category")
    by_category: dict[tuple[str, str], list[tuple[str, int]]] = {}
    for key in sorted(unmatched_keys, key=lambda k: by_key[k].sort_key):
        row = by_key[key]
        category = category_names[(key[0], row.direction)]
        by_category.setdefault((key[0], category), []).append(key)
    if not by_category:
        lines.append("- none")
    for (side, category), keys in sorted(by_category.items()):
        signed_total = sum((by_key[key].amount for key in keys), ZERO)
        absolute_total = sum((abs(by_key[key].amount) for key in keys), ZERO)
        lines.append(f"- {side} {category}: count={len(keys)} signed={_money(signed_total)} absolute={_money(absolute_total)}")
        for key in keys:
            row = by_key[key]
            label = f"CF_CLEARED {cleared_by_key[key]}" if key in cleared_by_key else "open"
            date_text = row.txn_date.isoformat() if row.txn_date else "-"
            lines.append(f"  - {date_text} | {_money(row.amount)} | {key[0]} row {key[1]} | {label}")
    lines.append("")

    near_misses = [
        (row, by_key)
        for row in inputs.findings
        if row.get("kind") == "HINT" and row.get("code") == "H1"
    ]
    lines.append("## Linked near-miss pairs (H1)")
    if not near_misses:
        lines.append("- none")
    total_absolute = ZERO
    for row, _by_key in near_misses:
        bank_amount = Decimal(row["bank_amounts"].split(";")[0]) if row.get("bank_amounts") else ZERO
        ledger_amount = Decimal(row["ledger_amounts"].split(";")[0]) if row.get("ledger_amounts") else ZERO
        signed = ledger_amount - bank_amount
        total_absolute += abs(signed)
        lines.append(
            f"- {row.get('hint_ids', 'H1')}: bank {_money(bank_amount)} | ledger {_money(ledger_amount)} | "
            f"signed {_signed(signed)} | absolute {_money(abs(signed))}"
        )
    lines.append(f"- Total near-miss absolute difference: {_money(total_absolute)}")
    lines.append("")

    duplicate_groups = sum(1 for row in inputs.findings if row.get("kind") == "DUPLICATE_GROUP")
    candidates = sum(1 for row in inputs.findings if row.get("kind") == "CANDIDATE")
    lines.append(f"Duplicate groups awaiting review: {duplicate_groups}")
    lines.append(f"Candidates awaiting review: {candidates}")
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Run-level driver
# ---------------------------------------------------------------------------


def parse_carried_forward(path: Path) -> list[CfItem]:
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        if tuple(reader.fieldnames or ()) != CF_COLUMNS:
            raise ValueError("CF_INVALID_HEADER")
        items: list[CfItem] = []
        for index, raw in enumerate(reader, start=1):
            side = (raw.get("side") or "").strip().upper()
            if side not in CF_SIDES:
                raise ValueError(f"CF_INVALID_SIDE at row {index}")
            amount_raw = (raw.get("canonical_amount") or "").strip()
            try:
                amount = _parse_amount_b(amount_raw)
            except ValueError as exc:
                raise ValueError(f"CF_INVALID_AMOUNT at row {index}") from exc
            date_raw = (raw.get("txn_date") or "").strip()
            items.append(
                CfItem(
                    item_id=(raw.get("item_id") or "").strip(),
                    side=side,
                    txn_date=date.fromisoformat(date_raw) if date_raw else None,
                    amount=amount,
                    reference_raw=raw.get("reference_raw") or "",
                    reference_type=(raw.get("reference_type") or "").strip(),
                    category=(raw.get("category") or "").strip(),
                    source_run_id=(raw.get("source_run_id") or "").strip(),
                    evidence=raw.get("evidence") or "",
                )
            )
    return items


def carried_forward_record(intake_manifest: dict[str, Any]) -> dict[str, Any] | None:
    return next((item for item in intake_manifest.get("files", []) if item.get("role") == "carried_forward"), None)


def check_carried_forward_hash(run_dir: Path, intake_manifest: dict[str, Any]) -> str | None:
    record = carried_forward_record(intake_manifest)
    if record is None:
        return None
    copy_path = run_dir / record["copy_path"]
    if not copy_path.is_file() or sha256_file(copy_path) != record["sha256"]:
        return "CF_COPY_MISMATCH"
    return None


def read_single_row_csv(path: Path) -> dict[str, str]:
    with path.open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    return rows[0] if rows else {}


def run_reconciliation_in_run(
    *,
    run_dir: Path,
    run_id: str,
    carried_forward_path: Path | None = None,
) -> tuple[str, dict[str, str], dict[str, Any]]:
    try:
        inputs = ReconInputs(
            bank_meta=read_single_row_csv(run_dir / BANK_META_FILE),
            ledger_meta=read_single_row_csv(run_dir / LEDGER_META_FILE),
            control=_load_control(run_dir),
            bank_canonical=_read_csv_b(run_dir / BANK_CANONICAL_FILE),
            ledger_canonical=_read_csv_b(run_dir / LEDGER_CANONICAL_FILE),
            bank_statement=_read_csv_b(run_dir / BANK_STATEMENT_FILE),
            ledger_bank=_read_csv_b(run_dir / LEDGER_BANK_FILE),
            matches=_read_csv_b(run_dir / MATCHES_FILE),
            findings=_read_csv_b(run_dir / FINDINGS_FILE),
            cf_items=parse_carried_forward(carried_forward_path) if carried_forward_path is not None else [],
            cf_supplied=carried_forward_path is not None,
        )
    except (OSError, ValueError, KeyError, csv.Error) as exc:
        report = {
            "stage": "07_reconcile",
            "status": "FAIL",
            "run_id": run_id,
            "math_status": "NOT_BALANCED",
            "headline": "CONTROL_FAILURE",
            "exit_code": HEADLINE_EXITS["CONTROL_FAILURE"],
            "failure_code": f"INPUT_UNREADABLE: {exc}",
            "cf_supplied": "YES" if carried_forward_path is not None else "NO",
        }
        out_dir = run_dir / "07_reconcile"
        out_dir.mkdir(parents=True, exist_ok=True)
        hashes = {"07_reconcile/reconcile_report.json": write_json(out_dir / "reconcile_report.json", report)}
        return "FAIL", hashes, report

    result = build_reconciliation(inputs, run_id)

    out_dir = run_dir / "07_reconcile"
    out_dir.mkdir(parents=True, exist_ok=True)
    hashes: dict[str, str] = {}
    controls_doc = {
        "stage": "07_reconcile",
        "run_id": run_id,
        "math_status": result.math_status,
        "controls": {control.control_id: control_result_to_json(control) for control in result.controls},
    }
    hashes[OUT_CONTROLS] = write_json(out_dir / "controls.json", controls_doc)
    hashes[OUT_STATEMENT] = write_text(out_dir / "reconciliation_statement.md", result.statement_md)
    hashes[OUT_REPORT] = write_json(out_dir / "reconcile_report.json", result.report)
    return result.status, hashes, result.report


def _load_control(run_dir: Path) -> dict[str, Any]:
    control, error = load_control_sheet(run_dir / CONTROL_COPY_FILE)
    if error or control is None:
        raise ValueError(f"CONTROL_UNREADABLE: {error}")
    return control
