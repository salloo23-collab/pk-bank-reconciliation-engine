"""Task J: graph stage 09_owner_review (the decisions loop). Synthetic only.

J1  Run 1 template end to end; grouping at golden level
J2  G24: ACCEPT the C1 candidate -> 0 open, READY_FOR_APPROVAL exit 0
J3  G28: OUTSTANDING_PAYMENT without evidence -> CLASSIFIED, CLASSIFICATION 1
J4  G23: DEPOSIT_IN_TRANSIT with evidence -> RESOLVED, carried forward
J5  G30: BANK_ITEM_NOT_IN_LEDGER needs an existing journal J-150
J6  G29/G37: uncleared carried-forward timing item -> AGED, OPEN_ITEMS
J7  G38: hinted row classified as timing without dismissing the hint -> rejected
J8  Rule 4: unknown item, bad category, blank decided_by, wrong decision type
J9  UNKNOWN never resolves; BOM accepted; non-UTF-8 rejected
J10 08 FAIL -> 09 NOT_RUN; changed byte in an 08 output blocks 09; history
J11 Console prints no rows; masking (K13) holds for the new tracked files
"""

from __future__ import annotations

import json
import re
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.conftest import run_cli
from tests.fixtures_gen import FixtureBundle
from tests.test_extract_and_layout import assert_no_long_digits
from tests.fixtures_ledger import LedgerFixtureBundle, generate_ledger_fixtures
from tests.fixtures_match import case_rows
from tests.fixtures_reconcile import unit_inputs
from tests.fixtures_review import (
    finding_by_row,
    first_candidate_id,
    review_setup,
    xdecision,
)

from hmb_engine.gate import check_predecessor, recheck_run, verify_log_chain
from hmb_engine.match import run_matching
from hmb_engine.pipeline import build_console_lines, execute_run
from hmb_engine.reconcile import CfItem, build_reconciliation
from hmb_engine.review import (
    DECISION_COLUMNS,
    PD15_CATEGORIES,
    build_review,
    build_template,
    decode_decisions_bytes,
    decision_rows_from_file,
    journal_ids_in_workbook,
)
from hmb_engine.util import sha256_file, write_csv


@pytest.fixture(scope="module")
def ledger_fixtures(fixtures: FixtureBundle, tmp_path_factory: pytest.TempPathFactory) -> LedgerFixtureBundle:
    folder = tmp_path_factory.mktemp("synthetic_ledger")
    return generate_ledger_fixtures(folder, oct_rows=fixtures.expected_rows, opening=fixtures.opening)


# J1 -------------------------------------------------------------------------


def test_J1_run1_template_end_to_end(
    fixtures: FixtureBundle, ledger_fixtures: LedgerFixtureBundle, tmp_path: Path
) -> None:
    """Run 1 writes review_template.csv with every open item, blank owner
    columns, candidates grouped under their rows; 09 AWAITING_OWNER; exit 1."""
    exit_code, manifest = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=tmp_path / "runs",
        ledger=ledger_fixtures.clean_xlsx,
        currency_decl=fixtures.currency_decl,
    )
    assert exit_code == 1
    assert manifest["headline"] == "OPEN_ITEMS"
    stage9 = manifest["stages"]["09_owner_review"]
    assert stage9["status"] == "AWAITING_OWNER"
    assert stage9["mode"] == "TEMPLATE"
    run_dir = tmp_path / "runs" / manifest["run_id"]

    template_path = run_dir / "09_owner_review" / "review_template.csv"
    assert template_path.is_file()
    with template_path.open("r", encoding="utf-8", newline="") as handle:
        import csv

        rows = list(csv.DictReader(handle))
    findings_rows = json.loads((run_dir / "06_findings" / "findings_report.json").read_text(encoding="utf-8"))
    open_kinds = {"UNMATCHED_ROW", "CANDIDATE", "HINT", "DUPLICATE_GROUP"}
    open_items = sum(1 for f in findings_rows["counts"]["by_kind"].items() if f[0] in open_kinds for _ in range(f[1]))
    assert len(rows) == open_items
    owner_cols = ("decision", "category", "evidence_ref", "journal_id", "bank_correction_ref", "decided_by", "decided_on")
    for row in rows:
        assert all(row[col] == "" for col in owner_cols), row
        assert row["run_id"] == manifest["run_id"]
        assert row["item_type"] in ("FINDING", "CANDIDATE", "HINT", "DUPLICATE_GROUP")

    # The findings history is untouched in run 1 (no state rows appended).
    assert "06_findings/findings_history.csv" not in stage9["outputs"]
    assert recheck_run(run_dir)["status"] == "VALID"
    assert verify_log_chain(run_dir)[0]

    # Grouping at golden level: G05 has one C1 candidate on rows 2; the
    # CANDIDATE line must sit immediately under its row's FINDING line.
    inputs = review_setup("G05")
    template = build_template(inputs)
    kinds = [row["item_type"] for row in template]
    assert kinds[0] == "FINDING" and kinds[1] == "CANDIDATE"
    assert template[0]["candidate_ids"] == template[1]["item_id"]
    assert template[1]["candidate_kinds"] == "C1"
    assert kinds.count("FINDING") == 2 and kinds.count("CANDIDATE") == 1


# J2 -------------------------------------------------------------------------


def test_J2_g24_accept_candidate_ready_for_approval() -> None:
    """G24 (stage 09 part): ACCEPT the C1 candidate -> 1 HUMAN_CONFIRMED at
    stage 05, 0 open findings, stage 09 READY_FOR_APPROVAL exit 0."""
    bank, ledger = case_rows("G05")
    run1 = run_matching(bank_rows=bank, ledger_rows=ledger, run_id="RUN1")
    candidate_id = first_candidate_id(run1, "C1")

    decisions = [xdecision("RUN1", "CANDIDATE", candidate_id, "ACCEPT", evidence="owner confirmed by phone")]
    inputs = review_setup("G05", decisions=decisions, accept=[candidate_id])
    assert inputs.exceptions == {"unmatched_rows_open": 0, "candidates": 0, "hints": 0, "duplicate_groups": 0}
    result = build_review(inputs)
    assert result.status == "PASS"
    assert result.headline == "READY_FOR_APPROVAL"
    assert result.exit_code == 0
    assert result.report["dimensions"]["EXCEPTIONS"] == 0
    assert result.report["dimensions"]["CLASSIFICATION"] == 0
    assert result.report["decisions"]["accepted"] == 1
    assert result.cf_rows == []
    # Every applied decision appends one history row (OD-101): the ACCEPT
    # records the candidate pairing as RESOLVED in the append-only history.
    assert len(result.history_rows) == 1
    assert result.history_rows[0]["status"] == "RESOLVED"
    assert result.history_rows[0]["category_label"] == "OWNER"


