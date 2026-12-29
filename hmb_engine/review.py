"""Stage 09: owner review and classification (PD-15, PD-11, OD-28 M3b, spec §3.6/§8).

The owner is the only decision maker: no code, AI or default ever fills a
decision. Run 1 (no --decisions) writes review_template.csv, one line per open
item, grouped so related items sit together (candidates under their rows), with
every owner column blank; the stage status is AWAITING_OWNER and the headline
stays OPEN_ITEMS (exit 1) while open items remain. Run 2 (--decisions) validates
the owner decisions file and applies it:

- candidates: unchanged Task F semantics (validated and applied at stage 05;
  here only rule-4 existence checks);
- findings: CLASSIFIED is not RESOLVED. A finding is RESOLVED only with owner
  confirmation, a non-blank evidence_ref and the category's own condition
  (timing: evidence; bank/ledger items and errors: a journal_id that exists in
  this run's ledger workbook; bank errors: a bank_correction_ref; UNKNOWN never
  resolves). RESOLVED timing items are written to carried_forward.csv;
- hints: a row carrying an H1 or H3 hint cannot be classified as timing unless
  the same file DISMISSEs that hint with an evidence_ref, else the whole file
  is rejected (DECISIONS_INVALID, exit 2);
- every decision must name an item of the referenced run; unknown item_id, a
  category outside the PD-15 list, a blank decided_by or a decision type that
  does not fit the item type rejects the whole file;
- carried-forward timing items that this month's statement does not clear
  become AGED, are reopened as open findings and force OPEN_ITEMS (G29, G37).

State rows are appended to 06_findings/findings_history.csv (append-only;
prior rows byte-identical). No narrations, descriptions or unmasked digit runs
are written to the tracked outputs (K13). The review template additionally
carries per-row context for the owner — row numbers, GL rows and K13-masked
descriptions from 02_extract/bank_statement.csv and 03_convert/ledger_bank.csv —
because it stays in the git-ignored run folder.
"""

from __future__ import annotations

import csv
import io
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from openpyxl import load_workbook

from .findings import FINDINGS_COLUMNS, read_csv
from .ledger import GL_SHEET
from .reconcile import CF_COLUMNS, CfItem, HEADLINE_EXITS, parse_carried_forward
from .util import format_decimal, mask_narration, sha256_file, write_csv, write_json

OUT_DIR = "09_owner_review"
OUT_TEMPLATE = "09_owner_review/review_template.csv"
OUT_REPORT = "09_owner_review/review_report.json"
OUT_CARRIED = "09_owner_review/carried_forward.csv"
OUT_HISTORY = "06_findings/findings_history.csv"

FINDINGS_FILE = "06_findings/findings.csv"
CANDIDATES_FILE = "05_match/candidates.csv"
HINTS_FILE = "05_match/hints.csv"
DUPLICATES_FILE = "05_match/duplicates.csv"
RECON_REPORT_FILE = "07_reconcile/reconcile_report.json"
INTAKE_MANIFEST_FILE = "01_intake/manifest.json"
BANK_CANONICAL_FILE = "03_convert/bank_canonical.csv"
LEDGER_CANONICAL_FILE = "03_convert/ledger_canonical.csv"
BANK_STATEMENT_FILE = "02_extract/bank_statement.csv"
LEDGER_BANK_FILE = "03_convert/ledger_bank.csv"

DECISION_COLUMNS = (
    "run_id",
    "item_type",
    "item_id",
    "decision",
    "category",
    "evidence_ref",
    "journal_id",
    "bank_correction_ref",
    "decided_by",
    "decided_on",
)
ITEM_TYPES = ("CANDIDATE", "FINDING", "HINT", "DUPLICATE_GROUP")
DECISIONS_BY_ITEM = {
    "CANDIDATE": ("ACCEPT", "REJECT"),
    "FINDING": ("CLASSIFY",),
    "HINT": ("DISMISS",),
    "DUPLICATE_GROUP": ("KEEP_BOTH", "SAME_TXN"),
}
PD15_CATEGORIES = (
    "OUTSTANDING_PAYMENT",
    "DEPOSIT_IN_TRANSIT",
    "BANK_ITEM_NOT_IN_LEDGER",
    "LEDGER_ERROR",
    "BANK_ERROR",
    "UNKNOWN",
)
TIMING_CATEGORIES = ("OUTSTANDING_PAYMENT", "DEPOSIT_IN_TRANSIT")
JOURNAL_CATEGORIES = ("BANK_ITEM_NOT_IN_LEDGER", "LEDGER_ERROR")

TEMPLATE_COLUMNS = [
    "run_id",
    "item_type",
    "item_id",
    "decision",
    "category",
    "evidence_ref",
    "journal_id",
    "bank_correction_ref",
    "decided_by",
    "decided_on",
    "side",
    "txn_date",
    "amount",
    "direction",
    "currency",
    "suggested_category",
    "candidate_ids",
    "candidate_kinds",
    "candidate_labels",
    "hint_ids",
    "duplicate_ids",
    "related_rows",
    "detail",
    "bank_row_no",
    "bank_description",
    "ledger_gl_row",
    "ledger_description",
]

OPEN_ITEM_KINDS = ("UNMATCHED_ROW", "CANDIDATE", "HINT", "DUPLICATE_GROUP")


# ---------------------------------------------------------------------------
# Decisions file parsing (UTF-8 with or without BOM; any other encoding is
# rejected).
# ---------------------------------------------------------------------------


def decode_decisions_bytes(raw: bytes) -> str:
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("DECISIONS_INVALID: not UTF-8") from exc


def parse_decisions_text(text: str) -> list[dict[str, str]]:
    reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
    rows = list(reader)
    return rows


def decision_rows_from_file(path: Path) -> list[dict[str, str]]:
    return parse_decisions_text(decode_decisions_bytes(path.read_bytes()))


# ---------------------------------------------------------------------------
# Referenced-run item index (sibling run folders under --out, plus this run).
# ---------------------------------------------------------------------------


@dataclass
class ReferencedItems:
    candidates: set[str] = field(default_factory=set)
    findings: dict[str, dict[str, str]] = field(default_factory=dict)
    hints: dict[str, dict[str, str]] = field(default_factory=dict)
    duplicate_groups: set[str] = field(default_factory=set)


