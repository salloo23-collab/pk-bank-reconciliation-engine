"""Stage 05: matching (spec §3, PD-01a, PD-02, PD-03, PD-08 as amended by OD-42/45).

Works on the stage 03/04 canonical files (bank_canonical.csv, ledger_canonical.csv).
All money is decimal.Decimal; all output ordering is fully deterministic
(processing order §3.5: txn_date, canonical amount, source, row_no).
"""

from __future__ import annotations

import csv
import itertools
import json
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from .util import canonical_json_bytes, format_decimal, sha256_bytes, write_csv, write_json

BANK_CANONICAL_FILE = "03_convert/bank_canonical.csv"
LEDGER_CANONICAL_FILE = "03_convert/ledger_canonical.csv"
BANK_META_FILE = "02_extract/bank_meta.csv"

OUT_MATCHES = "05_match/matches.csv"
OUT_CANDIDATES = "05_match/candidates.csv"
OUT_HINTS = "05_match/hints.csv"
OUT_DUPLICATES = "05_match/duplicates.csv"
OUT_REPORT = "05_match/match_report.json"

MATCH_KINDS = ("AUTO_MATCH", "HUMAN_CONFIRMED", "HUMAN_CONFIRMED_SPLIT")
CANDIDATE_KINDS = ("C1", "C3", "C4", "C5", "C6")
HINT_KINDS = ("H1", "H2", "H3")
DUPLICATE_KINDS = ("D1", "D2")

DECISIONS_COLUMNS = ("run_id", "candidate_id", "decision", "evidence_note", "decided_by", "decided_on")
DECISION_ACCEPT = "ACCEPT"
DECISION_REJECT = "REJECT"

# Extended decisions format (stage 09): candidates, findings, hints and
# duplicate groups in one file. Stage 05 applies only the CANDIDATE rows
# (unchanged Task F pair re-checks); stage 09 validates and applies the rest.
from .review import DECISION_COLUMNS as EXTENDED_DECISIONS_COLUMNS  # noqa: E402
from .review import DECISIONS_BY_ITEM  # noqa: E402

# Approved reference types per source (OD-28 M2). A row whose reference_raw is
# non-blank with a type outside its source's list is an integrity breach.
DEFAULT_APPROVED_REFERENCE_TYPES = frozenset(
    {"CHEQUE", "DEPOSIT_REF", "RRN", "STAN", "RAAST_ID", "POS_REF", "REQ_NO", "BANK_REF"}
)

MATCHES_COLUMNS = [
    "match_kind",
    "candidate_id",
    "txn_date",
    "bank_row_no",
    "ledger_row_no",
    "bank_amount",
    "ledger_amount",
    "direction",
    "currency",
    "evidence_note",
    "decided_by",
    "decided_on",
    "source_run_id",
]

CANDIDATES_COLUMNS = [
    "candidate_id",
    "candidate_kind",
    "labels",
    "bank_row_no",
    "ledger_row_no",
    "whole_side",
    "whole_row_no",
    "part_row_nos",
    "txn_date_bank",
    "txn_date_ledger",
    "gap_days",
    "amount_bank",
    "amount_ledger",
    "direction_bank",
    "direction_ledger",
    "currency_bank",
    "currency_ledger",
    "reference_bank",
    "reference_type_bank",
    "reference_origin_bank",
    "reference_ledger",
    "reference_type_ledger",
    "reference_origin_ledger",
]

HINTS_COLUMNS = [
    "hint_id",
    "hint_kind",
    "bank_row_no",
    "ledger_row_no",
    "txn_date_bank",
    "txn_date_ledger",
    "gap_days",
    "amount_bank",
    "amount_ledger",
    "direction_bank",
    "direction_ledger",
    "signed_difference",
    "absolute_difference",
    "reference_raw",
    "reference_type",
]

DUPLICATES_COLUMNS = [
    "duplicate_id",
    "duplicate_kind",
    "side",
    "row_no",
    "txn_date",
    "amount",
    "direction",
    "reference_raw",
    "reference_type",
    "reference_origin",
]

SIDE_ORDER = {"bank": 0, "ledger": 1}
ZERO = Decimal("0.00")


@dataclass
class Row:
    side: str
    row_no: int
    txn_date: date
    amount: Decimal
    currency: str
    reference_raw: str
    reference_type: str
    reference_origin: str
    reference_relation: str
    description_raw: str
    row_hash: str

    @property
    def direction(self) -> str:
        return "IN" if self.amount > ZERO else "OUT"

    @property
    def sort_key(self) -> tuple[str, Decimal, int, int]:
        return (self.txn_date.isoformat(), self.amount, SIDE_ORDER[self.side], self.row_no)


def _row_hash(side: str, fields: dict[str, str]) -> str:
    return sha256_bytes(canonical_json_bytes({"side": side, "fields": fields}))