# J3 -------------------------------------------------------------------------


def test_J3_g28_classification_without_evidence_does_not_resolve() -> None:
    """G28: OUTSTANDING_PAYMENT without evidence -> CLASSIFIED, not RESOLVED;
    CLASSIFICATION count 1; OPEN_ITEMS exit 1."""
    inputs0 = review_setup("G04G")
    ledger_finding = finding_by_row(inputs0.findings_rows, "ledger", 4)
    decisions = [
        xdecision("RUN1", "FINDING", ledger_finding["finding_id"], "CLASSIFY", category="OUTSTANDING_PAYMENT")
    ]
    inputs = review_setup("G04G", decisions=decisions)
    result = build_review(inputs)
    assert result.status == "AWAITING_OWNER"
    assert result.headline == "OPEN_ITEMS"
    assert result.exit_code == 1
    assert result.report["dimensions"]["EXCEPTIONS"] == 0
    assert result.report["dimensions"]["CLASSIFICATION"] == 1
    entry = next(e for e in result.report["findings"] if e["finding_id"] == ledger_finding["finding_id"])
    assert entry["state"] == "CLASSIFIED"
    assert "evidence" in entry["reason"]
    # The state change is recorded for the append-only history.
    assert len(result.history_rows) == 1
    assert result.history_rows[0]["status"] == "CLASSIFIED"
    assert result.history_rows[0]["suggested_category"] == "OUTSTANDING_PAYMENT"
    assert result.history_rows[0]["category_label"] == "OWNER"


# J4 -------------------------------------------------------------------------


def test_J4_g23_deposit_in_transits_carried_forward() -> None:
    """G23 (stage 09 part): DEPOSIT_IN_TRANSIT with evidence -> RESOLVED as
    timing, written to carried_forward.csv; READY_FOR_APPROVAL exit 0; the
    statement still lists the +10,000.00 line."""
    inputs0 = review_setup("G03G")
    ledger_finding = finding_by_row(inputs0.findings_rows, "ledger", 4)
    assert ledger_finding["suggested_category"] == "DEPOSIT_IN_TRANSIT"
    decisions = [
        xdecision(
            "RUN1",
            "FINDING",
            ledger_finding["finding_id"],
            "CLASSIFY",
            category="DEPOSIT_IN_TRANSIT",
            evidence="customer remittance advice, synthetic line 1",
        )
    ]
    inputs = review_setup("G03G", decisions=decisions)
    result = build_review(inputs)
    assert result.status == "PASS"
    assert result.headline == "READY_FOR_APPROVAL"
    assert result.exit_code == 0
    entry = next(e for e in result.report["findings"] if e["finding_id"] == ledger_finding["finding_id"])
    assert entry["state"] == "RESOLVED"
    assert len(result.cf_rows) == 1
    cf = result.cf_rows[0]
    assert cf["side"] == "LEDGER"
    assert cf["canonical_amount"] == "10000.00"
    assert cf["category"] == "DEPOSIT_IN_TRANSIT"
    assert cf["source_run_id"] == "RUN2"
    assert cf["item_id"] == ledger_finding["finding_id"]

    # The reconciliation statement still itemises the +10,000.00 line.
    recon = build_reconciliation(unit_inputs("G03G"), "RUN2")
    assert "10,000.00" in recon.statement_md
    assert recon.report["categories"]["ledger:DEPOSIT_IN_TRANSIT"]["count"] == 1


# J5 -------------------------------------------------------------------------


