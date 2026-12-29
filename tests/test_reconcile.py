"""Stage 07 reconciliation tests H1-H13 (TASK_H_KIMI.md).

Golden cases run at unit level on the register's base scenario B via
tests.fixtures_reconcile.unit_inputs (canonical + raw-beside-parsed + control
sheet built per case); end-to-end coverage runs the real pipeline on the
synthetic BP-1-like fixtures.
"""

from __future__ import annotations

import copy
import inspect
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

import hmb_engine.reconcile as reconcile
from hmb_engine.gate import check_predecessor, recheck_run, verify_log_chain
from hmb_engine.pipeline import build_console_lines, execute_run
from hmb_engine.reconcile import CfItem, build_reconciliation, compute_path_b_figures, parse_carried_forward
from hmb_engine.util import sha256_file, write_csv
from tests.fixtures_match import case_rows, decision_row
from tests.fixtures_reconcile import CASE_CLOSINGS, H3_CASES, g31_inputs, unit_inputs
from tests.test_extract_and_layout import assert_no_long_digits

ZERO = Decimal("0.00")


@pytest.fixture(scope="session")
def ledger_fixtures(fixtures: Any, tmp_path_factory: pytest.TempPathFactory) -> Any:
    from tests.fixtures_ledger import generate_ledger_fixtures

    folder = tmp_path_factory.mktemp("synthetic_reconcile_ledgers")
    return generate_ledger_fixtures(folder, oct_rows=fixtures.expected_rows, opening=fixtures.opening)


def run_case(case: str, **kwargs: Any) -> Any:
    inputs = unit_inputs(case, **kwargs)
    return build_reconciliation(inputs, "RUNH")


def controls_by_id(result: Any) -> dict[str, Any]:
    return {control.control_id: control for control in result.controls}


# H1 -------------------------------------------------------------------------


def test_H1_g01_balanced_ready_for_approval() -> None:
    """G01: MATH BALANCED, 0 findings, statement difference 0.00,
    READY_FOR_APPROVAL, exit 0."""
    result = run_case("G01")
    assert result.status == "PASS"
    assert result.math_status == "BALANCED"
    assert result.headline == "READY_FOR_APPROVAL"
    assert result.exit_code == 0
    assert all(control.status == "PASS" for control in result.controls)
    assert result.report["dimensions"] == {
        "INPUT": "ACCEPTED",
        "MATH": "BALANCED",
        "EXCEPTIONS": 0,
        "CLASSIFICATION": 0,
        "APPROVAL": "NONE",
    }
    assert result.report["totals"]["difference"] == "0.00"
    assert result.report["cf_supplied"] == "NO"
    assert "Difference: 0.00" in result.statement_md


# H2 -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("case", "category", "line"),
    [
        ("G02G", "bank:BANK_ITEM_NOT_IN_LEDGER", "2026-11-30 | -150.00 | bank row 4 | open"),
        ("G03G", "ledger:DEPOSIT_IN_TRANSIT", "2026-11-30 | 10,000.00 | ledger row 4 | open"),
        ("G04G", "ledger:OUTSTANDING_PAYMENT", "2026-11-29 | -7,500.00 | ledger row 4 | open"),
    ],
)
def test_H2_unmatched_item_category_identity(case: str, category: str, line: str) -> None:
    """G02/G03/G04: one unmatched item each, suggested category as stated,
    identity holds with difference 0.00, OPEN_ITEMS, exit 1."""
    result = run_case(case)
    assert result.math_status == "BALANCED"
    assert result.headline == "OPEN_ITEMS"
    assert result.exit_code == 1
    categories = result.report["categories"]
    assert list(categories) == [category]
    assert categories[category]["count"] == 1
    assert result.report["totals"]["difference"] == "0.00"
    assert line in result.statement_md
    assert result.report["exceptions"]["unmatched_rows_open"] == 1


# H3 -------------------------------------------------------------------------


