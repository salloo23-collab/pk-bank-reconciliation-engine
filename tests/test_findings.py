"""Stage 06 findings tests G1-G9 (TASK_G_KIMI.md).

ST02/ST05 (status tests) and G02/G03/G04 (suggested categories) cover the
stage-06 part only; headline OPEN_ITEMS and the statement difference belong to
stage 07: DEFERRED_TO_07 in every docstring below.
"""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from hmb_engine.findings import (
    FINDING_SEVERITIES,
    Finding,
    build_findings,
    check_prior_findings_hash,
    order_findings,
    parse_source_rows,
    run_findings_in_run,
    verify_findings_integrity,
)
from hmb_engine.gate import check_predecessor, load_run_manifest, recheck_run, save_run_manifest, verify_log_chain
from hmb_engine.intake import copy_readonly
from hmb_engine.match import run_matching, run_matching_in_run
from hmb_engine.pipeline import build_console_lines, execute_run
from hmb_engine.util import sha256_file, write_json
from tests.fixtures_match import case_rows
from tests.fixtures_validate import create_base_run, read_csv_rows, write_csv_rows
from tests.fixtures_ledger import LedgerFixtureBundle, generate_ledger_fixtures
from tests.test_extract_and_layout import assert_no_long_digits


@pytest.fixture(scope="session")
def ledger_fixtures(fixtures: Any, tmp_path_factory: pytest.TempPathFactory) -> LedgerFixtureBundle:
    folder = tmp_path_factory.mktemp("synthetic_findings_ledgers")
    return generate_ledger_fixtures(folder, oct_rows=fixtures.expected_rows, opening=fixtures.opening)


def run_case_findings(case: str, run_id: str = "RUN1") -> tuple[Any, Any]:
    bank, ledger = case_rows(case)
    match = run_matching(bank_rows=bank, ledger_rows=ledger, run_id=run_id)
    assert match.status == "PASS", match.report
    files = match.output_files
    result = build_findings(
        bank_rows=bank,
        ledger_rows=ledger,
        matches_rows=files["matches.csv"][1],
        candidates_rows=files["candidates.csv"][1],
        hints_rows=files["hints.csv"][1],
        duplicates_rows=files["duplicates.csv"][1],
        run_id=run_id,
    )
    assert result.status == "PASS", result.report
    return match, result


def finding_rows(result: Any) -> list[dict[str, str]]:
    return [f.to_row("RUN1") for f in result.findings]


def make_findings_run(root: Path, run_name: str) -> Path:
    """A run folder whose stage 05 yields one C1 candidate (ledger CHQ101 shifted)."""

    def shift(run_dir: Path) -> None:
        path = run_dir / "03_convert" / "ledger_canonical.csv"
        header, rows = read_csv_rows(path)
        rows[1]["txn_date"] = "2026-11-08"
        write_csv_rows(path, header, rows)

    run_dir = create_base_run(root, run_name, mutate=shift)
    status5, _hashes5, _report5 = run_matching_in_run(run_dir=run_dir, run_id=run_name, out_root=root)
    assert status5 == "PASS"
    status6, _hashes6, report6 = run_findings_in_run(run_dir=run_dir, run_id=run_name)
    assert status6 == "PASS", report6
    return run_dir


def attach_prior_findings(run_dir: Path, prior_csv: Path) -> None:
    """Record a prior_findings intake file in the (synthetic) intake manifest."""
    dst = run_dir / "01_intake" / "inputs" / "prior_findings.csv"
    copy_readonly(prior_csv, dst)
    manifest_path = run_dir / "01_intake" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["files"].append(
        {
            "role": "prior_findings",
            "original_path": str(prior_csv.resolve()),
            "copy_path": "01_intake/inputs/prior_findings.csv",
            "sha256": sha256_file(dst),
            "size_bytes": dst.stat().st_size,
            "detected_type": "CSV",
        }
    )
    write_json(manifest_path, manifest)
    run_manifest = load_run_manifest(run_dir)
    intake_sha = sha256_file(manifest_path)
    intake_record = run_manifest["stages"]["01_intake"]
    intake_record["manifest_sha256"] = intake_sha
    intake_record["outputs"]["01_intake/manifest.json"] = intake_sha
    intake_record["outputs"]["01_intake/inputs/prior_findings.csv"] = sha256_file(dst)
    save_run_manifest(run_dir, run_manifest)