def test_J5_g30_bank_item_needs_correcting_journal() -> None:
    """G30: BANK_ITEM_NOT_IN_LEDGER with evidence but no journal -> CLASSIFIED;
    with a ledger version holding journal J-150 -> RESOLVED. A corrected ledger
    makes the charge match (0 findings)."""
    inputs0 = review_setup("G02G")
    bank_finding = finding_by_row(inputs0.findings_rows, "bank", 4)
    assert bank_finding["suggested_category"] == "BANK_ITEM_NOT_IN_LEDGER"

    # Evidence but no journal: CLASSIFIED, not RESOLVED.
    decisions = [
        xdecision(
            "RUN1",
            "FINDING",
            bank_finding["finding_id"],
            "CLASSIFY",
            category="BANK_ITEM_NOT_IN_LEDGER",
            evidence="bank charge advice, synthetic",
        )
    ]
    result = build_review(review_setup("G02G", decisions=decisions, journal_ids=set()))
    assert result.report["dimensions"]["CLASSIFICATION"] == 1
    entry = result.report["findings"][0]
    assert entry["state"] == "CLASSIFIED"
    assert "journal" in entry["reason"]

    # A journal id that does not exist in this run's ledger workbook: CLASSIFIED.
    decisions[0]["journal_id"] = "J-999"
    result = build_review(review_setup("G02G", decisions=decisions, journal_ids={"J-150"}))
    assert result.report["findings"][0]["state"] == "CLASSIFIED"

    # Journal J-150 exists in the ledger workbook: RESOLVED, READY_FOR_APPROVAL.
    decisions[0]["journal_id"] = "J-150"
    result = build_review(review_setup("G02G", decisions=decisions, journal_ids={"J-150"}))
    assert result.headline == "READY_FOR_APPROVAL"
    assert result.report["findings"][0]["state"] == "RESOLVED"
    assert result.report["findings"][0]["reason"].startswith("journal_id J-150 exists")

    # The corrected ledger version: the -150.00 charge now has a C3 partner;
    # accepting it leaves 0 open findings.
    bank, ledger = case_rows("G02G")
    from tests.fixtures_match import _extra_ledger_row, blank_references

    ledger.append(blank_references(_extra_ledger_row(5, "2026-11-30", "BANK CHARGE SYN POSTED", "", "", "-150.00")))
    run1 = run_matching(bank_rows=bank, ledger_rows=ledger, run_id="RUN1")
    c3_id = first_candidate_id(run1, "C3")
    # Build the accepted run 2 manually on the corrected case.
    from hmb_engine.findings import build_findings
    from tests.fixtures_review import _matched_keys, exceptions_for, _referenced_from_run1, _finding_rows

    accept_row = xdecision("RUN1", "CANDIDATE", c3_id, "ACCEPT", evidence="matches corrected ledger")
    match2 = run_matching(
        bank_rows=bank,
        ledger_rows=ledger,
        run_id="RUN2",
        decisions=[accept_row],
        decisions_format="extended",
        prior_candidate_index={"RUN1": {c.candidate_id for c in run1.candidates}},
        prior_row_hashes={"RUN1": run1.report["row_hashes"]},
    )
    assert match2.report["decisions"]["accepted"] == 1
    files = match2.output_files
    findings2 = build_findings(
        bank_rows=bank,
        ledger_rows=ledger,
        matches_rows=files["matches.csv"][1],
        candidates_rows=files["candidates.csv"][1],
        hints_rows=files["hints.csv"][1],
        duplicates_rows=files["duplicates.csv"][1],
        run_id="RUN2",
    )
    f_rows = _finding_rows(findings2, "RUN2")
    assert exceptions_for(f_rows, _matched_keys(files["matches.csv"][1])) == {
        "unmatched_rows_open": 0,
        "candidates": 0,
        "hints": 0,
        "duplicate_groups": 0,
    }
    from hmb_engine.review import ReviewInputs

    inputs2 = ReviewInputs(
        run_id="RUN2",
        findings_rows=f_rows,
        candidates_rows=files["candidates.csv"][1],
        hints_rows=files["hints.csv"][1],
        duplicates_rows=files["duplicates.csv"][1],
        bank_canonical=bank,
        ledger_canonical=ledger,
        exceptions=exceptions_for(f_rows, _matched_keys(files["matches.csv"][1])),
        cf_items=[],
        cf_cleared_ids=set(),
        decisions=[accept_row],
        journal_ids={"J-150"},
        referenced={"RUN1": _referenced_from_run1(run1, _finding_rows_from(run1, bank, ledger))},
    )
    result2 = build_review(inputs2)
    assert result2.headline == "READY_FOR_APPROVAL"
    assert result2.exit_code == 0


def _finding_rows_from(match: Any, bank: list[dict[str, str]], ledger: list[dict[str, str]]) -> list[dict[str, str]]:
    from hmb_engine.findings import build_findings

    files = match.output_files
    findings = build_findings(
        bank_rows=bank,
        ledger_rows=ledger,
        matches_rows=files["matches.csv"][1],
        candidates_rows=files["candidates.csv"][1],
        hints_rows=files["hints.csv"][1],
        duplicates_rows=files["duplicates.csv"][1],
        run_id="RUN1",
    )
    return [f.to_row("RUN1") for f in findings.findings]


def test_J5_journal_ids_in_workbook(ledger_fixtures: LedgerFixtureBundle) -> None:
    """The journal resolution condition reads the run's ledger workbook."""
    ids = journal_ids_in_workbook(ledger_fixtures.clean_xlsx)
    assert "SYN-J-0000" in ids
    assert "SYN-NOV-03" in ids
    assert "J-150" not in ids
    assert journal_ids_in_workbook(Path("does-not-exist.xlsx")) == set()


# J6 -------------------------------------------------------------------------


def _chq103_cf_item() -> CfItem:
    import datetime

    return CfItem(
        item_id="CF-1",
        side="LEDGER",
        txn_date=datetime.date(2026, 11, 29),
        amount=Decimal("-7500.00"),
        reference_raw="CHQ103",
        reference_type="CHEQUE",
        category="OUTSTANDING_PAYMENT",
        source_run_id="RUN-NOV",
        evidence="synthetic timing evidence",
    )


def test_J6_aged_carried_forward_item_reopens() -> None:
    """G29/G37 (stage 09 part): an uncleared carried-forward timing item
    becomes AGED and reopens (OPEN_ITEMS exit 1); cleared -> no AGED."""

    # Month with no open findings and the CF list supplied: not cleared.
    inputs = review_setup("G01", cf_items=[_chq103_cf_item()], cf_cleared=set())
    result = build_review(inputs)
    assert result.headline == "OPEN_ITEMS"
    assert result.exit_code == 1
    assert result.status == "AWAITING_OWNER"
    assert result.report["dimensions"]["CLASSIFICATION"] == 1
    assert result.report["cf_items"][0]["state"] == "AGED"
    assert len(result.history_rows) == 1
    assert result.history_rows[0]["finding_id"] == "AGED-CF-1"
    assert result.history_rows[0]["status"] == "OPEN"

    # The clearing row appears on this month's statement: CLEARED, no AGED.
    inputs = review_setup("G01", cf_items=[_chq103_cf_item()], cf_cleared={"CF-1"})
    result = build_review(inputs)
    assert result.headline == "READY_FOR_APPROVAL"
    assert result.exit_code == 0
    assert result.report["cf_items"][0]["state"] == "CLEARED"
    assert result.history_rows == []


# J7 -------------------------------------------------------------------------