@pytest.mark.parametrize("case", H3_CASES)
def test_H3_deferred_register_cases(case: str) -> None:
    """Stage-07 parts of G05-G13, G21, G22, G27, G33-G35, G39: every statement
    line and difference 0.00, headline OPEN_ITEMS, exit 1."""
    bank_closing, ledger_closing = CASE_CLOSINGS[case]
    result = run_case(case)
    assert result.math_status == "BALANCED", result.report["controls"]
    assert result.headline == "OPEN_ITEMS"
    assert result.exit_code == 1
    totals = result.report["totals"]
    assert totals["bank_closing"] == bank_closing
    assert totals["computed_ledger_closing"] == ledger_closing
    assert totals["ledger_closing"] == ledger_closing
    assert totals["difference"] == "0.00"
    md = result.statement_md
    assert f"Bank closing balance: {Decimal(bank_closing):,.2f}" in md
    assert f"= Computed ledger closing: {Decimal(ledger_closing):,.2f}" in md
    assert f"Ledger closing balance: {Decimal(ledger_closing):,.2f}" in md
    assert "Difference: 0.00" in md


# H4/H5/H6 -------------------------------------------------------------------


def test_H4_g14_running_balance_break() -> None:
    """G14: control 2 fails at the stated row; CONTROL_FAILURE, exit 3."""
    inputs = unit_inputs("G01")
    inputs.bank_statement[2]["stated_balance"] = "124000.00"
    result = build_reconciliation(inputs, "RUNH")
    c2 = controls_by_id(result)["C2"]
    assert c2.status == "FAIL"
    assert c2.figures["breaks"] == [{"row_no": "3", "expected": "125000.00", "printed": "124000.00"}]
    assert result.math_status == "NOT_BALANCED"
    assert result.headline == "CONTROL_FAILURE"
    assert result.exit_code == 3
    assert result.status == "FAIL"


def test_H5_g15_bank_does_not_foot() -> None:
    """G15: control 1 fails by 100.00; CONTROL_FAILURE, exit 3."""
    result = run_case("G01", bank_closing="125100.00", control_overrides={"closing_balance": Decimal("125000.00")})
    c1 = controls_by_id(result)["C1"]
    assert c1.status == "FAIL"
    assert c1.figures["computed_closing"] == "125000.00"
    assert c1.figures["stated_closing"] == "125100.00"
    assert c1.difference == Decimal("-100.00")
    assert result.headline == "CONTROL_FAILURE"
    assert result.exit_code == 3


def test_H6_g32_opening_disagreement_no_cf() -> None:
    """G32: control 6 fails by -1,000.00 with no CF list; CONTROL_FAILURE, exit 3."""
    result = run_case("G01", ledger_opening="99000.00", ledger_closing="124000.00")
    c6 = controls_by_id(result)["C6"]
    assert c6.status == "FAIL"
    assert c6.difference == Decimal("-1000.00")
    assert c6.figures == {
        "ledger_opening": "99000.00",
        "bank_opening": "100000.00",
        "difference_openings": "-1000.00",
        "cf_net": "0.00",
        "cf_items": 0,
    }
    assert result.report["cf_supplied"] == "NO"
    assert result.headline == "CONTROL_FAILURE"
    assert result.exit_code == 3


# H7 -------------------------------------------------------------------------