def _load_items_from_run(run_dir: Path) -> ReferencedItems:
    items = ReferencedItems()
    candidates_path = run_dir / CANDIDATES_FILE
    if candidates_path.is_file():
        try:
            items.candidates = {row["candidate_id"] for row in read_csv(candidates_path)}
        except (OSError, KeyError, csv.Error):
            pass
    findings_path = run_dir / FINDINGS_FILE
    if findings_path.is_file():
        try:
            items.findings = {row["finding_id"]: row for row in read_csv(findings_path)}
        except (OSError, KeyError, csv.Error):
            pass
    hints_path = run_dir / HINTS_FILE
    if hints_path.is_file():
        try:
            items.hints = {row["hint_id"]: row for row in read_csv(hints_path)}
        except (OSError, KeyError, csv.Error):
            pass
    duplicates_path = run_dir / DUPLICATES_FILE
    if duplicates_path.is_file():
        try:
            items.duplicate_groups = {row["duplicate_id"] for row in read_csv(duplicates_path)}
        except (OSError, KeyError, csv.Error):
            pass
    return items


def load_referenced_index(out_root: Path, current_run_dir: Path, current_run_id: str) -> dict[str, ReferencedItems]:
    index: dict[str, ReferencedItems] = {}
    if out_root.is_dir():
        for child in sorted(out_root.iterdir()):
            if child.is_dir() and child.name != current_run_id:
                index[child.name] = _load_items_from_run(child)
    index[current_run_id] = _load_items_from_run(current_run_dir)
    return index


# ---------------------------------------------------------------------------
# Ledger workbook journal IDs (resolution condition for bank/ledger items).
# ---------------------------------------------------------------------------


def journal_ids_in_workbook(path: Path) -> set[str]:
    try:
        workbook = load_workbook(path, read_only=True, data_only=True)
    except Exception:
        return set()
    try:
        if GL_SHEET not in workbook.sheetnames:
            return set()
        sheet = workbook[GL_SHEET]
        rows = sheet.iter_rows(values_only=True)
        header = next(rows, None)
        if not header:
            return set()
        column = None
        for idx, name in enumerate(header):
            if str(name or "").strip() == "Journal ID":
                column = idx
                break
        if column is None:
            return set()
        ids: set[str] = set()
        for row in rows:
            value = row[column] if column < len(row) else None
            if value is not None:
                text = str(value).strip()
                if text:
                    ids.add(text)
        return ids
    except Exception:
        return set()
    finally:
        workbook.close()


# ---------------------------------------------------------------------------
# Core review computation.
# ---------------------------------------------------------------------------


@dataclass
class ReviewInputs:
    run_id: str
    findings_rows: list[dict[str, str]]
    candidates_rows: list[dict[str, str]]
    hints_rows: list[dict[str, str]]
    duplicates_rows: list[dict[str, str]]
    bank_canonical: list[dict[str, str]]
    ledger_canonical: list[dict[str, str]]
    exceptions: dict[str, int]
    cf_items: list[CfItem]
    cf_cleared_ids: set[str]
    decisions: list[dict[str, str]] | None
    journal_ids: set[str]
    referenced: dict[str, ReferencedItems]
    # (side, row_no) keys of unmatched rows that this month's statement cleared
    # against the carried-forward list (stage 07); their findings are not open
    # items for the owner.
    cf_cleared_row_keys: set[tuple[str, int]] = field(default_factory=set)
    # Row-level detail for the run-1 template, keyed by canonical row_no:
    # bank row_no -> raw description (02_extract/bank_statement.csv); ledger
    # row_no -> (gl_sheet_row, raw description) (03_convert/ledger_bank.csv).
    bank_descriptions: dict[int, str] = field(default_factory=dict)
    ledger_details: dict[int, tuple[str, str]] = field(default_factory=dict)


@dataclass
class ReviewResult:
    status: str
    headline: str
    exit_code: int
    failure_code: str | None
    report: dict[str, Any]
    template_rows: list[dict[str, str]]
    cf_rows: list[dict[str, str]]
    history_rows: list[dict[str, str]]


def _row_refs(inputs: ReviewInputs) -> dict[tuple[str, int], tuple[str, str]]:
    refs: dict[tuple[str, int], tuple[str, str]] = {}
    for side, rows in (("bank", inputs.bank_canonical), ("ledger", inputs.ledger_canonical)):
        for raw in rows:
            row_no = int(raw.get("row_no") or 0)
            refs[(side, row_no)] = (raw.get("reference_raw") or "", raw.get("reference_type") or "")
    return refs


def _split_ints(raw: str) -> list[int]:
    return [int(part) for part in (raw or "").split(";") if part.strip()]


def _bank_side_text(inputs: ReviewInputs, row_nos: list[int]) -> tuple[str, str]:
    """(row numbers, descriptions) for bank rows, one slot per row; multiple
    rows are listed ';'-joined and their descriptions joined with ' || '.
    Descriptions are K13-masked like every other template text."""
    labels = [str(n) for n in row_nos]
    descs = [mask_narration(inputs.bank_descriptions.get(n, "")) for n in row_nos]
    return ";".join(labels), " || ".join(d for d in descs if d)


def _ledger_side_text(inputs: ReviewInputs, row_nos: list[int]) -> tuple[str, str]:
    """(gl_sheet_row labels, descriptions) for ledger rows, one slot per row;
    multiple rows are ';'-joined and their descriptions joined with ' || '."""
    labels = [inputs.ledger_details.get(n, ("", ""))[0] for n in row_nos]
    descs = [mask_narration(inputs.ledger_details.get(n, ("", ""))[1]) for n in row_nos]
    return ";".join(labels), " || ".join(d for d in descs if d)


def _fill_row_details(
    line: dict[str, str], inputs: ReviewInputs, bank_nos: list[int], ledger_nos: list[int]
) -> None:
    line["bank_row_no"], line["bank_description"] = _bank_side_text(inputs, bank_nos)
    line["ledger_gl_row"], line["ledger_description"] = _ledger_side_text(inputs, ledger_nos)