def test_J7_g38_hinted_row_cannot_be_classified_as_timing() -> None:
    """G38: classifying the hinted ledger row as timing without dismissing the
    hint rejects the whole file (DECISIONS_INVALID, exit 2); dismissing the
    hint with evidence is accepted and the row RESOLVED, but the bank row
    CHQ102 -5,000.00 keeps the headline OPEN_ITEMS."""
    inputs0 = review_setup("G09")
    ledger_finding = finding_by_row(inputs0.findings_rows, "ledger", 3)
    bank_finding = finding_by_row(inputs0.findings_rows, "bank", 3)
    hint_row = inputs0.hints_rows[0]
    assert hint_row["hint_kind"] == "H1"
    assert hint_row["reference_raw"] == "CHQ102"

    classify = xdecision(
        "RUN1",
        "FINDING",
        ledger_finding["finding_id"],
        "CLASSIFY",
        category="OUTSTANDING_PAYMENT",
        evidence="synthetic remittance advice",
    )
    # Version 1: no dismissal -> whole file rejected.
    result = build_review(review_setup("G09", decisions=[classify]))
    assert result.status == "FAIL"
    assert result.headline == "REJECTED"
    assert result.exit_code == 2
    assert result.failure_code == "DECISIONS_INVALID"
    assert result.report["decisions"]["status"] == "REJECTED"
    assert all(e["state"] == "OPEN" for e in result.report["findings"])
    assert result.history_rows == []

    # Version 2: hint dismissed with evidence -> applied.
    dismiss = xdecision(
        "RUN1", "HINT", hint_row["hint_id"], "DISMISS", evidence="near-miss explained: fee rounding, synthetic"
    )
    result = build_review(review_setup("G09", decisions=[classify, dismiss]))
    assert result.status == "AWAITING_OWNER"
    assert result.headline == "OPEN_ITEMS"
    assert result.exit_code == 1
    assert result.failure_code is None
    entry = next(e for e in result.report["findings"] if e["finding_id"] == ledger_finding["finding_id"])
    assert entry["state"] == "RESOLVED"
    assert len(result.cf_rows) == 1
    assert result.cf_rows[0]["canonical_amount"] == "-5000.01"
    bank_entry = next(e for e in result.report["findings"] if e["finding_id"] == bank_finding["finding_id"])
    assert bank_entry["state"] == "OPEN"
    assert result.report["dimensions"]["EXCEPTIONS"] == 1
    assert result.report["dimensions"]["CLASSIFICATION"] == 0


# J8 -------------------------------------------------------------------------


def test_J8_rule4_rejects_the_whole_file() -> None:
    """Unknown item, category off the PD-15 list, blank decided_by, and a
    decision type that does not fit the item type each reject the whole file."""
    inputs0 = review_setup("G04G")
    ledger_finding = finding_by_row(inputs0.findings_rows, "ledger", 4)

    bad_files = [
        [xdecision("RUN1", "FINDING", "NO_SUCH_FINDING", "CLASSIFY", category="OUTSTANDING_PAYMENT")],
        [
            xdecision(
                "RUN1", "FINDING", ledger_finding["finding_id"], "CLASSIFY", category="NOT_ON_THE_LIST"
            )
        ],
        [
            xdecision(
                "RUN1",
                "FINDING",
                ledger_finding["finding_id"],
                "CLASSIFY",
                category="OUTSTANDING_PAYMENT",
                decided_by="",
            )
        ],
        [
            xdecision(
                "RUN1", "FINDING", ledger_finding["finding_id"], "ACCEPT", category="OUTSTANDING_PAYMENT"
            )
        ],
        [xdecision("RUN1", "HINT", "H1-NO_SUCH_HINT", "KEEP_BOTH")],
        [xdecision("NO_SUCH_RUN", "FINDING", ledger_finding["finding_id"], "CLASSIFY", category="UNKNOWN")],
    ]
    for decisions in bad_files:
        result = build_review(review_setup("G04G", decisions=decisions))
        assert result.status == "FAIL", decisions
        assert result.headline == "REJECTED"
        assert result.exit_code == 2
        assert result.failure_code == "DECISIONS_INVALID"
        assert result.report["decisions"]["status"] == "REJECTED"


# J9 -------------------------------------------------------------------------


def test_J9_unknown_never_resolves_and_encodings() -> None:
    """UNKNOWN never resolves; a BOM-prefixed UTF-8 decisions file is accepted;
    any other encoding is rejected."""
    inputs0 = review_setup("G04G")
    ledger_finding = finding_by_row(inputs0.findings_rows, "ledger", 4)
    decisions = [
        xdecision(
            "RUN1",
            "FINDING",
            ledger_finding["finding_id"],
            "CLASSIFY",
            category="UNKNOWN",
            evidence="no idea what this is, synthetic",
        )
    ]
    result = build_review(review_setup("G04G", decisions=decisions))
    assert result.report["findings"][0]["state"] == "CLASSIFIED"
    assert result.report["findings"][0]["reason"] == "UNKNOWN never resolves (PD-15)"
    assert result.headline == "OPEN_ITEMS"
    assert result.exit_code == 1

    # A category outside the PD-15 list is rejected even for UNKNOWN rows.
    assert set(PD15_CATEGORIES) >= {"UNKNOWN", "OUTSTANDING_PAYMENT", "DEPOSIT_IN_TRANSIT"}

    # BOM-prefixed UTF-8 parses; UTF-16 and latin-1 do not.
    text = "run_id,item_type,item_id,decision,category,evidence_ref,journal_id,bank_correction_ref,decided_by,decided_on\n"
    assert decode_decisions_bytes(b"\xef\xbb\xbf" + text.encode("utf-8")).startswith("run_id")
    assert decode_decisions_bytes(text.encode("utf-8")).startswith("run_id")
    with pytest.raises(ValueError):
        decode_decisions_bytes(text.encode("utf-16"))
    with pytest.raises(ValueError):
        decode_decisions_bytes("run_id,évidence\n".encode("latin-1"))


def test_J9_non_utf8_decisions_rejected_end_to_end(
    fixtures: FixtureBundle, ledger_fixtures: LedgerFixtureBundle, tmp_path: Path
) -> None:
    """A non-UTF-8 decisions file rejects the whole file: REJECTED exit 2."""
    decisions = tmp_path / "decisions_utf16.csv"
    decisions.write_bytes("run_id,item_type\nRUN1,CANDIDATE\n".encode("utf-16"))
    exit_code, manifest = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=tmp_path / "runs",
        ledger=ledger_fixtures.clean_xlsx,
        currency_decl=fixtures.currency_decl,
        decisions=decisions,
    )
    assert exit_code == 2
    assert manifest["headline"] == "REJECTED"
    assert manifest["stages"]["05_match"]["failure_code"] == "DECISIONS_INVALID"


# J10 ------------------------------------------------------------------------


