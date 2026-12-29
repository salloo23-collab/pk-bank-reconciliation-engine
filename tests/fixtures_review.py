"""Synthetic fixtures for stage 09 golden tests (register base scenario B).

The decisions loop is simulated at the golden level: run 1 produced the items
(referenced here as RUN1), run 2 re-runs the case (optionally applying an
ACCEPTed candidate through the real stage-05 path) and stage 09 consumes the
owner decisions file. All data is synthetic.
"""

from __future__ import annotations

from typing import Any

from hmb_engine.findings import build_findings
from hmb_engine.match import run_matching
from hmb_engine.reconcile import CfItem
from hmb_engine.review import ReferencedItems, ReviewInputs
from tests.fixtures_match import case_rows


def xdecision(
    run_id: str,
    item_type: str,
    item_id: str,
    decision: str,
    *,
    category: str = "",
    evidence: str = "",
    journal: str = "",
    bank_ref: str = "",
    decided_by: str = "SYNTHETIC_OWNER",
    decided_on: str = "2026-12-26",
) -> dict[str, str]:
    """One row of the extended stage-09 decisions file."""
    return {
        "run_id": run_id,
        "item_type": item_type,
        "item_id": item_id,
        "decision": decision,
        "category": category,
        "evidence_ref": evidence,
        "journal_id": journal,
        "bank_correction_ref": bank_ref,
        "decided_by": decided_by,
        "decided_on": decided_on,
    }


def _finding_rows(findings: Any, run_id: str) -> list[dict[str, str]]:
    return [finding.to_row(run_id) for finding in findings.findings]


def _referenced_from_run1(match: Any, findings_rows: list[dict[str, str]]) -> ReferencedItems:
    hint_rows = match.output_files["hints.csv"][1]
    return ReferencedItems(
        candidates={c.candidate_id for c in match.candidates},
        findings={row["finding_id"]: row for row in findings_rows},
        hints={row["hint_id"]: row for row in hint_rows},
        duplicate_groups={dup_id for dup_id, _kind, _members in match.duplicate_groups},
    )


def _matched_keys(matches_rows: list[dict[str, str]]) -> set[tuple[str, int]]:
    keys: set[tuple[str, int]] = set()
    for row in matches_rows:
        for side in ("bank", "ledger"):
            raw = row.get(f"{side}_row_no", "")
            if raw:
                keys.add((side, int(raw)))
    return keys


def exceptions_for(findings_rows: list[dict[str, str]], matched: set[tuple[str, int]]) -> dict[str, int]:
    """The exception buckets stage 07 reports, recomputed from the findings."""
    unmatched_subjects: set[tuple[str, int]] = set()
    counts = {"unmatched_rows_open": 0, "candidates": 0, "hints": 0, "duplicate_groups": 0}
    for row in findings_rows:
        kind = row.get("kind", "")
        if kind == "UNMATCHED_ROW":
            for side in ("bank", "ledger"):
                for part in (row.get(f"{side}_row_nos") or "").split(";"):
                    if part.strip():
                        unmatched_subjects.add((side, int(part)))
        elif kind == "CANDIDATE":
            counts["candidates"] += 1
        elif kind == "HINT":
            counts["hints"] += 1
        elif kind == "DUPLICATE_GROUP":
            counts["duplicate_groups"] += 1
    counts["unmatched_rows_open"] = len(unmatched_subjects - matched)
    return counts


def finding_by_row(findings_rows: list[dict[str, str]], side: str, row_no: int) -> dict[str, str]:
    for row in findings_rows:
        if row.get("kind") != "UNMATCHED_ROW":
            continue
        nos = [int(p) for p in (row.get(f"{side}_row_nos") or "").split(";") if p.strip()]
        if row_no in nos:
            return row
    raise AssertionError(f"no UNMATCHED_ROW finding for {side} row {row_no}")


def review_setup(
    case: str,
    *,
    run_id: str = "RUN2",
    decisions: list[dict[str, str]] | None = None,
    accept: list[str] | None = None,
    journal_ids: set[str] | None = None,
    cf_items: list[CfItem] | None = None,
    cf_cleared: set[str] | None = None,
) -> ReviewInputs:
    """ReviewInputs for run 2 of the loop on a golden case.

    accept: candidate_ids the owner ACCEPTed at stage 05 of run 2 (applied
    through the real matching path); referenced run is RUN1.
    """
    bank, ledger = case_rows(case)
    run1 = run_matching(bank_rows=bank, ledger_rows=ledger, run_id="RUN1")
    assert run1.status == "PASS", run1.report
    run1_files = run1.output_files
    run1_findings = build_findings(
        bank_rows=bank,
        ledger_rows=ledger,
        matches_rows=run1_files["matches.csv"][1],
        candidates_rows=run1_files["candidates.csv"][1],
        hints_rows=run1_files["hints.csv"][1],
        duplicates_rows=run1_files["duplicates.csv"][1],
        run_id="RUN1",
    )
    assert run1_findings.status == "PASS", run1_findings.report
    run1_finding_rows = _finding_rows(run1_findings, "RUN1")
    referenced = {"RUN1": _referenced_from_run1(run1, run1_finding_rows)}

    if accept:
        accept_ids = set(accept)
        candidate_rows = [
            xdecision("RUN1", "CANDIDATE", candidate_id, "ACCEPT", evidence="synthetic acceptance")
            for candidate_id in sorted(accept_ids)
        ]
        match2 = run_matching(
            bank_rows=bank,
            ledger_rows=ledger,
            run_id=run_id,
            decisions=candidate_rows,
            decisions_format="extended",
            prior_candidate_index={"RUN1": {c.candidate_id for c in run1.candidates}},
            prior_row_hashes={"RUN1": run1.report["row_hashes"]},
        )
        assert match2.status == "PASS", match2.report
        assert match2.report["decisions"]["accepted"] == len(accept_ids)
        files = match2.output_files
        findings2 = build_findings(
            bank_rows=bank,
            ledger_rows=ledger,
            matches_rows=files["matches.csv"][1],
            candidates_rows=files["candidates.csv"][1],
            hints_rows=files["hints.csv"][1],
            duplicates_rows=files["duplicates.csv"][1],
            run_id=run_id,
        )
        assert findings2.status == "PASS", findings2.report
        match_obj = match2
        findings_rows = _finding_rows(findings2, run_id)
    else:
        match_obj = run1
        # Same findings as run 1, tagged with this run's id (finding ids are
        # run-independent: they hash kind, code and member rows only).
        findings_rows = [{**row, "run_id": run_id} for row in run1_finding_rows]

    matches_rows = match_obj.output_files["matches.csv"][1]
    return ReviewInputs(
        run_id=run_id,
        findings_rows=findings_rows,
        candidates_rows=match_obj.output_files["candidates.csv"][1],
        hints_rows=match_obj.output_files["hints.csv"][1],
        duplicates_rows=match_obj.output_files["duplicates.csv"][1],
        bank_canonical=bank,
        ledger_canonical=ledger,
        exceptions=exceptions_for(findings_rows, _matched_keys(matches_rows)),
        cf_items=cf_items or [],
        cf_cleared_ids=cf_cleared or set(),
        decisions=decisions,
        journal_ids=journal_ids or set(),
        referenced=referenced,
    )


def first_candidate_id(match: Any, kind: str) -> str:
    targets = [c for c in match.candidates if c.kind == kind]
    assert len(targets) >= 1, f"no {kind} candidate"
    return targets[0].candidate_id
