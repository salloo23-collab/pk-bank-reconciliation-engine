"""Stage 08 independent validation tests I1-I9 (TASK_I_KIMI.md, HT-06).

Golden cases run at unit level: a synthetic run folder is assembled from the
engine's own stage 05/06/07 builders on the register's base scenario B, then
hmb_engine.independent (a stdlib-only second implementation) recomputes every
figure from the raw-beside-parsed files and compares. End-to-end coverage runs
the real pipeline on the synthetic BP-1-like fixtures. I9 covers runs whose
intake holds an owner decisions file: the recompute applies CANDIDATE ACCEPT /
REJECT the same way stage 05 does and still agrees, and a matches.csv altered
after the fact is caught.
"""

from __future__ import annotations

import ast
import csv
import hashlib
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from hmb_engine import independent
from hmb_engine import pipeline as pipeline_module
from hmb_engine.convert import LEDGER_BANK_COLUMNS, LEDGER_META_COLUMNS
from hmb_engine.extract import BANK_META_COLUMNS, BANK_STATEMENT_COLUMNS
from hmb_engine.findings import build_findings, findings_csv_bytes
from hmb_engine.gate import check_predecessor
from hmb_engine.match import run_matching
from hmb_engine.pipeline import build_console_lines, execute_run
from hmb_engine.reconcile import build_reconciliation, control_result_to_json
from hmb_engine.util import format_decimal, sha256_file, write_csv, write_json, write_text
from tests.conftest import run_cli
from tests.fixtures_match import case_rows
from tests.fixtures_reconcile import g31_inputs, unit_inputs
from tests.test_extract_and_layout import assert_no_long_digits

ZERO = Decimal("0.00")


@pytest.fixture(scope="session")
def ledger_fixtures(fixtures: Any, tmp_path_factory: pytest.TempPathFactory) -> Any:
    from tests.fixtures_ledger import generate_ledger_fixtures

    folder = tmp_path_factory.mktemp("synthetic_independent_ledgers")
    return generate_ledger_fixtures(folder, oct_rows=fixtures.expected_rows, opening=fixtures.opening)

ENGINE_MODULE_NAMES = {
    "convert",
    "validate",
    "match",
    "findings",
    "reconcile",
    "util",
    "pipeline",
    "intake",
    "gate",
    "extract",
    "profiles",
    "ledger",
    "selftest",
}


# ---------------------------------------------------------------------------
# Synthetic unit-run builder.
# ---------------------------------------------------------------------------


def _control_sheet_bytes(control: dict[str, Any]) -> str:
    fields = [
        ("period_start", str(control["period_start"])),
        ("period_end", str(control["period_end"])),
        ("opening_balance", format_decimal(Decimal(control["opening_balance"]))),
        ("closing_balance", format_decimal(Decimal(control["closing_balance"]))),
        ("row_count", str(control["row_count"])),
        ("debit_row_count", str(control["debit_row_count"])),
        ("credit_row_count", str(control["credit_row_count"])),
        ("total_debits", format_decimal(Decimal(control["total_debits"]))),
        ("total_credits", format_decimal(Decimal(control["total_credits"]))),
        ("source_sha256", "0" * 64),
        ("signed_by", "SYNTHETIC_OWNER"),
        ("signed_on", "2026-12-26"),
    ]
    return "field,value,source\n" + "".join(f"{k},{v},synthetic fixture\n" for k, v in fields)


