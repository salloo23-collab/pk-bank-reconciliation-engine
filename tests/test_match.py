"""Stage 05 golden tests F1-F13 (TASK_F_KIMI.md).

Stage 05 part only; headline / findings count / statement difference are stage
06/07 concerns: DEFERRED_TO_07 in every docstring below.

Register-vs-amendment note (recorded, not a silent deviation): the amended D1
(OD-42/45, task PD-08) links any same-day/same-amount/same-direction rows when
at least one reference is blank, and description_raw is not part of the key.
Under it, G11's two blank-ref ledger rows and L11's two '555' ledger rows form
D1 groups; the register rows predate the amendment and do not mention them.
"""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from typing import Any

import pytest

from hmb_engine.gate import check_predecessor, recheck_run, verify_log_chain
from hmb_engine.match import run_matching, run_matching_in_run
from hmb_engine.pipeline import build_console_lines, execute_run
from hmb_engine.util import sha256_file, write_csv
from tests.fixtures_match import (
    assert_no_cross_direction,
    assert_no_likely_variant,
    assert_partition,
    case_rows,
    decision_row,
)
from tests.fixtures_validate import create_base_run
from tests.fixtures_ledger import LedgerFixtureBundle, generate_ledger_fixtures
from tests.test_extract_and_layout import assert_no_long_digits


@pytest.fixture(scope="session")
def ledger_fixtures(fixtures: Any, tmp_path_factory: pytest.TempPathFactory) -> LedgerFixtureBundle:
    folder = tmp_path_factory.mktemp("synthetic_match_ledgers")
    return generate_ledger_fixtures(folder, oct_rows=fixtures.expected_rows, opening=fixtures.opening)


def run_case(case: str, **kwargs: Any):
    bank, ledger = case_rows(case)
    result = run_matching(bank_rows=bank, ledger_rows=ledger, run_id="RUN1", **kwargs)
    assert result.status == "PASS", result.report
    assert_partition(result, bank, ledger)
    assert_no_cross_direction(result)
    assert_no_likely_variant(result)
    return result


def matched_kinds(result: Any) -> dict[str, int]:
    return result.report["counts"]["matches"]


def test_F1_g01_clean_exact_matches() -> None:
    """G01: 3 AUTO_MATCH, no candidates or hints. DEFERRED_TO_07: headline, findings, difference."""
    result = run_case("G01")
    assert matched_kinds(result) == {"AUTO_MATCH": 3, "HUMAN_CONFIRMED": 0, "HUMAN_CONFIRMED_SPLIT": 0}
    assert result.report["counts"]["candidates"] == {"C1": 0, "C3": 0, "C4": 0, "C5": 0, "C6": 0}
    assert result.report["counts"]["hints"] == {"H1": 0, "H2": 0, "H3": 0}
    assert result.report["counts"]["duplicates"] == {"D1": 0, "D2": 0}
    auto = [m for m in result.matches_rows if m["match_kind"] == "AUTO_MATCH"]
    assert {(m["bank_row_no"], m["ledger_row_no"]) for m in auto} == {("1", "1"), ("2", "2"), ("3", "3")}


@pytest.mark.parametrize(
    ("case", "hint_kind", "gap", "signed", "absolute"),
    [
        ("G05", None, 2, None, None),  # C1 DATE_GAP, gap 2
        ("G06", "H2", 6, None, None),  # H2 DATE_FAR, gap 6
        ("G09", "H1", 0, "-0.01", "0.01"),  # H1 AMOUNT_NEAR_MISS
        ("G10", "H3", 0, None, None),  # H3 DIRECTION_CONFLICT
    ],
)
def test_F2_date_gap_and_hints(
    case: str, hint_kind: str | None, gap: int, signed: str | None, absolute: str | None
) -> None:
    """G05/G06/G09/G10: C1 (gap 2); H2 (gap 6); H1 (-0.01/0.01); H3; affected rows stay unmatched. DEFERRED_TO_07."""
    result = run_case(case)
    assert matched_kinds(result)["AUTO_MATCH"] == 2

    def unmatched_rows(side: str) -> set[int]:
        matched = {int(m[f"{side}_row_no"]) for m in result.matches_rows}
        return set(range(1, 4)) - matched

    if case == "G05":
        c1 = [c for c in result.candidates if c.kind == "C1"]
        assert len(c1) == 1
        assert abs((result._by_key[("bank", 2)].txn_date - result._by_key[("ledger", 2)].txn_date).days) == 2
        assert result.report["counts"]["hints"] == {"H1": 0, "H2": 0, "H3": 0}
        assert 2 in unmatched_rows("bank") and 2 in unmatched_rows("ledger")
        return

    assert result.report["counts"]["candidates"] == {"C1": 0, "C3": 0, "C4": 0, "C5": 0, "C6": 0}
    hints = result.hints
    assert len(hints) == 1
    hint = hints[0]
    assert hint.kind == hint_kind
    hint_row = result._hint_row(hint)
    assert int(hint_row["gap_days"]) == gap
    if signed is not None:
        assert hint_row["signed_difference"] == signed
        assert hint_row["absolute_difference"] == absolute
    bank_row = 3 if case in ("G09", "G10") else 2
    assert (hint.bank_row, hint.ledger_row) == (bank_row, bank_row)
    assert bank_row in unmatched_rows("bank") and bank_row in unmatched_rows("ledger")