def build_template(inputs: ReviewInputs) -> list[dict[str, str]]:
    """Run 1: one line per open item, grouped so related items sit together."""
    candidates_by_id = {row["candidate_id"]: row for row in inputs.candidates_rows}
    hints_by_id = {row["hint_id"]: row for row in inputs.hints_rows}
    template: list[dict[str, str]] = []
    emitted_candidates: set[str] = set()

    def base(item_type: str, item_id: str, finding: dict[str, str]) -> dict[str, str]:
        return {
            "run_id": inputs.run_id,
            "item_type": item_type,
            "item_id": item_id,
            "decision": "",
            "category": "",
            "evidence_ref": "",
            "journal_id": "",
            "bank_correction_ref": "",
            "decided_by": "",
            "decided_on": "",
            "side": finding.get("side", ""),
            "txn_date": finding.get("txn_date", ""),
            "amount": finding.get("amount", ""),
            "direction": finding.get("direction", ""),
            "currency": finding.get("currency", ""),
            "suggested_category": finding.get("suggested_category", ""),
            "candidate_ids": finding.get("candidate_ids", ""),
            "candidate_kinds": "",
            "candidate_labels": "",
            "hint_ids": finding.get("hint_ids", ""),
            "duplicate_ids": finding.get("duplicate_ids", ""),
            "related_rows": "",
            "detail": "",
            "bank_row_no": "",
            "bank_description": "",
            "ledger_gl_row": "",
            "ledger_description": "",
        }

    def candidate_line(candidate_id: str) -> dict[str, str]:
        cand = candidates_by_id.get(candidate_id, {})
        finding = {
            "side": "",
            "txn_date": cand.get("txn_date_bank") or cand.get("txn_date_ledger", ""),
            "amount": cand.get("amount_bank") or cand.get("amount_ledger", ""),
            "direction": cand.get("direction_bank") or cand.get("direction_ledger", ""),
            "currency": cand.get("currency_bank") or cand.get("currency_ledger", ""),
        }
        line = base("CANDIDATE", candidate_id, finding)
        line["candidate_kinds"] = cand.get("candidate_kind", "")
        line["candidate_labels"] = cand.get("labels", "")
        _fill_row_details(
            line,
            inputs,
            _split_ints(cand.get("bank_row_no", "")),
            _split_ints(cand.get("ledger_row_no", "")),
        )
        parts = []
        if cand.get("bank_row_no"):
            parts.append(f"bank rows {cand['bank_row_no']}")
        if cand.get("ledger_row_no"):
            parts.append(f"ledger rows {cand['ledger_row_no']}")
        if cand.get("whole_side"):
            parts.append(f"whole {cand['whole_side']} row {cand.get('whole_row_no', '')}")
        if cand.get("part_row_nos"):
            parts.append(f"parts {cand['part_row_nos']}")
        line["related_rows"] = mask_narration(" | ".join(parts))
        return line

    for finding in inputs.findings_rows:
        kind = finding.get("kind", "")
        if kind not in OPEN_ITEM_KINDS:
            continue
        if kind == "UNMATCHED_ROW":
            line = base("FINDING", finding["finding_id"], finding)
            _fill_row_details(
                line,
                inputs,
                _split_ints(finding.get("bank_row_nos", "")),
                _split_ints(finding.get("ledger_row_nos", "")),
            )
            kinds: list[str] = []
            labels: list[str] = []
            related: list[str] = []
            for candidate_id in [c for c in (finding.get("candidate_ids") or "").split(";") if c]:
                cand = candidates_by_id.get(candidate_id, {})
                kinds.append(cand.get("candidate_kind", ""))
                labels.append(cand.get("labels", ""))
                side_rows = []
                if cand.get("bank_row_no"):
                    side_rows.append(f"bank {cand['bank_row_no']}")
                if cand.get("ledger_row_no"):
                    side_rows.append(f"ledger {cand['ledger_row_no']}")
                if cand.get("whole_side"):
                    side_rows.append(f"whole {cand['whole_side']} {cand.get('whole_row_no', '')}")
                if cand.get("part_row_nos"):
                    side_rows.append(f"parts {cand['part_row_nos']}")
                related.append(f"candidate {candidate_id} ({'|'.join(side_rows)})")
            for hint_id in [h for h in (finding.get("hint_ids") or "").split(";") if h]:
                hint = hints_by_id.get(hint_id, {})
                related.append(
                    f"hint {hint_id} (bank {hint.get('bank_row_no', '')} | ledger {hint.get('ledger_row_no', '')})"
                )
            for dup_id in [d for d in (finding.get("duplicate_ids") or "").split(";") if d]:
                related.append(f"duplicate group {dup_id}")
            line["candidate_kinds"] = ";".join(k for k in kinds if k)
            line["candidate_labels"] = ";".join(l for l in labels if l)
            line["related_rows"] = mask_narration(" ; ".join(related))
            template.append(line)
            for candidate_id in [c for c in (finding.get("candidate_ids") or "").split(";") if c]:
                if candidate_id not in emitted_candidates:
                    emitted_candidates.add(candidate_id)
                    template.append(candidate_line(candidate_id))
        elif kind == "CANDIDATE":
            for candidate_id in [c for c in (finding.get("candidate_ids") or "").split(";") if c]:
                if candidate_id not in emitted_candidates:
                    emitted_candidates.add(candidate_id)
                    template.append(candidate_line(candidate_id))
        elif kind == "HINT":
            for hint_id in [h for h in (finding.get("hint_ids") or "").split(";") if h]:
                hint = hints_by_id.get(hint_id, {})
                line = base("HINT", hint_id, finding)
                _fill_row_details(
                    line,
                    inputs,
                    _split_ints(hint.get("bank_row_no", "")),
                    _split_ints(hint.get("ledger_row_no", "")),
                )
                line["related_rows"] = mask_narration(
                    f"bank row {hint.get('bank_row_no', '')} | ledger row {hint.get('ledger_row_no', '')}"
                )
                line["detail"] = (
                    f"{hint.get('hint_kind', '')} near-miss signed {hint.get('signed_difference', '')} "
                    f"absolute {hint.get('absolute_difference', '')}"
                    if hint.get("hint_kind") == "H1"
                    else f"{hint.get('hint_kind', '')} hint"
                )
                template.append(line)
        elif kind == "DUPLICATE_GROUP":
            for dup_id in [d for d in (finding.get("duplicate_ids") or "").split(";") if d]:
                members = [row for row in inputs.duplicates_rows if row.get("duplicate_id") == dup_id]
                sides = ";".join(f"{m.get('side', '')} {m.get('row_no', '')}" for m in members)
                line = base("DUPLICATE_GROUP", dup_id, finding)
                _fill_row_details(
                    line,
                    inputs,
                    [int(m["row_no"]) for m in members if m.get("side") == "bank" and m.get("row_no")],
                    [int(m["row_no"]) for m in members if m.get("side") == "ledger" and m.get("row_no")],
                )
                line["related_rows"] = mask_narration(sides)
                line["detail"] = f"{finding.get('code', '')} group of {len(members)} rows"
                template.append(line)
    return template