def test_H7_g31_carried_forward_clears() -> None:
    """G31: CHQ103 cleared against the CF item; identity 117,500.00 =
    117,500.00 + 7,500.00 + 0 + (-7,500.00); 0 open; READY_FOR_APPROVAL, exit 0."""
    inputs, cf_item = g31_inputs()
    result = build_reconciliation(inputs, "RUNH")
    assert result.math_status == "BALANCED", result.report["controls"]
    assert result.headline == "READY_FOR_APPROVAL"
    assert result.exit_code == 0
    assert result.report["cf_supplied"] == "YES"
    assert result.report["exceptions"] == {
        "unmatched_rows_open": 0,
        "candidates": 0,
        "hints": 0,
        "duplicate_groups": 0,
        "cf_cleared": 1,
        "cf_uncleared": 0,
    }
    totals = result.report["totals"]
    assert totals["unmatched_bank"] == "-7500.00"
    assert totals["unmatched_ledger"] == "0.00"
    assert totals["cf_net"] == "-7500.00"
    assert totals["computed_ledger_closing"] == "117500.00"
    assert totals["difference"] == "0.00"
    assert result.report["cf_items"] == [
        {
            "item_id": "CF-1",
            "side": "LEDGER",
            "txn_date": "2026-11-29",
            "amount": "-7500.00",
            "category": "OUTSTANDING_PAYMENT",
            "cleared": True,
            "cleared_by_row": "bank row 1",
        }
    ]
    assert "CF-1 | 2026-11-29 | -7,500.00 | OUTSTANDING_PAYMENT | CLEARED (bank row 1)" in result.statement_md

    # The cleared row stays listed (as cleared) and offsets its CF line.
    assert "2026-12-03 | -7,500.00 | bank row 1 | CF_CLEARED CF-1" in result.statement_md


def test_H7_blank_reference_never_clears() -> None:
    """A CF item with a blank reference stays uncleared (owner decision, stage 09)."""
    inputs, _cf_item = g31_inputs()
    inputs.cf_items = [
        CfItem(
            item_id="CF-2",
            side="LEDGER",
            txn_date=None,
            amount=Decimal("-7500.00"),
            reference_raw="",
            reference_type="",
            category="OUTSTANDING_PAYMENT",
            source_run_id="RUN-NOV",
            evidence="synthetic",
        )
    ]
    result = build_reconciliation(inputs, "RUNH")
    assert result.report["exceptions"]["cf_cleared"] == 0
    assert result.report["exceptions"]["cf_uncleared"] == 1
    assert result.report["exceptions"]["unmatched_rows_open"] == 1
    assert result.headline == "OPEN_ITEMS"
    assert "CF-2 | - | -7,500.00 | OUTSTANDING_PAYMENT | UNCLEARED" in result.statement_md


# H8 -------------------------------------------------------------------------


def test_H8_st01_balanced_never_means_reconciled() -> None:
    """ST01 (G02 inputs): MATH BALANCED but OPEN_ITEMS; never a RECONCILED_* status."""
    result = run_case("G02G")
    assert result.math_status == "BALANCED"
    assert result.headline == "OPEN_ITEMS"
    assert "RECONCILED" not in result.headline
    assert result.exit_code == 1


def test_H8_st03_per_category_count_signed_absolute() -> None:
    """ST03 (G09 + G10): per-category count, signed and absolute totals."""
    g09 = run_case("G09")
    assert g09.report["categories"] == {
        "bank:BANK_ITEM_NOT_IN_LEDGER": {"count": 1, "signed_total": "-5000.00", "absolute_total": "5000.00"},
        "ledger:OUTSTANDING_PAYMENT": {"count": 1, "signed_total": "-5000.01", "absolute_total": "5000.01"},
    }
    g10 = run_case("G10")
    assert g10.report["categories"] == {
        "bank:BANK_ITEM_NOT_IN_LEDGER": {"count": 1, "signed_total": "-5000.00", "absolute_total": "5000.00"},
        "ledger:DEPOSIT_IN_TRANSIT": {"count": 1, "signed_total": "5000.00", "absolute_total": "5000.00"},
    }
    md = g09.statement_md
    assert "bank BANK_ITEM_NOT_IN_LEDGER: count=1 signed=-5,000.00 absolute=5,000.00" in md
    assert "ledger OUTSTANDING_PAYMENT: count=1 signed=-5,000.01 absolute=5,000.01" in md