def test_G1_st02_every_item_is_a_finding() -> None:
    """ST02 (G05+G09+G13 combined): findings.csv holds every candidate, hint and duplicate
    group plus every unmatched row; counts per kind equal the expected counts. DEFERRED_TO_07."""
    match, result = run_case_findings("ST02")
    counts = result.report["counts"]
    assert counts["by_kind"] == {
        "UNMATCHED_ROW": 7,
        "CANDIDATE": 3,
        "HINT": 1,
        "DUPLICATE_GROUP": 1,
        "INFO": 0,
    }
    assert counts["total"] == 12

    # Every stage-05 item is a finding.
    candidate_ids = {c.candidate_id for c in match.candidates}
    hint_ids = {h.hint_id for h in match.hints}
    dup_ids = {dup_id for dup_id, _kind, _members in match.duplicate_groups}
    rows = finding_rows(result)
    assert {cid for row in rows for cid in row["candidate_ids"].split(";") if cid} >= candidate_ids
    assert {hid for row in rows for hid in row["hint_ids"].split(";") if hid} >= hint_ids
    assert {did for row in rows for did in row["duplicate_ids"].split(";") if did} >= dup_ids

    # Every unmatched row is a finding, listing what it belongs to.
    matched = {
        (side, n)
        for m in match.matches_rows
        for side in ("bank", "ledger")
        for n in ([int(x) for x in m[f"{side}_row_no"].split(";") if x])
    }
    by_key = parse_source_rows(*case_rows("ST02"))
    for key in sorted(set(by_key) - matched):
        subjects = [f for f in result.findings if f.kind == "UNMATCHED_ROW" and key in f.member_keys()]
        assert len(subjects) == 1, key
        row = subjects[0].to_row("RUN1")
        assert row["side"] == key[0] and row["bank_row_nos" if key[0] == "bank" else "ledger_row_nos"] == str(key[1])
        if key == ("bank", 2):
            assert row["candidate_ids"].startswith("C1-")
        if key in (("bank", 4), ("bank", 5)):
            assert row["duplicate_ids"].startswith("D1-")
        if key == ("ledger", 3):
            assert row["hint_ids"].startswith("H1-")

    # CANDIDATE findings carry the code and labels.
    kinds = {(f.code, ";".join(f.labels)) for f in result.findings if f.kind == "CANDIDATE"}
    assert kinds == {("C1", ""), ("C4", "AMBIGUOUS")}


def test_G2_st05_severity_ordering() -> None:
    """ST05: mixed UNMATCHED, CANDIDATE, HINT and INFO findings are ordered by severity;
    nothing dropped. DEFERRED_TO_07."""
    _match, result = run_case_findings("ST02INFO")
    rows = finding_rows(result)
    ranks = [FINDING_SEVERITIES.index(row["severity"]) for row in rows]
    assert ranks == sorted(ranks)
    assert rows[0]["severity"] == "UNMATCHED"
    assert rows[-1]["severity"] == "INFO"
    counts = result.report["counts"]
    assert counts["by_severity"]["UNMATCHED"] == 10  # 8 from ST02 + fx row + counterleg row
    assert counts["by_severity"]["CANDIDATE"] == 3
    assert counts["by_severity"]["HINT"] == 1
    assert counts["by_severity"]["INFO"] == 2
    assert counts["total"] == len(rows)

    # Ordering within a severity follows the processing order (date, amount, source, row_no).
    unmatched = [row for row in rows if row["severity"] == "UNMATCHED"]
    keys = [(row["txn_date"], Decimal(row["amount"]), row["side"]) for row in unmatched]
    assert keys == sorted(keys, key=lambda k: (k[0], k[1], 0 if k[2] in ("bank", "both") else 1))


