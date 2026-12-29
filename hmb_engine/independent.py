"""Stage 08: independent validation (spec §7 control 8 extended, §9.2, PD-11, HT-06).

A second implementation written from the specification, not from the engine.
Standard library only: no engine module is imported, called or copied (a test
enforces this by parsing this file's imports with ast).

From the raw-beside-parsed files (02_extract/bank_statement.csv debit/credit,
03_convert/ledger_bank.csv debit/credit), re-parsed with its own Decimal
parser, it recomputes:

1. canonical amounts for every bank (credit - debit) and ledger (debit -
   credit) row;
2. stage 05 results: AUTO_MATCH pairs (PD-01a rules), the C1/C3/C4/C5/C6
   candidate sets, the H1-H3 hint sets and the D1/D2 duplicate groups, all as
   sets of row-number tuples, compared exactly with the engine's sets;
3. stage 06 results: the unmatched-row set, counts per finding kind and
   severity, and the partition;
4. stage 07 results: controls 1, 3, 5, 6, 7 and the statement figures;
5. the control sheet: row counts, total IN, total OUT, opening, closing.

Test mode (synthetic golden runs only): --expected <csv> with
--expected-sha256 <hex>. A signing-hash mismatch voids stage 08 with
EXPECTED_RESULTS_TAMPERED. Otherwise every metric is compared to the engine's
output.

Owner decisions: when the intake manifest lists
01_intake/inputs/decisions.csv, the recompute applies the owner's CANDIDATE
decisions exactly as stage 05 does (spec 3.6): a re-verified ACCEPT turns that
pair into a HUMAN_CONFIRMED match - the candidate and every candidate touching
its rows leave the review set and both rows leave the unmatched set; a REJECT
decides only that candidate, the row itself stays open. FINDING, HINT and
DUPLICATE_GROUP lines are stage 09's and never change stage 08's counts.

Any disagreement -> stage 08 FAIL, headline CONTROL_FAILURE (PD-11), exit 3,
naming the first differing stage (05, 06 or 07, in that order). Agreement ->
stage 08 PASS and the run headline stays what stage 07 set.

No narrations, descriptions or raw references are written here (K13).
"""

from __future__ import annotations

import csv
import hashlib
import itertools
import json
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

# Approved reference types per source (OD-28 M2). A row whose non-blank
# reference_type is outside its source's list is an integrity breach (stage 05
# fails closed before stage 08 can run).
APPROVED_REFERENCE_TYPES = frozenset(
    {"CHEQUE", "DEPOSIT_REF", "RRN", "STAN", "RAAST_ID", "POS_REF", "REQ_NO", "BANK_REF"}
)

CANDIDATE_KINDS = ("C1", "C3", "C4", "C5", "C6")
HINT_KINDS = ("H1", "H2", "H3")
DUPLICATE_KINDS = ("D1", "D2")
FINDING_KINDS = ("UNMATCHED_ROW", "CANDIDATE", "HINT", "DUPLICATE_GROUP", "INFO")
FINDING_SEVERITIES = ("CONTROL", "REJECT", "ERROR", "UNMATCHED", "CANDIDATE", "HINT", "INFO")
SEVERITY_BY_KIND = {
    "UNMATCHED_ROW": "UNMATCHED",
    "CANDIDATE": "CANDIDATE",
    "HINT": "HINT",
    "DUPLICATE_GROUP": "UNMATCHED",
    "INFO": "INFO",
}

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

RUN_MANIFEST_FILE = "run_manifest.json"
INTAKE_MANIFEST_FILE = "01_intake/manifest.json"
BANK_STATEMENT_FILE = "02_extract/bank_statement.csv"
BANK_META_FILE = "02_extract/bank_meta.csv"
LEDGER_BANK_FILE = "03_convert/ledger_bank.csv"
LEDGER_META_FILE = "03_convert/ledger_meta.csv"
CONTROL_COPY_FILE = "01_intake/inputs/control_sheet.csv"
CF_COPY_FILE = "01_intake/inputs/carried_forward.csv"
DECISIONS_COPY_FILE = "01_intake/inputs/decisions.csv"
MATCHES_FILE = "05_match/matches.csv"
CANDIDATES_FILE = "05_match/candidates.csv"
HINTS_FILE = "05_match/hints.csv"
DUPLICATES_FILE = "05_match/duplicates.csv"
MATCH_REPORT_FILE = "05_match/match_report.json"
FINDINGS_FILE = "06_findings/findings.csv"
FINDINGS_REPORT_FILE = "06_findings/findings_report.json"
CONTROLS_FILE = "07_reconcile/controls.json"
RECONCILE_REPORT_FILE = "07_reconcile/reconcile_report.json"
OUT_VALIDATION = "08_independent_validation/validation_report.json"

ZERO = Decimal("0.00")