def test_H8_st04_near_miss_section() -> None:
    """ST04 (G09): the near-miss section as stated, with a total line; both rows
    also stay listed as unmatched."""
    result = run_case("G09")
    md = result.statement_md
    assert "## Linked near-miss pairs (H1)" in md
    assert "bank -5,000.00 | ledger -5,000.01 | signed -0.01 | absolute 0.01" in md
    assert "Total near-miss absolute difference: 0.01" in md
    assert "2026-11-15 | -5,000.00 | bank row 3 | open" in md
    assert "2026-11-15 | -5,000.01 | ledger row 3 | open" in md


# H9 -------------------------------------------------------------------------


def test_H9_pair_equality_checked_one_by_one() -> None:
    """Control 5: matched pairs forced unequal fail control 5 even though the
    matched totals are fudged to agree (they cancel)."""
    bank, ledger = case_rows("G01")
    bank[0]["canonical_amount"] = "-5000.00"
    bank[0]["debit"] = "5000.00"
    bank[0]["credit"] = "0.00"
    bank[1]["canonical_amount"] = "5000.00"
    bank[1]["debit"] = "0.00"
    bank[1]["credit"] = "5000.00"
    bank[2]["canonical_amount"] = "0.00"
    bank[2]["debit"] = "0.00"
    bank[2]["credit"] = "0.00"
    ledger[0]["canonical_amount"] = "-5000.01"
    ledger[0]["debit"] = "0.00"
    ledger[0]["credit"] = "5000.01"
    ledger[1]["canonical_amount"] = "5000.01"
    ledger[1]["debit"] = "5000.01"
    ledger[1]["credit"] = "0.00"
    ledger[2]["canonical_amount"] = "0.00"
    ledger[2]["debit"] = "0.00"
    ledger[2]["credit"] = "0.00"
    matches_rows = [
        {
            "match_kind": "AUTO_MATCH",
            "candidate_id": "",
            "txn_date": "2026-11-10",
            "bank_row_no": "1",
            "ledger_row_no": "1",
            "bank_amount": "-5000.00",
            "ledger_amount": "-5000.01",
            "direction": "OUT",
            "currency": "PKR",
            "evidence_note": "",
            "decided_by": "",
            "decided_on": "",
            "source_run_id": "",
        },
        {
            "match_kind": "AUTO_MATCH",
            "candidate_id": "",
            "txn_date": "2026-11-03",
            "bank_row_no": "2",
            "ledger_row_no": "2",
            "bank_amount": "5000.00",
            "ledger_amount": "5000.01",
            "direction": "IN",
            "currency": "PKR",
            "evidence_note": "",
            "decided_by": "",
            "decided_on": "",
            "source_run_id": "",
        },
        {
            "match_kind": "AUTO_MATCH",
            "candidate_id": "",
            "txn_date": "2026-11-15",
            "bank_row_no": "3",
            "ledger_row_no": "3",
            "bank_amount": "0.00",
            "ledger_amount": "0.00",
            "direction": "OUT",
            "currency": "PKR",
            "evidence_note": "",
            "decided_by": "",
            "decided_on": "",
            "source_run_id": "",
        },
    ]
    inputs = unit_inputs(
        "G01",
        bank_closing="100000.00",
        ledger_closing="100000.00",
        control_overrides={
            "row_count": 3,
            "debit_row_count": 1,
            "credit_row_count": 1,
            "total_debits": Decimal("5000.00"),
            "total_credits": Decimal("5000.00"),
        },
    )
    inputs.bank_canonical = bank
    inputs.ledger_canonical = ledger
    inputs.matches = matches_rows
    inputs.findings = []
    # Matched totals fudged to agree: -5,000.00 + 5,000.00 == -5,000.01 + 5,000.01.
    assert sum((Decimal(m["bank_amount"]) for m in matches_rows), ZERO) == sum(
        (Decimal(m["ledger_amount"]) for m in matches_rows), ZERO
    )
    result = build_reconciliation(inputs, "RUNH")
    c5 = controls_by_id(result)["C5"]
    assert c5.status == "FAIL"
    assert len(c5.figures["pair_failures"]) == 2
    assert c5.figures["pairs_checked"] == 3
    assert controls_by_id(result)["C4"].status == "PASS"
    assert result.headline == "CONTROL_FAILURE"
    assert result.exit_code == 3