def build_unit_run(
    tmp_path: Path,
    case: str,
    *,
    run_id: str = "RUNI",
    extra_bank: list[dict[str, str]] | None = None,
    extra_ledger: list[dict[str, str]] | None = None,
) -> Path:
    """Assemble a synthetic run folder for a golden case from the engine's own
    stage 05/06/07 builders (unit level; all data synthetic)."""
    bank, ledger = case_rows(case)
    if extra_bank:
        bank = bank + extra_bank
    if extra_ledger:
        ledger = ledger + extra_ledger
    match = run_matching(bank_rows=bank, ledger_rows=ledger, run_id=run_id)
    assert match.status == "PASS", match.report
    files = match.output_files
    findings = build_findings(
        bank_rows=bank,
        ledger_rows=ledger,
        matches_rows=files["matches.csv"][1],
        candidates_rows=files["candidates.csv"][1],
        hints_rows=files["hints.csv"][1],
        duplicates_rows=files["duplicates.csv"][1],
        run_id=run_id,
    )
    assert findings.status == "PASS", findings.report
    inputs = unit_inputs(case)
    assert inputs.bank_canonical == bank and inputs.ledger_canonical == ledger
    result = build_reconciliation(inputs, run_id)

    run_dir = tmp_path / f"unit_run_{case}"
    outputs: dict[str, str] = {}

    control_path = run_dir / "01_intake/inputs/control_sheet.csv"
    write_text(control_path, _control_sheet_bytes(inputs.control))

    statement_rows: list[dict[str, str]] = []
    running = Decimal(inputs.bank_meta["opening_balance"])
    bank_refs = {raw["row_no"]: raw for raw in bank}
    for raw in inputs.bank_statement:
        running += Decimal(raw["credit"]) - Decimal(raw["debit"])
        row = dict(raw)
        row["stated_balance"] = format_decimal(running)
        row["computed_balance"] = format_decimal(running)
        canonical = bank_refs.get(raw["row_no"], {})
        for col in (
            "reference_raw",
            "reference_type",
            "reference_origin",
            "reference_relation",
            "fx_flag",
            "orig_currency_raw",
            "orig_amount_raw",
        ):
            row[col] = canonical.get(col, "")
        statement_rows.append(row)
    statement_path = run_dir / "02_extract/bank_statement.csv"
    outputs["02_extract/bank_statement.csv"] = write_csv(statement_path, list(BANK_STATEMENT_COLUMNS), statement_rows)
    bank_meta_path = run_dir / "02_extract/bank_meta.csv"
    outputs["02_extract/bank_meta.csv"] = write_csv(bank_meta_path, list(BANK_META_COLUMNS), [inputs.bank_meta])

    ledger_bank_rows = [{col: raw.get(col, "") for col in LEDGER_BANK_COLUMNS} for raw in ledger]
    ledger_bank_path = run_dir / "03_convert/ledger_bank.csv"
    outputs["03_convert/ledger_bank.csv"] = write_csv(ledger_bank_path, list(LEDGER_BANK_COLUMNS), ledger_bank_rows)
    ledger_meta_path = run_dir / "03_convert/ledger_meta.csv"
    outputs["03_convert/ledger_meta.csv"] = write_csv(ledger_meta_path, list(LEDGER_META_COLUMNS), [inputs.ledger_meta])

    out5 = run_dir / "05_match"
    for name, (columns, rows) in files.items():
        outputs[f"05_match/{name}"] = write_csv(out5 / name, columns, rows)
    outputs["05_match/match_report.json"] = write_json(out5 / "match_report.json", match.report)

    out6 = run_dir / "06_findings"
    out6.mkdir(parents=True, exist_ok=True)
    (out6 / "findings.csv").write_bytes(findings_csv_bytes(findings.findings, run_id))
    outputs["06_findings/findings.csv"] = sha256_file(out6 / "findings.csv")
    outputs["06_findings/findings_report.json"] = write_json(out6 / "findings_report.json", findings.report)

    out7 = run_dir / "07_reconcile"
    controls_doc = {
        "stage": "07_reconcile",
        "run_id": run_id,
        "math_status": result.math_status,
        "controls": {control.control_id: control_result_to_json(control) for control in result.controls},
    }
    outputs["07_reconcile/controls.json"] = write_json(out7 / "controls.json", controls_doc)
    outputs["07_reconcile/reconciliation_statement.md"] = write_text(out7 / "reconciliation_statement.md", result.statement_md)
    outputs["07_reconcile/reconcile_report.json"] = write_json(out7 / "reconcile_report.json", result.report)

    run_manifest = {
        "run_id": run_id,
        "engine_version": "synthetic",
        "status": "COMPLETE",
        "stages": {
            "02_extract": {"status": "PASS", "outputs": {k: v for k, v in outputs.items() if k.startswith("02_extract/")}},
            "03_convert": {"status": "PASS", "outputs": {k: v for k, v in outputs.items() if k.startswith("03_convert/")}},
            "05_match": {"status": "PASS", "outputs": {k: v for k, v in outputs.items() if k.startswith("05_match/")}},
            "06_findings": {"status": "PASS", "outputs": {k: v for k, v in outputs.items() if k.startswith("06_findings/")}},
            "07_reconcile": {"status": "PASS", "outputs": {k: v for k, v in outputs.items() if k.startswith("07_reconcile/")}},
        },
    }
    write_json(run_dir / "run_manifest.json", run_manifest)
    intake_manifest = {
        "stage": "01_intake",
        "status": "PASS",
        "files": [
            {
                "role": "control_sheet",
                "copy_path": "01_intake/inputs/control_sheet.csv",
                "sha256": sha256_file(control_path),
            }
        ],
    }
    write_json(run_dir / "01_intake/manifest.json", intake_manifest)
    return run_dir