def _cf_row_for_finding(
    inputs: ReviewInputs, finding: dict[str, str], category: str, evidence: str
) -> dict[str, str]:
    side = "BANK" if finding.get("side") == "bank" else "LEDGER"
    refs = _row_refs(inputs)
    reference_raw = ""
    reference_type = ""
    row_side = "bank" if finding.get("side") == "bank" else "ledger"
    row_nos = _split_ints(finding.get(f"{row_side}_row_nos", ""))
    if row_nos:
        reference_raw, reference_type = refs.get((row_side, row_nos[0]), ("", ""))
    return {
        "item_id": finding["finding_id"],
        "side": side,
        "txn_date": finding.get("txn_date", ""),
        "canonical_amount": finding.get("amount", ""),
        "reference_raw": reference_raw,
        "reference_type": reference_type,
        "category": category,
        "source_run_id": inputs.run_id,
        "evidence": mask_narration(evidence),
    }


def _history_row(
    source: dict[str, str],
    *,
    run_id: str,
    status: str,
    category: str,
    info_detail: str,
) -> dict[str, str]:
    row = {col: source.get(col, "") for col in FINDINGS_COLUMNS}
    row["run_id"] = run_id
    row["status"] = status
    row["suggested_category"] = category
    row["category_label"] = "OWNER"
    row["info_detail"] = mask_narration(info_detail)
    return row


def _aged_history_row(item: CfItem, run_id: str) -> dict[str, str]:
    row = {col: "" for col in FINDINGS_COLUMNS}
    row.update(
        {
            "finding_id": f"AGED-{item.item_id}",
            "run_id": run_id,
            "severity": "UNMATCHED",
            "kind": "UNMATCHED_ROW",
            "status": "OPEN",
            "suggested_category": item.category,
            "category_label": "OWNER",
            "side": item.side.lower(),
            "direction": "IN" if item.amount > 0 else "OUT",
            "txn_date": item.txn_date.isoformat() if item.txn_date else "",
            "amount": format_decimal(item.amount),
            "currency": "PKR",
            "info_detail": mask_narration(
                f"AGED: carried-forward timing item did not clear by period end; source_run_id={item.source_run_id}"
            ),
        }
    )
    return row


def _aged_entry(item: CfItem) -> dict[str, Any]:
    """A reopened AGED timing item as a review_report findings entry."""
    return {
        "finding_id": f"AGED-{item.item_id}",
        "kind": "UNMATCHED_ROW",
        "side": item.side.lower(),
        "txn_date": item.txn_date.isoformat() if item.txn_date else "",
        "amount": format_decimal(item.amount),
        "state": "AGED",
        "reason": "carried-forward timing item did not clear by period end; reopened (PD-15)",
        "category": item.category,
    }


def _cleared_state(finding: dict[str, str], inputs: ReviewInputs) -> dict[str, Any] | None:
    """RESOLVED state for an unmatched row this month's statement cleared against
    the carried-forward list: not an open item for the owner (stage 07)."""
    if finding.get("kind") != "UNMATCHED_ROW":
        return None
    side = finding.get("side", "")
    if side not in ("bank", "ledger"):
        return None
    row_nos = _split_ints(finding.get(f"{side}_row_nos", ""))
    if len(row_nos) == 1 and (side, row_nos[0]) in inputs.cf_cleared_row_keys:
        return {
            "state": "RESOLVED",
            "reason": "cleared on this month's statement against the carried-forward list",
            "category": finding.get("suggested_category", ""),
            "evidence_ref": "",
            "journal_id": "",
            "bank_correction_ref": "",
        }
    return None


def _enforce_state_invariant(result: ReviewResult) -> ReviewResult:
    """OPEN + CLASSIFIED + AGED entries in review_report.json must equal the
    EXCEPTIONS + CLASSIFICATION dimensions exactly. A mismatch is a
    CONTROL_FAILURE, not a warning (OD-101)."""
    report = result.report
    entries = report.get("findings") or []
    dimensions = report.get("dimensions") or {}
    if "EXCEPTIONS" not in dimensions:
        return result
    open_classified = sum(1 for entry in entries if entry.get("state") in ("OPEN", "CLASSIFIED", "AGED"))
    expected = int(dimensions["EXCEPTIONS"]) + int(dimensions["CLASSIFICATION"])
    if open_classified == expected:
        return result
    report["state_invariant"] = {
        "open_plus_classified_plus_aged": open_classified,
        "dimensions_total": expected,
    }
    report["status"] = "FAIL"
    report["reason"] = "REVIEW_STATE_MISMATCH"
    report["headline"] = "CONTROL_FAILURE"
    report["exit_code"] = HEADLINE_EXITS["CONTROL_FAILURE"]
    return ReviewResult(
        status="FAIL",
        headline="CONTROL_FAILURE",
        exit_code=HEADLINE_EXITS["CONTROL_FAILURE"],
        failure_code="REVIEW_STATE_MISMATCH",
        report=report,
        template_rows=result.template_rows,
        cf_rows=[],
        history_rows=[],
    )


def validate_decisions(inputs: ReviewInputs) -> str | None:
    """Task J rules 3 and 4. Any failure rejects the whole file."""
    assert inputs.decisions is not None
    referenced = inputs.referenced

    for index, row in enumerate(inputs.decisions, start=1):
        run_ref = (row.get("run_id") or "").strip()
        item_type = (row.get("item_type") or "").strip()
        item_id = (row.get("item_id") or "").strip()
        decision = (row.get("decision") or "").strip()
        category = (row.get("category") or "").strip()
        evidence = (row.get("evidence_ref") or "").strip()
        decided_by = (row.get("decided_by") or "").strip()
        if item_type not in DECISIONS_BY_ITEM or not item_id:
            return "DECISIONS_INVALID"
        if not run_ref or run_ref not in referenced:
            return "DECISIONS_INVALID"
        if decision not in DECISIONS_BY_ITEM[item_type]:
            return "DECISIONS_INVALID"
        if not decided_by:
            return "DECISIONS_INVALID"
        if item_type == "FINDING":
            if category not in PD15_CATEGORIES:
                return "DECISIONS_INVALID"
        elif category:
            return "DECISIONS_INVALID"
        items = referenced[run_ref]
        if item_type == "CANDIDATE" and item_id not in items.candidates:
            return "DECISIONS_INVALID"
        if item_type == "HINT" and item_id not in items.hints:
            return "DECISIONS_INVALID"
        if item_type == "DUPLICATE_GROUP" and item_id not in items.duplicate_groups:
            return "DECISIONS_INVALID"
        if item_type == "FINDING":
            finding = items.findings.get(item_id)
            if finding is None:
                return "DECISIONS_INVALID"
            if category in TIMING_CATEGORIES:
                # Rule 3 (OD-28 M3b, G38): a row carrying an H1 or H3 hint cannot
                # be classified as timing unless the same file dismisses that
                # hint with an evidence_ref.
                hint_kinds: dict[str, str] = {}
                for hint_id in [h for h in (finding.get("hint_ids") or "").split(";") if h]:
                    hint_row = items.hints.get(hint_id)
                    if hint_row is None:
                        hint_row = next((h for h in inputs.hints_rows if h.get("hint_id") == hint_id), None)
                    if hint_row is not None:
                        hint_kinds[hint_id] = hint_row.get("hint_kind", "")
                for hint_id, hint_kind in hint_kinds.items():
                    if hint_kind not in ("H1", "H3"):
                        continue
                    dismissed = any(
                        (d.get("item_type") or "").strip() == "HINT"
                        and (d.get("item_id") or "").strip() == hint_id
                        and (d.get("evidence_ref") or "").strip()
                        for d in inputs.decisions
                    )
                    if not dismissed:
                        return "DECISIONS_INVALID"
    return None