# H10 ------------------------------------------------------------------------


def test_H10_independent_recomputation() -> None:
    """Control 8: a broken first-path total fails control 8; the two paths share
    no parsing helper."""
    from hmb_engine import util as util_module

    inputs = unit_inputs("G01")
    ok = build_reconciliation(inputs, "RUNH")
    assert controls_by_id(ok)["C8"].status == "PASS"

    # Deliberately break the first path's total (canonical file) while the
    # raw-beside-parsed files stay intact: control 8 must catch the disagreement.
    tampered = copy.deepcopy(inputs)
    tampered.bank_canonical[0]["canonical_amount"] = "50000.01"
    broken = build_reconciliation(tampered, "RUNH")
    c8 = controls_by_id(broken)["C8"]
    assert c8.status == "FAIL"
    assert c8.figures["disagreements"] == ["c1"]

    # Path B is a separate code path: its own parser, no shared helpers, and it
    # never opens the canonical files (only the raw-beside-parsed ones).
    path_b_source = inspect.getsource(reconcile.compute_path_b_figures)
    path_b_source += inspect.getsource(reconcile._parse_amount_b)
    assert "parse_decimal" not in path_b_source
    assert "BANK_CANONICAL_FILE" not in path_b_source
    assert "LEDGER_CANONICAL" not in path_b_source
    assert reconcile._parse_amount_b is not util_module.parse_decimal

    figures_b = compute_path_b_figures(
        bank_statement_rows=inputs.bank_statement,
        ledger_bank_rows=inputs.ledger_bank,
        bank_meta=inputs.bank_meta,
        ledger_meta=inputs.ledger_meta,
        matches_rows=inputs.matches,
        matched_keys={("bank", 1), ("bank", 2), ("bank", 3), ("ledger", 1), ("ledger", 2), ("ledger", 3)},
        cf_items=[],
    )
    assert figures_b.c1_difference == ZERO
    assert figures_b.identity_difference == ZERO


# H11 ------------------------------------------------------------------------


def test_H11_control_sheet_one_row_off() -> None:
    """Control 9: a control sheet one row off fails the control."""
    result = run_case("G01", control_overrides={"row_count": 2})
    c9 = controls_by_id(result)["C9"]
    assert c9.status == "FAIL"
    assert c9.figures["differences"] == {"row_count": "1.00"}
    assert result.headline == "CONTROL_FAILURE"
    assert result.exit_code == 3


# H12 ------------------------------------------------------------------------