@pytest.mark.parametrize("case", ["G07", "G08", "G21", "G22", "G33", "G34"])
def test_F3_c5_ref_differs_no_likely_variant(case: str) -> None:
    """G07/G08/G21/G22/G33/G34: 0 AUTO_MATCH for the pair, a C5 candidate, no LIKELY_VARIANT ever. DEFERRED_TO_07."""
    result = run_case(case)
    assert matched_kinds(result)["AUTO_MATCH"] == 2
    c5 = [c for c in result.candidates if c.kind == "C5"]
    assert len(c5) == 1, [c.kind for c in result.candidates]
    assert c5[0].bank_rows == [3] and c5[0].ledger_rows == [3]
    auto_pairs = {(m["bank_row_no"], m["ledger_row_no"]) for m in result.matches_rows}
    assert ("3", "3") not in auto_pairs
    for c in result.candidates:
        assert "LIKELY_VARIANT" not in c.labels
    if case == "G34":
        b = result._by_key[("bank", 3)]
        l = result._by_key[("ledger", 3)]
        assert b.reference_raw == l.reference_raw and b.reference_type != l.reference_type


def test_F4_g11_g12_blank_ref_candidates() -> None:
    """G11: 2 C3 AMBIGUOUS; G12: 1 C3 unique. DEFERRED_TO_07.

    Amendment note: under amended D1, G11's two blank-ref ledger rows also form a
    D1 group (descriptions 'Fuel'/'Diesel' do not break the link); that does not
    change the C3 candidate set. G12 has one row per side, so no D1 group.
    """
    g11 = run_case("G11")
    assert matched_kinds(g11)["AUTO_MATCH"] == 3
    c3 = [c for c in g11.candidates if c.kind == "C3"]
    assert len(c3) == 2
    assert all(c.labels == ["AMBIGUOUS"] for c in c3)
    assert g11.report["counts"]["duplicates"]["D1"] == 1  # amended-D1 consequence, see module note
    dup_members = [r for _i, k, members in g11.duplicate_groups if k == "D1" for r in members]
    assert sorted(r.row_no for r in dup_members) == [4, 5]
    assert all(r.side == "ledger" for r in dup_members)

    g12 = run_case("G12")
    assert matched_kinds(g12)["AUTO_MATCH"] == 3
    c3 = [c for c in g12.candidates if c.kind == "C3"]
    assert len(c3) == 1
    assert c3[0].labels == []
    assert g12.report["counts"]["duplicates"] == {"D1": 0, "D2": 0}