def _parse_rows(side: str, raw_rows: list[dict[str, str]], currency: str) -> list[Row]:
    rows: list[Row] = []
    for index, raw in enumerate(raw_rows, start=1):
        row_no = int(raw.get("row_no") or index)
        rows.append(
            Row(
                side=side,
                row_no=row_no,
                txn_date=date.fromisoformat(raw["txn_date"]),
                amount=Decimal(raw["canonical_amount"]),
                currency=currency,
                reference_raw=raw.get("reference_raw", ""),
                reference_type=raw.get("reference_type", ""),
                reference_origin=raw.get("reference_origin", ""),
                reference_relation=raw.get("reference_relation", ""),
                description_raw=raw.get("description_raw", ""),
                row_hash=_row_hash(side, raw),
            )
        )
    return rows


@dataclass
class Candidate:
    kind: str
    content: dict[str, Any]
    bank_rows: list[int]
    ledger_rows: list[int]
    labels: list[str] = field(default_factory=list)

    @property
    def candidate_id(self) -> str:
        return f"{self.kind}-{sha256_bytes(canonical_json_bytes(self.content))[:16]}"

    @property
    def all_row_keys(self) -> list[tuple[str, int]]:
        return [("bank", n) for n in self.bank_rows] + [("ledger", n) for n in self.ledger_rows]


@dataclass
class Hint:
    kind: str
    bank_row: int
    ledger_row: int

    @property
    def hint_id(self) -> str:
        return f"{self.kind}-{sha256_bytes(canonical_json_bytes({'kind': self.kind, 'bank': self.bank_row, 'ledger': self.ledger_row}))[:16]}"


@dataclass
class MatchResult:
    status: str
    failure_code: str | None
    exit_code: int
    matches_rows: list[dict[str, str]]
    candidates: list[Candidate]
    hints: list[Hint]
    duplicate_groups: list[tuple[str, str, list[Row]]]
    report: dict[str, Any]

    @property
    def output_files(self) -> dict[str, tuple[list[str], list[dict[str, str]]]]:
        return {
            "matches.csv": (MATCHES_COLUMNS, self.matches_rows),
            "candidates.csv": (CANDIDATES_COLUMNS, [self._candidate_row(c) for c in self.candidates]),
            "hints.csv": (HINTS_COLUMNS, [self._hint_row(h) for h in self.hints]),
            "duplicates.csv": (DUPLICATES_COLUMNS, self._duplicate_rows()),
        }

    def _candidate_row(self, c: Candidate) -> dict[str, str]:
        bank_refs = [r for r in self._bank if r.row_no in set(c.bank_rows)]
        ledger_refs = [r for r in self._ledger if r.row_no in set(c.ledger_rows)]
        bank = bank_refs[0] if bank_refs else None
        ledger = ledger_refs[0] if ledger_refs else None
        whole_side = c.content.get("whole_side", "")
        whole_row = c.content.get("whole_row_no", "")
        parts = c.content.get("part_row_nos", [])
        txn_bank = ""
        txn_ledger = ""
        gap = ""
        if bank is not None and ledger is not None:
            txn_bank = bank.txn_date.isoformat()
            txn_ledger = ledger.txn_date.isoformat()
            gap = str(abs((bank.txn_date - ledger.txn_date).days))
        elif whole_side and parts:
            whole = self._by_key[(whole_side, int(whole_row))]
            txn_bank = whole.txn_date.isoformat()
            txn_ledger = whole.txn_date.isoformat()
            gap = "0"
        return {
            "candidate_id": c.candidate_id,
            "candidate_kind": c.kind,
            "labels": ";".join(sorted(c.labels)),
            "bank_row_no": ";".join(str(n) for n in sorted(c.bank_rows)),
            "ledger_row_no": ";".join(str(n) for n in sorted(c.ledger_rows)),
            "whole_side": whole_side,
            "whole_row_no": str(whole_row),
            "part_row_nos": ";".join(str(n) for n in parts),
            "txn_date_bank": txn_bank,
            "txn_date_ledger": txn_ledger,
            "gap_days": gap,
            "amount_bank": format_decimal(bank.amount) if bank is not None else "",
            "amount_ledger": format_decimal(ledger.amount) if ledger is not None else "",
            "direction_bank": bank.direction if bank is not None else "",
            "direction_ledger": ledger.direction if ledger is not None else "",
            "currency_bank": bank.currency if bank is not None else "",
            "currency_ledger": ledger.currency if ledger is not None else "",
            "reference_bank": bank.reference_raw if bank is not None else "",
            "reference_type_bank": bank.reference_type if bank is not None else "",
            "reference_origin_bank": bank.reference_origin if bank is not None else "",
            "reference_ledger": ledger.reference_raw if ledger is not None else "",
            "reference_type_ledger": ledger.reference_type if ledger is not None else "",
            "reference_origin_ledger": ledger.reference_origin if ledger is not None else "",
        }

    def _hint_row(self, h: Hint) -> dict[str, str]:
        bank = self._by_key[("bank", h.bank_row)]
        ledger = self._by_key[("ledger", h.ledger_row)]
        signed = ledger.amount - bank.amount
        return {
            "hint_id": h.hint_id,
            "hint_kind": h.kind,
            "bank_row_no": str(h.bank_row),
            "ledger_row_no": str(h.ledger_row),
            "txn_date_bank": bank.txn_date.isoformat(),
            "txn_date_ledger": ledger.txn_date.isoformat(),
            "gap_days": str(abs((bank.txn_date - ledger.txn_date).days)),
            "amount_bank": format_decimal(bank.amount),
            "amount_ledger": format_decimal(ledger.amount),
            "direction_bank": bank.direction,
            "direction_ledger": ledger.direction,
            "signed_difference": format_decimal(signed),
            "absolute_difference": format_decimal(abs(signed)),
            "reference_raw": bank.reference_raw,
            "reference_type": bank.reference_type,
        }

    def _duplicate_rows(self) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        for dup_id, kind, members in self.duplicate_groups:
            for row in sorted(members, key=lambda r: r.sort_key):
                out.append(
                    {
                        "duplicate_id": dup_id,
                        "duplicate_kind": kind,
                        "side": row.side,
                        "row_no": str(row.row_no),
                        "txn_date": row.txn_date.isoformat(),
                        "amount": format_decimal(row.amount),
                        "direction": row.direction,
                        "reference_raw": row.reference_raw,
                        "reference_type": row.reference_type,
                        "reference_origin": row.reference_origin,
                    }
                )
        return out

    _bank: list[Row] = field(default_factory=list)  # type: ignore[misc]
    _ledger: list[Row] = field(default_factory=list)  # type: ignore[misc]
    _by_key: dict[tuple[str, int], Row] = field(default_factory=dict)  # type: ignore[misc]