def test_H12_end_to_end(fixtures: Any, ledger_fixtures: Any, tmp_path: Path) -> None:
    """End to end: BP-1-like fixtures -> 07 PASS (BALANCED, OPEN_ITEMS, exit 1);
    a changed byte in a 06 output blocks 07; 06 NOT_RUN -> 07 NOT_RUN;
    --carried-forward copied and hashed."""
    out_root = tmp_path / "runs"
    exit_code, manifest = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=out_root,
        ledger=ledger_fixtures.clean_xlsx,
        currency_decl=fixtures.currency_decl,
    )
    assert exit_code == 1  # OPEN_ITEMS: the fixture rows carry no references (PD-16 option A)
    stage7 = manifest["stages"]["07_reconcile"]
    assert stage7["status"] == "PASS"
    assert stage7["math_status"] == "BALANCED"
    assert stage7["headline"] == "OPEN_ITEMS"
    assert stage7["exit_code"] == 1
    run_dir = out_root / manifest["run_id"]
    for name in ("controls.json", "reconciliation_statement.md", "reconcile_report.json"):
        assert (run_dir / "07_reconcile" / name).is_file()
    assert recheck_run(run_dir)["status"] == "VALID"
    assert verify_log_chain(run_dir)[0]
    report = json.loads((run_dir / "07_reconcile" / "reconcile_report.json").read_text(encoding="utf-8"))
    assert report["cf_supplied"] == "NO"
    assert report["dimensions"]["MATH"] == "BALANCED"
    assert report["dimensions"]["EXCEPTIONS"] > 0
    controls = {cid: control["status"] for cid, control in report["controls"].items()}
    assert set(controls) == {"C1", "C2", "C3", "C4", "C5", "C6", "C7", "C8", "C9"}
    assert set(controls.values()) == {"PASS"}

    # A changed byte in a 06 output blocks 07.
    target = run_dir / "06_findings" / "findings.csv"
    original = target.read_bytes()
    try:
        with target.open("ab") as handle:
            handle.write(b" ")
        decision = check_predecessor(run_dir, "07_reconcile")
        assert not decision.allowed
        assert decision.code == "OUTPUT_HASH_MISMATCH"
    finally:
        target.write_bytes(original)
    assert check_predecessor(run_dir, "07_reconcile").allowed

    # 06 NOT_RUN -> 07 NOT_RUN (decisions file rejected whole at stage 05).
    bogus = tmp_path / "decisions_bogus.csv"
    write_csv(
        bogus,
        ["run_id", "candidate_id", "decision", "evidence_note", "decided_by", "decided_on"],
        [decision_row("NO_SUCH_RUN", "C3-" + "0123" + "456789" + "abcdef")],
    )
    bad_code, bad_manifest = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=out_root,
        ledger=ledger_fixtures.clean_xlsx,
        currency_decl=fixtures.currency_decl,
        decisions=bogus,
    )
    assert bad_code == 2
    assert bad_manifest["stages"]["06_findings"]["status"] == "NOT_RUN"
    assert bad_manifest["stages"]["07_reconcile"]["status"] == "NOT_RUN"

    # --carried-forward is copied and hashed at intake; an empty list is CF_SUPPLIED=YES.
    cf_path = tmp_path / "carried_forward.csv"
    write_csv(
        cf_path,
        list(reconcile.CF_COLUMNS),
        [],
    )
    cf_code, cf_manifest = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=out_root,
        ledger=ledger_fixtures.clean_xlsx,
        currency_decl=fixtures.currency_decl,
        carried_forward=cf_path,
    )
    assert cf_code == 1  # OPEN_ITEMS unchanged
    assert "01_intake/inputs/carried_forward.csv" in cf_manifest["stages"]["01_intake"]["outputs"]
    cf_run = out_root / cf_manifest["run_id"]
    cf_report = json.loads((cf_run / "07_reconcile" / "reconcile_report.json").read_text(encoding="utf-8"))
    assert cf_report["cf_supplied"] == "YES"
    assert cf_report["exceptions"]["cf_cleared"] == 0

    # A malformed CF file fails closed at stage 07 (CONTROL_FAILURE, exit 3).
    bad_cf = tmp_path / "carried_forward_bad.csv"
    bad_cf.write_text("item_id,side\nX,BANK\n", encoding="utf-8")
    bad_cf_code, _bad_cf_manifest = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=out_root,
        ledger=ledger_fixtures.clean_xlsx,
        currency_decl=fixtures.currency_decl,
        carried_forward=bad_cf,
    )
    assert bad_cf_code == 3