def test_F5_g13_g27_g35_duplicates() -> None:
    """G13: D1 group of 2, 2 C4 AMBIGUOUS; G27: D2, C4 + C1 AMBIGUOUS; G35: D2, C4 unique, H2. DEFERRED_TO_07.

    0 rows deleted in all three: partition check plus duplicate member rows all
    still present in outputs.
    """
    g13 = run_case("G13")
    assert matched_kinds(g13)["AUTO_MATCH"] == 3
    assert g13.report["counts"]["duplicates"] == {"D1": 1, "D2": 0}
    dup_members = [r.row_no for _i, k, members in g13.duplicate_groups if k == "D1" for r in members]
    assert sorted(dup_members) == [4, 5]
    c4 = [c for c in g13.candidates if c.kind == "C4"]
    assert len(c4) == 2
    assert all(c.labels == ["AMBIGUOUS"] for c in c4)
    assert {tuple(c.bank_rows) for c in c4} == {(4,), (5,)}

    g27 = run_case("G27")
    assert g27.report["counts"]["duplicates"] == {"D1": 0, "D2": 1}
    dup_members = [r.row_no for _i, k, members in g27.duplicate_groups if k == "D2" for r in members]
    assert sorted(dup_members) == [4, 5]
    assert matched_kinds(g27)["AUTO_MATCH"] == 3
    c4 = [c for c in g27.candidates if c.kind == "C4"]
    c1 = [c for c in g27.candidates if c.kind == "C1"]
    assert len(c4) == 1 and c4[0].bank_rows == [4]
    assert len(c1) == 1 and c1[0].bank_rows == [5]
    assert c4[0].labels == ["AMBIGUOUS"] and c1[0].labels == ["AMBIGUOUS"]

    g35 = run_case("G35")
    assert g35.report["counts"]["duplicates"] == {"D1": 0, "D2": 1}
    assert matched_kinds(g35)["AUTO_MATCH"] == 3
    c4 = [c for c in g35.candidates if c.kind == "C4"]
    assert len(c4) == 1 and c4[0].labels == []
    hints = g35.hints
    assert len(hints) == 1 and hints[0].kind == "H2"
    assert hints[0].bank_row == 5 and hints[0].ledger_row == 4


def test_F6_amended_d1_groups() -> None:
    """Amended D1 (OD-42/45): (a) blank double posting, descriptions differ by one trailing space -> one D1 group;
    (b) POS55 + blank same day, ledger POS55 -> one D1 group, 0 AUTO_MATCH;
    (c) CHQ101 / blank / CHQ102 same day OUT 2,000.00 -> one D1 group of 3, 0 AUTO_MATCH. DEFERRED_TO_07."""
    f6a = run_case("F6A")
    assert f6a.report["counts"]["duplicates"] == {"D1": 1, "D2": 0}
    members = [r.row_no for _i, k, ms in f6a.duplicate_groups if k == "D1" for r in ms]
    assert sorted(members) == [4, 5]
    descs = [result_desc for result_desc in (f6a._by_key[("bank", 4)].description_raw, f6a._by_key[("bank", 5)].description_raw)]
    assert descs[0] != descs[1]  # differ by the trailing space; still one group

    f6b = run_case("F6B")
    assert f6b.report["counts"]["duplicates"] == {"D1": 1, "D2": 0}
    members = [r.row_no for _i, k, ms in f6b.duplicate_groups if k == "D1" for r in ms]
    assert sorted(members) == [4, 5]
    assert matched_kinds(f6b)["AUTO_MATCH"] == 3  # ledger POS55 cannot auto-match (bank rows flagged)

    f6c = run_case("F6C")
    assert f6c.report["counts"]["duplicates"] == {"D1": 1, "D2": 0}
    members = [r.row_no for _i, k, ms in f6c.duplicate_groups if k == "D1" for r in ms]
    assert sorted(members) == [4, 5, 6]  # blank row bridges CHQ101 and CHQ102
    assert matched_kinds(f6c)["AUTO_MATCH"] == 3
    assert {r.reference_raw for r in (f6c._by_key[("bank", 4)], f6c._by_key[("bank", 6)])} == {"CHQ101", "CHQ102"}


def test_F7_g36_without_bad_rule_blank_ledger_refs() -> None:
    """G36 without the bad rule: ledger references blank -> 0 AUTO_MATCH, C3 candidates. DEFERRED_TO_07."""
    result = run_case("G36_NO_RULE")
    assert matched_kinds(result)["AUTO_MATCH"] == 0
    c3 = [c for c in result.candidates if c.kind == "C3"]
    assert len(c3) == 3
    assert {tuple(c.bank_rows) for c in c3} == {(1,), (2,), (3,)}


def test_F7b_reference_type_not_approved_is_integrity_breach() -> None:
    """A row whose reference_type is not on its source's approved list -> stage 05 FAIL, exit 1. DEFERRED_TO_07."""
    bank, ledger = case_rows("G01")
    bank[2]["reference_type"] = "JOURNAL_ID"
    result = run_matching(bank_rows=bank, ledger_rows=ledger, run_id="RUN1")
    assert result.status == "FAIL"
    assert result.failure_code == "REFERENCE_TYPE_NOT_APPROVED"
    assert result.exit_code == 1
    assert result.report["integrity"]["reference_type_breaches"] == [
        {"side": "bank", "row_no": 3, "reference_type": "JOURNAL_ID"}
    ]