def test_G2_unit_control_reject_error_sort_above() -> None:
    """PD-11: a synthetic CONTROL / REJECT / ERROR finding sorts above UNMATCHED/CANDIDATE/
    HINT/INFO; the full severity order is implemented. Unit level (these severities never
    arise at stage 06 on a run that reached it). DEFERRED_TO_07."""
    _match, result = run_case_findings("ST02INFO")

    def synthetic(severity: str) -> Finding:
        return Finding(
            kind="UNMATCHED_ROW",
            severity=severity,
            txn_date=date(2026, 11, 30),
            amount=Decimal("150.00"),
            side="bank",
            bank_rows=(9,),
        )

    mixed = [synthetic("ERROR"), synthetic("CONTROL"), *result.findings, synthetic("REJECT")]
    ordered = order_findings(mixed)
    assert [f.severity for f in ordered[:3]] == ["CONTROL", "REJECT", "ERROR"]
    rest = [f.severity for f in ordered[3:]]
    assert set(rest) <= {"UNMATCHED", "CANDIDATE", "HINT", "INFO"}
    assert "UNMATCHED" in rest
    assert len(ordered) == len(mixed)  # nothing dropped


@pytest.mark.parametrize(
    ("case", "side", "direction", "category"),
    [
        ("G02G", "bank", "OUT", "BANK_ITEM_NOT_IN_LEDGER"),
        ("BANK_IN", "bank", "IN", "BANK_ITEM_NOT_IN_LEDGER"),
        ("G03G", "ledger", "IN", "DEPOSIT_IN_TRANSIT"),
        ("G04G", "ledger", "OUT", "OUTSTANDING_PAYMENT"),
    ],
)
def test_G3_suggested_categories(case: str, side: str, direction: str, category: str) -> None:
    """G02/G03/G04: suggested category from side and direction only, labelled SUGGESTED;
    every new finding is OPEN. DEFERRED_TO_07."""
    _match, result = run_case_findings(case)
    unmatched = [f for f in result.findings if f.kind == "UNMATCHED_ROW"]
    assert len(unmatched) == 1
    finding = unmatched[0]
    assert finding.side == side and finding.direction == direction
    assert finding.suggested_category == category
    row = finding.to_row("RUN1")
    assert row["category_label"] == "SUGGESTED"
    assert row["status"] == "OPEN"
    expected = {"BANK_ITEM_NOT_IN_LEDGER": 0, "DEPOSIT_IN_TRANSIT": 1, "OUTSTANDING_PAYMENT": 2}
    assert list(result.report["counts"]["by_suggested_category"].keys()) == [
        "BANK_ITEM_NOT_IN_LEDGER",
        "DEPOSIT_IN_TRANSIT",
        "OUTSTANDING_PAYMENT",
    ]
    assert result.report["counts"]["by_suggested_category"][category] == 1
    assert sum(result.report["counts"]["by_suggested_category"].values()) == 1

    # Candidate / hint / duplicate / INFO findings get no category.
    _match, st02 = run_case_findings("ST02")
    assert all(f.suggested_category == "" for f in st02.findings if f.kind != "UNMATCHED_ROW")