def test_J10_gates_and_append_only_history(
    fixtures: FixtureBundle, ledger_fixtures: LedgerFixtureBundle, tmp_path: Path
) -> None:
    """08 FAIL -> 09 NOT_RUN; a changed byte in an 08 output blocks 09; the
    findings history keeps prior rows byte-identical."""
    out_root = tmp_path / "runs"
    exit_code, manifest = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=out_root,
        ledger=ledger_fixtures.clean_xlsx,
        currency_decl=fixtures.currency_decl,
    )
    assert exit_code == 1
    run1_dir = out_root / manifest["run_id"]
    run1_history = (run1_dir / "06_findings" / "findings_history.csv").read_bytes()

    # A changed byte in an 08 output blocks 09.
    target = run1_dir / "08_independent_validation" / "validation_report.json"
    original = target.read_bytes()
    try:
        with target.open("ab") as handle:
            handle.write(b" ")
        decision = check_predecessor(run1_dir, "09_owner_review")
        assert not decision.allowed
        assert decision.code == "OUTPUT_HASH_MISMATCH"
    finally:
        target.write_bytes(original)
    assert check_predecessor(run1_dir, "09_owner_review").allowed

    # 08 FAIL (test mode: expected-results hash mismatch) -> 09 NOT_RUN, exit 3.
    expected = tmp_path / "expected.csv"
    write_csv(expected, ["test_id", "metric", "expected_value"], [])
    exit3, manifest3 = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=out_root,
        ledger=ledger_fixtures.clean_xlsx,
        currency_decl=fixtures.currency_decl,
        expected=expected,
        expected_sha256="0" * 64,
    )
    assert exit3 == 3
    assert manifest3["stages"]["09_owner_review"]["status"] == "NOT_RUN"

    # Run 2 carries run 1's history; the prior rows stay byte-identical.
    prior_findings = tmp_path / "prior_findings.csv"
    prior_findings.write_bytes(run1_history)
    exit2, manifest2 = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=out_root,
        ledger=ledger_fixtures.clean_xlsx,
        currency_decl=fixtures.currency_decl,
        prior_findings=prior_findings,
    )
    assert exit2 == 1
    run2_dir = out_root / manifest2["run_id"]
    run2_history = (run2_dir / "06_findings" / "findings_history.csv").read_bytes()
    assert run2_history.startswith(run1_history)

    # Run 3 applies owner decisions: state rows are appended after the run's
    # own findings rows; everything before them stays byte-identical.
    import csv as _csv

    with (run1_dir / "06_findings" / "findings.csv").open("r", encoding="utf-8", newline="") as handle:
        run1_finding_row = next(r for r in _csv.DictReader(handle) if r["kind"] == "UNMATCHED_ROW")
    decisions = tmp_path / "decisions.csv"
    write_csv(
        decisions,
        list(DECISION_COLUMNS),
        [
            xdecision(
                manifest["run_id"],
                "FINDING",
                run1_finding_row["finding_id"],
                "CLASSIFY",
                category="OUTSTANDING_PAYMENT",
                evidence="synthetic owner evidence",
            )
        ],
    )
    exit3b, manifest3b = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=out_root,
        ledger=ledger_fixtures.clean_xlsx,
        currency_decl=fixtures.currency_decl,
        prior_findings=prior_findings,
        decisions=decisions,
    )
    assert exit3b == 1  # one timing item resolved; ~79 other open items remain
    run3_dir = out_root / manifest3b["run_id"]
    run3_history = (run3_dir / "06_findings" / "findings_history.csv").read_bytes()
    assert run3_history.startswith(run1_history)
    # Run 3's own findings rows carry run 3's run_id, so run 2's rows cannot be
    # a contiguous prefix; run 1's rows are the byte-identical anchor.
    # The state row is appended last and records the owner classification.
    last_line = run3_history.decode("utf-8").splitlines()[-1]
    assert run1_finding_row["finding_id"] in last_line
    assert ",RESOLVED," in last_line or ",CLASSIFIED," in last_line
    assert "OWNER" in last_line
    # Stage 09 recorded the updated history hash; the run still verifies.
    stage9 = manifest3b["stages"]["09_owner_review"]
    assert "06_findings/findings_history.csv" in stage9["outputs"]
    assert (
        manifest3b["stages"]["06_findings"]["outputs"]["06_findings/findings_history.csv"]
        == stage9["outputs"]["06_findings/findings_history.csv"]
    )
    assert recheck_run(run3_dir)["status"] == "VALID"
    assert verify_log_chain(run3_dir)[0]
    report = json.loads((run3_dir / "09_owner_review" / "review_report.json").read_text(encoding="utf-8"))
    assert report["history_appended_rows"] == 1
    resolved = [e for e in report["findings"] if e["state"] == "RESOLVED"]
    assert len(resolved) == 1
    assert resolved[0]["finding_id"] == run1_finding_row["finding_id"]
    # The resolved timing item is written to carried_forward.csv for next month.
    with (run3_dir / "09_owner_review" / "carried_forward.csv").open("r", encoding="utf-8", newline="") as handle:
        cf_rows = list(_csv.DictReader(handle))
    assert len(cf_rows) == 1
    assert cf_rows[0]["item_id"] == run1_finding_row["finding_id"]
    assert cf_rows[0]["category"] == "OUTSTANDING_PAYMENT"


# J11 ------------------------------------------------------------------------