def build_review(inputs: ReviewInputs) -> ReviewResult:
    current_findings = {row["finding_id"]: row for row in inputs.findings_rows}
    current_candidate_ids = {row["candidate_id"] for row in inputs.candidates_rows}
    current_hint_ids = {row["hint_id"] for row in inputs.hints_rows}
    current_dup_ids = {row["duplicate_id"] for row in inputs.duplicates_rows}

    exceptions = {
        "unmatched_rows_open": int(inputs.exceptions.get("unmatched_rows_open", 0)),
        "candidates": int(inputs.exceptions.get("candidates", 0)),
        "hints": int(inputs.exceptions.get("hints", 0)),
        "duplicate_groups": int(inputs.exceptions.get("duplicate_groups", 0)),
    }

    aged_items = [
        item
        for item in inputs.cf_items
        if item.item_id not in inputs.cf_cleared_ids and item.category in TIMING_CATEGORIES
    ]
    classification_count = len(aged_items)

    report: dict[str, Any] = {
        "stage": "09_owner_review",
        "run_id": inputs.run_id,
        "decisions": {"supplied": 0, "status": "NONE", "reason": None},
        "findings": [],
        "cf_items": [
            {
                "item_id": item.item_id,
                "side": item.side,
                "txn_date": item.txn_date.isoformat() if item.txn_date else "",
                "amount": format_decimal(item.amount),
                "category": item.category,
                "state": "AGED" if item in aged_items else "CLEARED",
                "reason": (
                    "timing item did not clear by period end; reopened (PD-15)"
                    if item in aged_items
                    else "cleared on this month's statement"
                ),
            }
            for item in sorted(inputs.cf_items, key=lambda i: i.item_id)
        ],
    }
    cf_rows: list[dict[str, str]] = []
    history_rows: list[dict[str, str]] = []

    def finding_entry(finding: dict[str, str], state: str, reason: str, extra: dict[str, Any]) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "finding_id": finding.get("finding_id", ""),
            "kind": finding.get("kind", ""),
            "side": finding.get("side", ""),
            "txn_date": finding.get("txn_date", ""),
            "amount": finding.get("amount", ""),
            "state": state,
            "reason": reason,
        }
        entry.update(extra)
        return entry

    if inputs.decisions is None:
        # Run 1: template only; nothing is decided. AGED carried-forward items
        # are still reopened and recorded in the append-only history.
        history_rows = [_aged_history_row(item, inputs.run_id) for item in aged_items]
        for finding in inputs.findings_rows:
            if finding.get("kind") not in OPEN_ITEM_KINDS:
                continue
            decided = _cleared_state(finding, inputs)
            if decided is None:
                report["findings"].append(
                    finding_entry(finding, "OPEN", "awaiting owner decision", {"category": finding.get("suggested_category", "")})
                )
            else:
                report["findings"].append(finding_entry(finding, decided["state"], decided["reason"], decided))
        for item in aged_items:
            report["findings"].append(_aged_entry(item))
        open_exceptions = sum(exceptions.values())
        headline = "OPEN_ITEMS" if (open_exceptions > 0 or classification_count > 0) else "READY_FOR_APPROVAL"
        report["mode"] = "TEMPLATE"
        report["decisions"] = {"supplied": 0, "status": "NONE", "reason": None}
        status = "AWAITING_OWNER" if headline == "OPEN_ITEMS" else "PASS"
        report.update(_dimensions(report, exceptions, classification_count, headline))
        return _enforce_state_invariant(
            ReviewResult(
                status=status,
                headline=headline,
                exit_code=HEADLINE_EXITS[headline],
                failure_code=None,
                report=report,
                template_rows=build_template(inputs),
                cf_rows=cf_rows,
                history_rows=history_rows,
            )
        )

    report["mode"] = "DECISIONS"
    failure = validate_decisions(inputs)
    report["decisions"] = {
        "supplied": len(inputs.decisions),
        "status": "REJECTED" if failure else "APPLIED",
        "reason": failure,
    }
    if failure is not None:
        for finding in inputs.findings_rows:
            if finding.get("kind") not in OPEN_ITEM_KINDS:
                continue
            report["findings"].append(
                finding_entry(finding, "OPEN", "decisions file rejected whole; nothing applied", {})
            )
        for item in aged_items:
            report["findings"].append(_aged_entry(item))
        headline = "REJECTED"
        report.update(_dimensions(report, exceptions, classification_count, headline))
        return _enforce_state_invariant(
            ReviewResult(
                status="FAIL",
                headline=headline,
                exit_code=HEADLINE_EXITS[headline],
                failure_code=failure,
                report=report,
                template_rows=[],
                cf_rows=cf_rows,
                history_rows=history_rows,
            )
        )

    # Apply the decisions.
    decided_candidates: dict[str, dict[str, str]] = {}  # candidate_id -> decision row
    decided_hints: dict[str, dict[str, str]] = {}  # hint_id -> decision row
    decided_dups: dict[str, dict[str, str]] = {}  # duplicate_id -> decision row
    decided_findings: dict[str, dict[str, Any]] = {}
    counts = {"accepted": 0, "rejected": 0, "dismissed": 0, "classified": 0, "duplicate_groups": 0}

    for row in inputs.decisions:
        run_ref = (row.get("run_id") or "").strip()
        item_type = (row.get("item_type") or "").strip()
        item_id = (row.get("item_id") or "").strip()
        decision = (row.get("decision") or "").strip()
        category = (row.get("category") or "").strip()
        evidence = (row.get("evidence_ref") or "").strip()
        journal = (row.get("journal_id") or "").strip()
        bank_correction = (row.get("bank_correction_ref") or "").strip()
        decided_by = (row.get("decided_by") or "").strip()
        decided_on = (row.get("decided_on") or "").strip()

        if item_type == "CANDIDATE":
            if decision == "ACCEPT":
                counts["accepted"] += 1
            else:
                counts["rejected"] += 1
            if item_id in current_candidate_ids:
                decided_candidates[item_id] = row
                exceptions["candidates"] -= 1
            continue
        if item_type == "HINT":
            counts["dismissed"] += 1
            if item_id in current_hint_ids:
                decided_hints[item_id] = row
                exceptions["hints"] -= 1
            continue
        if item_type == "DUPLICATE_GROUP":
            counts["duplicate_groups"] += 1
            if item_id in current_dup_ids:
                decided_dups[item_id] = row
                exceptions["duplicate_groups"] -= 1
            continue

        # FINDING / CLASSIFY
        counts["classified"] += 1
        finding = current_findings.get(item_id) or inputs.referenced[run_ref].findings.get(item_id)
        if finding is None:  # unreachable: validated above
            continue
        state = "CLASSIFIED"
        reason = ""
        carried = False
        if category == "UNKNOWN":
            reason = "UNKNOWN never resolves (PD-15)"
        elif category in TIMING_CATEGORIES:
            if evidence:
                state = "RESOLVED"
                reason = "owner confirmation + evidence_ref; timing item carried forward (PD-15)"
                carried = True
            else:
                reason = "no evidence_ref; classified is not resolved (PD-15)"
        elif category in JOURNAL_CATEGORIES:
            if evidence and journal and journal in inputs.journal_ids:
                state = "RESOLVED"
                reason = f"journal_id {journal} exists in this run's ledger workbook"
            elif not journal:
                reason = "no journal_id naming a correcting ledger entry; classified is not resolved (PD-15)"
            else:
                reason = f"journal_id {journal} not found in this run's ledger workbook"
        else:  # BANK_ERROR
            if evidence and bank_correction:
                state = "RESOLVED"
                reason = "bank_correction_ref recorded on a later statement"
            else:
                reason = "no bank_correction_ref; classified is not resolved (PD-15)"
        decided_findings[item_id] = {
            "state": state,
            "category": category,
            "reason": reason,
            "evidence_ref": mask_narration(evidence),
            "journal_id": journal,
            "bank_correction_ref": mask_narration(bank_correction),
            "decided_by": decided_by,
            "decided_on": decided_on,
        }
        if finding.get("finding_id") in current_findings:
            kind = finding.get("kind", "")
            if kind == "UNMATCHED_ROW":
                exceptions["unmatched_rows_open"] -= 1
            elif kind == "CANDIDATE":
                for candidate_id in [c for c in (finding.get("candidate_ids") or "").split(";") if c]:
                    if candidate_id not in decided_candidates and candidate_id in current_candidate_ids:
                        decided_candidates[candidate_id] = row
                        exceptions["candidates"] -= 1
            elif kind == "HINT":
                for hint_id in [h for h in (finding.get("hint_ids") or "").split(";") if h]:
                    if hint_id not in decided_hints and hint_id in current_hint_ids:
                        decided_hints[hint_id] = row
                        exceptions["hints"] -= 1
            elif kind == "DUPLICATE_GROUP":
                for dup_id in [d for d in (finding.get("duplicate_ids") or "").split(";") if d]:
                    if dup_id not in decided_dups and dup_id in current_dup_ids:
                        decided_dups[dup_id] = row
                        exceptions["duplicate_groups"] -= 1
        if carried:
            cf_rows.append(_cf_row_for_finding(inputs, finding, category, evidence))

    # One history row per applied decision (append-only; prior rows stay
    # byte-identical). FINDING decisions were validated against the referenced
    # run; item-level decisions are resolved to the finding that names them.
    id_field_by_kind = {"CANDIDATE": "candidate_ids", "HINT": "hint_ids", "DUPLICATE_GROUP": "duplicate_ids"}

    def _history_source(kind: str, item_id: str, run_ref: str) -> dict[str, str]:
        id_field = id_field_by_kind[kind]
        for row in inputs.findings_rows:
            if row.get("kind") == kind and item_id in [i for i in (row.get(id_field) or "").split(";") if i]:
                return row
        referenced = inputs.referenced.get(run_ref)
        if referenced is not None:
            for row in referenced.findings.values():
                if row.get("kind") == kind and item_id in [i for i in (row.get(id_field) or "").split(";") if i]:
                    return row
        source = {col: "" for col in FINDINGS_COLUMNS}
        source["finding_id"] = item_id
        source["kind"] = kind
        return source

    for row in inputs.decisions:
        run_ref = (row.get("run_id") or "").strip()
        item_type = (row.get("item_type") or "").strip()
        item_id = (row.get("item_id") or "").strip()
        decision = (row.get("decision") or "").strip()
        decided_by = (row.get("decided_by") or "").strip()
        decided_on = (row.get("decided_on") or "").strip()
        info_detail = f"decision={decision};item_type={item_type};decided_by={decided_by};decided_on={decided_on}"
        if item_type == "FINDING":
            finding = current_findings.get(item_id) or inputs.referenced[run_ref].findings.get(item_id)
            decided = decided_findings.get(item_id)
            if finding is None or decided is None:  # unreachable: validated above
                continue
            category = decided.get("category", "")
            history_rows.append(
                _history_row(
                    finding,
                    run_id=inputs.run_id,
                    status=decided["state"],
                    category=category,
                    info_detail=(
                        f"evidence_ref={decided.get('evidence_ref', '')};journal_id={decided.get('journal_id', '')};"
                        f"bank_correction_ref={decided.get('bank_correction_ref', '')};decided_by={decided_by};decided_on={decided_on}"
                    ),
                )
            )
        elif item_type == "CANDIDATE":
            status = "RESOLVED"  # ACCEPT or REJECT: the pairing question is decided
            history_rows.append(
                _history_row(
                    _history_source("CANDIDATE", item_id, run_ref),
                    run_id=inputs.run_id,
                    status=status,
                    category="",
                    info_detail=info_detail,
                )
            )
        elif item_type == "HINT":
            history_rows.append(
                _history_row(
                    _history_source("HINT", item_id, run_ref),
                    run_id=inputs.run_id,
                    status="RESOLVED",
                    category="",
                    info_detail=info_detail,
                )
            )
        elif item_type == "DUPLICATE_GROUP":
            same_txn_resolved = (
                decision == "SAME_TXN" and evidence and journal and journal in inputs.journal_ids
            )
            status = "RESOLVED" if (decision == "KEEP_BOTH" or same_txn_resolved) else "CLASSIFIED"
            history_rows.append(
                _history_row(
                    _history_source("DUPLICATE_GROUP", item_id, run_ref),
                    run_id=inputs.run_id,
                    status=status,
                    category="",
                    info_detail=info_detail,
                )
            )

    for item in aged_items:
        history_rows.append(_aged_history_row(item, inputs.run_id))

    def item_state(finding: dict[str, str]) -> dict[str, Any] | None:
        """State for a finding decided through an item-level decision (candidate
        ACCEPT/REJECT, hint DISMISS, duplicate group KEEP_BOTH/SAME_TXN) rather
        than a CLASSIFY on the finding itself."""
        kind = finding.get("kind", "")
        base: dict[str, Any] = {"category": "", "evidence_ref": "", "journal_id": "", "bank_correction_ref": ""}

        def decided_meta(row: dict[str, str]) -> dict[str, Any]:
            return {**base, "decided_by": (row.get("decided_by") or "").strip(), "decided_on": (row.get("decided_on") or "").strip()}

        if kind == "CANDIDATE":
            for candidate_id in [c for c in (finding.get("candidate_ids") or "").split(";") if c]:
                row = decided_candidates.get(candidate_id)
                if row is not None:
                    if (row.get("decision") or "").strip() == "ACCEPT":
                        return {
                            **decided_meta(row),
                            "state": "RESOLVED",
                            "reason": "owner ACCEPTed the candidate; pairing confirmed (PD-15)",
                        }
                    return {
                        **decided_meta(row),
                        "state": "RESOLVED",
                        "reason": "owner REJECTed the candidate; the row stays open for classification (PD-15)",
                    }
        elif kind == "HINT":
            for hint_id in [h for h in (finding.get("hint_ids") or "").split(";") if h]:
                row = decided_hints.get(hint_id)
                if row is not None:
                    return {**decided_meta(row), "state": "RESOLVED", "reason": "owner dismissed the hint (PD-15)"}
        elif kind == "DUPLICATE_GROUP":
            for dup_id in [d for d in (finding.get("duplicate_ids") or "").split(";") if d]:
                row = decided_dups.get(dup_id)
                if row is not None:
                    if (row.get("decision") or "").strip() == "KEEP_BOTH":
                        return {
                            **decided_meta(row),
                            "state": "RESOLVED",
                            "reason": "owner confirmed separate transactions (KEEP_BOTH, PD-15)",
                        }
                    journal_id = (row.get("journal_id") or "").strip()
                    evidence_ref = (row.get("evidence_ref") or "").strip()
                    if evidence_ref and journal_id and journal_id in inputs.journal_ids:
                        return {
                            **decided_meta(row),
                            "state": "RESOLVED",
                            "reason": f"journal_id {journal_id} exists in this run's ledger workbook; duplicate resolved (SAME_TXN, PD-15)",
                        }
                    return {
                        **decided_meta(row),
                        "state": "CLASSIFIED",
                        "reason": "duplicate confirmed; needs a correcting ledger journal or bank correction (SAME_TXN, PD-15)",
                    }
        return None

    for finding in inputs.findings_rows:
        kind = finding.get("kind", "")
        if kind not in OPEN_ITEM_KINDS:
            continue
        decided = decided_findings.get(finding["finding_id"]) or item_state(finding) or _cleared_state(finding, inputs)
        if decided is None:
            report["findings"].append(
                finding_entry(finding, "OPEN", "awaiting owner decision", {"category": finding.get("suggested_category", "")})
            )
        else:
            report["findings"].append(finding_entry(finding, decided["state"], decided["reason"], decided))
            if decided["state"] == "CLASSIFIED":
                classification_count += 1
    for item in aged_items:
        report["findings"].append(_aged_entry(item))
    # Decisions naming findings that no longer exist in this run (e.g. their
    # candidate was accepted): report them, but they do not change the counts.
    for row in inputs.decisions:
        if (row.get("item_type") or "").strip() != "FINDING":
            continue
        item_id = (row.get("item_id") or "").strip()
        if item_id in decided_findings and item_id not in current_findings:
            finding = inputs.referenced[(row.get("run_id") or "").strip()].findings[item_id]
            decided = decided_findings[item_id]
            report["findings"].append(
                finding_entry(
                    finding,
                    decided["state"],
                    decided["reason"] + "; finding resolved in the referenced run, no longer open here",
                    decided,
                )
            )
            if decided["state"] == "CLASSIFIED":
                classification_count += 1

    report["decisions"].update(counts)
    open_exceptions = sum(max(0, value) for value in exceptions.values())
    headline = "OPEN_ITEMS" if (open_exceptions > 0 or classification_count > 0) else "READY_FOR_APPROVAL"
    report.update(_dimensions(report, exceptions, classification_count, headline))
    status = "AWAITING_OWNER" if headline == "OPEN_ITEMS" else "PASS"
    return _enforce_state_invariant(
        ReviewResult(
            status=status,
            headline=headline,
            exit_code=HEADLINE_EXITS[headline],
            failure_code=None,
            report=report,
            template_rows=[],
            cf_rows=cf_rows,
            history_rows=history_rows,
        )
    )