def test_F8_l10_l11_extracted_references() -> None:
    """L10: 0 AUTO_MATCH, candidate REF_SUPPORTED. L11: 0 AUTO_MATCH, QUOTED_OTHER never REF_SUPPORTED. DEFERRED_TO_07."""
    l10 = run_case("L10")
    assert matched_kinds(l10)["AUTO_MATCH"] == 2
    supported = [c for c in l10.candidates if "REF_SUPPORTED" in c.labels]
    assert len(supported) == 1
    assert supported[0].labels == ["REF_SUPPORTED"]  # single candidate on both rows: not AMBIGUOUS
    b = l10._by_key[("bank", 3)]
    l = l10._by_key[("ledger", 3)]
    assert b.reference_origin == "EXTRACTED" and l.reference_origin == "EXTRACTED"

    l11 = run_case("L11")
    assert matched_kinds(l11)["AUTO_MATCH"] == 2
    by_label = {}
    for c in l11.candidates:
        if c.bank_rows == [3] and c.kind == "C1":
            by_label[c.ledger_rows[0]] = c.labels
    assert by_label[4] == ["AMBIGUOUS"]  # QUOTED_OTHER: REF_SUPPORTED must not appear
    assert by_label[5] == ["AMBIGUOUS", "REF_SUPPORTED"]
    quoted = l11._by_key[("ledger", 4)]
    assert quoted.reference_relation == "QUOTED_OTHER"


def _run1_and_decide(case: str, kind: str):
    bank, ledger = case_rows(case)
    run1 = run_matching(bank_rows=bank, ledger_rows=ledger, run_id="RUN1")
    target = [c for c in run1.candidates if c.kind == kind]
    assert len(target) == 1
    candidate = target[0]
    decisions = [decision_row("RUN1", candidate.candidate_id)]
    run2 = run_matching(
        bank_rows=bank,
        ledger_rows=ledger,
        run_id="RUN2",
        decisions=decisions,
        prior_candidate_index={"RUN1": {c.candidate_id for c in run1.candidates}},
        prior_row_hashes={"RUN1": run1.report["row_hashes"]},
    )
    return run1, candidate, run2


def test_F9_g24_g39_owner_accepts() -> None:
    """G24: ACCEPT C1 -> HUMAN_CONFIRMED, reported apart from AUTO_MATCH. G39: ACCEPT C6 -> HUMAN_CONFIRMED_SPLIT. DEFERRED_TO_07."""
    _run1, candidate, run2 = _run1_and_decide("G05", "C1")
    assert run2.status == "PASS"
    assert matched_kinds(run2) == {"AUTO_MATCH": 2, "HUMAN_CONFIRMED": 1, "HUMAN_CONFIRMED_SPLIT": 0}
    human = [m for m in run2.matches_rows if m["match_kind"] == "HUMAN_CONFIRMED"]
    assert len(human) == 1
    assert human[0]["candidate_id"] == candidate.candidate_id
    assert human[0]["evidence_note"] == "synthetic evidence"
    assert human[0]["bank_row_no"] == "2" and human[0]["ledger_row_no"] == "2"
    assert run2.report["decisions"]["status"] == "APPLIED"

    _run1, candidate, run2 = _run1_and_decide("G39", "C6")
    assert run2.status == "PASS"
    assert matched_kinds(run2) == {"AUTO_MATCH": 3, "HUMAN_CONFIRMED": 0, "HUMAN_CONFIRMED_SPLIT": 2}
    assert run2.report["counts"]["human_confirmed_split_groups"] == 1
    split = [m for m in run2.matches_rows if m["match_kind"] == "HUMAN_CONFIRMED_SPLIT"]
    assert {m["candidate_id"] for m in split} == {candidate.candidate_id}
    assert {(m["bank_row_no"], m["ledger_row_no"]) for m in split} == {("4", "4"), ("4", "5")}
    assert all(m["bank_amount"] == "-4035.00" for m in split)


def _rejected(run2: Any) -> None:
    assert run2.status == "FAIL"
    assert run2.failure_code == "DECISIONS_INVALID"
    assert run2.exit_code == 2
    assert run2.report["decisions"]["status"] == "REJECTED"
    assert matched_kinds(run2)["HUMAN_CONFIRMED"] == 0
    assert matched_kinds(run2)["HUMAN_CONFIRMED_SPLIT"] == 0