def test_G4_history_append_only_and_hash_gate(tmp_path: Path, fixtures: Any, ledger_fixtures: Any) -> None:
    """History: run 2 with prior findings keeps every prior row byte-identical and in order,
    appends run 2's rows; an edited prior file is detected by its hash. DEFERRED_TO_07."""
    root = tmp_path / "runs"
    run1 = make_findings_run(root, "RUN1")
    history1 = (run1 / "06_findings" / "findings_history.csv").read_bytes()
    findings1 = (run1 / "06_findings" / "findings.csv").read_bytes()
    assert history1 == findings1  # run 1 history = its own findings
    run1_rows = history1.splitlines()
    assert len(run1_rows) == 1 + 3  # header + 2 UNMATCHED_ROW + 1 CANDIDATE

    # Run 2 appends: prior bytes untouched, run-2 rows appended.
    run2 = make_findings_run(root, "RUN2")
    status, hashes, report = run_findings_in_run(
        run_dir=run2,
        run_id="RUN2",
        prior_findings_path=run1 / "06_findings" / "findings_history.csv",
    )
    assert status == "PASS", report
    history2 = (run2 / "06_findings" / "findings_history.csv").read_bytes()
    assert history2.startswith(history1)
    findings2 = (run2 / "06_findings" / "findings.csv").read_bytes()
    assert history2[len(history1) :] == findings2.split(b"\n", 1)[1]  # run 2's rows appended verbatim under one header
    assert report["history"] == {"supplied": True, "prior_rows": 3, "appended_rows": 3, "prior_sha256": sha256_file(run1 / "06_findings" / "findings_history.csv")}
    assert "06_findings/findings_history.csv" in hashes

    # The finding_id is stable across runs (same inputs -> same ids).
    _h2, rows2 = read_csv_rows(run2 / "06_findings" / "findings_history.csv")
    ids1 = [row["finding_id"] for row in read_csv_rows(run1 / "06_findings" / "findings.csv")[1]]
    ids2 = [row["finding_id"] for row in rows2]
    assert ids2 == ids1 + ids1

    # An edited prior file is detected by its hash (intake copy vs intake record).
    run3 = make_findings_run(root, "RUN3")
    attach_prior_findings(run3, run1 / "06_findings" / "findings_history.csv")
    intake_manifest = json.loads((run3 / "01_intake" / "manifest.json").read_text(encoding="utf-8"))
    assert check_prior_findings_hash(run3, intake_manifest) is None
    copy = run3 / "01_intake" / "inputs" / "prior_findings.csv"
    import os

    os.chmod(copy, 0o644)  # the intake copy is read-only; an editor would clear the bit first
    with copy.open("ab") as handle:
        handle.write(b"# edited\n")
    assert check_prior_findings_hash(run3, intake_manifest) == "FINDINGS_COPY_MISMATCH"

    # A prior file with a foreign header is rejected (fail closed), no history written.
    bogus = tmp_path / "bogus_history.csv"
    bogus.write_bytes(b"not,a,findings,file\n1,2,3\n")
    run4 = create_base_run(root, "RUN4")
    status5b, _h5b, _r5b = run_matching_in_run(run_dir=run4, run_id="RUN4", out_root=root)
    assert status5b == "PASS"
    status4, _hashes4, report4 = run_findings_in_run(run_dir=run4, run_id="RUN4", prior_findings_path=bogus)
    assert status4 == "FAIL"
    assert report4["failure_code"] == "FINDINGS_HISTORY_INVALID"
    assert not (run4 / "06_findings" / "findings_history.csv").exists()

    # End to end through intake and the pipeline: --prior-findings is copied and hashed.
    out_root = tmp_path / "e2e_runs"
    exit_code, manifest = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=out_root,
        ledger=ledger_fixtures.clean_xlsx,
        currency_decl=fixtures.currency_decl,
        prior_findings=run1 / "06_findings" / "findings_history.csv",
    )
    assert exit_code == 1  # stage 07 OPEN_ITEMS (PD-11)
    assert manifest["stages"]["06_findings"]["status"] == "PASS"
    run_dir = out_root / manifest["run_id"]
    record = next(item for item in manifest["stages"]["01_intake"]["outputs"] if "prior_findings" in item)
    assert record == "01_intake/inputs/prior_findings.csv"
    e2e_history = (run_dir / "06_findings" / "findings_history.csv").read_bytes()
    assert e2e_history.startswith(history1)