def test_J11_console_no_rows_and_masking(
    fixtures: FixtureBundle, ledger_fixtures: LedgerFixtureBundle, tmp_path: Path, capsys: Any
) -> None:
    """Console prints counts per state and category, the headline and hashes
    only (no rows); K13 masking holds for the new tracked files."""
    out_root = tmp_path / "runs"
    exit_code, manifest = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=out_root,
        ledger=ledger_fixtures.clean_xlsx,
        currency_decl=fixtures.currency_decl,
    )
    assert exit_code == 1
    run1_dir = out_root / manifest["run_id"]

    fake_account = str(7 * 10**13 + 4242)
    import csv as _csv

    with (run1_dir / "06_findings" / "findings.csv").open("r", encoding="utf-8", newline="") as handle:
        run1_finding_row = next(r for r in _csv.DictReader(handle) if r["kind"] == "UNMATCHED_ROW")
    decisions = tmp_path / "decisions.csv"
    write_csv(
        decisions,
        list(DECISION_COLUMNS),
        [
            xdecision(
                manifest["run_id"],
                "FINDING",
                run1_finding_row["finding_id"],
                "CLASSIFY",
                category="OUTSTANDING_PAYMENT",
                evidence=f"synthetic advice ACCT {fake_account} line 3",
            )
        ],
    )
    exit2, manifest2 = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=out_root,
        ledger=ledger_fixtures.clean_xlsx,
        currency_decl=fixtures.currency_decl,
        decisions=decisions,
    )
    assert exit2 == 1
    run2_dir = out_root / manifest2["run_id"]

    for line in build_console_lines(run2_dir, manifest2):
        print(line)
    captured = capsys.readouterr()
    out = captured.out
    assert "09_owner_review: AWAITING_OWNER" in out
    assert "review_mode: DECISIONS" in out
    assert "review_states:" in out
    assert "review_categories:" in out
    assert "headline: OPEN_ITEMS" in out
    assert "SYNTHETIC" not in out
    assert fake_account not in out
    assert_no_long_digits(out)
    headline_lines = [line for line in out.splitlines() if line.startswith("headline:")]
    assert len(headline_lines) == 1

    # Masking (K13) holds for the new tracked files.
    template_text = (run1_dir / "09_owner_review" / "review_template.csv").read_text(encoding="utf-8")
    assert_no_long_digits(template_text)
    report_text = (run2_dir / "09_owner_review" / "review_report.json").read_text(encoding="utf-8")
    assert fake_account not in report_text
    assert "SYNTHETIC PARTY" not in report_text
    assert_no_long_digits(report_text)
    history_text = (run2_dir / "06_findings" / "findings_history.csv").read_text(encoding="utf-8")
    assert fake_account not in history_text
    assert_no_long_digits(history_text)
    cf_text = (run2_dir / "09_owner_review" / "carried_forward.csv").read_text(encoding="utf-8")
    assert fake_account not in cf_text
    assert_no_long_digits(cf_text)


def test_J11b_template_round_trips_into_decisions(tmp_path: Path) -> None:
    """The run-1 template columns are a superset of the decisions columns, so
    the owner can fill the blank owner columns and return the file as
    decisions.csv (UTF-8 with or without BOM)."""
    inputs = review_setup("ST02")
    template = build_template(inputs)
    assert template, "expected open items"
    filled = []
    for row in template:
        keep = {col: row[col] for col in DECISION_COLUMNS}
        if keep["item_type"] == "CANDIDATE":
            keep["decision"] = "REJECT"
        elif keep["item_type"] == "HINT":
            keep["decision"] = "DISMISS"
            keep["evidence_ref"] = "synthetic dismissal"
        elif keep["item_type"] == "DUPLICATE_GROUP":
            keep["decision"] = "KEEP_BOTH"
        else:
            keep["decision"] = "CLASSIFY"
            keep["category"] = "UNKNOWN"
        keep["decided_by"] = "SYNTHETIC_OWNER"
        keep["decided_on"] = "2026-12-26"
        filled.append(keep)
    path = tmp_path / "decisions_filled.csv"
    write_csv(path, list(DECISION_COLUMNS), filled)
    rows = decision_rows_from_file(path)
    assert len(rows) == len(filled)
    # Same content with a BOM is accepted too.
    path_bom = tmp_path / "decisions_filled_bom.csv"
    path_bom.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())
    assert decision_rows_from_file(path_bom) == rows
    # Every FINDING line carries its SUGGESTED category as context.
    suggested = {row["item_id"]: row["suggested_category"] for row in template if row["item_type"] == "FINDING"}
    assert suggested


# K1 (stage 09 state fix, OD-101) ------------------------------------------------


def _open_classified(report: Any) -> int:
    return sum(1 for e in report["findings"] if e["state"] in ("OPEN", "CLASSIFIED", "AGED"))


def test_K1_decided_items_leave_the_open_pool() -> None:
    """A DUPLICATE_GROUP decided by the owner leaves the OPEN pool: KEEP_BOTH ->
    RESOLVED (separate transactions), SAME_TXN -> CLASSIFIED (needs a
    correcting journal; never resolves alone). Decided hints and rejected
    candidates resolve their own findings too. Every applied decision appends
    one history row, and OPEN + CLASSIFIED + AGED always equals the EXCEPTIONS
    + CLASSIFICATION dimensions."""
    inputs0 = review_setup("ST02")
    dup_finding = next(r for r in inputs0.findings_rows if r["kind"] == "DUPLICATE_GROUP")
    dup_id = dup_finding["duplicate_ids"].split(";")[0]
    hint_row = inputs0.hints_rows[0]
    c4 = sorted(
        (c for c in inputs0.candidates_rows if c["candidate_kind"] == "C4"),
        key=lambda r: r["candidate_id"],
    )[0]

    decisions = [
        xdecision("RUN1", "DUPLICATE_GROUP", dup_id, "KEEP_BOTH"),
        xdecision("RUN1", "HINT", hint_row["hint_id"], "DISMISS", evidence="synthetic dismissal"),
        xdecision("RUN1", "CANDIDATE", c4["candidate_id"], "REJECT"),
    ]
    result = build_review(review_setup("ST02", decisions=decisions))
    assert result.failure_code is None
    entries = {e["finding_id"]: e for e in result.report["findings"]}
    dup_entry = entries[dup_finding["finding_id"]]
    assert dup_entry["state"] == "RESOLVED"
    assert "separate transactions" in dup_entry["reason"]
    hint_entry = next(e for e in result.report["findings"] if e["kind"] == "HINT")
    assert hint_entry["state"] == "RESOLVED"
    # The rejected candidate's own CANDIDATE-kind finding is resolved; the
    # row's UNMATCHED_ROW finding stays open for classification.
    candidate_findings = {
        r["finding_id"]: r for r in inputs0.findings_rows if r["kind"] == "CANDIDATE"
    }
    rejected_finding = next(
        e
        for e in result.report["findings"]
        if e["kind"] == "CANDIDATE" and c4["candidate_id"] in (candidate_findings[e["finding_id"]].get("candidate_ids") or "").split(";")
    )
    assert rejected_finding["state"] == "RESOLVED"
    assert any(e["state"] == "OPEN" for e in result.report["findings"] if e["kind"] == "UNMATCHED_ROW")
    dims = result.report["dimensions"]
    assert _open_classified(result.report) == dims["EXCEPTIONS"] + dims["CLASSIFICATION"]
    assert dims["CLASSIFICATION"] == 0
    assert len(result.history_rows) == 3  # one row per applied decision
    assert all(row["category_label"] == "OWNER" for row in result.history_rows)

    # SAME_TXN: the group is CLASSIFIED, counts toward CLASSIFICATION, and the
    # invariant still holds.
    decisions = [xdecision("RUN1", "DUPLICATE_GROUP", dup_id, "SAME_TXN")]
    result = build_review(review_setup("ST02", decisions=decisions))
    entries = {e["finding_id"]: e for e in result.report["findings"]}
    assert entries[dup_finding["finding_id"]]["state"] == "CLASSIFIED"
    assert "correcting" in entries[dup_finding["finding_id"]]["reason"]
    dims = result.report["dimensions"]
    assert dims["CLASSIFICATION"] == 1
    assert _open_classified(result.report) == dims["EXCEPTIONS"] + dims["CLASSIFICATION"]

    # Template mode: the invariant holds with nothing decided.
    result = build_review(review_setup("ST02"))
    dims = result.report["dimensions"]
    assert _open_classified(result.report) == dims["EXCEPTIONS"] + dims["CLASSIFICATION"]
    assert dims["EXCEPTIONS"] == 12  # 7 unmatched rows + 3 candidates + 1 hint + 1 group