def test_F10_g26_unequal_pair_rejected() -> None:
    """G26: ACCEPT of the H1 near-miss pair -> whole file rejected, nothing applied. DEFERRED_TO_07."""
    bank, ledger = case_rows("G09")
    run1 = run_matching(bank_rows=bank, ledger_rows=ledger, run_id="RUN1")
    # The owner tries to accept the H1 near-miss pair: no candidate id exists for it,
    # so the decision names a fabricated candidate id from RUN1.
    fabricated = "C3-" + "0" * 16
    run2 = run_matching(
        bank_rows=bank,
        ledger_rows=ledger,
        run_id="RUN2",
        decisions=[decision_row("RUN1", fabricated)],
        prior_candidate_index={"RUN1": {fabricated}},
        prior_row_hashes={"RUN1": run1.report["row_hashes"]},
    )
    _rejected(run2)
    assert run2.report["unmatched"] == {"bank": 1, "ledger": 1}  # nothing applied


def test_F10_decision_rejection_cases() -> None:
    """Each of: direction mismatch, currency mismatch, candidate_id from another run, changed row hash,
    row already matched, ACCEPT of a hint -> DECISIONS_INVALID, exit 2, nothing applied. DEFERRED_TO_07."""
    bank, ledger = case_rows("G05")
    run1 = run_matching(bank_rows=bank, ledger_rows=ledger, run_id="RUN1")
    c1 = [c for c in run1.candidates if c.kind == "C1"][0]

    # direction mismatch: flip the ledger row sign in run 2
    flipped = [dict(r) for r in ledger]
    flipped[1]["canonical_amount"] = "20000.00"
    flipped[1]["debit"] = "20000.00"
    flipped[1]["debit_raw"] = "20000.00"
    flipped[1]["credit"] = "0.00"
    flipped[1]["credit_raw"] = ""
    run2 = run_matching(
        bank_rows=bank,
        ledger_rows=flipped,
        run_id="RUN2",
        decisions=[decision_row("RUN1", c1.candidate_id)],
        prior_candidate_index={"RUN1": {c1.candidate_id}},
        prior_row_hashes={"RUN1": run1.report["row_hashes"]},
    )
    _rejected(run2)

    # currency mismatch
    run2 = run_matching(
        bank_rows=bank,
        ledger_rows=ledger,
        run_id="RUN2",
        decisions=[decision_row("RUN1", c1.candidate_id)],
        prior_candidate_index={"RUN1": {c1.candidate_id}},
        prior_row_hashes={"RUN1": run1.report["row_hashes"]},
        ledger_currency="USD",
    )
    _rejected(run2)

    # candidate_id from another run
    run2 = run_matching(
        bank_rows=bank,
        ledger_rows=ledger,
        run_id="RUN2",
        decisions=[decision_row("RUN_OTHER", c1.candidate_id)],
        prior_candidate_index={"RUN1": {c1.candidate_id}},
        prior_row_hashes={"RUN1": run1.report["row_hashes"]},
    )
    _rejected(run2)

    # changed row hash
    changed = [dict(r) for r in ledger]
    changed[1]["description_raw"] = "CHANGED DESCRIPTION"
    run2 = run_matching(
        bank_rows=bank,
        ledger_rows=changed,
        run_id="RUN2",
        decisions=[decision_row("RUN1", c1.candidate_id)],
        prior_candidate_index={"RUN1": {c1.candidate_id}},
        prior_row_hashes={"RUN1": run1.report["row_hashes"]},
    )
    _rejected(run2)

    # row already matched: accept both G11 C3 candidates (they share bank row 4)
    bank11, ledger11 = case_rows("G11")
    run1b = run_matching(bank_rows=bank11, ledger_rows=ledger11, run_id="RUN1")
    c3 = [c for c in run1b.candidates if c.kind == "C3"]
    assert len(c3) == 2
    run2 = run_matching(
        bank_rows=bank11,
        ledger_rows=ledger11,
        run_id="RUN2",
        decisions=[decision_row("RUN1", c.candidate_id) for c in c3],
        prior_candidate_index={"RUN1": {c.candidate_id for c in run1b.candidates}},
        prior_row_hashes={"RUN1": run1b.report["row_hashes"]},
    )
    _rejected(run2)
    assert matched_kinds(run2)["HUMAN_CONFIRMED"] == 0

    # ACCEPT of a hint: hint ids are never in the candidate index... even if the owner
    # fabricates one and names a real prior run, the id is not a candidate of that run.
    bank09, ledger09 = case_rows("G09")
    run1c = run_matching(bank_rows=bank09, ledger_rows=ledger09, run_id="RUN1")
    hint_id = "H1-" + "0123" + "456789" + "abcdef"
    run2 = run_matching(
        bank_rows=bank09,
        ledger_rows=ledger09,
        run_id="RUN2",
        decisions=[decision_row("RUN1", hint_id)],
        prior_candidate_index={"RUN1": {hint_id}},
        prior_row_hashes={"RUN1": run1c.report["row_hashes"]},
    )
    _rejected(run2)

    # G39 4,034.99 version: parts changed so they no longer sum to the whole
    bank39, ledger39 = case_rows("G39")
    run1d = run_matching(bank_rows=bank39, ledger_rows=ledger39, run_id="RUN1")
    c6 = [c for c in run1d.candidates if c.kind == "C6"][0]
    changed39 = [dict(r) for r in ledger39]
    changed39[4]["canonical_amount"] = "-34.99"
    changed39[4]["credit"] = "34.99"
    changed39[4]["credit_raw"] = "34.99"
    run2 = run_matching(
        bank_rows=bank39,
        ledger_rows=changed39,
        run_id="RUN2",
        decisions=[decision_row("RUN1", c6.candidate_id)],
        prior_candidate_index={"RUN1": {c6.candidate_id}},
        prior_row_hashes={"RUN1": run1d.report["row_hashes"]},
    )
    _rejected(run2)
    assert matched_kinds(run2)["HUMAN_CONFIRMED_SPLIT"] == 0