def test_G5_stable_ids() -> None:
    """The same inputs give the same finding_id values in two runs (content-derived). DEFERRED_TO_07."""
    _m1, r1 = run_case_findings("ST02", run_id="RUNA")
    _m2, r2 = run_case_findings("ST02", run_id="RUNB")
    assert [f.finding_id for f in r1.findings] == [f.finding_id for f in r2.findings]
    assert len({f.finding_id for f in r1.findings}) == len(r1.findings)


def test_G6_partition_and_traceability(tmp_path: Path) -> None:
    """Partition: a row deleted from the finding set -> FAIL; every finding traces to existing
    source rows. DEFERRED_TO_07."""
    bank, ledger = case_rows("ST02")
    match = run_matching(bank_rows=bank, ledger_rows=ledger, run_id="RUN1")
    files = match.output_files
    result = build_findings(
        bank_rows=bank,
        ledger_rows=ledger,
        matches_rows=files["matches.csv"][1],
        candidates_rows=files["candidates.csv"][1],
        hints_rows=files["hints.csv"][1],
        duplicates_rows=files["duplicates.csv"][1],
        run_id="RUN1",
    )
    matched = {
        (side, int(n))
        for m in match.matches_rows
        for side in ("bank", "ledger")
        for n in m[f"{side}_row_no"].split(";")
        if n
    }
    by_key = parse_source_rows(bank, ledger)

    # Intact set: no breaches.
    assert verify_findings_integrity(result.findings, matched, by_key) == []

    # Delete one UNMATCHED_ROW finding: partition breach.
    tampered = [f for f in result.findings if not (f.kind == "UNMATCHED_ROW" and ("bank", 2) in f.member_keys())]
    breaches = verify_findings_integrity(tampered, matched, by_key)
    assert any(b.startswith("PARTITION_BREACH") for b in breaches)

    # A finding on a row that does not exist: traceability breach.
    ghost = Finding(kind="UNMATCHED_ROW", severity="UNMATCHED", txn_date=date(2026, 11, 1), amount=Decimal("1.00"), ledger_rows=(999,))
    breaches = verify_findings_integrity([*result.findings, ghost], matched, by_key)
    assert any(b.startswith("TRACEABILITY_BREACH") for b in breaches)

    # Two UNMATCHED_ROW findings on the same row: partition breach.
    dup = [f for f in result.findings if f.kind == "UNMATCHED_ROW" and ("bank", 2) in f.member_keys()][0]
    breaches = verify_findings_integrity([*result.findings, dup], matched, by_key)
    assert any(b.startswith("PARTITION_BREACH") for b in breaches)

    # At run level: a stage-05 matches row naming a row the canonical files do not
    # have -> stage 06 FAILs with a traceability breach.
    root = tmp_path / "runs"
    run_dir = make_findings_run(root, "RUNP")
    matches_path = run_dir / "05_match" / "matches.csv"
    header, rows = read_csv_rows(matches_path)
    rows[0]["ledger_row_no"] = "999"
    write_csv_rows(matches_path, header, rows)
    status, _hashes, report = run_findings_in_run(run_dir=run_dir, run_id="RUNP")
    assert status == "FAIL"
    assert report["failure_code"] == "TRACEABILITY_BREACH"
    assert report["integrity"]["traceability"] == "FAIL"


def test_G7_info_findings() -> None:
    """INFO: an fx_flag row (PD-19) and a TRANSFER_COUNTERLEG row (OD-85) each give one INFO
    finding; information only. DEFERRED_TO_07."""
    match, result = run_case_findings("INFO")
    info = [f for f in result.findings if f.kind == "INFO"]
    assert len(info) == 2
    fx = next(f for f in info if f.code == "INFO_FX_ORIGINAL_CURRENCY")
    assert fx.side == "bank" and fx.severity == "INFO" and fx.status == "OPEN"
    assert fx.suggested_category == ""
    assert "orig_currency=USD" in fx.info_detail and "orig_amount=9.01" in fx.info_detail
    counterleg = next(f for f in info if f.code == "INFO_TRANSFER_COUNTERLEG")
    assert counterleg.side == "ledger" and counterleg.severity == "INFO"
    assert counterleg.info_detail == "link_tag=TRANSFER_COUNTERLEG"
    # They are also unmatched rows with their own UNMATCHED_ROW findings.
    kinds = [f.kind for f in result.findings]
    assert kinds.count("UNMATCHED_ROW") == 2
    assert result.report["counts"]["by_severity"]["INFO"] == 2