def build_g31_run(tmp_path: Path, *, run_id: str = "RUNI31") -> Path:
    """The December half of G31: one unmatched bank row clears a carried-forward
    item; the CF list is supplied as an intake copy."""
    inputs, cf_item = g31_inputs()
    result = build_reconciliation(inputs, run_id)
    run_dir = tmp_path / "unit_run_G31"
    outputs: dict[str, str] = {}

    control_path = run_dir / "01_intake/inputs/control_sheet.csv"
    write_text(control_path, _control_sheet_bytes(inputs.control))
    cf_path = run_dir / "01_intake/inputs/carried_forward.csv"
    write_csv(
        cf_path,
        list(independent.CF_COLUMNS),
        [
            {
                "item_id": cf_item.item_id,
                "side": cf_item.side,
                "txn_date": cf_item.txn_date.isoformat() if cf_item.txn_date else "",
                "canonical_amount": format_decimal(cf_item.amount),
                "reference_raw": cf_item.reference_raw,
                "reference_type": cf_item.reference_type,
                "category": cf_item.category,
                "source_run_id": cf_item.source_run_id,
                "evidence": cf_item.evidence,
            }
        ],
    )

    statement_path = run_dir / "02_extract/bank_statement.csv"
    outputs["02_extract/bank_statement.csv"] = write_csv(
        statement_path, list(BANK_STATEMENT_COLUMNS), inputs.bank_statement
    )
    bank_meta_path = run_dir / "02_extract/bank_meta.csv"
    outputs["02_extract/bank_meta.csv"] = write_csv(bank_meta_path, list(BANK_META_COLUMNS), [inputs.bank_meta])
    ledger_bank_path = run_dir / "03_convert/ledger_bank.csv"
    outputs["03_convert/ledger_bank.csv"] = write_csv(ledger_bank_path, list(LEDGER_BANK_COLUMNS), inputs.ledger_bank)
    ledger_meta_path = run_dir / "03_convert/ledger_meta.csv"
    outputs["03_convert/ledger_meta.csv"] = write_csv(ledger_meta_path, list(LEDGER_META_COLUMNS), [inputs.ledger_meta])

    out5 = run_dir / "05_match"
    for name, columns in (
        ("matches.csv", ["match_kind", "candidate_id", "txn_date", "bank_row_no", "ledger_row_no", "bank_amount", "ledger_amount", "direction", "currency", "evidence_note", "decided_by", "decided_on", "source_run_id"]),
        ("candidates.csv", ["candidate_id"]),
        ("hints.csv", ["hint_id"]),
        ("duplicates.csv", ["duplicate_id"]),
    ):
        outputs[f"05_match/{name}"] = write_csv(out5 / name, columns, [])
    match_report = {"stage": "05_match", "status": "PASS", "run_id": run_id, "counts": {"matches": {}, "candidates": {}, "hints": {}, "duplicates": {}}}
    outputs["05_match/match_report.json"] = write_json(out5 / "match_report.json", match_report)

    findings = build_findings(
        bank_rows=inputs.bank_canonical,
        ledger_rows=inputs.ledger_canonical,
        matches_rows=[],
        candidates_rows=[],
        hints_rows=[],
        duplicates_rows=[],
        run_id=run_id,
    )
    out6 = run_dir / "06_findings"
    out6.mkdir(parents=True, exist_ok=True)
    (out6 / "findings.csv").write_bytes(findings_csv_bytes(findings.findings, run_id))
    outputs["06_findings/findings.csv"] = sha256_file(out6 / "findings.csv")
    outputs["06_findings/findings_report.json"] = write_json(out6 / "findings_report.json", findings.report)

    out7 = run_dir / "07_reconcile"
    controls_doc = {
        "stage": "07_reconcile",
        "run_id": run_id,
        "math_status": result.math_status,
        "controls": {control.control_id: control_result_to_json(control) for control in result.controls},
    }
    outputs["07_reconcile/controls.json"] = write_json(out7 / "controls.json", controls_doc)
    outputs["07_reconcile/reconciliation_statement.md"] = write_text(out7 / "reconciliation_statement.md", result.statement_md)
    outputs["07_reconcile/reconcile_report.json"] = write_json(out7 / "reconcile_report.json", result.report)

    run_manifest = {
        "run_id": run_id,
        "status": "COMPLETE",
        "stages": {
            stage: {"status": "PASS", "outputs": {k: v for k, v in outputs.items() if k.startswith(f"{stage}/")}}
            for stage in ("02_extract", "03_convert", "05_match", "06_findings", "07_reconcile")
        },
    }
    write_json(run_dir / "run_manifest.json", run_manifest)
    intake_manifest = {
        "stage": "01_intake",
        "status": "PASS",
        "files": [
            {"role": "control_sheet", "copy_path": "01_intake/inputs/control_sheet.csv", "sha256": sha256_file(control_path)},
            {"role": "carried_forward", "copy_path": "01_intake/inputs/carried_forward.csv", "sha256": sha256_file(cf_path)},
        ],
    }
    write_json(run_dir / "01_intake/manifest.json", intake_manifest)
    return run_dir


def load_manifest(run_dir: Path) -> dict[str, Any]:
    return json.loads((run_dir / "run_manifest.json").read_text(encoding="utf-8"))


def rehash_in_manifest(run_dir: Path, rel: str) -> None:
    manifest = load_manifest(run_dir)
    digest = sha256_file(run_dir / rel)
    for record in manifest["stages"].values():
        if rel in record.get("outputs", {}):
            record["outputs"][rel] = digest
    write_json(run_dir / "run_manifest.json", manifest)


def rehash_intake_copy(run_dir: Path, rel: str) -> None:
    intake_manifest = json.loads((run_dir / "01_intake/manifest.json").read_text(encoding="utf-8"))
    digest = sha256_file(run_dir / rel)
    for item in intake_manifest["files"]:
        if item["copy_path"] == rel:
            item["sha256"] = digest
    write_json(run_dir / "01_intake/manifest.json", intake_manifest)


def run_stage08(run_dir: Path, **kwargs: Any) -> tuple[str, dict[str, str], dict[str, Any]]:
    return independent.run_independent_validation_in_run(
        run_dir=run_dir, run_id=load_manifest(run_dir)["run_id"], **kwargs
    )


# I1 -------------------------------------------------------------------------