def _duplicate_id(kind: str, side: str, row_nos: list[int]) -> str:
    return f"{kind}-{sha256_bytes(canonical_json_bytes({'kind': kind, 'side': side, 'rows': sorted(row_nos)}))[:16]}"


class _UnionFind:
    def __init__(self, items: list[int]) -> None:
        self.parent = {i: i for i in items}

    def find(self, i: int) -> int:
        while self.parent[i] != i:
            self.parent[i] = self.parent[self.parent[i]]
            i = self.parent[i]
        return i

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def run_matching(
    *,
    bank_rows: list[dict[str, str]],
    ledger_rows: list[dict[str, str]],
    run_id: str | None = None,
    bank_currency: str = "PKR",
    ledger_currency: str = "PKR",
    bank_reference_types: set[str] | frozenset[str] | None = None,
    ledger_reference_types: set[str] | frozenset[str] | None = None,
    decisions: list[dict[str, str]] | None = None,
    decisions_format: str = "legacy",
    prior_candidate_index: dict[str, set[str]] | None = None,
    prior_row_hashes: dict[str, dict[str, dict[str, str]]] | None = None,
) -> MatchResult:
    bank_types = bank_reference_types if bank_reference_types is not None else DEFAULT_APPROVED_REFERENCE_TYPES
    ledger_types = ledger_reference_types if ledger_reference_types is not None else DEFAULT_APPROVED_REFERENCE_TYPES

    bank = _parse_rows("bank", bank_rows, bank_currency)
    ledger = _parse_rows("ledger", ledger_rows, ledger_currency)
    by_key = {(r.side, r.row_no): r for r in [*bank, *ledger]}
    all_rows = sorted([*bank, *ledger], key=lambda r: r.sort_key)

    breaches = [
        {"side": r.side, "row_no": r.row_no, "reference_type": r.reference_type}
        for r in all_rows
        if r.reference_raw != ""
        and r.reference_type not in (bank_types if r.side == "bank" else ledger_types)
    ]

    # --- Duplicates first (§3.4 as amended by OD-42/OD-45) ---
    dup_kinds: dict[tuple[str, int], set[str]] = {}
    duplicate_groups: list[tuple[str, str, list[Row]]] = []

    for side, rows in (("bank", bank), ("ledger", ledger)):
        by_amount_date: dict[tuple[date, Decimal], list[Row]] = {}
        for r in rows:
            by_amount_date.setdefault((r.txn_date, r.amount), []).append(r)
        uf = _UnionFind([r.row_no for r in rows])
        for group in by_amount_date.values():
            for a, b in itertools.combinations(group, 2):
                if a.reference_raw == b.reference_raw and a.reference_raw != "":
                    uf.union(a.row_no, b.row_no)
                elif a.reference_raw == "" or b.reference_raw == "":
                    uf.union(a.row_no, b.row_no)
        components: dict[int, list[Row]] = {}
        for r in rows:
            components.setdefault(uf.find(r.row_no), []).append(r)
        for members in components.values():
            if len(members) > 1:
                row_nos = sorted(r.row_no for r in members)
                dup_id = _duplicate_id("D1", side, row_nos)
                for r in members:
                    dup_kinds.setdefault((side, r.row_no), set()).add("D1")
                duplicate_groups.append((dup_id, "D1", sorted(members, key=lambda r: r.sort_key)))

        by_ref: dict[tuple[str, str, Decimal], list[Row]] = {}
        for r in rows:
            if r.reference_raw != "" and r.reference_origin == "STRUCTURED":
                by_ref.setdefault((r.reference_raw, r.reference_type, r.amount), []).append(r)
        for group in by_ref.values():
            distinct_dates = {r.txn_date for r in group}
            same_direction = len({r.direction for r in group}) == 1
            if len(group) > 1 and same_direction and len(distinct_dates) > 1:
                row_nos = sorted(r.row_no for r in group)
                dup_id = _duplicate_id("D2", side, row_nos)
                for r in group:
                    dup_kinds.setdefault((side, r.row_no), set()).add("D2")
                duplicate_groups.append((dup_id, "D2", sorted(group, key=lambda r: r.sort_key)))

    duplicate_groups.sort(key=lambda g: (g[1], g[2][0].side, g[2][0].row_no, g[0]))

    def in_dup(row: Row) -> bool:
        return (row.side, row.row_no) in dup_kinds

    # --- AUTO_MATCH (PD-01a), one-to-one, duplicates excluded ---
    matched: set[tuple[str, int]] = set()
    matches: list[dict[str, Any]] = []

    def pair_content(b: Row, l: Row) -> dict[str, Any]:
        return {
            "bank_row_no": b.row_no,
            "ledger_row_no": l.row_no,
            "txn_date": b.txn_date.isoformat(),
            "amount": format_decimal(b.amount),
        }

    auto_keys: dict[tuple[str, str, date, Decimal], dict[str, list[Row]]] = {}
    for r in all_rows:
        if r.reference_raw == "" or r.reference_origin != "STRUCTURED":
            continue
        key = (r.reference_raw, r.reference_type, r.txn_date, r.amount)
        auto_keys.setdefault(key, {"bank": [], "ledger": []})[r.side].append(r)

    c4_pairs: list[tuple[Row, Row]] = []
    for key in sorted(auto_keys, key=lambda k: (k[2].isoformat(), k[3], k[0], k[1])):
        groups = auto_keys[key]
        banks = sorted(groups["bank"], key=lambda r: r.sort_key)
        ledgers = sorted(groups["ledger"], key=lambda r: r.sort_key)
        if len(banks) == 1 and len(ledgers) == 1 and not in_dup(banks[0]) and not in_dup(ledgers[0]):
            b, l = banks[0], ledgers[0]
            if b.currency == l.currency:
                matched.add(("bank", b.row_no))
                matched.add(("ledger", l.row_no))
                matches.append(
                    {
                        "kind": "AUTO_MATCH",
                        "candidate_id": "",
                        "bank_row_no": b.row_no,
                        "ledger_row_no": l.row_no,
                        "txn_date": b.txn_date.isoformat(),
                        "bank_amount": b.amount,
                        "ledger_amount": l.amount,
                        "direction": b.direction,
                        "currency": b.currency,
                        "evidence_note": "",
                        "decided_by": "",
                        "decided_on": "",
                        "source_run_id": "",
                        "row_keys": [("bank", b.row_no), ("ledger", l.row_no)],
                    }
                )
                continue
        for b in banks:
            for l in ledgers:
                if b.currency == l.currency:
                    c4_pairs.append((b, l))

    candidates: list[Candidate] = []

    def unmatched(row: Row) -> bool:
        return (row.side, row.row_no) not in matched

    for b, l in c4_pairs:
        if not unmatched(b) or not unmatched(l):
            continue
        candidates.append(
            Candidate(
                kind="C4",
                content={"kind": "C4", **pair_content(b, l)},
                bank_rows=[b.row_no],
                ledger_rows=[l.row_no],
            )
        )

    # --- Candidates (§3.2) among rows not auto-matched ---
    bank_unmatched = sorted([r for r in bank if unmatched(r)], key=lambda r: r.sort_key)
    ledger_unmatched = sorted([r for r in ledger if unmatched(r)], key=lambda r: r.sort_key)

    for b in bank_unmatched:
        for l in ledger_unmatched:
            if b.currency != l.currency or b.direction != l.direction:
                continue
            gap = abs((b.txn_date - l.txn_date).days)
            same_ref = (
                b.reference_raw != ""
                and b.reference_raw == l.reference_raw
                and b.reference_type == l.reference_type
            )
            if same_ref and ((1 <= gap <= 3) or (gap == 0 and not (b.reference_origin == "STRUCTURED" and l.reference_origin == "STRUCTURED"))):
                candidates.append(
                    Candidate(
                        kind="C1",
                        content={"kind": "C1", **pair_content(b, l), "gap_days": gap},
                        bank_rows=[b.row_no],
                        ledger_rows=[l.row_no],
                    )
                )
                continue
            if b.reference_raw == "" or l.reference_raw == "":
                if b.amount == l.amount and gap <= 3:
                    candidates.append(
                        Candidate(
                            kind="C3",
                            content={"kind": "C3", **pair_content(b, l), "gap_days": gap},
                            bank_rows=[b.row_no],
                            ledger_rows=[l.row_no],
                        )
                    )
                continue
            if not same_ref and b.amount == l.amount and gap <= 3:
                candidates.append(
                    Candidate(
                        kind="C5",
                        content={
                            "kind": "C5",
                            **pair_content(b, l),
                            "gap_days": gap,
                            "reference_differ": b.reference_raw != l.reference_raw,
                            "type_differ": b.reference_type != l.reference_type,
                        },
                        bank_rows=[b.row_no],
                        ledger_rows=[l.row_no],
                    )
                )

    # C6 SPLIT_ENTRY: one unmatched row equals, to the paisa, the sum of 2 or 3
    # unmatched rows on the other side, same date and direction.
    for side, wholes, parts_pool in (
        ("bank", bank_unmatched, ledger_unmatched),
        ("ledger", ledger_unmatched, bank_unmatched),
    ):
        pool_by_key: dict[tuple[date, str], list[Row]] = {}
        for p in parts_pool:
            pool_by_key.setdefault((p.txn_date, p.direction), []).append(p)
        for whole in wholes:
            pool = sorted(
                [p for p in pool_by_key.get((whole.txn_date, whole.direction), []) if unmatched(p)],
                key=lambda r: r.sort_key,
            )
            combos: list[tuple[Row, ...]] = []
            for size in (2, 3):
                for combo in itertools.combinations(pool, size):
                    if sum((p.amount for p in combo), ZERO) == whole.amount:
                        combos.append(combo)
            combos.sort(key=lambda c: tuple(p.row_no for p in c))
            for combo in combos:
                content = {
                    "kind": "C6",
                    "whole_side": side,
                    "whole_row_no": whole.row_no,
                    "part_row_nos": [p.row_no for p in combo],
                    "txn_date": whole.txn_date.isoformat(),
                    "whole_amount": format_decimal(whole.amount),
                    "sum_amount": format_decimal(sum((p.amount for p in combo), ZERO)),
                }
                bank_rows_c = [whole.row_no] if side == "bank" else [p.row_no for p in combo]
                ledger_rows_c = [whole.row_no] if side == "ledger" else [p.row_no for p in combo]
                candidates.append(Candidate(kind="C6", content=content, bank_rows=bank_rows_c, ledger_rows=ledger_rows_c))

    candidates.sort(key=lambda c: (c.kind, c.candidate_id))

    # --- Labels (§3.2): AMBIGUOUS, REF_SUPPORTED. Never LIKELY_VARIANT (PD-02 deferred). ---
    participation: dict[tuple[str, int], int] = {}
    for c in candidates:
        for key in c.all_row_keys:
            participation[key] = participation.get(key, 0) + 1

    ref_supported_ids: set[str] = set()
    for c in candidates:
        if len(c.bank_rows) == 1 and len(c.ledger_rows) == 1:
            b = by_key[("bank", c.bank_rows[0])]
            l = by_key[("ledger", c.ledger_rows[0])]
            if (
                b.reference_raw != ""
                and b.reference_raw == l.reference_raw
                and b.reference_type == l.reference_type
                and b.reference_origin == "EXTRACTED"
                and l.reference_origin == "EXTRACTED"
                and b.reference_relation == "OWN_UNCONFIRMED"
                and l.reference_relation == "OWN_UNCONFIRMED"
            ):
                ref_supported_ids.add(c.candidate_id)

    for c in candidates:
        labels: set[str] = set()
        if any(participation[key] > 1 for key in c.all_row_keys):
            labels.add("AMBIGUOUS")
        if c.candidate_id in ref_supported_ids:
            labels.add("REF_SUPPORTED")
        c.labels = sorted(labels)

    # --- Hints (§3.3): links for investigation, never pairs, never acceptable. ---
    hints: list[Hint] = []
    for b in bank_unmatched:
        for l in ledger_unmatched:
            if b.reference_raw == "" or b.reference_raw != l.reference_raw or b.reference_type != l.reference_type:
                continue
            gap = abs((b.txn_date - l.txn_date).days)
            if b.direction != l.direction:
                if b.amount == -l.amount and gap <= 3:
                    hints.append(Hint("H3", b.row_no, l.row_no))
            elif b.amount != l.amount:
                if gap <= 3:
                    hints.append(Hint("H1", b.row_no, l.row_no))
            else:
                if gap > 3:
                    hints.append(Hint("H2", b.row_no, l.row_no))
    hints.sort(key=lambda h: (h.kind, h.bank_row, h.ledger_row))

    # --- Owner decisions (§3.6; Task J extended format) ---
    decisions_status = "NONE"
    decisions_reason: str | None = None
    accepted = 0
    rejected = 0
    candidate_by_id = {c.candidate_id: c for c in candidates}

    if decisions is not None:
        decisions_status = "APPLIED"
        prior_candidate_index = prior_candidate_index or {}
        prior_row_hashes = prior_row_hashes or {}
        seen_candidate_ids: set[str] = set()
        planned: list[Candidate] = []
        planned_rows: set[tuple[str, int]] = set()
        failure: str | None = None

        def candidate_id_of(row: dict[str, str]) -> str:
            return ((row.get("candidate_id") or row.get("item_id") or "")).strip()

        for index, row in enumerate(decisions, start=1):
            if decisions_format == "extended":
                if any(col not in row for col in EXTENDED_DECISIONS_COLUMNS):
                    failure = f"DECISIONS_INVALID: missing column at row {index}"
                    break
                item_type = (row.get("item_type") or "").strip()
                decision = (row.get("decision") or "").strip()
                run_ref = (row.get("run_id") or "").strip()
                item_id = (row.get("item_id") or "").strip()
                if item_type not in DECISIONS_BY_ITEM:
                    failure = f"DECISIONS_INVALID: unknown item_type at row {index}"
                    break
                if decision not in DECISIONS_BY_ITEM[item_type] or not run_ref or not item_id:
                    failure = f"DECISIONS_INVALID: malformed decision at row {index}"
                    break
                if item_type != "CANDIDATE":
                    # Findings, hints and duplicate groups are validated and
                    # applied by stage 09; stage 05 only checks the format.
                    continue
                candidate_id = item_id
            else:
                if any(col not in row for col in DECISIONS_COLUMNS):
                    failure = f"DECISIONS_INVALID: missing column at row {index}"
                    break
                decision = (row.get("decision") or "").strip()
                run_ref = (row.get("run_id") or "").strip()
                candidate_id = (row.get("candidate_id") or "").strip()
                if decision not in (DECISION_ACCEPT, DECISION_REJECT) or not run_ref or not candidate_id:
                    failure = f"DECISIONS_INVALID: malformed decision at row {index}"
                    break
            if candidate_id not in prior_candidate_index.get(run_ref, set()):
                failure = f"DECISIONS_INVALID: candidate_id not generated in run {run_ref}"
                break
            current = candidate_by_id.get(candidate_id)
            if current is None:
                failure = "DECISIONS_INVALID: candidate not present in this run"
                break
            if candidate_id in seen_candidate_ids:
                failure = "DECISIONS_INVALID: duplicate decision for candidate"
                break
            seen_candidate_ids.add(candidate_id)
            if decision == DECISION_REJECT:
                rejected += 1
                continue
            # ACCEPT: re-verify the exact item pair by pair (spec 3.6).
            rows_now = [by_key[key] for key in current.all_row_keys]
            prior_hashes_for_run = prior_row_hashes.get(run_ref, {})
            for side, row_no in current.all_row_keys:
                recorded = prior_hashes_for_run.get(side, {}).get(str(row_no))
                if recorded is None or recorded != by_key[(side, row_no)].row_hash:
                    failure = "DECISIONS_INVALID: row missing or hash changed"
                    break
            if failure:
                break
            if current.kind == "C6":
                whole = by_key[(current.content["whole_side"], int(current.content["whole_row_no"]))]
                part_rows = [
                    by_key[("ledger" if current.content["whole_side"] == "bank" else "bank", n)]
                    for n in current.content["part_row_nos"]
                ]
                if whole.direction != part_rows[0].direction or any(p.direction != whole.direction for p in part_rows):
                    failure = "DECISIONS_INVALID: direction mismatch"
                    break
                if any(p.txn_date != whole.txn_date for p in part_rows):
                    failure = "DECISIONS_INVALID: date mismatch"
                    break
                if sum((p.amount for p in part_rows), ZERO) != whole.amount:
                    failure = "DECISIONS_INVALID: split parts do not sum to the whole"
                    break
                if any(p.currency != whole.currency for p in part_rows):
                    failure = "DECISIONS_INVALID: currency mismatch"
                    break
            else:
                b = by_key[("bank", current.bank_rows[0])]
                l = by_key[("ledger", current.ledger_rows[0])]
                if b.amount != l.amount:
                    failure = "DECISIONS_INVALID: amounts differ"
                    break
                if b.direction != l.direction:
                    failure = "DECISIONS_INVALID: direction mismatch"
                    break
                if b.currency != l.currency:
                    failure = "DECISIONS_INVALID: currency mismatch"
                    break
            overlap = planned_rows & set(current.all_row_keys)
            if overlap or any(key in matched for key in current.all_row_keys):
                failure = "DECISIONS_INVALID: row already matched"
                break
            planned_rows |= set(current.all_row_keys)
            planned.append(current)

        if failure is not None:
            decisions_status = "REJECTED"
            decisions_reason = failure.split(":", 1)[0]
            accepted = 0
            rejected = 0
            planned = []
        else:
            for current in planned:
                accepted += 1
                decision_row = next(r for r in decisions if candidate_id_of(r) == current.candidate_id)
                note = decision_row.get("evidence_note") or decision_row.get("evidence_ref") or ""
                if current.kind == "C6":
                    whole_side = current.content["whole_side"]
                    whole = by_key[(whole_side, int(current.content["whole_row_no"]))]
                    part_side = "ledger" if whole_side == "bank" else "bank"
                    for n in current.content["part_row_nos"]:
                        part = by_key[(part_side, n)]
                        matches.append(
                            {
                                "kind": "HUMAN_CONFIRMED_SPLIT",
                                "candidate_id": current.candidate_id,
                                "bank_row_no": whole.row_no if whole_side == "bank" else n,
                                "ledger_row_no": whole.row_no if whole_side == "ledger" else n,
                                "txn_date": whole.txn_date.isoformat(),
                                "bank_amount": whole.amount if whole_side == "bank" else part.amount,
                                "ledger_amount": whole.amount if whole_side == "ledger" else part.amount,
                                "direction": whole.direction,
                                "currency": whole.currency,
                                "evidence_note": note,
                                "decided_by": decision_row.get("decided_by", ""),
                                "decided_on": decision_row.get("decided_on", ""),
                                "source_run_id": decision_row.get("run_id", ""),
                                "row_keys": [(whole_side, whole.row_no), (part_side, n)],
                            }
                        )
                else:
                    b = by_key[("bank", current.bank_rows[0])]
                    l = by_key[("ledger", current.ledger_rows[0])]
                    matches.append(
                        {
                            "kind": "HUMAN_CONFIRMED",
                            "candidate_id": current.candidate_id,
                            "bank_row_no": b.row_no,
                            "ledger_row_no": l.row_no,
                            "txn_date": b.txn_date.isoformat(),
                            "bank_amount": b.amount,
                            "ledger_amount": l.amount,
                            "direction": b.direction,
                            "currency": b.currency,
                            "evidence_note": note,
                            "decided_by": decision_row.get("decided_by", ""),
                            "decided_on": decision_row.get("decided_on", ""),
                            "source_run_id": decision_row.get("run_id", ""),
                            "row_keys": [("bank", b.row_no), ("ledger", l.row_no)],
                        }
                    )
                for key in current.all_row_keys:
                    matched.add(key)

        # Spent candidates: once ACCEPTed rows are matched, every candidate
        # touching those rows is decided or moot and leaves the review set
        # (accepted C1, its C4 siblings sharing a duplicate group, etc.).
        if decisions is not None and not failure:
            candidates = [c for c in candidates if not any(key in matched for key in c.all_row_keys)]
            candidate_by_id = {c.candidate_id: c for c in candidates}

    matches.sort(key=lambda m: (m["kind"], m["txn_date"], m["bank_amount"], m["bank_row_no"], m["ledger_row_no"]))

    matches_rows = [
        {
            "match_kind": m["kind"],
            "candidate_id": m["candidate_id"],
            "txn_date": m["txn_date"],
            "bank_row_no": str(m["bank_row_no"]),
            "ledger_row_no": str(m["ledger_row_no"]),
            "bank_amount": format_decimal(m["bank_amount"]),
            "ledger_amount": format_decimal(m["ledger_amount"]),
            "direction": m["direction"],
            "currency": m["currency"],
            "evidence_note": m["evidence_note"],
            "decided_by": m["decided_by"],
            "decided_on": m["decided_on"],
            "source_run_id": m["source_run_id"],
        }
        for m in matches
    ]

    # --- Partition (integrity): every row matched or unmatched, exactly once. ---
    matched_bank = {n for side, n in matched if side == "bank"}
    matched_ledger = {n for side, n in matched if side == "ledger"}
    partition_ok = len(matched) == len(matched_bank) + len(matched_ledger)

    match_counts: dict[str, int] = {k: 0 for k in MATCH_KINDS}
    for m in matches:
        match_counts[m["kind"]] += 1
    split_groups = len({m["candidate_id"] for m in matches if m["kind"] == "HUMAN_CONFIRMED_SPLIT"})

    candidate_counts = {k: 0 for k in CANDIDATE_KINDS}
    for c in candidates:
        candidate_counts[c.kind] += 1
    hint_counts = {k: 0 for k in HINT_KINDS}
    for h in hints:
        hint_counts[h.kind] += 1
    duplicate_counts = {k: 0 for k in DUPLICATE_KINDS}
    for _dup_id, kind, _members in duplicate_groups:
        duplicate_counts[kind] += 1

    failure_code: str | None = None
    exit_code = 0
    if breaches:
        failure_code = "REFERENCE_TYPE_NOT_APPROVED"
        exit_code = 1
    elif not partition_ok:
        failure_code = "PARTITION_BREACH"
        exit_code = 1
    elif decisions_reason is not None:
        failure_code = decisions_reason
        exit_code = 2

    status = "FAIL" if failure_code else "PASS"

    row_hashes = {
        "bank": {str(r.row_no): r.row_hash for r in bank},
        "ledger": {str(r.row_no): r.row_hash for r in ledger},
    }
    report = {
        "stage": "05_match",
        "status": status,
        "failure_code": failure_code,
        "run_id": run_id,
        "integrity": {
            "reference_type_breaches": breaches,
            "partition": "PASS" if partition_ok else "FAIL",
        },
        "counts": {
            "bank_rows": len(bank),
            "ledger_rows": len(ledger),
            "matches": match_counts,
            "human_confirmed_split_groups": split_groups,
            "candidates": candidate_counts,
            "hints": hint_counts,
            "duplicates": duplicate_counts,
        },
        "unmatched": {
            "bank": len(bank) - len(matched_bank),
            "ledger": len(ledger) - len(matched_ledger),
        },
        "decisions": {
            "supplied": len(decisions) if decisions is not None else 0,
            "accepted": accepted,
            "rejected": rejected,
            "status": decisions_status,
            "reason": decisions_reason,
            "format": decisions_format if decisions is not None else None,
        },
        "row_hashes": row_hashes,
        "candidate_index": {run_id: sorted(candidate_by_id)} if run_id else {},
    }

    result = MatchResult(
        status=status,
        failure_code=failure_code,
        exit_code=exit_code,
        matches_rows=matches_rows,
        candidates=candidates,
        hints=hints,
        duplicate_groups=duplicate_groups,
        report=report,
    )
    result._bank = bank
    result._ledger = ledger
    result._by_key = by_key
    return result