def test_G8_end_to_end(fixtures: Any, ledger_fixtures: Any, tmp_path: Path) -> None:
    """End to end: BP-1-like fixtures -> 06 PASS; a changed byte in a 05 output blocks 06;
    03 FAIL -> 06 NOT_RUN. DEFERRED_TO_07."""
    out_root = tmp_path / "runs"
    exit_code, manifest = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=out_root,
        ledger=ledger_fixtures.clean_xlsx,
        currency_decl=fixtures.currency_decl,
    )
    assert exit_code == 1  # stage 07 OPEN_ITEMS (PD-11)
    assert manifest["stages"]["06_findings"]["status"] == "PASS"
    run_dir = out_root / manifest["run_id"]
    for name in ("findings.csv", "findings_history.csv", "findings_report.json"):
        assert (run_dir / "06_findings" / name).is_file()
    assert recheck_run(run_dir)["status"] == "VALID"
    assert verify_log_chain(run_dir)[0]
    report = json.loads((run_dir / "06_findings" / "findings_report.json").read_text(encoding="utf-8"))
    assert report["integrity"]["partition"] == "PASS"
    assert report["counts"]["by_status"] == {"OPEN": report["counts"]["total"], "CLASSIFIED": 0, "RESOLVED": 0}

    # A changed byte in a 05 output blocks 06.
    target = run_dir / "05_match" / "hints.csv"
    original = target.read_bytes()
    try:
        with target.open("ab") as handle:
            handle.write(b" ")
        decision = check_predecessor(run_dir, "06_findings")
        assert not decision.allowed
        assert decision.code == "OUTPUT_HASH_MISMATCH"
    finally:
        target.write_bytes(original)
    assert check_predecessor(run_dir, "06_findings").allowed

    # 03 FAIL -> 04/05/06 NOT_RUN.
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
    assert fail_manifest["stages"]["06_findings"]["status"] == "NOT_RUN"

    # A run without a ledger never runs 06 (stages stop after 02).
    no_ledger_code, no_ledger_manifest = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=out_root,
    )
    assert no_ledger_code == 0
    assert no_ledger_manifest["stages"]["06_findings"]["status"] == "NOT_RUN"


def test_G9_console_and_outputs_masking(
    fixtures: Any, ledger_fixtures: Any, tmp_path: Path, monkeypatch: Any, capsys: Any
) -> None:
    """Console prints no rows; K13 masking holds for the new 06_findings files. DEFERRED_TO_07."""
    from hmb_engine import pipeline as pipeline_module
    from hmb_engine.util import write_text

    secret_phrase = "SECRET_STAGE6_RAW_TOKEN"
    fake_account = str(7 * 10**13 + 99)

    def inject_secret(run_dir: Path) -> None:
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
    assert "06_findings: PASS" in captured.out
    assert "finding_severity_counts:" in captured.out
    assert "finding_kind_counts:" in captured.out
    for name in ("findings.csv", "findings_history.csv", "findings_report.json"):
        assert f"06_findings/{name}" in captured.out  # hashes only
    assert secret_phrase not in captured.out
    assert fake_account not in captured.out
    assert_no_long_digits(captured.out)

    for name in ("findings.csv", "findings_history.csv", "findings_report.json"):
        text = (run_dir / "06_findings" / name).read_text(encoding="utf-8")
        assert secret_phrase not in text
        assert fake_account not in text
        assert "description_raw" not in text
        assert "SYNTHETIC" not in text  # no descriptions of any kind
        assert_no_long_digits(text)