def test_I1_independence_ast() -> None:
    """No engine module is imported, called or copied in independent.py."""
    source_path = Path(independent.__file__)
    tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"relative import in independent.py: {ast.dump(node)}"
            if node.module:
                imported.add(node.module.split(".")[0])
    leaked = imported & ENGINE_MODULE_NAMES
    assert "hmb_engine" not in imported
    assert leaked == set(), f"engine modules imported: {leaked}"

    # The module really recomputes: it exposes its own parser and stage-05 rule.
    assert independent._parse_amount("1,234.50") == Decimal("1234.50")
    with pytest.raises(ValueError):
        independent._parse_amount("12.5%")


# I2 -------------------------------------------------------------------------


@pytest.mark.parametrize("case", ["G01", "G05", "G09", "G11", "G13", "G39"])
def test_I2_clean_run_every_figure_agrees(tmp_path: Path, case: str) -> None:
    """Clean synthetic run: 08 PASS; every recomputed figure equals the engine's."""
    run_dir = build_unit_run(tmp_path, case)
    status, hashes, report = run_stage08(run_dir)
    failed = {cid: check for cid, check in report["checks"].items() if check["status"] != "PASS"}
    assert status == "PASS", failed
    assert report["first_differing_stage"] is None
    assert report["checks_failed"] == 0
    assert report["reason"] is None
    assert "08_independent_validation/validation_report.json" in hashes
    written = json.loads((run_dir / "08_independent_validation/validation_report.json").read_text(encoding="utf-8"))
    assert written["status"] == "PASS"
    check_ids = set(written["checks"])
    assert "stage05.auto_match" in check_ids
    for cid in ("stage05.candidates.C1", "stage05.candidates.C3", "stage05.candidates.C4", "stage05.candidates.C5", "stage05.candidates.C6"):
        assert cid in check_ids
    for cid in ("stage06.unmatched_rows", "stage06.counts.by_kind", "stage06.counts.by_severity", "stage06.partition"):
        assert cid in check_ids
    for cid in (
        "stage07.control_1_bank_foots",
        "stage07.control_3_ledger_foots",
        "stage07.control_5_pair_equality",
        "stage07.control_6_opening_agreement",
        "stage07.control_7_statement_identity",
    ):
        assert cid in check_ids
    assert "control_sheet" in check_ids


def test_I2_carried_forward_run_agrees(tmp_path: Path) -> None:
    """G31 with a carried-forward intake copy: 08 PASS, CF figures agree."""
    run_dir = build_g31_run(tmp_path)
    status, _hashes, report = run_stage08(run_dir)
    failed = {cid: check for cid, check in report["checks"].items() if check["status"] != "PASS"}
    assert status == "PASS", failed
    c6 = report["checks"]["stage07.control_6_opening_agreement"]
    assert c6["engine"]["cf_net"] == "-7500.00"
    assert c6["independent"]["cf_net"] == "-7500.00"


# I3 -------------------------------------------------------------------------


def test_I3_dropped_c3_candidate_names_stage05(tmp_path: Path) -> None:
    """A C3 candidate dropped from the engine's candidates.csv (copy re-hashed
    so the gate would pass) is caught by recomputation: first differing 05."""
    run_dir = build_unit_run(tmp_path, "G11")  # G11 carries two C3 candidates
    candidates_path = run_dir / "05_match/candidates.csv"
    with candidates_path.open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    kept = [r for r in rows if not (r["candidate_kind"] == "C3" and r["bank_row_no"] == "4" and r["ledger_row_no"] == "4")]
    assert len(kept) == len(rows) - 1
    with candidates_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()), lineterminator="\n")
        writer.writeheader()
        writer.writerows(kept)
    rehash_in_manifest(run_dir, "05_match/candidates.csv")

    status, _hashes, report = run_stage08(run_dir)
    assert status == "FAIL"
    assert report["first_differing_stage"] == "05_match"
    assert report["checks"]["stage05.candidates.C3"]["status"] == "FAIL"
    assert report["checks"]["stage06.unmatched_rows"]["status"] == "PASS"


def test_I3_extra_unmatched_finding_names_stage06(tmp_path: Path) -> None:
    """An extra UNMATCHED_ROW finding in findings.csv: first differing 06."""
    run_dir = build_unit_run(tmp_path, "G05")
    findings_path = run_dir / "06_findings/findings.csv"
    with findings_path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        rows = list(reader)
        fieldnames = list(reader.fieldnames or [])
    extra = dict(rows[0])  # an UNMATCHED_ROW finding
    assert extra["kind"] == "UNMATCHED_ROW"
    extra["finding_id"] = "UNMATCHED_ROW-ffff-ffff-ffff-ffff"
    extra["bank_row_nos"] = "1"  # a matched row: the engine's set now has an extra subject
    rows.append(extra)
    with findings_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    rehash_in_manifest(run_dir, "06_findings/findings.csv")

    status, _hashes, report = run_stage08(run_dir)
    assert status == "FAIL"
    assert report["first_differing_stage"] == "06_findings"
    assert report["checks"]["stage06.unmatched_rows"]["status"] == "FAIL"
    assert report["checks"]["stage05.auto_match"]["status"] == "PASS"