def test_K1_same_txn_resolves_with_journal() -> None:
    """SAME_TXN on a DUPLICATE_GROUP becomes RESOLVED, not CLASSIFIED, when the
    decision carries a journal_id that exists in this run's ledger workbook and
    an evidence_ref (the LEDGER_ERROR rule). Without both it stays CLASSIFIED."""
    inputs0 = review_setup("ST02")
    dup_finding = next(r for r in inputs0.findings_rows if r["kind"] == "DUPLICATE_GROUP")
    dup_id = dup_finding["duplicate_ids"].split(";")[0]

    # journal in workbook + evidence -> RESOLVED.
    decisions = [
        xdecision(
            "RUN1", "DUPLICATE_GROUP", dup_id, "SAME_TXN",
            journal="J-150", evidence="synthetic correcting journal",
        )
    ]
    result = build_review(review_setup("ST02", decisions=decisions, journal_ids={"J-150"}))
    entries = {e["finding_id"]: e for e in result.report["findings"]}
    entry = entries[dup_finding["finding_id"]]
    assert entry["state"] == "RESOLVED"
    assert "J-150" in entry["reason"]
    dims = result.report["dimensions"]
    assert dims["CLASSIFICATION"] == 0
    assert _open_classified(result.report) == dims["EXCEPTIONS"] + dims["CLASSIFICATION"]
    assert len(result.history_rows) == 1
    assert result.history_rows[0]["status"] == "RESOLVED"

    # Missing evidence -> CLASSIFIED, even with a valid journal.
    decisions = [
        xdecision("RUN1", "DUPLICATE_GROUP", dup_id, "SAME_TXN", journal="J-150")
    ]
    result = build_review(review_setup("ST02", decisions=decisions, journal_ids={"J-150"}))
    entries = {e["finding_id"]: e for e in result.report["findings"]}
    assert entries[dup_finding["finding_id"]]["state"] == "CLASSIFIED"
    dims = result.report["dimensions"]
    assert dims["CLASSIFICATION"] == 1
    assert _open_classified(result.report) == dims["EXCEPTIONS"] + dims["CLASSIFICATION"]
    assert result.history_rows[0]["status"] == "CLASSIFIED"

    # Evidence but the journal is not in this run's workbook -> CLASSIFIED.
    decisions = [
        xdecision(
            "RUN1", "DUPLICATE_GROUP", dup_id, "SAME_TXN",
            journal="J-999", evidence="synthetic correcting journal",
        )
    ]
    result = build_review(review_setup("ST02", decisions=decisions, journal_ids={"J-150"}))
    entries = {e["finding_id"]: e for e in result.report["findings"]}
    assert entries[dup_finding["finding_id"]]["state"] == "CLASSIFIED"
    assert result.report["dimensions"]["CLASSIFICATION"] == 1


def test_K1_history_byte_identical_and_console_hash_once(
    fixtures: FixtureBundle, ledger_fixtures: LedgerFixtureBundle, tmp_path: Path
) -> None:
    """End to end: decisions append state rows after the prior history
    byte-identically, and the console prints each output hash exactly once."""
    out_root = tmp_path / "runs"
    exit_code, manifest = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=out_root,
        ledger=ledger_fixtures.clean_xlsx,
        currency_decl=fixtures.currency_decl,
    )
    assert exit_code == 1
    run1_dir = out_root / manifest["run_id"]
    run1_history = (run1_dir / "06_findings" / "findings_history.csv").read_bytes()
    assert run1_history  # the run's own findings rows exist even before stage 09

    import csv as _csv

    with (run1_dir / "06_findings" / "findings.csv").open("r", encoding="utf-8", newline="") as handle:
        finding_row = next(r for r in _csv.DictReader(handle) if r["kind"] == "UNMATCHED_ROW")
    decisions = tmp_path / "decisions.csv"
    write_csv(
        decisions,
        list(DECISION_COLUMNS),
        [
            xdecision(
                manifest["run_id"],
                "FINDING",
                finding_row["finding_id"],
                "CLASSIFY",
                category="OUTSTANDING_PAYMENT",
                evidence="synthetic owner evidence",
            )
        ],
    )
    prior = tmp_path / "prior_findings.csv"
    prior.write_bytes(run1_history)
    exit2, manifest2 = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=out_root,
        ledger=ledger_fixtures.clean_xlsx,
        currency_decl=fixtures.currency_decl,
        prior_findings=prior,
        decisions=decisions,
    )
    assert exit2 == 1
    run2_dir = out_root / manifest2["run_id"]
    run2_history = (run2_dir / "06_findings" / "findings_history.csv").read_bytes()
    assert run2_history.startswith(run1_history)
    # The prior rows stay byte-identical; the owner's decision is appended last.
    last_line = run2_history.decode("utf-8").splitlines()[-1]
    assert finding_row["finding_id"] in last_line
    assert ",RESOLVED," in last_line
    assert "OWNER" in last_line

    out_lines = build_console_lines(run2_dir, manifest2)
    hash_lines = [line for line in out_lines if line.startswith("  ") and ": " in line]
    paths = [line.split(":", 1)[0].strip() for line in hash_lines]
    assert len(paths) == len(set(paths)), "each output hash line prints once"