def test_F11_determinism_and_partition() -> None:
    """Two runs on identical inputs give byte-identical outputs; partition holds in every test. DEFERRED_TO_07."""
    for case in ("G01", "G05", "G11", "G13", "G27", "G35", "G39", "F6C", "L11"):
        bank, ledger = case_rows(case)
        r1 = run_matching(bank_rows=bank, ledger_rows=ledger, run_id="RUNA")
        r2 = run_matching(bank_rows=bank, ledger_rows=ledger, run_id="RUNB")

        def dump(res: Any) -> dict[str, str]:
            out = {}
            for name, (cols, rows) in res.output_files.items():
                buffer = io.StringIO()
                writer = csv.DictWriter(buffer, fieldnames=cols, lineterminator="\n")
                writer.writeheader()
                writer.writerows(rows)
                out[name] = buffer.getvalue()
            return out

        assert dump(r1) == dump(r2), case
        assert_partition(r1, bank, ledger)
        assert_no_cross_direction(r1)


def test_F12_end_to_end_stage5_and_gates(fixtures: Any, ledger_fixtures: Any, tmp_path: Path) -> None:
    """End to end: BP-1-like PDF + ledger + currency declaration -> 05 PASS; a changed byte in a 03/04
    output blocks 05; 04 FAIL -> 05 NOT_RUN. DEFERRED_TO_07."""
    out_root = tmp_path / "runs"
    exit_code, manifest = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=out_root,
        ledger=ledger_fixtures.clean_xlsx,
        currency_decl=fixtures.currency_decl,
    )
    assert exit_code == 1  # stage 07 OPEN_ITEMS (PD-11)
    assert manifest["stages"]["05_match"]["status"] == "PASS"
    run_dir = out_root / manifest["run_id"]
    for name in ("matches.csv", "candidates.csv", "hints.csv", "duplicates.csv", "match_report.json"):
        assert (run_dir / "05_match" / name).is_file()
    assert recheck_run(run_dir)["status"] == "VALID"
    assert verify_log_chain(run_dir)[0]
    report = json.loads((run_dir / "05_match" / "match_report.json").read_text(encoding="utf-8"))
    assert report["integrity"]["partition"] == "PASS"

    # changed byte in a 04 output blocks 05
    target = run_dir / "04_validate" / "validation_report.json"
    original = target.read_bytes()
    try:
        with target.open("ab") as handle:
            handle.write(b" ")
        decision = check_predecessor(run_dir, "05_match")
        assert not decision.allowed
        assert decision.code == "OUTPUT_HASH_MISMATCH"
    finally:
        target.write_bytes(original)
    assert check_predecessor(run_dir, "05_match").allowed

    # changed byte in a 03 canonical output blocks 05
    target = run_dir / "03_convert" / "bank_canonical.csv"
    original = target.read_bytes()
    try:
        with target.open("ab") as handle:
            handle.write(b" ")
        decision = check_predecessor(run_dir, "05_match")
        assert not decision.allowed
        assert decision.code == "OUTPUT_HASH_MISMATCH"
    finally:
        target.write_bytes(original)

    # 03 FAIL -> 04 NOT_RUN and 05 NOT_RUN
    fail_code, fail_manifest = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=out_root,
        ledger=ledger_fixtures.ti_empty_xlsx,
        currency_decl=fixtures.currency_decl,
    )
    assert fail_code == 1
    assert fail_manifest["stages"]["03_convert"]["status"] == "FAIL"
    assert fail_manifest["stages"]["04_validate"]["status"] == "NOT_RUN"
    assert fail_manifest["stages"]["05_match"]["status"] == "NOT_RUN"