def test_I3_statement_total_off_names_stage07(tmp_path: Path) -> None:
    """A bank meta closing 0.01 off (copy re-hashed): first differing 07."""
    run_dir = build_unit_run(tmp_path, "G01")
    meta_path = run_dir / "02_extract/bank_meta.csv"
    text = meta_path.read_text(encoding="utf-8")
    meta_path.write_text(text.replace("125000.00", "125000.01", 1), encoding="utf-8")
    rehash_in_manifest(run_dir, "02_extract/bank_meta.csv")

    status, _hashes, report = run_stage08(run_dir)
    assert status == "FAIL"
    assert report["first_differing_stage"] == "07_reconcile"
    assert report["checks"]["stage07.control_1_bank_foots"]["status"] == "FAIL"
    assert report["checks"]["stage05.auto_match"]["status"] == "PASS"
    assert report["checks"]["stage06.partition"]["status"] == "PASS"


def test_I3_stage08_failure_is_control_failure_exit3(
    fixtures: Any, ledger_fixtures: Any, tmp_path: Any, monkeypatch: Any
) -> None:
    """Pipeline mapping: a stage-08 disagreement is CONTROL_FAILURE, exit 3,
    failure_returns_to 05_match, and the run headline never shows OPEN_ITEMS."""
    digest = "a" * 64
    fake_report = {
        "status": "FAIL",
        "reason": "DISAGREEMENT",
        "first_differing_stage": "05_match",
        "test_mode": {"status": "NOT_RUN"},
    }

    def fake_validate(**kwargs: Any) -> tuple[str, dict[str, str], dict[str, Any]]:
        return "FAIL", {"08_independent_validation/validation_report.json": digest}, fake_report

    monkeypatch.setattr(pipeline_module, "run_independent_validation_in_run", fake_validate)
    exit_code, manifest = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=tmp_path / "runs",
        ledger=ledger_fixtures.clean_xlsx,
        currency_decl=fixtures.currency_decl,
    )
    assert exit_code == 3
    assert manifest["headline"] == "CONTROL_FAILURE"
    assert manifest["failure_returns_to"] == "05_match"
    assert manifest["stages"]["08_independent_validation"]["status"] == "FAIL"
    assert manifest["stages"]["08_independent_validation"]["first_differing_stage"] == "05_match"


# I4 -------------------------------------------------------------------------


def test_I4_control_sheet_one_row_off(tmp_path: Path) -> None:
    """A control sheet one row off (intake copy re-hashed) fails stage 08."""
    run_dir = build_unit_run(tmp_path, "G01")
    control_path = run_dir / "01_intake/inputs/control_sheet.csv"
    text = control_path.read_text(encoding="utf-8")
    control_path.write_text(text.replace("row_count,3,", "row_count,4,", 1), encoding="utf-8")
    rehash_intake_copy(run_dir, "01_intake/inputs/control_sheet.csv")

    status, _hashes, report = run_stage08(run_dir)
    assert status == "FAIL"
    assert report["checks"]["control_sheet"]["status"] == "FAIL"
    assert report["checks"]["control_sheet"]["independent"]["differences"] == {"row_count": "-1.00"}


# I5 -------------------------------------------------------------------------


def _signed_expected(path: Path, rows: list[tuple[str, str, str]]) -> str:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(["test_id", "metric", "expected_value"])
        writer.writerows(rows)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_I5_expected_results_tampered(tmp_path: Path) -> None:
    """HT-06: an expected-results file changed after signing voids stage 08."""
    run_dir = build_unit_run(tmp_path / "case", "G01")
    expected = tmp_path / "expected_g01.csv"
    signing_hash = _signed_expected(
        expected,
        [("G01", "match.auto_match", "3"), ("G01", "stage7.exit_code", "0")],
    )
    expected.write_text(expected.read_text(encoding="utf-8") + "G01,match.auto_match,3\n", encoding="utf-8")

    status, _hashes, report = run_stage08(run_dir, expected_path=expected, expected_sha256=signing_hash)
    assert status == "FAIL"
    assert report["reason"] == "EXPECTED_RESULTS_TAMPERED"
    assert report["test_mode"]["status"] == "FAIL"
    assert report["first_differing_stage"] is None
    assert report["checks"] == {}

    # An invalid signing hash voids stage 08 as well.
    status2, _h2, report2 = run_stage08(run_dir, expected_path=expected, expected_sha256="not-hex")
    assert status2 == "FAIL"
    assert report2["reason"] == "EXPECTED_RESULTS_TAMPERED"


def test_I5_expected_cli_pairing(fixtures: Any, tmp_path: Path) -> None:
    """--expected without --expected-sha256 (and vice versa) is refused."""
    expected = tmp_path / "expected.csv"
    _signed_expected(expected, [("G01", "match.auto_match", "3")])
    result = run_cli(
        "run",
        "--source", str(fixtures.good_pdf),
        "--control", str(fixtures.good_control),
        "--out", str(tmp_path / "runs"),
        "--ledger", str(fixtures.good_pdf),
        "--expected", str(expected),
    )
    assert result.returncode == 2
    assert "--expected and --expected-sha256 must be given together" in result.stdout


# I6 -------------------------------------------------------------------------