_AMOUNT_RE = re.compile(r"^-?\d{1,3}(?:,\d{3})*\.\d{2}$|^-?\d+\.\d{2}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

# The stage that owns each recompute group, in disagreement order.
_STAGE_OF_CHECK = {
    "stage05": "05_match",
    "stage06": "06_findings",
    "stage07": "07_reconcile",
    "control_sheet": "07_reconcile",
}
_METRIC_STAGE = {"match.": "05_match", "findings.": "06_findings", "stage7.": "07_reconcile"}


# ---------------------------------------------------------------------------
# Small self-contained helpers (nothing shared with other stages).
# ---------------------------------------------------------------------------


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _parse_amount(raw: str) -> Decimal:
    text = raw.strip()
    if not _AMOUNT_RE.match(text):
        raise ValueError(f"invalid amount: {raw!r}")
    try:
        value = Decimal(text.replace(",", ""))
    except InvalidOperation as exc:
        raise ValueError(f"invalid decimal: {raw!r}") from exc
    if value.as_tuple().exponent != -2:
        raise ValueError(f"amount must have exactly 2 decimals: {raw!r}")
    return value


def _fmt(value: Decimal) -> str:
    text = f"{value:.2f}"
    return "0.00" if text == "-0.00" else text


def _read_csv(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, obj: Any) -> str:
    text = json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    data = text.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def _parse_date(raw: str) -> date:
    return date.fromisoformat(raw.strip())


def _split_ints(raw: str) -> list[int]:
    return [int(part) for part in (raw or "").split(";") if part.strip()]


# ---------------------------------------------------------------------------
# Row model.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SourceRow:
    side: str
    row_no: int
    txn_date: date
    amount: Decimal
    currency: str
    reference_raw: str
    reference_type: str
    reference_origin: str
    fx_flag: str
    link_tag: str

    @property
    def direction(self) -> str:
        return "IN" if self.amount > ZERO else "OUT"


def _parse_bank_rows(raw_rows: list[dict[str, str]], currency: str) -> list[SourceRow]:
    rows: list[SourceRow] = []
    for index, raw in enumerate(raw_rows, start=1):
        row_no = int(raw.get("row_no") or index)
        debit = _parse_amount(raw.get("debit") or "0.00")
        credit = _parse_amount(raw.get("credit") or "0.00")
        rows.append(
            SourceRow(
                side="bank",
                row_no=row_no,
                txn_date=_parse_date(raw.get("txn_date") or ""),
                amount=credit - debit,
                currency=currency,
                reference_raw=raw.get("reference_raw") or "",
                reference_type=raw.get("reference_type") or "",
                reference_origin=raw.get("reference_origin") or "",
                fx_flag=raw.get("fx_flag") or "",
                link_tag="",
            )
        )
    return rows


def _parse_ledger_rows(raw_rows: list[dict[str, str]]) -> list[SourceRow]:
    rows: list[SourceRow] = []
    for index, raw in enumerate(raw_rows, start=1):
        row_no = int(raw.get("row_no") or index)
        debit = _parse_amount(raw.get("debit") or "0.00")
        credit = _parse_amount(raw.get("credit") or "0.00")
        rows.append(
            SourceRow(
                side="ledger",
                row_no=row_no,
                txn_date=_parse_date(raw.get("txn_date") or ""),
                amount=debit - credit,
                currency="PKR",
                reference_raw=raw.get("reference_raw") or "",
                reference_type=raw.get("reference_type") or "",
                reference_origin=raw.get("reference_origin") or "",
                fx_flag="",
                link_tag=raw.get("link_tag") or "",
            )
        )
    return rows


# ---------------------------------------------------------------------------
# Stage 05 recomputation (spec §3, PD-01a, PD-02, PD-03, PD-08 as amended).
# ---------------------------------------------------------------------------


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


@dataclass
class Recomputed05:
    auto_match: set[tuple[int, int]]
    candidates: dict[str, set[tuple[tuple[int, ...], tuple[int, ...]]]]
    hints: dict[str, set[tuple[int, int]]]
    duplicates: dict[tuple[str, str], set[tuple[int, ...]]]
    # candidate_id -> (kind, bank_rows, ledger_rows); the id is derived from the
    # candidate content the same way stage 05 derives it, so owner decisions
    # naming ids can be applied to the recomputed sets.
    candidate_index: dict[str, tuple[str, tuple[int, ...], tuple[int, ...]]]


def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _candidate_id(kind: str, content: dict[str, Any]) -> str:
    return f"{kind}-" + hashlib.sha256(_canonical_json_bytes(content)).hexdigest()[:16]


def _pair_candidate_content(kind: str, b: SourceRow, l: SourceRow, gap: int) -> dict[str, Any]:
    content: dict[str, Any] = {
        "kind": kind,
        "bank_row_no": b.row_no,
        "ledger_row_no": l.row_no,
        "txn_date": b.txn_date.isoformat(),
        "amount": _fmt(b.amount),
    }
    if kind in ("C1", "C3", "C5"):
        content["gap_days"] = gap
    if kind == "C5":
        content["reference_differ"] = b.reference_raw != l.reference_raw
        content["type_differ"] = b.reference_type != l.reference_type
    return content


def _register_candidate(
    index: dict[str, tuple[str, tuple[int, ...], tuple[int, ...]]],
    kind: str,
    content: dict[str, Any],
    bank_rows: tuple[int, ...],
    ledger_rows: tuple[int, ...],
) -> None:
    index[_candidate_id(kind, content)] = (kind, bank_rows, ledger_rows)


def recompute_stage05(bank: list[SourceRow], ledger: list[SourceRow]) -> Recomputed05:
    """AUTO_MATCH (PD-01/OD-02/OD-04/OD-14/OD-15), candidates (PD-02 C1/C4/C5,
    PD-03 C3, M4 C6), hints (§3.3) and duplicate groups (PD-08 as amended by
    OD-42/45) from the raw rows alone."""
    by_key = {(r.side, r.row_no): r for r in [*bank, *ledger]}

    # --- Duplicates first (PD-08 as amended by OD-42/OD-45) ---
    dup_kinds: dict[tuple[str, int], set[str]] = {}
    duplicates: dict[tuple[str, str], set[tuple[int, ...]]] = {}
    for side, rows in (("bank", bank), ("ledger", ledger)):
        by_amount_date: dict[tuple[date, Decimal], list[SourceRow]] = {}
        for r in rows:
            by_amount_date.setdefault((r.txn_date, r.amount), []).append(r)
        uf = _UnionFind([r.row_no for r in rows])
        for group in by_amount_date.values():
            for a in group:
                for b in group:
                    if a.row_no >= b.row_no:
                        continue
                    if a.reference_raw != "" and a.reference_raw == b.reference_raw:
                        uf.union(a.row_no, b.row_no)
                    elif a.reference_raw == "" or b.reference_raw == "":
                        uf.union(a.row_no, b.row_no)
        components: dict[int, list[SourceRow]] = {}
        for r in rows:
            components.setdefault(uf.find(r.row_no), []).append(r)
        for members in components.values():
            if len(members) > 1:
                key = ("D1", side)
                duplicates.setdefault(key, set()).add(tuple(sorted(r.row_no for r in members)))
                for r in members:
                    dup_kinds.setdefault((side, r.row_no), set()).add("D1")

        by_ref: dict[tuple[str, str, Decimal], list[SourceRow]] = {}
        for r in rows:
            if r.reference_raw != "" and r.reference_origin == "STRUCTURED":
                by_ref.setdefault((r.reference_raw, r.reference_type, r.amount), []).append(r)
        for group in by_ref.values():
            distinct_dates = {r.txn_date for r in group}
            same_direction = len({r.direction for r in group}) == 1
            if len(group) > 1 and same_direction and len(distinct_dates) > 1:
                key = ("D2", side)
                duplicates.setdefault(key, set()).add(tuple(sorted(r.row_no for r in group)))
                for r in group:
                    dup_kinds.setdefault((side, r.row_no), set()).add("D2")

    def in_dup(row: SourceRow) -> bool:
        return (row.side, row.row_no) in dup_kinds

    # --- AUTO_MATCH (PD-01a), one-to-one, duplicates excluded ---
    matched: set[tuple[str, int]] = set()
    auto_match: set[tuple[int, int]] = set()
    auto_keys: dict[tuple[str, str, date, Decimal], dict[str, list[SourceRow]]] = {}
    for r in [*bank, *ledger]:
        if r.reference_raw == "" or r.reference_origin != "STRUCTURED":
            continue
        if r.reference_type not in APPROVED_REFERENCE_TYPES:
            continue
        key = (r.reference_raw, r.reference_type, r.txn_date, r.amount)
        auto_keys.setdefault(key, {"bank": [], "ledger": []})[r.side].append(r)

    c4_pairs: list[tuple[SourceRow, SourceRow]] = []
    for groups in auto_keys.values():
        banks = groups["bank"]
        ledgers = groups["ledger"]
        if len(banks) == 1 and len(ledgers) == 1 and not in_dup(banks[0]) and not in_dup(ledgers[0]):
            b, l = banks[0], ledgers[0]
            if b.currency == l.currency:
                matched.add(("bank", b.row_no))
                matched.add(("ledger", l.row_no))
                auto_match.add((b.row_no, l.row_no))
                continue
        for b in banks:
            for l in ledgers:
                if b.currency == l.currency:
                    c4_pairs.append((b, l))

    def unmatched(row: SourceRow) -> bool:
        return (row.side, row.row_no) not in matched

    candidates: dict[str, set[tuple[tuple[int, ...], tuple[int, ...]]]] = {k: set() for k in CANDIDATE_KINDS}
    candidate_index: dict[str, tuple[str, tuple[int, ...], tuple[int, ...]]] = {}
    for b, l in c4_pairs:
        if not unmatched(b) or not unmatched(l):
            continue
        candidates["C4"].add(((b.row_no,), (l.row_no,)))
        _register_candidate(
            candidate_index,
            "C4",
            _pair_candidate_content("C4", b, l, 0),
            (b.row_no,),
            (l.row_no,),
        )

    bank_unmatched = [r for r in bank if unmatched(r)]
    ledger_unmatched = [r for r in ledger if unmatched(r)]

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
                candidates["C1"].add(((b.row_no,), (l.row_no,)))
                _register_candidate(
                    candidate_index,
                    "C1",
                    _pair_candidate_content("C1", b, l, gap),
                    (b.row_no,),
                    (l.row_no,),
                )
                continue
            if b.reference_raw == "" or l.reference_raw == "":
                if b.amount == l.amount and gap <= 3:
                    candidates["C3"].add(((b.row_no,), (l.row_no,)))
                    _register_candidate(
                        candidate_index,
                        "C3",
                        _pair_candidate_content("C3", b, l, gap),
                        (b.row_no,),
                        (l.row_no,),
                    )
                continue
            if not same_ref and b.amount == l.amount and gap <= 3:
                candidates["C5"].add(((b.row_no,), (l.row_no,)))
                _register_candidate(
                    candidate_index,
                    "C5",
                    _pair_candidate_content("C5", b, l, gap),
                    (b.row_no,),
                    (l.row_no,),
                )

    # C6 SPLIT_ENTRY: one unmatched row equals, to the paisa, the sum of 2 or 3
    # unmatched rows on the other side, same date and direction (M4).
    for side, wholes, parts_pool in (
        ("bank", bank_unmatched, ledger_unmatched),
        ("ledger", ledger_unmatched, bank_unmatched),
    ):
        pool_by_key: dict[tuple[date, str], list[SourceRow]] = {}
        for p in parts_pool:
            pool_by_key.setdefault((p.txn_date, p.direction), []).append(p)
        for whole in wholes:
            # Same processing order as the engine (txn_date, amount, source,
            # row_no) so derived candidate ids agree.
            pool = sorted(
                [p for p in pool_by_key.get((whole.txn_date, whole.direction), []) if unmatched(p)],
                key=lambda r: (r.txn_date.isoformat(), r.amount, 0 if r.side == "bank" else 1, r.row_no),
            )
            for size in (2, 3):
                for combo in itertools.combinations(pool, size):
                    if sum((p.amount for p in combo), ZERO) == whole.amount:
                        bank_rows = (whole.row_no,) if side == "bank" else tuple(p.row_no for p in combo)
                        ledger_rows = (whole.row_no,) if side == "ledger" else tuple(p.row_no for p in combo)
                        candidates["C6"].add((tuple(sorted(bank_rows)), tuple(sorted(ledger_rows))))
                        content = {
                            "kind": "C6",
                            "whole_side": side,
                            "whole_row_no": whole.row_no,
                            "part_row_nos": [p.row_no for p in combo],
                            "txn_date": whole.txn_date.isoformat(),
                            "whole_amount": _fmt(whole.amount),
                            "sum_amount": _fmt(sum((p.amount for p in combo), ZERO)),
                        }
                        _register_candidate(
                            candidate_index,
                            "C6",
                            content,
                            tuple(sorted(bank_rows)),
                            tuple(sorted(ledger_rows)),
                        )

    # --- Hints (§3.3): links for investigation, never pairs, never acceptable. ---
    hints: dict[str, set[tuple[int, int]]] = {k: set() for k in HINT_KINDS}
    for b in bank_unmatched:
        for l in ledger_unmatched:
            if b.reference_raw == "" or b.reference_raw != l.reference_raw or b.reference_type != l.reference_type:
                continue
            gap = abs((b.txn_date - l.txn_date).days)
            if b.direction != l.direction:
                if b.amount == -l.amount and gap <= 3:
                    hints["H3"].add((b.row_no, l.row_no))
            elif b.amount != l.amount:
                if gap <= 3:
                    hints["H1"].add((b.row_no, l.row_no))
            else:
                if gap > 3:
                    hints["H2"].add((b.row_no, l.row_no))

    return Recomputed05(
        auto_match=auto_match,
        candidates=candidates,
        hints=hints,
        duplicates=duplicates,
        candidate_index=candidate_index,
    )


# ---------------------------------------------------------------------------
# Engine-output readers (the comparison targets).
# ---------------------------------------------------------------------------


def _engine_stage05_sets(
    matches_rows: list[dict[str, str]],
    candidates_rows: list[dict[str, str]],
    hints_rows: list[dict[str, str]],
    duplicates_rows: list[dict[str, str]],
) -> Recomputed05:
    auto_match = {
        (int(row["bank_row_no"]), int(row["ledger_row_no"]))
        for row in matches_rows
        if row.get("match_kind") == "AUTO_MATCH"
    }
    candidates: dict[str, set[tuple[tuple[int, ...], tuple[int, ...]]]] = {k: set() for k in CANDIDATE_KINDS}
    for row in candidates_rows:
        kind = row.get("candidate_kind", "")
        if kind in candidates:
            candidates[kind].add(
                (tuple(_split_ints(row.get("bank_row_no", ""))), tuple(_split_ints(row.get("ledger_row_no", ""))))
            )
    hints: dict[str, set[tuple[int, int]]] = {k: set() for k in HINT_KINDS}
    for row in hints_rows:
        kind = row.get("hint_kind", "")
        if kind in hints:
            hints[kind].add((int(row["bank_row_no"]), int(row["ledger_row_no"])))
    duplicates: dict[tuple[str, str], set[tuple[int, ...]]] = {}
    groups: dict[tuple[str, str, str], list[int]] = {}
    for row in duplicates_rows:
        key = (row.get("duplicate_kind", ""), row.get("side", ""), row.get("duplicate_id", ""))
        groups.setdefault(key, []).append(int(row.get("row_no", "0")))
    for kind, side, _dup_id in groups:
        duplicates.setdefault((kind, side), set()).add(tuple(sorted(groups[(kind, side, _dup_id)])))
    return Recomputed05(
        auto_match=auto_match,
        candidates=candidates,
        hints=hints,
        duplicates=duplicates,
        candidate_index={},
    )


def _engine_unmatched_subjects(findings_rows: list[dict[str, str]]) -> set[tuple[str, int]]:
    subjects: set[tuple[str, int]] = set()
    for row in findings_rows:
        if row.get("kind") != "UNMATCHED_ROW":
            continue
        for side in ("bank", "ledger"):
            for n in _split_ints(row.get(f"{side}_row_nos", "")):
                subjects.add((side, n))
    return subjects


def _matched_keys_from_matches(matches_rows: list[dict[str, str]]) -> set[tuple[str, int]]:
    keys: set[tuple[str, int]] = set()
    for row in matches_rows:
        for side in ("bank", "ledger"):
            raw = row.get(f"{side}_row_no", "")
            if raw:
                keys.add((side, int(raw)))
    return keys


# ---------------------------------------------------------------------------
# Carried-forward items (intake copy; the CF list is an input, not recomputed).
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class IndepCfItem:
    item_id: str
    side: str
    amount: Decimal


def parse_cf_copy(path: Path | None) -> list[IndepCfItem]:
    if path is None or not path.is_file():
        return []
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        if tuple(reader.fieldnames or ()) != CF_COLUMNS:
            raise ValueError("CF_INVALID_HEADER")
        items: list[IndepCfItem] = []
        for index, raw in enumerate(reader, start=1):
            side = (raw.get("side") or "").strip().upper()
            if side not in CF_SIDES:
                raise ValueError(f"CF_INVALID_SIDE at row {index}")
            items.append(
                IndepCfItem(
                    item_id=(raw.get("item_id") or "").strip(),
                    side=side,
                    amount=_parse_amount(raw.get("canonical_amount") or ""),
                )
            )
    return items


def _cf_net(cf_items: list[IndepCfItem]) -> Decimal:
    return sum((item.amount for item in cf_items if item.side == "LEDGER"), ZERO) - sum(
        (item.amount for item in cf_items if item.side == "BANK"), ZERO
    )


# ---------------------------------------------------------------------------
# Owner decisions (intake copy; applied to the recompute as stage 05 applies
# them, spec 3.6).
# ---------------------------------------------------------------------------

_DECISION_ACCEPT = "ACCEPT"
_DECISION_REJECT = "REJECT"


def read_owner_decisions(path: Path) -> list[dict[str, str]]:
    """The intake copy of the owner's decisions file (UTF-8 with or without BOM)."""
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def _decision_candidates(rows: list[dict[str, str]]) -> list[tuple[str, str]]:
    """(candidate_id, decision) for CANDIDATE decisions only, in both file
    formats. FINDING, HINT and DUPLICATE_GROUP lines belong to stage 09 and
    never change stage 08's counts."""
    parsed: list[tuple[str, str]] = []
    for row in rows:
        decision = (row.get("decision") or "").strip()
        if "item_type" in row:
            if (row.get("item_type") or "").strip() != "CANDIDATE":
                continue
            candidate_id = (row.get("item_id") or "").strip()
        else:
            candidate_id = (row.get("candidate_id") or "").strip()
        if candidate_id and decision in (_DECISION_ACCEPT, _DECISION_REJECT):
            parsed.append((candidate_id, decision))
    return parsed


def apply_owner_decisions(
    recomputed05: Recomputed05,
    decisions: list[dict[str, str]],
    by_key: dict[tuple[str, int], SourceRow],
) -> set[tuple[str, int]]:
    """Apply owner CANDIDATE decisions to the recomputed stage 05 exactly as the
    engine does: a re-verified ACCEPT turns that pair into a HUMAN_CONFIRMED
    match - the candidate and every candidate touching its rows leave the
    review set and both rows leave the unmatched set. A REJECT decides only
    that candidate; the row itself stays open, so the candidate sets are
    unchanged. Returns the accepted (side, row_no) keys."""
    accepted: set[tuple[str, int]] = set()
    seen: set[str] = set()
    for candidate_id, decision in _decision_candidates(decisions):
        if candidate_id in seen:
            continue
        seen.add(candidate_id)
        entry = recomputed05.candidate_index.get(candidate_id)
        if entry is None:
            continue
        kind, bank_rows, ledger_rows = entry
        keys = [("bank", n) for n in bank_rows] + [("ledger", n) for n in ledger_rows]
        if decision == _DECISION_REJECT:
            continue
        if any(key in accepted or key not in by_key for key in keys):
            continue
        if kind == "C6":
            whole_side = "bank" if len(bank_rows) == 1 else "ledger"
            part_side = "ledger" if whole_side == "bank" else "bank"
            whole_no = bank_rows[0] if whole_side == "bank" else ledger_rows[0]
            part_nos = ledger_rows if whole_side == "bank" else bank_rows
            whole = by_key[(whole_side, whole_no)]
            parts = [by_key[(part_side, n)] for n in part_nos]
            ok = (
                all(p.direction == whole.direction for p in parts)
                and all(p.txn_date == whole.txn_date for p in parts)
                and sum((p.amount for p in parts), ZERO) == whole.amount
                and all(p.currency == whole.currency for p in parts)
            )
        else:
            b = by_key[("bank", bank_rows[0])]
            l = by_key[("ledger", ledger_rows[0])]
            ok = b.amount == l.amount and b.direction == l.direction and b.currency == l.currency
        if ok:
            accepted.update(keys)
    if accepted:
        accepted_bank = {n for side, n in accepted if side == "bank"}
        accepted_ledger = {n for side, n in accepted if side == "ledger"}
        for kind in CANDIDATE_KINDS:
            recomputed05.candidates[kind] = {
                pair
                for pair in recomputed05.candidates[kind]
                if not (set(pair[0]) & accepted_bank or set(pair[1]) & accepted_ledger)
            }
    return accepted


# ---------------------------------------------------------------------------
# Control sheet (owner-signed intake copy).
# ---------------------------------------------------------------------------

_CONTROL_REQUIRED_FIELDS = (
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


def parse_control_sheet(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        headers = reader.fieldnames or []
        if not {"field", "value", "source"}.issubset(set(headers)):
            raise ValueError("CONTROL_INVALID_HEADER")
        raw: dict[str, str] = {}
        for row in reader:
            key = (row.get("field") or "").strip()
            if not key:
                continue
            if key in raw:
                raise ValueError("CONTROL_DUPLICATE_FIELD")
            raw[key] = (row.get("value") or "").strip()
    missing = [field for field in _CONTROL_REQUIRED_FIELDS if field not in raw]
    if missing:
        raise ValueError("CONTROL_MISSING_FIELD")
    if not raw["signed_by"] or not raw["signed_on"]:
        raise ValueError("CONTROL_UNSIGNED")
    control: dict[str, Any] = {
        "opening_balance": _parse_amount(raw["opening_balance"]),
        "closing_balance": _parse_amount(raw["closing_balance"]),
        "row_count": int(raw["row_count"]),
        "debit_row_count": int(raw["debit_row_count"]),
        "credit_row_count": int(raw["credit_row_count"]),
        "total_debits": _parse_amount(raw["total_debits"]),
        "total_credits": _parse_amount(raw["total_credits"]),
    }
    return control


# ---------------------------------------------------------------------------
# The validation run.
# ---------------------------------------------------------------------------


def _sorted_nested(value: Any) -> Any:
    if isinstance(value, (set, frozenset)):
        return sorted((_sorted_nested(v) for v in value), key=lambda x: json.dumps(x, sort_keys=True))
    if isinstance(value, dict):
        return {k: _sorted_nested(v) for k, v in sorted(value.items())}
    if isinstance(value, (list, tuple)):
        return [_sorted_nested(v) for v in value]
    if isinstance(value, Decimal):
        return _fmt(value)
    return value


class ValidationRun:
    def __init__(self, run_dir: Path, run_id: str) -> None:
        self.run_dir = run_dir
        self.run_id = run_id
        self.checks: dict[str, dict[str, Any]] = {}
        self.input_hashes: dict[str, str] = {}
        self.first_differing_stage: str | None = None
        self.reason: str | None = None

    def add_check(self, check_id: str, ok: bool, engine: Any, independent: Any) -> None:
        owner = next((stage for prefix, stage in _STAGE_OF_CHECK.items() if check_id == prefix or check_id.startswith(prefix + ".")), None)
        self.checks[check_id] = {
            "status": "PASS" if ok else "FAIL",
            "engine": _sorted_nested(engine),
            "independent": _sorted_nested(independent),
            "first_differing_stage": (None if ok else owner),
        }
        if not ok and self.first_differing_stage is None and owner is not None:
            self.first_differing_stage = owner

    def verify_input_hashes(self, rel_paths: list[str]) -> str | None:
        """Re-hash every input against the run manifest; name the file that fails."""
        manifest = _read_json(self.run_dir / RUN_MANIFEST_FILE)
        stages = manifest.get("stages", {})
        intake_manifest_path = self.run_dir / INTAKE_MANIFEST_FILE
        intake_manifest = _read_json(intake_manifest_path) if intake_manifest_path.is_file() else {}
        intake_hashes = {
            item.get("copy_path"): item.get("sha256") for item in intake_manifest.get("files", [])
        }
        for rel in rel_paths:
            path = self.run_dir / rel
            owner = rel.split("/")[0]
            if not path.is_file():
                self.reason = f"INPUT_MISSING: {rel}"
                self.first_differing_stage = self.first_differing_stage or owner
                return rel
            actual = _sha256_file(path)
            self.input_hashes[rel] = actual
            expected = None
            for stage_id, record in stages.items():
                if rel in (record.get("outputs") or {}):
                    expected = record["outputs"][rel]
                    owner = stage_id
                    break
            if expected is None and rel in intake_hashes:
                expected = intake_hashes[rel]
            if expected is None:
                self.reason = f"INPUT_NOT_IN_MANIFEST: {rel}"
                return rel
            if actual != expected:
                self.reason = f"INPUT_HASH_MISMATCH: {rel}"
                self.first_differing_stage = self.first_differing_stage or owner
                return rel
        return None


def _collect_engine_metrics(
    match_report: dict[str, Any],
    findings_report: dict[str, Any],
    reconcile_report: dict[str, Any],
) -> dict[str, str]:
    metrics: dict[str, str] = {}
    counts = match_report.get("counts", {})
    matches = counts.get("matches", {})
    metrics["match.auto_match"] = str(matches.get("AUTO_MATCH", 0))
    metrics["match.human_confirmed"] = str(matches.get("HUMAN_CONFIRMED", 0))
    metrics["match.human_confirmed_split"] = str(matches.get("HUMAN_CONFIRMED_SPLIT", 0))
    for kind in CANDIDATE_KINDS:
        metrics[f"match.candidates.{kind}"] = str(counts.get("candidates", {}).get(kind, 0))
    for kind in HINT_KINDS:
        metrics[f"match.hints.{kind}"] = str(counts.get("hints", {}).get(kind, 0))
    for kind in DUPLICATE_KINDS:
        metrics[f"match.duplicates.{kind}"] = str(counts.get("duplicates", {}).get(kind, 0))
    f_counts = findings_report.get("counts", {})
    metrics["findings.total"] = str(f_counts.get("total", 0))
    for kind in FINDING_KINDS:
        metrics[f"findings.by_kind.{kind}"] = str(f_counts.get("by_kind", {}).get(kind, 0))
    for severity in FINDING_SEVERITIES:
        metrics[f"findings.by_severity.{severity}"] = str(f_counts.get("by_severity", {}).get(severity, 0))
    metrics["stage7.math_status"] = str(reconcile_report.get("math_status", ""))
    metrics["stage7.headline"] = str(reconcile_report.get("headline", ""))
    metrics["stage7.exit_code"] = str(reconcile_report.get("exit_code", ""))
    totals = reconcile_report.get("totals", {})
    for key in ("difference", "unmatched_bank", "unmatched_ledger", "cf_net"):
        metrics[f"stage7.{key}"] = str(totals.get(key, ""))
    return metrics


def _fail_report(run: ValidationRun, test_mode: dict[str, Any]) -> dict[str, Any]:
    return {
        "stage": "08_independent_validation",
        "status": "FAIL",
        "run_id": run.run_id,
        "reason": run.reason or "DISAGREEMENT",
        "first_differing_stage": run.first_differing_stage,
        "input_hashes": run.input_hashes,
        "checks": run.checks,
        "test_mode": test_mode,
    }


def run_independent_validation_in_run(
    *,
    run_dir: Path,
    run_id: str,
    expected_path: Path | None = None,
    expected_sha256: str | None = None,
) -> tuple[str, dict[str, str], dict[str, Any]]:
    """Stage 08 driver. Returns (status, output_hashes, report)."""
    out_dir = run_dir / "08_independent_validation"
    run = ValidationRun(run_dir, run_id)
    test_mode: dict[str, Any] = {"supplied": expected_path is not None, "status": "NOT_RUN", "mismatches": []}

    try:
        # --- gather inputs (each re-hashed against the run manifest) ---
        rel_inputs = [
            BANK_STATEMENT_FILE,
            BANK_META_FILE,
            LEDGER_BANK_FILE,
            LEDGER_META_FILE,
            CONTROL_COPY_FILE,
            MATCHES_FILE,
            CANDIDATES_FILE,
            HINTS_FILE,
            DUPLICATES_FILE,
            MATCH_REPORT_FILE,
            FINDINGS_FILE,
            FINDINGS_REPORT_FILE,
            CONTROLS_FILE,
            RECONCILE_REPORT_FILE,
        ]
        intake_manifest = _read_json(run_dir / INTAKE_MANIFEST_FILE)
        has_cf = any(item.get("role") == "carried_forward" and item.get("copy_path") == CF_COPY_FILE for item in intake_manifest.get("files", []))
        if has_cf:
            rel_inputs.append(CF_COPY_FILE)
        has_decisions = any(
            item.get("role") == "owner_decisions" and item.get("copy_path") == DECISIONS_COPY_FILE
            for item in intake_manifest.get("files", [])
        )
        if has_decisions:
            rel_inputs.append(DECISIONS_COPY_FILE)
        bad_input = run.verify_input_hashes(rel_inputs)
        if bad_input is not None:
            report = _fail_report(run, test_mode)
            hashes = {OUT_VALIDATION: _write_json(out_dir / "validation_report.json", report)}
            return "FAIL", hashes, report

        bank_meta_rows = _read_csv(run_dir / BANK_META_FILE)
        ledger_meta_rows = _read_csv(run_dir / LEDGER_META_FILE)
        bank_meta = bank_meta_rows[0] if bank_meta_rows else {}
        ledger_meta = ledger_meta_rows[0] if ledger_meta_rows else {}
        bank_currency = (bank_meta.get("currency") or "PKR").strip() or "PKR"

        bank = _parse_bank_rows(_read_csv(run_dir / BANK_STATEMENT_FILE), bank_currency)
        ledger = _parse_ledger_rows(_read_csv(run_dir / LEDGER_BANK_FILE))
        control = parse_control_sheet(run_dir / CONTROL_COPY_FILE)
        cf_items = parse_cf_copy(run_dir / CF_COPY_FILE) if has_cf else []

        matches_rows = _read_csv(run_dir / MATCHES_FILE)
        candidates_rows = _read_csv(run_dir / CANDIDATES_FILE)
        hints_rows = _read_csv(run_dir / HINTS_FILE)
        duplicates_rows = _read_csv(run_dir / DUPLICATES_FILE)
        match_report = _read_json(run_dir / MATCH_REPORT_FILE)
        findings_rows = _read_csv(run_dir / FINDINGS_FILE)
        findings_report = _read_json(run_dir / FINDINGS_REPORT_FILE)
        controls_doc = _read_json(run_dir / CONTROLS_FILE)
        reconcile_report = _read_json(run_dir / RECONCILE_REPORT_FILE)
        engine_controls = controls_doc.get("controls", {})
        owner_decisions = read_owner_decisions(run_dir / DECISIONS_COPY_FILE) if has_decisions else []
    except (OSError, ValueError, KeyError, csv.Error, json.JSONDecodeError) as exc:
        run.reason = f"INPUT_UNREADABLE: {exc}"
        report = _fail_report(run, test_mode)
        hashes = {OUT_VALIDATION: _write_json(out_dir / "validation_report.json", report)}
        return "FAIL", hashes, report

    # --- test mode: the signing hash is checked before anything is trusted ---
    if expected_path is not None:
        expected_sha256 = (expected_sha256 or "").strip().lower()
        if not _HEX64_RE.match(expected_sha256 or ""):
            run.reason = "EXPECTED_RESULTS_TAMPERED"
            test_mode["status"] = "FAIL"
            test_mode["mismatches"] = ["EXPECTED_SHA256_INVALID"]
            report = _fail_report(run, test_mode)
            hashes = {OUT_VALIDATION: _write_json(out_dir / "validation_report.json", report)}
            return "FAIL", hashes, report
        if not expected_path.is_file():
            run.reason = "EXPECTED_RESULTS_TAMPERED"
            test_mode["status"] = "FAIL"
            test_mode["mismatches"] = ["EXPECTED_RESULTS_MISSING"]
            report = _fail_report(run, test_mode)
            hashes = {OUT_VALIDATION: _write_json(out_dir / "validation_report.json", report)}
            return "FAIL", hashes, report
        actual_expected_hash = _sha256_file(expected_path)
        test_mode["expected_sha256"] = expected_sha256
        test_mode["actual_sha256"] = actual_expected_hash
        if actual_expected_hash != expected_sha256:
            run.reason = "EXPECTED_RESULTS_TAMPERED"
            test_mode["status"] = "FAIL"
            test_mode["mismatches"] = ["EXPECTED_RESULTS_TAMPERED"]
            report = _fail_report(run, test_mode)
            hashes = {OUT_VALIDATION: _write_json(out_dir / "validation_report.json", report)}
            return "FAIL", hashes, report
        run.input_hashes[str(expected_path)] = actual_expected_hash

    # --- recompute canonical amounts and stage 05/06/07 figures ---
    recomputed = recompute_stage05(bank, ledger)
    by_key = {(r.side, r.row_no): r for r in [*bank, *ledger]}
    candidate_decisions = _decision_candidates(owner_decisions)
    accepted_rows = apply_owner_decisions(recomputed, owner_decisions, by_key) if candidate_decisions else set()
    engine05 = _engine_stage05_sets(matches_rows, candidates_rows, hints_rows, duplicates_rows)

    run.add_check("stage05.auto_match", recomputed.auto_match == engine05.auto_match, engine05.auto_match, recomputed.auto_match)
    for kind in CANDIDATE_KINDS:
        run.add_check(
            f"stage05.candidates.{kind}",
            recomputed.candidates[kind] == engine05.candidates[kind],
            engine05.candidates[kind],
            recomputed.candidates[kind],
        )
    for kind in HINT_KINDS:
        run.add_check(
            f"stage05.hints.{kind}",
            recomputed.hints[kind] == engine05.hints[kind],
            engine05.hints[kind],
            recomputed.hints[kind],
        )
    for kind in DUPLICATE_KINDS:
        for side in ("bank", "ledger"):
            key = (kind, side)
            engine_set = engine05.duplicates.get(key, set())
            my_set = recomputed.duplicates.get(key, set())
            run.add_check(
                f"stage05.duplicates.{kind}.{side}",
                my_set == engine_set,
                {f"{kind}:{side}": engine_set},
                {f"{kind}:{side}": my_set},
            )

    matched_keys = _matched_keys_from_matches(matches_rows)
    recomputed_unmatched = set(by_key) - matched_keys
    engine_unmatched = _engine_unmatched_subjects(findings_rows)
    run.add_check(
        "stage06.unmatched_rows",
        recomputed_unmatched == engine_unmatched,
        engine_unmatched,
        recomputed_unmatched,
    )

    kind_counts = {kind: 0 for kind in FINDING_KINDS}
    kind_counts["UNMATCHED_ROW"] = len(recomputed_unmatched)
    kind_counts["CANDIDATE"] = sum(len(s) for s in recomputed.candidates.values())
    kind_counts["HINT"] = sum(len(s) for s in recomputed.hints.values())
    kind_counts["DUPLICATE_GROUP"] = sum(len(s) for s in recomputed.duplicates.values())
    kind_counts["INFO"] = sum(1 for r in bank if r.fx_flag == "1") + sum(
        1 for r in ledger if r.link_tag == "TRANSFER_COUNTERLEG"
    )
    severity_counts = {severity: 0 for severity in FINDING_SEVERITIES}
    for kind, count in kind_counts.items():
        severity_counts[SEVERITY_BY_KIND[kind]] += count
    engine_kind_counts = findings_report.get("counts", {}).get("by_kind", {})
    engine_severity_counts = findings_report.get("counts", {}).get("by_severity", {})
    run.add_check(
        "stage06.counts.by_kind",
        all(kind_counts[k] == int(engine_kind_counts.get(k, 0)) for k in FINDING_KINDS),
        {k: int(engine_kind_counts.get(k, 0)) for k in FINDING_KINDS},
        kind_counts,
    )
    run.add_check(
        "stage06.counts.by_severity",
        all(severity_counts[s] == int(engine_severity_counts.get(s, 0)) for s in FINDING_SEVERITIES),
        {s: int(engine_severity_counts.get(s, 0)) for s in FINDING_SEVERITIES},
        severity_counts,
    )
    partition_ok = not (matched_keys & recomputed_unmatched) and (matched_keys | recomputed_unmatched) == set(by_key)
    engine_partition = findings_report.get("integrity", {}).get("partition", "")
    run.add_check(
        "stage06.partition",
        partition_ok and engine_partition == "PASS",
        {"matched": len(matched_keys), "unmatched": len(engine_unmatched), "partition": engine_partition},
        {"matched": len(matched_keys), "unmatched": len(recomputed_unmatched), "partition": "PASS" if partition_ok else "FAIL"},
    )

    # --- stage 07 figures (from the raw files and the meta rows) ---
    bank_opening = _parse_amount(bank_meta.get("opening_balance") or "0.00")
    bank_closing = _parse_amount(bank_meta.get("closing_balance") or "0.00")
    ledger_opening = _parse_amount(ledger_meta.get("opening_balance") or "0.00")
    ledger_closing = _parse_amount(ledger_meta.get("closing_balance") or "0.00")
    bank_total_in = sum((r.amount for r in bank if r.amount > ZERO), ZERO)
    bank_total_out = sum((-r.amount for r in bank if r.amount < ZERO), ZERO)
    ledger_movement = sum((r.amount for r in ledger), ZERO)
    cf_net = _cf_net(cf_items)

    unmatched_bank_total = sum((by_key[key].amount for key in recomputed_unmatched if key[0] == "bank"), ZERO)
    unmatched_ledger_total = sum((by_key[key].amount for key in recomputed_unmatched if key[0] == "ledger"), ZERO)

    c1_computed = bank_opening + bank_total_in - bank_total_out
    c1_difference = c1_computed - bank_closing
    c3_computed = ledger_opening + ledger_movement
    c3_difference = c3_computed - ledger_closing
    c6_difference = ledger_opening - bank_opening - cf_net
    c7_computed = bank_closing - unmatched_bank_total + unmatched_ledger_total + cf_net
    c7_difference = c7_computed - ledger_closing

    c1_figures = {
        "opening": _fmt(bank_opening),
        "total_in": _fmt(bank_total_in),
        "total_out": _fmt(bank_total_out),
        "computed_closing": _fmt(c1_computed),
        "stated_closing": _fmt(bank_closing),
    }
    c1_engine = engine_controls.get("C1", {})
    run.add_check(
        "stage07.control_1_bank_foots",
        c1_engine.get("status") == ("PASS" if c1_difference == ZERO else "FAIL") and c1_figures == c1_engine.get("figures", {}),
        {"status": c1_engine.get("status"), **c1_engine.get("figures", {})},
        {"status": "PASS" if c1_difference == ZERO else "FAIL", **c1_figures, "difference": _fmt(c1_difference)},
    )

    c3_figures = {
        "opening": _fmt(ledger_opening),
        "movement": _fmt(ledger_movement),
        "computed_closing": _fmt(c3_computed),
        "stated_closing": _fmt(ledger_closing),
    }
    c3_engine = engine_controls.get("C3", {})
    run.add_check(
        "stage07.control_3_ledger_foots",
        c3_engine.get("status") == ("PASS" if c3_difference == ZERO else "FAIL") and c3_figures == c3_engine.get("figures", {}),
        {"status": c3_engine.get("status"), **c3_engine.get("figures", {})},
        {"status": "PASS" if c3_difference == ZERO else "FAIL", **c3_figures, "difference": _fmt(c3_difference)},
    )

    # Control 5: pair equality one by one, from the raw rows (not the canonical
    # files and not the amounts recorded in matches.csv).
    bank_by_no = {r.row_no: r for r in bank}
    ledger_by_no = {r.row_no: r for r in ledger}
    pair_failures: set[tuple[str, str, str]] = set()
    pairs_checked = 0
    split_groups: dict[str, list[dict[str, str]]] = {}
    for row in matches_rows:
        if row.get("match_kind") == "HUMAN_CONFIRMED_SPLIT":
            split_groups.setdefault(row.get("candidate_id", ""), []).append(row)
            continue
        pairs_checked += 1
        bank_no = int(row["bank_row_no"])
        ledger_no = int(row["ledger_row_no"])
        equal = False
        if bank_no in bank_by_no and ledger_no in ledger_by_no:
            b, l = bank_by_no[bank_no], ledger_by_no[ledger_no]
            equal = b.amount == l.amount and b.direction == l.direction and b.currency == l.currency
        if not equal:
            pair_failures.add((row.get("match_kind", ""), row["bank_row_no"], row["ledger_row_no"]))
    split_failures: set[str] = set()
    for candidate_id, rows in split_groups.items():
        bank_nos = sorted({int(r["bank_row_no"]) for r in rows})
        ledger_nos = sorted({int(r["ledger_row_no"]) for r in rows})
        ok = False
        if len(bank_nos) == 1 and len(ledger_nos) == len(rows) and all(n in ledger_by_no for n in ledger_nos):
            whole = bank_by_no.get(bank_nos[0])
            if whole is not None:
                ok = whole.amount == sum((ledger_by_no[n].amount for n in ledger_nos), ZERO) and all(
                    ledger_by_no[n].direction == whole.direction for n in ledger_nos
                )
        elif len(ledger_nos) == 1 and len(bank_nos) == len(rows) and all(n in bank_by_no for n in bank_nos):
            whole = ledger_by_no.get(ledger_nos[0])
            if whole is not None:
                ok = whole.amount == sum((bank_by_no[n].amount for n in bank_nos), ZERO) and all(
                    bank_by_no[n].direction == whole.direction for n in bank_nos
                )
        if not ok:
            split_failures.add(candidate_id)
    c5_engine = engine_controls.get("C5", {})
    c5_engine_figures = c5_engine.get("figures", {})
    engine_pair_failures = {
        (f.get("match_kind", ""), f.get("bank_row_no", ""), f.get("ledger_row_no", ""))
        for f in c5_engine_figures.get("pair_failures", [])
    }
    engine_split_failures = {f.get("candidate_id", "") for f in c5_engine_figures.get("split_failures", [])}
    c5_status = "PASS" if not pair_failures and not split_failures else "FAIL"
    run.add_check(
        "stage07.control_5_pair_equality",
        c5_engine.get("status") == c5_status
        and int(c5_engine_figures.get("pairs_checked", -1)) == pairs_checked
        and int(c5_engine_figures.get("split_groups_checked", -1)) == len(split_groups)
        and engine_pair_failures == pair_failures
        and engine_split_failures == split_failures,
        {
            "status": c5_engine.get("status"),
            "pairs_checked": c5_engine_figures.get("pairs_checked"),
            "split_groups_checked": c5_engine_figures.get("split_groups_checked"),
            "pair_failures": engine_pair_failures,
            "split_failures": engine_split_failures,
        },
        {
            "status": c5_status,
            "pairs_checked": pairs_checked,
            "split_groups_checked": len(split_groups),
            "pair_failures": pair_failures,
            "split_failures": split_failures,
        },
    )

    c6_figures = {
        "ledger_opening": _fmt(ledger_opening),
        "bank_opening": _fmt(bank_opening),
        "difference_openings": _fmt(ledger_opening - bank_opening),
        "cf_net": _fmt(cf_net),
        "cf_items": len(cf_items),
    }
    c6_engine = engine_controls.get("C6", {})
    run.add_check(
        "stage07.control_6_opening_agreement",
        c6_engine.get("status") == ("PASS" if c6_difference == ZERO else "FAIL") and c6_figures == c6_engine.get("figures", {}),
        {"status": c6_engine.get("status"), **c6_engine.get("figures", {})},
        {"status": "PASS" if c6_difference == ZERO else "FAIL", **c6_figures, "difference": _fmt(c6_difference)},
    )

    c7_figures = {
        "bank_closing": _fmt(bank_closing),
        "unmatched_bank": _fmt(unmatched_bank_total),
        "unmatched_ledger": _fmt(unmatched_ledger_total),
        "cf_net": _fmt(cf_net),
        "computed_ledger_closing": _fmt(c7_computed),
        "stated_ledger_closing": _fmt(ledger_closing),
    }
    c7_engine = engine_controls.get("C7", {})
    run.add_check(
        "stage07.control_7_statement_identity",
        c7_engine.get("status") == ("PASS" if c7_difference == ZERO else "FAIL") and c7_figures == c7_engine.get("figures", {}),
        {"status": c7_engine.get("status"), **c7_engine.get("figures", {})},
        {"status": "PASS" if c7_difference == ZERO else "FAIL", **c7_figures, "difference": _fmt(c7_difference)},
    )

    sheet_figures = {
        "row_count": (len(bank), control["row_count"]),
        "debit_row_count": (sum(1 for r in bank if r.amount < ZERO), control["debit_row_count"]),
        "credit_row_count": (sum(1 for r in bank if r.amount > ZERO), control["credit_row_count"]),
        "total_in": (_fmt(bank_total_in), _fmt(control["total_credits"])),
        "total_out": (_fmt(bank_total_out), _fmt(control["total_debits"])),
        "opening": (_fmt(bank_opening), _fmt(control["opening_balance"])),
        "closing": (_fmt(bank_closing), _fmt(control["closing_balance"])),
    }
    sheet_differences = {
        name: f"{_fmt(Decimal(str(computed)) - Decimal(str(expected)))}"
        for name, (computed, expected) in sheet_figures.items()
        if Decimal(str(computed)) != Decimal(str(expected))
    }
    c9_engine = engine_controls.get("C9", {})
    engine_c9_computed = c9_engine.get("figures", {}).get("computed", {})
    engine_c9_sheet = c9_engine.get("figures", {}).get("control_sheet", {})
    independent_sheet = {
        "row_count": len(bank),
        "debit_row_count": sheet_figures["debit_row_count"][0],
        "credit_row_count": sheet_figures["credit_row_count"][0],
        "total_in": sheet_figures["total_in"][0],
        "total_out": sheet_figures["total_out"][0],
        "opening_balance": sheet_figures["opening"][0],
        "closing_balance": sheet_figures["closing"][0],
    }
    engine_sheet = {
        "row_count": int(Decimal(engine_c9_computed.get("row_count", "-1"))),
        "debit_row_count": int(Decimal(engine_c9_computed.get("debit_row_count", "-1"))),
        "credit_row_count": int(Decimal(engine_c9_computed.get("credit_row_count", "-1"))),
        "total_in": engine_c9_computed.get("total_in", ""),
        "total_out": engine_c9_computed.get("total_out", ""),
        "opening_balance": engine_c9_computed.get("opening_balance", ""),
        "closing_balance": engine_c9_computed.get("closing_balance", ""),
    }
    sheet_ok = (
        not sheet_differences
        and c9_engine.get("status") == "PASS"
        and engine_sheet == independent_sheet
        and engine_c9_sheet == {
            "row_count": _fmt(Decimal(control["row_count"])),
            "debit_row_count": _fmt(Decimal(control["debit_row_count"])),
            "credit_row_count": _fmt(Decimal(control["credit_row_count"])),
            "total_in": _fmt(control["total_credits"]),
            "total_out": _fmt(control["total_debits"]),
            "opening_balance": _fmt(control["opening_balance"]),
            "closing_balance": _fmt(control["closing_balance"]),
        }
    )
    run.add_check(
        "control_sheet",
        bool(sheet_ok),
        {"status": c9_engine.get("status"), "computed": engine_sheet, "control_sheet": engine_c9_sheet},
        {"differences": sheet_differences, "computed": independent_sheet},
    )

    # --- test mode: compare each signed metric to the engine's output ---
    if expected_path is not None:
        with expected_path.open("r", encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            if not {"test_id", "metric", "expected_value"}.issubset(set(reader.fieldnames or [])):
                run.reason = "EXPECTED_RESULTS_TAMPERED"
                test_mode["status"] = "FAIL"
                test_mode["mismatches"] = ["EXPECTED_RESULTS_INVALID_HEADER"]
                report = _fail_report(run, test_mode)
                hashes = {OUT_VALIDATION: _write_json(out_dir / "validation_report.json", report)}
                return "FAIL", hashes, report
            expected_rows = list(reader)
        engine_metrics = _collect_engine_metrics(match_report, findings_report, reconcile_report)
        mismatches: list[str] = []
        for row in expected_rows:
            metric = (row.get("metric") or "").strip()
            test_id = (row.get("test_id") or "").strip()
            expected_value = (row.get("expected_value") or "").strip()
            actual = engine_metrics.get(metric)
            if actual is None or actual != expected_value:
                mismatches.append(f"{test_id}:{metric}")
                owner = next((stage for prefix, stage in _METRIC_STAGE.items() if metric.startswith(prefix)), None)
                if run.first_differing_stage is None and owner is not None:
                    run.first_differing_stage = owner
        test_mode["status"] = "PASS" if not mismatches else "FAIL"
        test_mode["mismatches"] = mismatches
        run.add_check(
            "expected_results.metrics",
            not mismatches,
            {f"{r.get('test_id')}:{r.get('metric')}": engine_metrics.get((r.get("metric") or "").strip(), "<missing>") for r in expected_rows},
            {f"{r.get('test_id')}:{r.get('metric')}": (r.get("expected_value") or "").strip() for r in expected_rows},
        )
        if mismatches:
            run.reason = "EXPECTED_RESULTS_MISMATCH"

    all_pass = all(check["status"] == "PASS" for check in run.checks.values())
    report = {
        "stage": "08_independent_validation",
        "status": "PASS" if all_pass else "FAIL",
        "run_id": run_id,
        "reason": None if all_pass else (run.reason or "DISAGREEMENT"),
        "first_differing_stage": None if all_pass else run.first_differing_stage,
        "checks_passed": sum(1 for check in run.checks.values() if check["status"] == "PASS"),
        "checks_failed": sum(1 for check in run.checks.values() if check["status"] == "FAIL"),
        "owner_decisions": {
            "supplied": len(owner_decisions),
            "candidate_decisions": len(candidate_decisions),
            "accepted_rows": len(accepted_rows),
        },
        "input_hashes": run.input_hashes,
        "checks": run.checks,
        "test_mode": test_mode,
    }
    hashes = {OUT_VALIDATION: _write_json(out_dir / "validation_report.json", report)}
    return report["status"], hashes, report
