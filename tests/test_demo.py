"""Task S (OD-118): S1-S3, the demo dataset shows the full lifecycle.

Each test runs over BP-2..BP-5. Run 1 (S1) has no decisions: everything
matches as candidates except the four planted items, which are open items.
Run 2 (S2) applies the demo decisions: every candidate ACCEPTed, the four
planted items classified -> READY_FOR_APPROVAL with nothing open. S3 approves
run 2 as the declared owner and checks the ICM report. Synthetic only.
"""
from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

import pytest

from hmb_engine import approval
from hmb_engine.icm import ICM_STAGES, generate_icm, verify_icm
from hmb_engine.pipeline import execute_run
from tests.fixtures_demo import DemoBundle, generate_demo, materialize_decisions

OWNER = "SYNTHETIC_OWNER"
PROFILES = ("BP-2", "BP-3", "BP-4", "BP-5")


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _read_csv(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def _split_ints(raw: str) -> set[int]:
    return {int(part) for part in (raw or "").split(";") if part.strip()}


@pytest.fixture(scope="module", params=PROFILES)
def demo(tmp_path_factory: pytest.TempPathFactory, request: pytest.FixtureRequest) -> DemoBundle:
    root = tmp_path_factory.mktemp(f"demo_{request.param.lower().replace('-', '')}")
    return generate_demo(root, request.param)


@pytest.fixture(scope="module")
def run1(demo: DemoBundle, tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, int, dict[str, Any]]:
    out_root = tmp_path_factory.mktemp(f"demo_runs_{demo.profile_id.lower().replace('-', '')}")
    exit_code, manifest = execute_run(
        source=demo.pdf,
        control=demo.control,
        out_root=out_root,
        ledger=demo.ledger,
        currency_decl=demo.declaration,
        profile_id=demo.profile_id,
    )
    return out_root, exit_code, manifest


@pytest.fixture(scope="module")
def run2(demo: DemoBundle, run1: tuple[Path, int, dict[str, Any]]) -> tuple[Path, int, dict[str, Any]]:
    out_root, _exit1, manifest1 = run1
    decisions = materialize_decisions(demo, out_root / manifest1["run_id"])
    exit_code, manifest = execute_run(
        source=demo.pdf,
        control=demo.control,
        out_root=out_root,
        ledger=demo.ledger,
        currency_decl=demo.declaration,
        decisions=decisions,
        profile_id=demo.profile_id,
    )
    return out_root, exit_code, manifest


def test_S1_first_run_open_items(demo: DemoBundle, run1: tuple[Path, int, dict[str, Any]]) -> None:
    out_root, exit_code, manifest = run1
    run_dir = out_root / manifest["run_id"]
    assert exit_code == 1
    assert manifest["headline"] == "OPEN_ITEMS"

    extract = _read_json(run_dir / "02_extract/extraction_report.json")
    assert extract["line_class_counts"].get("UNKNOWN", 0) == 0
    for gate in ("X1", "X2", "X3", "X4", "X5", "X6", "X8"):
        assert extract["gates"][gate]["status"] in ("PASS", "NOT_PRINTED"), gate

    stages = manifest["stages"]
    assert stages["03_convert"]["status"] == "PASS"
    assert stages["07_reconcile"]["status"] == "PASS"
    assert stages["08_independent_validation"]["status"] == "PASS"

    match = _read_json(run_dir / "05_match/match_report.json")
    counts = match["counts"]
    assert counts["matches"]["AUTO_MATCH"] == 0
    assert counts["matches"]["HUMAN_CONFIRMED"] == 0
    assert counts["candidates"] == {"C1": 0, "C3": 58, "C4": 0, "C5": 0, "C6": 0}
    assert counts["hints"] == {"H1": 0, "H2": 0, "H3": 0}
    assert counts["duplicates"] == {"D1": 0, "D2": 0}

    # Matches plus candidates cover every statement row except the planted ones.
    covered: set[int] = set()
    for name in ("matches.csv", "candidates.csv"):
        for row in _read_csv(run_dir / "05_match" / name):
            covered |= _split_ints(row["bank_row_no"])
    planted_bank = {p.bank_row_no for p in demo.expected if p.bank_row_no}
    assert planted_bank == {12, 22}
    assert covered == set(range(1, 61)) - planted_bank

    # Every planted item appears as an open finding: an unmatched row that
    # belongs to no candidate, hint or duplicate group.
    open_findings = [
        row
        for row in _read_csv(run_dir / "06_findings/findings.csv")
        if row["kind"] == "UNMATCHED_ROW" and not row["candidate_ids"] and not row["hint_ids"] and not row["duplicate_ids"]
    ]
    assert len(open_findings) == 5
    found_bank: set[int] = set()
    found_ledger: set[int] = set()
    for row in open_findings:
        found_bank |= _split_ints(row["bank_row_nos"])
        found_ledger |= _split_ints(row["ledger_row_nos"])
    assert found_bank == {12, 22}
    assert found_ledger == {21, 60, 61}

    review = _read_json(run_dir / "09_owner_review/review_report.json")
    assert review["headline"] == "OPEN_ITEMS"
    assert review["mode"] == "TEMPLATE"
    assert review["status_counts"]["OPEN"] >= 5


def test_S2_second_run_with_decisions(demo: DemoBundle, run2: tuple[Path, int, dict[str, Any]]) -> None:
    out_root, exit_code, manifest = run2
    run_dir = out_root / manifest["run_id"]
    assert exit_code == 0
    assert manifest["headline"] == "READY_FOR_APPROVAL"

    match = _read_json(run_dir / "05_match/match_report.json")
    counts = match["counts"]
    assert counts["matches"]["AUTO_MATCH"] == 0
    assert counts["matches"]["HUMAN_CONFIRMED"] == 58
    assert sum(counts["candidates"].values()) == 0  # every candidate was ACCEPTed and spent
    assert match["decisions"]["status"] == "APPLIED"
    assert match["decisions"]["accepted"] == 58
    assert match["decisions"]["rejected"] == 0

    stages = manifest["stages"]
    assert stages["06_findings"]["status"] == "PASS"
    assert stages["07_reconcile"]["status"] == "PASS"
    assert stages["08_independent_validation"]["status"] == "PASS"

    review = _read_json(run_dir / "09_owner_review/review_report.json")
    assert review["headline"] == "READY_FOR_APPROVAL"
    assert review["mode"] == "DECISIONS"
    assert review["status_counts"]["OPEN"] == 0
    for category in ("BANK_ITEM_NOT_IN_LEDGER", "LEDGER_ERROR", "OUTSTANDING_PAYMENT", "DEPOSIT_IN_TRANSIT"):
        assert review["category_counts"].get(category, 0) >= 1, category

    # The two resolved timing items carry forward into the next month.
    carried = _read_csv(run_dir / "09_owner_review/carried_forward.csv")
    assert len(carried) == 2
    assert {row["category"] for row in carried} == {"OUTSTANDING_PAYMENT", "DEPOSIT_IN_TRANSIT"}


def test_S3_approve_and_icm(demo: DemoBundle, run2: tuple[Path, int, dict[str, Any]], tmp_path: Path) -> None:
    out_root, exit_code, manifest = run2
    assert exit_code == 0
    run_id = manifest["run_id"]
    run_dir = out_root / run_id

    declaration = tmp_path / f"declaration_{run_id}.txt"
    declaration.write_text(f"I, {OWNER}, am the owner and I approve run {run_id} as APPROVED.\n", encoding="utf-8")
    result = approval.approve(out_root, run_id, "APPROVED", OWNER, declaration)
    assert result.ok, result.refusal
    assert result.approval is not None
    # Spec §10: a month approved with uncleared timing items carried forward is
    # recorded RECONCILED_PROVISIONAL (TASK_S_KIMI.md says RECONCILED_APPROVED;
    # see KIMI_REPORT.md WRITE-BACK).
    assert result.approval["recorded_status"] == "RECONCILED_PROVISIONAL"
    status = approval.status(out_root, run_id)
    assert status.effective == "RECONCILED_PROVISIONAL"

    verifications = approval.verify_approvals(out_root)
    assert [v.status for v in verifications] == ["VALID"]

    # Restate the ICM layer on the approved run.
    generate_icm(run_dir, out_root)
    ok, mismatches = verify_icm(run_dir)
    assert ok, mismatches
    state = (run_dir / "icm/RUN_STATE.md").read_text(encoding="utf-8")
    assert result.approval["approval_id"] in state

    checks = {stage: _read_json(run_dir / "icm" / stage / "checks.json") for stage in ICM_STAGES}
    assert checks["01_ingest"]["status"] == "PENDING"  # X7 synthetic spot-check awaits the owner
    x7 = next(check for check in checks["01_ingest"]["checks"] if check["id"] == "X7")
    assert x7["status"] in ("PENDING", "PENDING_OWNER")
    for stage in ("02_match", "03_investigate", "04_report"):
        assert checks[stage]["status"] == "PASS", stage
    approval_check = next(check for check in checks["04_report"]["checks"] if check["id"] == "approval")
    assert approval_check["status"] == "PASS"
    assert approval_check["value"] == result.approval["approval_id"]