def test_F12b_decisions_end_to_end(tmp_path: Path) -> None:
    """run_matching_in_run: decisions naming an unknown run are rejected whole (DECISIONS_INVALID);
    a valid ACCEPT from a prior run applies (HUMAN_CONFIRMED); intake copies and hashes the file. DEFERRED_TO_07."""
    from tests.fixtures_validate import read_csv_rows, write_csv_rows

    def shift_ledger_date(run_dir: Path) -> None:
        # G05 variant: ledger CHQ101 dated 2026-11-08 -> one C1 candidate in every run folder
        path = run_dir / "03_convert" / "ledger_canonical.csv"
        header, rows = read_csv_rows(path)
        rows[1]["txn_date"] = "2026-11-08"
        write_csv_rows(path, header, rows)

    out_root = tmp_path / "decisions_runs"
    run1_dir = create_base_run(out_root, "RUN1")
    shift_ledger_date(run1_dir)
    status1, _hashes1, report1 = run_matching_in_run(run_dir=run1_dir, run_id=run1_dir.name, out_root=out_root)
    assert status1 == "PASS"
    c1_id = report1["candidate_index"][run1_dir.name][0]

    bogus = tmp_path / "decisions_bogus.csv"
    write_csv(
        bogus,
        ["run_id", "candidate_id", "decision", "evidence_note", "decided_by", "decided_on"],
        [decision_row("NO_SUCH_RUN", "C3-" + "0123" + "456789" + "abcdef")],
    )
    run2_dir = create_base_run(out_root, "RUN2")
    shift_ledger_date(run2_dir)
    status2, _hashes2, report2 = run_matching_in_run(
        run_dir=run2_dir, run_id=run2_dir.name, out_root=out_root, decisions_path=bogus
    )
    assert status2 == "FAIL"
    assert report2["failure_code"] == "DECISIONS_INVALID"
    assert report2["decisions"]["status"] == "REJECTED"
    assert report2["counts"]["matches"]["HUMAN_CONFIRMED"] == 0

    # a valid ACCEPT from run 1 applies in run 2 (prior-run index scan by folder name)
    accept = tmp_path / "decisions_accept.csv"
    write_csv(
        accept,
        ["run_id", "candidate_id", "decision", "evidence_note", "decided_by", "decided_on"],
        [decision_row(run1_dir.name, c1_id)],
    )
    run3_dir = create_base_run(out_root, "RUN3")
    shift_ledger_date(run3_dir)
    status3, _hashes3, report3 = run_matching_in_run(
        run_dir=run3_dir, run_id=run3_dir.name, out_root=out_root, decisions_path=accept
    )
    assert status3 == "PASS"
    assert report3["decisions"]["status"] == "APPLIED"
    assert report3["decisions"]["accepted"] == 1
    assert report3["counts"]["matches"]["HUMAN_CONFIRMED"] == 1
    assert report3["counts"]["matches"]["AUTO_MATCH"] == 2

    # an empty decisions file leaves the run PASS with nothing applied
    empty = tmp_path / "decisions_empty.csv"
    write_csv(empty, ["run_id", "candidate_id", "decision", "evidence_note", "decided_by", "decided_on"], [])
    run4_dir = create_base_run(out_root, "RUN4")
    shift_ledger_date(run4_dir)
    status4, _hashes4, report4 = run_matching_in_run(
        run_dir=run4_dir, run_id=run4_dir.name, out_root=out_root, decisions_path=empty
    )
    assert status4 == "PASS"
    assert report4["decisions"]["status"] == "APPLIED"
    assert report4["decisions"]["accepted"] == 0

    # intake copies the decisions file and records its hash (CSV source: no PDF checks)
    from hmb_engine.intake import run_intake

    decisions_record = tmp_path / "owner_decisions.csv"
    write_csv(
        decisions_record,
        ["run_id", "candidate_id", "decision", "evidence_note", "decided_by", "decided_on"],
        [],
    )
    source_csv = tmp_path / "source.csv"
    write_csv(source_csv, ["Date", "Particulars", "Debit", "Credit", "Balance"], [])
    control_csv = tmp_path / "control_sheet.csv"
    from hmb_engine.util import write_text

    write_text(
        control_csv,
        "field,value,source\n"
        "period_start,2026-11-01,synthetic\n"
        "period_end,2026-11-30,synthetic\n"
        "opening_balance,100000.00,synthetic\n"
        "closing_balance,125000.00,synthetic\n"
        "row_count,0,synthetic\n"
        "debit_row_count,0,synthetic\n"
        "credit_row_count,0,synthetic\n"
        "total_debits,0.00,synthetic\n"
        "total_credits,0.00,synthetic\n"
        f"source_sha256,{sha256_file(source_csv)},synthetic\n"
        "signed_by,SYNTHETIC_OWNER,synthetic\n"
        "signed_on,2026-12-26,synthetic\n",
    )
    intake_dir = tmp_path / "intake_run"
    intake_dir.mkdir()
    manifest = run_intake(intake_dir, source_csv, control_csv, decisions_path=decisions_record)
    assert manifest["status"] == "PASS"
    record = next(item for item in manifest["files"] if item["role"] == "owner_decisions")
    assert record["sha256"] == sha256_file(intake_dir / "01_intake" / "inputs" / "decisions.csv")
    assert record["copy_path"] == "01_intake/inputs/decisions.csv"


