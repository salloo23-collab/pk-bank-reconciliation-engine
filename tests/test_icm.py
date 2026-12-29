"""Task Q (OD-114): double-approval guard + ICM layer. Synthetic only."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from hmb_engine import approval
from hmb_engine.icm import ICM_STAGES, generate_icm, verify_icm
from hmb_engine.pipeline import execute_run
from hmb_engine.util import sha256_file
from tests.conftest import run_cli
from tests.fixtures_gen import build_october_rows
from tests.fixtures_profiles import generate_profile_fixtures, render_bp2_pdf
from tests.test_approval import OWNER, _build, _declaration


@pytest.fixture(scope="module")
def profile_fixtures(tmp_path_factory: pytest.TempPathFactory):
    rows, closing = build_october_rows()
    root = tmp_path_factory.mktemp("icm_profile_fixtures")
    return generate_profile_fixtures(root, rows, closing)


def _full_run(profile_fixtures: Any, tmp_path: Path, *, narration_digit: str | None = None) -> tuple[Path, Path]:
    rows, closing = build_october_rows()
    out_root = tmp_path / "runs"
    if narration_digit is not None:
        pdf = tmp_path / "bp2_digits.pdf"
        custom = [
            type(rows[0])(
                posting_date=rows[0].posting_date,
                txn_date_in_narration=rows[0].txn_date_in_narration,
                segments=[f"SYNTHETIC ITEM REF {narration_digit} END"],
                cross_page_tail=rows[0].cross_page_tail,
                debit=rows[0].debit,
                credit=rows[0].credit,
                stated_balance=rows[0].stated_balance,
                stan=rows[0].stan,
                kind=rows[0].kind,
            )
        ] + list(rows[1:])
        render_bp2_pdf(pdf, custom, profile_fixtures.opening, closing)
        source = pdf
    else:
        source = profile_fixtures.pdfs["BP-2"]
    exit_code, manifest = execute_run(
        source=source,
        control=profile_fixtures.controls["BP-2"],
        out_root=out_root,
        ledger=profile_fixtures.ledgers["BP-2"],
        currency_decl=profile_fixtures.declarations["BP-2"],
        profile_id="BP-2",
    )
    return out_root / manifest["run_id"], manifest


def _icm_files(run_dir: Path) -> dict[str, bytes]:
    icm_dir = run_dir / "icm"
    return {
        str(path.relative_to(icm_dir)): path.read_bytes()
        for path in sorted(icm_dir.rglob("*"))
        if path.is_file()
    }


# Q1-Q3: double-approval guard ------------------------------------------------


def test_Q1_second_approval_refused_and_file_untouched(tmp_path: Path) -> None:
    out_root = tmp_path / "runs"
    run_dir = _build(tmp_path, "G01", "RUN-Q1", [])
    first = approval.approve(out_root, "RUN-Q1", "APPROVED", OWNER, _declaration(tmp_path, "RUN-Q1", "APPROVED"))
    assert first.ok, first.refusal
    approvals_csv = out_root / "approvals" / "approvals.csv"
    before = approvals_csv.read_bytes()
    second = approval.approve(out_root, "RUN-Q1", "APPROVED", OWNER, _declaration(tmp_path, "RUN-Q1", "APPROVED"))
    assert not second.ok
    assert (second.refusal or "").startswith("ALREADY_APPROVED")
    assert second.refusal == f"ALREADY_APPROVED {first.approval['approval_id']}"
    assert approvals_csv.read_bytes() == before


def test_Q2_approval_allowed_after_invalidation(tmp_path: Path) -> None:
    out_root = tmp_path / "runs"
    run_dir = _build(tmp_path, "G01", "RUN-Q2", [])
    first = approval.approve(out_root, "RUN-Q2", "APPROVED", OWNER, _declaration(tmp_path, "RUN-Q2", "APPROVED"))
    assert first.ok, first.refusal
    # Invalidate the first approval: one byte changes in a hashed run output.
    tampered = run_dir / "06_findings" / "findings.csv"
    original = tampered.read_bytes()
    data = bytearray(original)
    data[0] = ord("X") if data[0:1] != b"X" else ord("Y")
    tampered.write_bytes(bytes(data))
    assert approval.verify_approvals(out_root)[0].status == "APPROVAL_INVALIDATED"
    second = approval.approve(out_root, "RUN-Q2", "APPROVED", OWNER, _declaration(tmp_path, "RUN-Q2", "APPROVED"))
    assert second.ok, second.refusal
    assert second.approval is not None
    # The old invalidated approval stays on record; the new one is appended.
    assert len(approval.read_approvals(out_root)) == 2
    # The new approval records the manifest hashes, so once the tampered byte
    # is restored it verifies VALID (the first is re-checked independently).
    tampered.write_bytes(original)
    assert approval.verify_approvals(out_root)[1].status == "VALID"


def test_Q3_guard_is_per_run(tmp_path: Path) -> None:
    out_root = tmp_path / "runs"
    _build(tmp_path, "G01", "RUN-Q3-A", [])
    _build(tmp_path, "G01", "RUN-Q3-B", [])
    first = approval.approve(out_root, "RUN-Q3-A", "APPROVED", OWNER, _declaration(tmp_path, "RUN-Q3-A", "APPROVED"))
    assert first.ok, first.refusal
    refused = approval.approve(out_root, "RUN-Q3-A", "APPROVED", OWNER, _declaration(tmp_path, "RUN-Q3-A", "APPROVED"))
    assert not refused.ok and (refused.refusal or "").startswith("ALREADY_APPROVED")
    other = approval.approve(out_root, "RUN-Q3-B", "APPROVED", OWNER, _declaration(tmp_path, "RUN-Q3-B", "APPROVED"))
    assert other.ok, other.refusal


# Q4-Q11: ICM layer ------------------------------------------------------------


def test_Q4_full_run_writes_icm_folder(profile_fixtures: Any, tmp_path: Path) -> None:
    run_dir, _ = _full_run(profile_fixtures, tmp_path)
    icm_dir = run_dir / "icm"
    for stage in ICM_STAGES:
        assert (icm_dir / stage / "CONTEXT.md").is_file()
        assert (icm_dir / stage / "checks.json").is_file()
    assert (icm_dir / "RUN_STATE.md").is_file()
    assert (icm_dir / "icm_manifest.json").is_file()
    checks = {
        stage: json.loads((icm_dir / stage / "checks.json").read_text(encoding="utf-8"))
        for stage in ICM_STAGES
    }
    assert checks["01_ingest"]["status"] == "PENDING"  # X7 awaits the owner
    assert checks["02_match"]["status"] == "PASS"
    assert checks["03_investigate"]["status"] == "PENDING"  # owner review (template)
    assert checks["04_report"]["status"] in ("PENDING", "NOT_RUN")


def test_Q5_deterministic_bytes(profile_fixtures: Any, tmp_path: Path) -> None:
    run_dir, _ = _full_run(profile_fixtures, tmp_path)
    first = _icm_files(run_dir)
    generate_icm(run_dir, run_dir.parent)
    second = _icm_files(run_dir)
    assert first == second


def test_Q6_run_stopped_at_stage02(profile_fixtures: Any, tmp_path: Path) -> None:
    # A statement whose printed closing disagrees with the footing fails X1
    # and stops the run at stage 02.
    from tests.fixtures_gen import write_control_sheet

    rows, closing = build_october_rows()
    pdf = tmp_path / "bp2_wrong_closing.pdf"
    render_bp2_pdf(pdf, rows, profile_fixtures.opening, closing + Decimal("100.00"))
    control = tmp_path / "control_wrong.csv"
    write_control_sheet(control, pdf, rows, profile_fixtures.opening, closing + Decimal("100.00"))
    out_root = tmp_path / "runs"
    exit_code, manifest = execute_run(
        source=pdf,
        control=control,
        out_root=out_root,
        ledger=profile_fixtures.ledgers["BP-2"],
        currency_decl=profile_fixtures.declarations["BP-2"],
        profile_id="BP-2",
    )
    assert exit_code != 0
    run_dir = out_root / manifest["run_id"]
    ingest = json.loads((run_dir / "icm/01_ingest/checks.json").read_text(encoding="utf-8"))
    assert ingest["status"] == "FAIL"
    x1 = next(check for check in ingest["checks"] if check["id"] == "X1")
    assert x1["status"] == "FAIL"
    for stage in ("02_match", "03_investigate", "04_report"):
        data = json.loads((run_dir / f"icm/{stage}/checks.json").read_text(encoding="utf-8"))
        assert data["status"] == "NOT_RUN", stage
    state = (run_dir / "icm/RUN_STATE.md").read_text(encoding="utf-8")
    assert "current stage: 01_ingest" in state
    assert "X1" in state


def test_Q7_figures_match_source_files(profile_fixtures: Any, tmp_path: Path) -> None:
    run_dir, _ = _full_run(profile_fixtures, tmp_path)
    icm_dir = run_dir / "icm"
    manifest = json.loads((icm_dir / "icm_manifest.json").read_text(encoding="utf-8"))
    for stage in ICM_STAGES:
        data = json.loads((icm_dir / stage / "checks.json").read_text(encoding="utf-8"))
        for rel, digest in data["sources"].items():
            assert manifest["files"][rel] == digest
            assert sha256_file(run_dir / rel) == digest
        for check in data["checks"]:
            source_path = run_dir / check["source"]
            if not source_path.is_file():
                continue  # e.g. approvals.csv before any approval exists
            source_text = source_path.read_text(encoding="utf-8")
            if check["value"]:
                assert check["value"] in source_text, (stage, check)
    # Exact figures, not just substrings.
    extract = json.loads((run_dir / "02_extract/extraction_report.json").read_text(encoding="utf-8"))
    ingest = json.loads((icm_dir / "01_ingest/checks.json").read_text(encoding="utf-8"))
    x1 = next(c for c in ingest["checks"] if c["id"] == "X1")
    assert x1["value"] == extract["gates"]["X1"]["computed_closing"]
    match = json.loads((icm_dir / "02_match/checks.json").read_text(encoding="utf-8"))
    match_report = json.loads((run_dir / "05_match/match_report.json").read_text(encoding="utf-8"))
    auto = next(c for c in match["checks"] if c["id"] == "matches.AUTO_MATCH")
    assert auto["value"] == str(match_report["counts"]["matches"]["AUTO_MATCH"])


def test_Q8_no_statement_lines_reach_icm(profile_fixtures: Any, tmp_path: Path) -> None:
    digit_run = "1234" + "5678" + "90"  # K13: no piece of an 8+ digit run in a tracked file
    run_dir, _ = _full_run(profile_fixtures, tmp_path, narration_digit=digit_run)
    leaked = [
        path
        for path in sorted((run_dir / "icm").rglob("*"))
        if path.is_file() and digit_run.encode() in path.read_bytes()
    ]
    assert not leaked


def test_Q9_engine_outputs_unchanged_by_icm(profile_fixtures: Any, tmp_path: Path) -> None:
    run_dir, _ = _full_run(profile_fixtures, tmp_path)

    def engine_tree() -> dict[str, str]:
        return {
            str(path.relative_to(run_dir)): sha256_file(path)
            for path in sorted(run_dir.rglob("*"))
            if path.is_file() and "icm" not in path.relative_to(run_dir).parts
        }

    before = engine_tree()
    generate_icm(run_dir, run_dir.parent)
    assert engine_tree() == before


def test_Q10_verify_icm_cli(profile_fixtures: Any, tmp_path: Path) -> None:
    run_dir, manifest = _full_run(profile_fixtures, tmp_path)
    out_root = run_dir.parent
    ok, mismatches = verify_icm(run_dir)
    assert ok and not mismatches
    proc = run_cli("verify-icm", "--run", manifest["run_id"], "--out", str(out_root))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "icm_verify: VALID" in proc.stdout
    state_path = run_dir / "icm" / "RUN_STATE.md"
    data = bytearray(state_path.read_bytes())
    data[0] = ord("X") if data[0:1] != b"X" else ord("Y")
    state_path.write_bytes(bytes(data))
    ok, mismatches = verify_icm(run_dir)
    assert not ok and mismatches
    proc = run_cli("verify-icm", "--run", manifest["run_id"], "--out", str(out_root))
    assert proc.returncode != 0
    assert "icm_verify: MISMATCH" in proc.stdout
    # Regeneration restores validity.
    generate_icm(run_dir, out_root)
    ok, _ = verify_icm(run_dir)
    assert ok


def test_Q11_run_state_after_approval(tmp_path: Path) -> None:
    out_root = tmp_path / "runs"
    run_dir = _build(tmp_path, "G01", "RUN-Q11", [])
    result = approval.approve(out_root, "RUN-Q11", "APPROVED", OWNER, _declaration(tmp_path, "RUN-Q11", "APPROVED"))
    assert result.ok, result.refusal
    assert result.approval is not None
    state = (run_dir / "icm" / "RUN_STATE.md").read_text(encoding="utf-8")
    assert "RECONCILED_APPROVED" in state
    assert result.approval["approval_id"] in state
    report = json.loads((run_dir / "icm/04_report/checks.json").read_text(encoding="utf-8"))
    assert report["status"] == "PASS"
    approval_check = next(check for check in report["checks"] if check["id"] == "approval")
    assert approval_check["value"] == result.approval["approval_id"]