def test_H12_carried_forward_parse_validation(tmp_path: Path) -> None:
    """parse_carried_forward is strict about its schema (fail closed)."""
    good = tmp_path / "cf_good.csv"
    write_csv(
        good,
        list(reconcile.CF_COLUMNS),
        [
            {
                "item_id": "CF-1",
                "side": "LEDGER",
                "txn_date": "2026-11-29",
                "canonical_amount": "-7500.00",
                "reference_raw": "CHQ103",
                "reference_type": "CHEQUE",
                "category": "OUTSTANDING_PAYMENT",
                "source_run_id": "RUN-NOV",
                "evidence": "synthetic",
            }
        ],
    )
    items = parse_carried_forward(good)
    assert len(items) == 1
    assert items[0].item_id == "CF-1"
    assert items[0].amount == Decimal("-7500.00")

    bad_header = tmp_path / "cf_bad_header.csv"
    bad_header.write_text("item_id,side\nX,BANK\n", encoding="utf-8")
    with pytest.raises(ValueError):
        parse_carried_forward(bad_header)

    bad_side = tmp_path / "cf_bad_side.csv"
    write_csv(
        bad_side,
        list(reconcile.CF_COLUMNS),
        [
            {
                "item_id": "CF-1",
                "side": " ledger ",
                "txn_date": "",
                "canonical_amount": "-7500.00",
                "reference_raw": "",
                "reference_type": "",
                "category": "",
                "source_run_id": "",
                "evidence": "",
            }
        ],
    )
    parse_carried_forward(bad_side)  # side is trimmed and upper-cased
    items = parse_carried_forward(bad_side)
    assert items[0].side == "LEDGER"

    bad_amount = tmp_path / "cf_bad_amount.csv"
    write_csv(
        bad_amount,
        list(reconcile.CF_COLUMNS),
        [
            {
                "item_id": "CF-1",
                "side": "BANK",
                "txn_date": "",
                "canonical_amount": "12.5%",
                "reference_raw": "",
                "reference_type": "",
                "category": "",
                "source_run_id": "",
                "evidence": "",
            }
        ],
    )
    with pytest.raises(ValueError):
        parse_carried_forward(bad_amount)


# H13 ------------------------------------------------------------------------


def test_H13_console_and_statement_masking(
    fixtures: Any, ledger_fixtures: Any, tmp_path: Path, monkeypatch: Any, capsys: Any
) -> None:
    """Console and statement carry no descriptions or long digit runs (K13)."""
    from hmb_engine import pipeline as pipeline_module
    from hmb_engine.util import write_text

    secret_phrase = "SECRET_STAGE7_RAW_TOKEN"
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

    def wrapper(**kwargs: Any) -> Any:
        status, hashes, report = real_run_conversion(**kwargs)
        run_dir: Path = kwargs["run_dir"]
        inject_secret(run_dir)
        for rel_path in list(hashes):
            hashes[rel_path] = sha256_file(run_dir / rel_path)
        from hmb_engine.gate import load_run_manifest, save_run_manifest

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
    assert exit_code == 1  # OPEN_ITEMS
    run_dir = tmp_path / "runs" / manifest["run_id"]

    for line in build_console_lines(run_dir, manifest):
        print(line)
    captured = capsys.readouterr()
    assert "07_reconcile: PASS" in captured.out
    assert "math_status: BALANCED" in captured.out
    assert "headline: OPEN_ITEMS" in captured.out
    assert "control_statuses:" in captured.out
    for name in ("controls.json", "reconciliation_statement.md", "reconcile_report.json"):
        assert f"07_reconcile/{name}" in captured.out  # hashes only
    assert secret_phrase not in captured.out
    assert fake_account not in captured.out
    assert_no_long_digits(captured.out)

    statement = (run_dir / "07_reconcile" / "reconciliation_statement.md").read_text(encoding="utf-8")
    assert secret_phrase not in statement
    assert fake_account not in statement
    assert "SYNTHETIC" not in statement  # no descriptions of any kind
    assert "ALPHA" not in statement and "RAAST" not in statement and "Upwork" not in statement
    assert_no_long_digits(statement)
    for name in ("controls.json", "reconcile_report.json"):
        text = (run_dir / "07_reconcile" / name).read_text(encoding="utf-8")
        assert secret_phrase not in text
        assert fake_account not in text
        assert "description_raw" not in text
        assert "SYNTHETIC" not in text
        assert_no_long_digits(text)