# Expected values written from the acceptance register (register base scenario
# B, before owner acceptance where the register defers).
GOLDEN_EXPECTED: dict[str, list[tuple[str, str, str]]] = {
    "G01": [
        ("G01", "match.auto_match", "3"),
        ("G01", "findings.total", "0"),
        ("G01", "stage7.math_status", "BALANCED"),
        ("G01", "stage7.difference", "0.00"),
        ("G01", "stage7.headline", "READY_FOR_APPROVAL"),
        ("G01", "stage7.exit_code", "0"),
    ],
    "G05": [
        ("G05", "match.auto_match", "2"),
        ("G05", "match.candidates.C1", "1"),
        ("G05", "findings.by_kind.UNMATCHED_ROW", "2"),
        ("G05", "findings.by_kind.CANDIDATE", "1"),
        ("G05", "stage7.headline", "OPEN_ITEMS"),
        ("G05", "stage7.exit_code", "1"),
    ],
    "G09": [
        ("G09", "match.auto_match", "2"),
        ("G09", "match.hints.H1", "1"),
        ("G09", "stage7.difference", "0.00"),
        ("G09", "stage7.headline", "OPEN_ITEMS"),
        ("G09", "stage7.exit_code", "1"),
    ],
    "G13": [
        ("G13", "match.auto_match", "3"),
        ("G13", "match.duplicates.D1", "1"),
        ("G13", "match.candidates.C4", "2"),
        ("G13", "stage7.headline", "OPEN_ITEMS"),
        ("G13", "stage7.exit_code", "1"),
    ],
    "G39": [
        ("G39", "match.auto_match", "3"),
        ("G39", "match.candidates.C6", "1"),
        ("G39", "stage7.difference", "0.00"),
        ("G39", "stage7.headline", "OPEN_ITEMS"),
        ("G39", "stage7.exit_code", "1"),
    ],
}


@pytest.mark.parametrize("case", ["G01", "G05", "G09", "G13", "G39"])
def test_I6_test_mode_golden(tmp_path: Path, case: str) -> None:
    """HT-06 golden mode: the engine's outputs equal the signed register values."""
    run_dir = build_unit_run(tmp_path / "case", case)
    expected = tmp_path / f"expected_{case}.csv"
    signing_hash = _signed_expected(expected, GOLDEN_EXPECTED[case])

    status, _hashes, report = run_stage08(run_dir, expected_path=expected, expected_sha256=signing_hash)
    assert status == "PASS", report["test_mode"]
    assert report["test_mode"]["status"] == "PASS"
    assert report["test_mode"]["mismatches"] == []
    assert report["checks"]["expected_results.metrics"]["status"] == "PASS"


def test_I6_test_mode_metric_mismatch(tmp_path: Path) -> None:
    """A signed metric the engine does not reproduce is a disagreement (exit 3
    at pipeline level; FAIL naming the metric's stage)."""
    run_dir = build_unit_run(tmp_path / "case", "G01")
    expected = tmp_path / "expected_bad.csv"
    signing_hash = _signed_expected(expected, [("G01", "match.auto_match", "4")])
    status, _hashes, report = run_stage08(run_dir, expected_path=expected, expected_sha256=signing_hash)
    assert status == "FAIL"
    assert report["reason"] == "EXPECTED_RESULTS_MISMATCH"
    assert report["first_differing_stage"] == "05_match"
    assert report["test_mode"]["mismatches"] == ["G01:match.auto_match"]


# I7 -------------------------------------------------------------------------


def test_I7_not_run_and_output_tamper_blocks_gate(
    fixtures: Any, ledger_fixtures: Any, tmp_path: Path
) -> None:
    """07 FAIL -> 08 NOT_RUN; a changed byte in a 07 output blocks 08."""
    bad_cf = tmp_path / "carried_forward_bad.csv"
    bad_cf.write_text("item_id,side\nX,BANK\n", encoding="utf-8")
    exit_code, manifest = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=tmp_path / "runs",
        ledger=ledger_fixtures.clean_xlsx,
        currency_decl=fixtures.currency_decl,
        carried_forward=bad_cf,
    )
    assert exit_code == 3  # stage 07 fails closed on the malformed CF list
    assert manifest["stages"]["07_reconcile"]["status"] == "FAIL"
    assert manifest["stages"]["08_independent_validation"]["status"] == "NOT_RUN"

    ok_code, ok_manifest = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=tmp_path / "runs",
        ledger=ledger_fixtures.clean_xlsx,
        currency_decl=fixtures.currency_decl,
    )
    assert ok_code == 1  # OPEN_ITEMS
    assert ok_manifest["stages"]["08_independent_validation"]["status"] == "PASS"
    run_dir = tmp_path / "runs" / ok_manifest["run_id"]

    target = run_dir / "07_reconcile" / "controls.json"
    original = target.read_bytes()
    try:
        with target.open("ab") as handle:
            handle.write(b" ")
        decision = check_predecessor(run_dir, "08_independent_validation")
        assert not decision.allowed
        assert decision.code == "OUTPUT_HASH_MISMATCH"
    finally:
        target.write_bytes(original)
    assert check_predecessor(run_dir, "08_independent_validation").allowed


# I8 -------------------------------------------------------------------------