def test_F13_console_and_outputs_masking(
    fixtures: Any, ledger_fixtures: Any, tmp_path: Path, monkeypatch: Any, capsys: Any
) -> None:
    """Console prints no rows; K13 masking holds for the new 05_match files. DEFERRED_TO_07."""
    from hmb_engine import pipeline as pipeline_module
    from hmb_engine.gate import load_run_manifest, save_run_manifest
    from hmb_engine.util import write_text

    secret_phrase = "SECRET_STAGE5_RAW_TOKEN"
    fake_account = str(7 * 10**13 + 99)

    def inject_secret(run_dir: Path) -> None:
        from tests.fixtures_validate import read_csv_rows

        path = run_dir / "03_convert" / "bank_canonical.csv"
        _header, rows = read_csv_rows(path)
        first_desc = rows[0]["description_raw"]
        assert first_desc and "," not in first_desc
        text = path.read_text(encoding="utf-8")
        write_text(path, text.replace(first_desc, f"{secret_phrase} ACCT {fake_account} {first_desc}", 1))

    real_run_conversion = pipeline_module.run_conversion

    def wrapper(**kwargs: Any) -> tuple[str, dict[str, str], dict[str, Any]]:
        status, hashes, report = real_run_conversion(**kwargs)
        run_dir: Path = kwargs["run_dir"]
        inject_secret(run_dir)
        for rel_path in list(hashes):
            hashes[rel_path] = sha256_file(run_dir / rel_path)
        manifest = load_run_manifest(run_dir)
        for stage in manifest["stages"].values():
            for rel_path in list(stage.get("outputs", {})):
                target = run_dir / rel_path
                if target.is_file():
                    stage["outputs"][rel_path] = sha256_file(target)
        save_run_manifest(run_dir, manifest)
        return status, hashes, report

    monkeypatch.setattr(pipeline_module, "run_conversion", wrapper)

    exit_code, manifest = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=tmp_path / "runs",
        ledger=ledger_fixtures.clean_xlsx,
        currency_decl=fixtures.currency_decl,
    )
    assert exit_code == 1  # stage 07 OPEN_ITEMS (PD-11)
    run_dir = tmp_path / "runs" / manifest["run_id"]

    for line in build_console_lines(run_dir, manifest):
        print(line)
    captured = capsys.readouterr()
    assert "05_match: PASS" in captured.out
    for name in ("matches.csv", "candidates.csv", "hints.csv", "duplicates.csv"):
        assert f"05_match/{name}" in captured.out  # hashes only
    assert secret_phrase not in captured.out
    assert fake_account not in captured.out
    assert_no_long_digits(captured.out)

    for name in ("matches.csv", "candidates.csv", "hints.csv", "duplicates.csv", "match_report.json"):
        text = (run_dir / "05_match" / name).read_text(encoding="utf-8")
        assert secret_phrase not in text
        assert fake_account not in text
        assert "description_raw" not in text
        assert_no_long_digits(text)