def read_canonical_csv(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def read_decisions_csv(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def read_decisions_any(path: Path) -> tuple[list[dict[str, str]], str]:
    """Read an owner decisions file and detect its format: "extended" (stage 09
    format covering candidates, findings, hints and duplicate groups) or
    "legacy" (Task F candidate-only format)."""
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        fieldnames = tuple(reader.fieldnames or ())
        rows = list(reader)
    if set(EXTENDED_DECISIONS_COLUMNS).issubset(set(fieldnames)):
        return rows, "extended"
    return rows, "legacy"


def load_prior_run_index(out_root: Path, current_run_id: str) -> tuple[dict[str, set[str]], dict[str, dict[str, dict[str, str]]]]:
    """Scan sibling run folders for prior 05_match candidate ids and row hashes."""
    candidate_index: dict[str, set[str]] = {}
    row_hashes: dict[str, dict[str, dict[str, str]]] = {}
    if not out_root.is_dir():
        return candidate_index, row_hashes
    for child in sorted(out_root.iterdir()):
        if not child.is_dir() or child.name == current_run_id:
            continue
        candidates_path = child / "05_match" / "candidates.csv"
        if candidates_path.is_file():
            try:
                with candidates_path.open("r", encoding="utf-8", newline="") as handle:
                    candidate_index[child.name] = {row["candidate_id"] for row in csv.DictReader(handle)}
            except (OSError, csv.Error, KeyError):
                continue
        report_path = child / "05_match" / "match_report.json"
        if report_path.is_file():
            try:
                report = json.loads(report_path.read_text(encoding="utf-8"))
                hashes = report.get("row_hashes")
                if isinstance(hashes, dict):
                    row_hashes[child.name] = {
                        "bank": dict(hashes.get("bank", {})),
                        "ledger": dict(hashes.get("ledger", {})),
                    }
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                continue
    return candidate_index, row_hashes


def run_matching_in_run(
    *,
    run_dir: Path,
    run_id: str,
    out_root: Path,
    decisions_path: Path | None = None,
    bank_reference_types: set[str] | frozenset[str] | None = None,
    ledger_reference_types: set[str] | frozenset[str] | None = None,
) -> tuple[str, dict[str, str], dict[str, Any]]:
    bank_rows = read_canonical_csv(run_dir / BANK_CANONICAL_FILE)
    ledger_rows = read_canonical_csv(run_dir / LEDGER_CANONICAL_FILE)
    bank_currency = "PKR"
    bank_meta_path = run_dir / BANK_META_FILE
    if bank_meta_path.is_file():
        with bank_meta_path.open("r", encoding="utf-8", newline="") as handle:
            meta_rows = list(csv.DictReader(handle))
        if meta_rows and meta_rows[0].get("currency"):
            bank_currency = meta_rows[0]["currency"]

    decisions: list[dict[str, str]] | None = None
    decisions_format = "legacy"
    if decisions_path is not None:
        decisions, decisions_format = read_decisions_any(decisions_path)

    prior_index, prior_hashes = load_prior_run_index(out_root, current_run_id=run_id)
    result = run_matching(
        bank_rows=bank_rows,
        ledger_rows=ledger_rows,
        run_id=run_id,
        bank_currency=bank_currency,
        ledger_currency="PKR",
        bank_reference_types=bank_reference_types,
        ledger_reference_types=ledger_reference_types,
        decisions=decisions,
        decisions_format=decisions_format,
        prior_candidate_index=prior_index,
        prior_row_hashes=prior_hashes,
    )

    out_dir = run_dir / "05_match"
    out_dir.mkdir(parents=True, exist_ok=True)
    hashes: dict[str, str] = {}
    for name, (columns, rows) in result.output_files.items():
        rel = f"05_match/{name}"
        hashes[rel] = write_csv(out_dir / name, columns, rows)
    hashes[OUT_REPORT] = write_json(out_dir / "match_report.json", result.report)
    return result.status, hashes, result.report