def test_I8_console_single_headline_and_masking(
    fixtures: Any, ledger_fixtures: Any, tmp_path: Path, capsys: Any
) -> None:
    """Console: one headline: line only (stage 04 renamed validate_headline:),
    no rows, masking (K13) holds."""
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
    out = captured.out

    headline_lines = [line for line in out.splitlines() if line.startswith("headline:")]
    assert headline_lines == ["headline: OPEN_ITEMS"]
    assert "validate_headline: READY_FOR_APPROVAL" in out
    assert "08_independent_validation: PASS" in out
    assert "validation_counts: passed=23 | failed=0" in out
    assert "first_differing_stage:" not in out
    assert "08_independent_validation/validation_report.json" in out  # hashes only

    # No statement rows, no descriptions, no long digit runs (K13).
    assert "SYNTHETIC" not in out
    assert "description" not in out
    assert "narration" not in out
    assert_no_long_digits(out)


# I9 -------------------------------------------------------------------------


_EXTENDED_DECISION_COLUMNS = (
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


def build_decisions_unit_run(tmp_path: Path, case: str = "ST02", run_id: str = "RUNI9") -> Path:
    """A synthetic unit run whose stage 05 applied an owner decisions file:
    ACCEPT of the C1 candidate, REJECT of one C4 candidate, plus HINT,
    DUPLICATE_GROUP and FINDING lines that stage 05 must leave to stage 09."""
    bank, ledger = case_rows(case)
    run1 = run_matching(bank_rows=bank, ledger_rows=ledger, run_id="RUN1")
    c1 = next(c for c in run1.candidates if c.kind == "C1")
    c4 = sorted((c for c in run1.candidates if c.kind == "C4"), key=lambda c: c.candidate_id)[0]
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
    hint_id = run1_files["hints.csv"][1][0]["hint_id"]
    dup_id = run1_files["duplicates.csv"][1][0]["duplicate_id"]
    finding_row = next(f.to_row("RUN1") for f in run1_findings.findings if f.kind == "UNMATCHED_ROW")

    def decision(item_type: str, item_id: str, decision_value: str, category: str = "", evidence: str = "") -> dict[str, str]:
        return {
            "run_id": "RUN1",
            "item_type": item_type,
            "item_id": item_id,
            "decision": decision_value,
            "category": category,
            "evidence_ref": evidence,
            "journal_id": "",
            "bank_correction_ref": "",
            "decided_by": "SYNTHETIC_OWNER",
            "decided_on": "2026-12-27",
        }

    decisions = [
        decision("CANDIDATE", c1.candidate_id, "ACCEPT", evidence="owner confirmed, synthetic"),
        decision("CANDIDATE", c4.candidate_id, "REJECT"),
        decision("HINT", hint_id, "DISMISS", evidence="synthetic dismissal"),
        decision("DUPLICATE_GROUP", dup_id, "KEEP_BOTH"),
        decision("FINDING", finding_row["finding_id"], "CLASSIFY", category="UNKNOWN"),
    ]
    match = run_matching(
        bank_rows=bank,
        ledger_rows=ledger,
        run_id=run_id,
        decisions=decisions,
        decisions_format="extended",
        prior_candidate_index={"RUN1": {c.candidate_id for c in run1.candidates}},
        prior_row_hashes={"RUN1": run1.report["row_hashes"]},
    )
    assert match.status == "PASS", match.report
    assert match.report["decisions"]["accepted"] == 1
    assert match.report["decisions"]["rejected"] == 1

    files = match.output_files
    findings = build_findings(
        bank_rows=bank,
        ledger_rows=ledger,
        matches_rows=files["matches.csv"][1],
        candidates_rows=files["candidates.csv"][1],
        hints_rows=files["hints.csv"][1],
        duplicates_rows=files["duplicates.csv"][1],
        run_id=run_id,
    )
    assert findings.status == "PASS", findings.report

    inputs = unit_inputs(case, bank_closing="121000.00", ledger_closing="123000.00")
    inputs.matches = files["matches.csv"][1]
    inputs.findings = [f.to_row(run_id) for f in findings.findings]
    result = build_reconciliation(inputs, run_id)

    run_dir = tmp_path / f"unit_run_{case}_decisions"
    outputs: dict[str, str] = {}
    control_path = run_dir / "01_intake/inputs/control_sheet.csv"
    write_text(control_path, _control_sheet_bytes(inputs.control))

    statement_rows = []
    running = Decimal(inputs.bank_meta["opening_balance"])
    bank_refs = {raw["row_no"]: raw for raw in bank}
    for raw in inputs.bank_statement:
        running += Decimal(raw["credit"]) - Decimal(raw["debit"])
        row = dict(raw)
        row["stated_balance"] = format_decimal(running)
        row["computed_balance"] = format_decimal(running)
        canonical = bank_refs.get(raw["row_no"], {})
        for col in (
            "reference_raw",
            "reference_type",
            "reference_origin",
            "reference_relation",
            "fx_flag",
            "orig_currency_raw",
            "orig_amount_raw",
        ):
            row[col] = canonical.get(col, "")
        statement_rows.append(row)
    outputs["02_extract/bank_statement.csv"] = write_csv(
        run_dir / "02_extract/bank_statement.csv", list(BANK_STATEMENT_COLUMNS), statement_rows
    )
    outputs["02_extract/bank_meta.csv"] = write_csv(
        run_dir / "02_extract/bank_meta.csv", list(BANK_META_COLUMNS), [inputs.bank_meta]
    )
    outputs["03_convert/ledger_bank.csv"] = write_csv(
        run_dir / "03_convert/ledger_bank.csv",
        list(LEDGER_BANK_COLUMNS),
        [{col: raw.get(col, "") for col in LEDGER_BANK_COLUMNS} for raw in ledger],
    )
    outputs["03_convert/ledger_meta.csv"] = write_csv(
        run_dir / "03_convert/ledger_meta.csv", list(LEDGER_META_COLUMNS), [inputs.ledger_meta]
    )

    out5 = run_dir / "05_match"
    for name, (columns, rows) in files.items():
        outputs[f"05_match/{name}"] = write_csv(out5 / name, columns, rows)
    outputs["05_match/match_report.json"] = write_json(out5 / "match_report.json", match.report)

    out6 = run_dir / "06_findings"
    out6.mkdir(parents=True, exist_ok=True)
    (out6 / "findings.csv").write_bytes(findings_csv_bytes(findings.findings, run_id))
    outputs["06_findings/findings.csv"] = sha256_file(out6 / "findings.csv")
    outputs["06_findings/findings_report.json"] = write_json(out6 / "findings_report.json", findings.report)

    out7 = run_dir / "07_reconcile"
    controls_doc = {
        "stage": "07_reconcile",
        "run_id": run_id,
        "math_status": result.math_status,
        "controls": {control.control_id: control_result_to_json(control) for control in result.controls},
    }
    outputs["07_reconcile/controls.json"] = write_json(out7 / "controls.json", controls_doc)
    outputs["07_reconcile/reconciliation_statement.md"] = write_text(out7 / "reconciliation_statement.md", result.statement_md)
    outputs["07_reconcile/reconcile_report.json"] = write_json(out7 / "reconcile_report.json", result.report)

    decisions_path = run_dir / "01_intake/inputs/decisions.csv"
    write_csv(decisions_path, list(_EXTENDED_DECISION_COLUMNS), decisions)

    run_manifest = {
        "run_id": run_id,
        "engine_version": "synthetic",
        "status": "COMPLETE",
        "stages": {
            stage: {"status": "PASS", "outputs": {k: v for k, v in outputs.items() if k.startswith(f"{stage}/")}}
            for stage in ("02_extract", "03_convert", "05_match", "06_findings", "07_reconcile")
        },
    }
    write_json(run_dir / "run_manifest.json", run_manifest)
    write_json(
        run_dir / "01_intake/manifest.json",
        {
            "stage": "01_intake",
            "status": "PASS",
            "files": [
                {
                    "role": "control_sheet",
                    "copy_path": "01_intake/inputs/control_sheet.csv",
                    "sha256": sha256_file(control_path),
                },
                {
                    "role": "owner_decisions",
                    "copy_path": "01_intake/inputs/decisions.csv",
                    "sha256": sha256_file(decisions_path),
                },
            ],
        },
    )
    return run_dir


def test_I9_owner_decisions_accepts_agree_23_of_23(tmp_path: Path) -> None:
    """A run whose intake holds decisions.csv: 08 applies the CANDIDATE ACCEPT
    (HUMAN_CONFIRMED pair, rows leave the unmatched set, the candidate and its
    spent siblings leave the candidate sets) and the REJECT (which decides only
    that candidate; the row stays open). FINDING, HINT and DUPLICATE_GROUP
    lines do not change 08's counts. All 23 checks agree."""
    run_dir = build_decisions_unit_run(tmp_path)
    status, _hashes, report = run_stage08(run_dir)
    assert status == "PASS"
    assert report["reason"] is None
    assert report["first_differing_stage"] is None
    assert report["checks_passed"] == 23
    assert report["checks_failed"] == 0
    assert report["owner_decisions"] == {
        "supplied": 5,
        "candidate_decisions": 2,
        "accepted_rows": 2,
    }
    assert report["checks"]["stage05.candidates.C1"]["status"] == "PASS"
    assert report["checks"]["stage05.candidates.C4"]["status"] == "PASS"


def test_I9b_tampered_matches_disagree(tmp_path: Path) -> None:
    """The same run, but stage 05's matches.csv altered after the fact (the
    HUMAN_CONFIRMED row dropped, manifest re-hashed): 08 still reports a
    DISAGREEMENT, first differing at stage 06 (the accepted rows re-enter the
    unmatched set the independent side recomputes)."""
    run_dir = build_decisions_unit_run(tmp_path)
    matches_path = run_dir / "05_match" / "matches.csv"
    with matches_path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        rows = list(reader)
        fieldnames = list(reader.fieldnames or [])
    kept = [row for row in rows if row["match_kind"] != "HUMAN_CONFIRMED"]
    assert len(kept) == len(rows) - 1
    write_csv(matches_path, fieldnames, kept)
    rehash_in_manifest(run_dir, "05_match/matches.csv")

    status, _hashes, report = run_stage08(run_dir)
    assert status == "FAIL"
    assert report["reason"] == "DISAGREEMENT"
    assert report["first_differing_stage"] == "06_findings"
    failed = [name for name, check in report["checks"].items() if check["status"] != "PASS"]
    assert "stage06.unmatched_rows" in failed