def _dimensions(report: dict[str, Any], exceptions: dict[str, int], classification_count: int, headline: str) -> dict[str, Any]:
    open_exceptions = sum(max(0, value) for value in exceptions.values())
    status_counts = {"OPEN": 0, "CLASSIFIED": 0, "RESOLVED": 0, "AGED": 0}
    category_counts = {category: 0 for category in PD15_CATEGORIES}
    for entry in report.get("findings", []):
        state = entry.get("state", "OPEN")
        status_counts[state] = status_counts.get(state, 0) + 1
        if state in ("CLASSIFIED", "RESOLVED", "AGED") and entry.get("category") in category_counts:
            category_counts[entry["category"]] += 1
    return {
        "dimensions": {
            "INPUT": "ACCEPTED",
            "MATH": "BALANCED",
            "EXCEPTIONS": open_exceptions,
            "CLASSIFICATION": classification_count,
            "APPROVAL": "NONE",
        },
        "exceptions": dict(exceptions),
        "status_counts": status_counts,
        "category_counts": category_counts,
        "headline": headline,
        "exit_code": HEADLINE_EXITS[headline],
    }


# ---------------------------------------------------------------------------
# Run-level driver.
# ---------------------------------------------------------------------------


def run_review_in_run(
    *,
    run_dir: Path,
    run_id: str,
    out_root: Path,
    decisions_path: Path | None = None,
    carried_forward_path: Path | None = None,
) -> tuple[str, dict[str, str], dict[str, Any]]:
    try:
        findings_rows = read_csv(run_dir / FINDINGS_FILE)
        candidates_rows = read_csv(run_dir / CANDIDATES_FILE)
        hints_rows = read_csv(run_dir / HINTS_FILE)
        duplicates_rows = read_csv(run_dir / DUPLICATES_FILE)
        bank_canonical = read_csv(run_dir / BANK_CANONICAL_FILE)
        ledger_canonical = read_csv(run_dir / LEDGER_CANONICAL_FILE)
        bank_statement = read_csv(run_dir / BANK_STATEMENT_FILE)
        ledger_bank = read_csv(run_dir / LEDGER_BANK_FILE)
        recon_report = json.loads((run_dir / RECON_REPORT_FILE).read_text(encoding="utf-8"))
        intake_manifest = json.loads((run_dir / INTAKE_MANIFEST_FILE).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, KeyError, csv.Error) as exc:
        report = {
            "stage": "09_owner_review",
            "status": "FAIL",
            "failure_code": f"INPUT_UNREADABLE: {exc}",
            "headline": "CONTROL_FAILURE",
            "exit_code": HEADLINE_EXITS["CONTROL_FAILURE"],
        }
        out_dir = run_dir / OUT_DIR
        out_dir.mkdir(parents=True, exist_ok=True)
        hashes = {OUT_REPORT: write_json(out_dir / "review_report.json", report)}
        return "FAIL", hashes, report

    journal_ids: set[str] = set()
    ledger_record = next(
        (item for item in intake_manifest.get("files", []) if item.get("role") == "ledger_workbook"), None
    )
    if ledger_record is not None:
        journal_ids = journal_ids_in_workbook(run_dir / ledger_record["copy_path"])

    decisions: list[dict[str, str]] | None = None
    if decisions_path is not None:
        try:
            decisions = decision_rows_from_file(decisions_path)
        except ValueError:
            decisions = []
            decode_failed = True
        else:
            decode_failed = False
    else:
        decode_failed = False

    cf_items: list[CfItem] = []
    if carried_forward_path is not None:
        try:
            cf_items = parse_carried_forward(carried_forward_path)
        except (OSError, ValueError, csv.Error):
            cf_items = []
    cf_cleared_ids = {
        item.get("item_id", "")
        for item in recon_report.get("cf_items", [])
        if item.get("cleared")
    }
    cf_cleared_row_keys: set[tuple[str, int]] = set()
    for item in recon_report.get("cf_items", []):
        cleared_by = (item.get("cleared_by_row") or "").split()
        if item.get("cleared") and len(cleared_by) == 3 and cleared_by[0] in ("bank", "ledger"):
            cf_cleared_row_keys.add((cleared_by[0], int(cleared_by[2])))

    referenced = load_referenced_index(out_root, run_dir, run_id)
    bank_descriptions = {
        int(row["row_no"]): row.get("description_raw", "") for row in bank_statement if row.get("row_no")
    }
    ledger_details = {
        int(row["row_no"]): (row.get("gl_sheet_row", ""), row.get("description_raw", ""))
        for row in ledger_bank
        if row.get("row_no")
    }
    inputs = ReviewInputs(
        run_id=run_id,
        findings_rows=findings_rows,
        candidates_rows=candidates_rows,
        hints_rows=hints_rows,
        duplicates_rows=duplicates_rows,
        bank_canonical=bank_canonical,
        ledger_canonical=ledger_canonical,
        exceptions=recon_report.get("exceptions", {}),
        cf_items=cf_items,
        cf_cleared_ids=cf_cleared_ids,
        decisions=decisions,
        journal_ids=journal_ids,
        referenced=referenced,
        bank_descriptions=bank_descriptions,
        ledger_details=ledger_details,
        cf_cleared_row_keys=cf_cleared_row_keys,
    )
    result = build_review(inputs)

    if decode_failed:
        result = ReviewResult(
            status="FAIL",
            headline="REJECTED",
            exit_code=2,
            failure_code="DECISIONS_INVALID",
            report={
                "stage": "09_owner_review",
                "run_id": run_id,
                "mode": "DECISIONS",
                "status": "FAIL",
                "failure_code": "DECISIONS_INVALID",
                "decisions": {"supplied": 0, "status": "REJECTED", "reason": "DECISIONS_INVALID"},
                "headline": "REJECTED",
                "exit_code": 2,
            },
            template_rows=[],
            cf_rows=[],
            history_rows=[],
        )

    out_dir = run_dir / OUT_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    hashes: dict[str, str] = {}
    # Append-only findings history: prior rows stay byte-identical, state rows
    # for this review are appended after the run's own findings rows.
    if result.failure_code is None and result.history_rows:
        history_path = run_dir / OUT_HISTORY
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=FINDINGS_COLUMNS, lineterminator="\n", extrasaction="ignore")
        for row in result.history_rows:
            writer.writerow(row)
        with history_path.open("ab") as handle:
            handle.write(buffer.getvalue().encode("utf-8"))
        hashes[OUT_HISTORY] = sha256_file(history_path)
        result.report["history_appended_rows"] = len(result.history_rows)
    if decisions is None:
        # Run 1 always writes the template (possibly header-only).
        hashes[OUT_TEMPLATE] = write_csv(out_dir / "review_template.csv", TEMPLATE_COLUMNS, result.template_rows)
    if inputs.decisions is not None and result.failure_code is None:
        hashes[OUT_CARRIED] = write_csv(out_dir / "carried_forward.csv", list(CF_COLUMNS), result.cf_rows)
    hashes[OUT_REPORT] = write_json(out_dir / "review_report.json", result.report)
    return result.status, hashes, result.report