# J12 ------------------------------------------------------------------------


def test_J12_template_carries_row_numbers_and_descriptions() -> None:
    """Owner fix (OD-99): every template line names the rows it refers to,
    with their descriptions — CANDIDATE lines both sides, FINDING lines their
    own row, DUPLICATE_GROUP lines all members joined ' || '. Descriptions are
    K13-masked (long digit runs and IBANs become [#])."""
    inputs = review_setup("ST02")
    bank, ledger = case_rows("ST02")
    inputs.bank_descriptions = {int(r["row_no"]): r["description_raw"] for r in bank}
    inputs.ledger_details = {
        int(r["row_no"]): (r["gl_sheet_row"], r["description_raw"]) for r in ledger
    }
    # A statement description carrying an account-like digit run is masked.
    long_run = "7" * 12
    inputs.bank_descriptions[3] = f"FEE ACCT {long_run} SYN"
    template = build_template(inputs)
    by_id = {row["item_id"]: row for row in template}

    # CANDIDATE line (the G05 C1 candidate on rows 2): both sides shown.
    cand = next(r for r in template if r["item_type"] == "CANDIDATE" and r["candidate_kinds"] == "C1")
    assert cand["bank_row_no"] == "2"
    assert cand["bank_description"] == "SYNTHETIC CHEQUE PAYMENT"
    assert cand["ledger_gl_row"] == "6"
    assert cand["ledger_description"] == "SYNTHETIC LEDGER CHEQUE"

    # FINDING lines: their own row only, with the description of that row.
    bank_finding = finding_by_row(inputs.findings_rows, "bank", 3)
    line = by_id[bank_finding["finding_id"]]
    assert line["item_type"] == "FINDING"
    assert line["bank_row_no"] == "3"
    assert line["bank_description"] == "FEE ACCT [#] SYN"
    assert line["ledger_gl_row"] == ""
    assert line["ledger_description"] == ""
    ledger_finding = finding_by_row(inputs.findings_rows, "ledger", 3)
    line = by_id[ledger_finding["finding_id"]]
    assert line["bank_row_no"] == ""
    assert line["bank_description"] == ""
    assert line["ledger_gl_row"] == "7"
    assert line["ledger_description"] == "SYNTHETIC LEDGER SECOND CHEQUE"

    # HINT lines: the near-miss pair, both sides.
    hint = next(r for r in template if r["item_type"] == "HINT")
    assert hint["bank_row_no"] == "3"
    assert hint["bank_description"] == "FEE ACCT [#] SYN"
    assert hint["ledger_gl_row"] == "7"
    assert hint["ledger_description"] == "SYNTHETIC LEDGER SECOND CHEQUE"

    # DUPLICATE_GROUP lines: all members joined with ' || '. The G13 D1 group
    # holds bank rows 4 and 5; ledger row 4 sits under its C4 candidates.
    dup = next(r for r in template if r["item_type"] == "DUPLICATE_GROUP")
    assert dup["bank_row_no"] == "4;5"
    assert dup["bank_description"] == "POS PURCHASE || POS PURCHASE"
    assert dup["ledger_gl_row"] == ""
    assert dup["ledger_description"] == ""
    c4 = [r for r in template if r["item_type"] == "CANDIDATE" and r["candidate_kinds"] == "C4"]
    assert len(c4) == 2
    assert {r["bank_row_no"] for r in c4} == {"4", "5"}
    assert all(r["ledger_gl_row"] == "14" for r in c4)
    assert all(r["ledger_description"] == "POS PURCHASE LEDGER" for r in c4)


def test_J12b_template_descriptions_match_source_files(
    fixtures: FixtureBundle, ledger_fixtures: LedgerFixtureBundle, tmp_path: Path
) -> None:
    """End to end: the run-1 template's bank_row_no/bank_description come from
    02_extract/bank_statement.csv and its ledger_gl_row/ledger_description from
    03_convert/ledger_bank.csv, for every line and every referred row."""
    exit_code, manifest = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=tmp_path / "runs",
        ledger=ledger_fixtures.clean_xlsx,
        currency_decl=fixtures.currency_decl,
    )
    assert exit_code == 1
    run_dir = tmp_path / "runs" / manifest["run_id"]

    import csv as _csv

    with (run_dir / "09_owner_review" / "review_template.csv").open("r", encoding="utf-8", newline="") as handle:
        template = list(_csv.DictReader(handle))
    assert template
    with (run_dir / "02_extract" / "bank_statement.csv").open("r", encoding="utf-8", newline="") as handle:
        bank_desc = {int(r["row_no"]): r["description_raw"] for r in _csv.DictReader(handle)}
    with (run_dir / "03_convert" / "ledger_bank.csv").open("r", encoding="utf-8", newline="") as handle:
        ledger_by_gl = {
            r["gl_sheet_row"]: r["description_raw"] for r in _csv.DictReader(handle) if r.get("gl_sheet_row")
        }

    from hmb_engine.util import mask_narration

    for line in template:
        # Every line refers to at least one row, on one side or both.
        assert line["bank_row_no"] or line["ledger_gl_row"], line
        if line["bank_row_no"]:
            descs = [mask_narration(bank_desc[int(n)]) for n in line["bank_row_no"].split(";")]
            assert line["bank_description"] == " || ".join(d for d in descs if d), line
        else:
            assert line["bank_description"] == ""
        if line["ledger_gl_row"]:
            descs = [mask_narration(ledger_by_gl[gl]) for gl in line["ledger_gl_row"].split(";")]
            assert line["ledger_description"] == " || ".join(d for d in descs if d), line
        else:
            assert line["ledger_description"] == ""
