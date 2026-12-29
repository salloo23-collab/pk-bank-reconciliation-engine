from __future__ import annotations

import csv
import inspect
import json
from pathlib import Path
from typing import Any, Callable

import pytest

from hmb_engine import pipeline as pipeline_module
from hmb_engine import validate as validate_module
from hmb_engine.gate import check_predecessor, load_run_manifest, recheck_run, save_run_manifest, verify_log_chain
from hmb_engine.pipeline import execute_run
from hmb_engine.profiles import BP_1
from hmb_engine.util import sha256_file
from hmb_engine.validate import classify_amount, run_validation
from tests.conftest import run_cli
from tests.fixtures_gen import FixtureBundle, write_currency_declaration
from tests.fixtures_ledger import LedgerFixtureBundle, generate_ledger_fixtures
from tests.fixtures_validate import (
    REGISTER_CASES,
    build_register_case,
    create_base_run,
    read_csv_rows,
)
from tests.test_extract_and_layout import assert_no_long_digits


@pytest.fixture(scope="session")
def ledger_fixtures(fixtures: FixtureBundle, tmp_path_factory: pytest.TempPathFactory) -> LedgerFixtureBundle:
    folder = tmp_path_factory.mktemp("synthetic_validate_ledgers")
    return generate_ledger_fixtures(folder, oct_rows=fixtures.expected_rows, opening=fixtures.opening)


def read_rejects(run_dir: Path) -> list[dict[str, str]]:
    with (run_dir / "04_validate" / "reject_report.csv").open("r", encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def read_validation_report(run_dir: Path) -> dict[str, Any]:
    return json.loads((run_dir / "04_validate" / "validation_report.json").read_text(encoding="utf-8"))


def corrupt_after_conversion(
    monkeypatch: pytest.MonkeyPatch,
    corrupt: Callable[[Path], None],
    *,
    update_hashes: bool = True,
) -> None:
    real_run_conversion = pipeline_module.run_conversion

    def wrapper(**kwargs: Any) -> tuple[str, dict[str, str], dict[str, Any]]:
        status, hashes, report = real_run_conversion(**kwargs)
        run_dir: Path = kwargs["run_dir"]
        corrupt(run_dir)
        if update_hashes:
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


def rewrite_bank_cell(run_dir: Path, row_index: int, column: str, value: str) -> None:
    rel = "03_convert/bank_canonical.csv"
    path = run_dir / rel
    header, rows = read_csv_rows(path)
    rows[row_index][column] = value
    from hmb_engine.util import write_csv

    write_csv(path, header, rows)


@pytest.mark.parametrize("test_id", ["G16", "G17", "G18", "G19", "G20", "G25"])
def test_E1_golden_register_cases_rejected(test_id: str, tmp_path: Path) -> None:
    expected_reason, expected_file = REGISTER_CASES[test_id]
    run_dir = build_register_case(tmp_path, test_id)

    gate = check_predecessor(run_dir, "04_validate")
    assert gate.allowed, gate.detail
    status, _, report = run_validation(run_dir=run_dir, profile=BP_1)

    assert status == "FAIL"
    assert report["headline"] == "REJECTED"
    assert report["exit_code"] == 2
    assert report["failure_returns_to"] == "03_convert"
    assert report["rejections"]["by_reason"][expected_reason] >= 1

    rejects = read_rejects(run_dir)
    matching = [r for r in rejects if r["reason_code"] == expected_reason and r["file"] == expected_file]
    assert matching, rejects
    assert all(r["raw_row_text"] for r in matching)
    assert all(int(r["row_number"]) >= 1 for r in matching)


@pytest.mark.parametrize("test_id", ["G16", "G18", "G19", "G20"])
def test_E1_golden_cases_end_to_end_exit_2(
    test_id: str,
    fixtures: FixtureBundle,
    ledger_fixtures: LedgerFixtureBundle,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected_reason = REGISTER_CASES[test_id][0]

    def corrupt(run_dir: Path) -> None:
        if test_id == "G16":
            rewrite_bank_cell(run_dir, 2, "debit", "$5,000.00")
        elif test_id == "G18":
            path = run_dir / "03_convert" / "ledger_bank.csv"
            header, rows = read_csv_rows(path)
            rows[1]["credit"] = "12.5%"
            from hmb_engine.util import write_csv

            write_csv(path, header, rows)
        elif test_id == "G19":
            path = run_dir / "03_convert" / "bank_canonical.csv"
            header, rows = read_csv_rows(path)
            idx = header.index("debit")
            new_header = [*header[: idx + 1], "debit", *header[idx + 1 :]]
            from hmb_engine.util import write_text

            lines = [",".join(new_header)]
            for row in rows:
                values = [row[c] for c in header]
                lines.append(",".join([*values[: idx + 1], "0.00", *values[idx + 1 :]]))
            write_text(path, "\n".join(lines) + "\n")
        elif test_id == "G20":
            rewrite_bank_cell(run_dir, 2, "debit", "1000.00")
            rewrite_bank_cell(run_dir, 2, "credit", "1000.00")

    corrupt_after_conversion(monkeypatch, corrupt)
    exit_code, manifest = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=tmp_path / "runs",
        ledger=ledger_fixtures.clean_xlsx,
        currency_decl=fixtures.currency_decl,
    )
    assert exit_code == 2
    assert manifest["headline"] == "REJECTED"
    assert manifest["failure_returns_to"] == "03_convert"
    run_dir = tmp_path / "runs" / manifest["run_id"]
    assert manifest["stages"]["04_validate"]["status"] == "FAIL"
    assert expected_reason in manifest["stages"]["04_validate"]["rejections_by_reason"]
    assert not (run_dir / "05_match").exists()
    assert verify_log_chain(run_dir)[0]


@pytest.mark.parametrize("test_id", [f"V{i:02d}" for i in range(1, 11)])
def test_E2_v01_to_v10_rejected_with_raw_row_in_reject_report(test_id: str, tmp_path: Path) -> None:
    expected_reason, expected_file = REGISTER_CASES[test_id]
    run_dir = build_register_case(tmp_path, test_id)

    gate = check_predecessor(run_dir, "04_validate")
    assert gate.allowed, gate.detail
    status, hashes, report = run_validation(run_dir=run_dir, profile=BP_1)

    assert status == "FAIL"
    assert report["headline"] == "REJECTED"
    assert report["exit_code"] == 2
    assert expected_reason in report["rejections"]["by_reason"]
    assert set(hashes) == {"04_validate/reject_report.csv", "04_validate/validation_report.json"}
    assert not (run_dir / "05_match").exists()

    rejects = read_rejects(run_dir)
    matching = [r for r in rejects if r["reason_code"] == expected_reason and r["file"] == expected_file]
    assert len(matching) >= 1, rejects
    hit = matching[0]
    assert hit["raw_row_text"]
    assert int(hit["row_number"]) >= 1

    raw_lines = (run_dir / expected_file).read_bytes().split(b"\n")
    line_no = int(hit["row_number"])
    if test_id == "V07":
        assert "CAF" in hit["raw_row_text"]
        assert line_no == 3
    else:
        assert hit["raw_row_text"].encode("utf-8") in raw_lines[line_no - 1]

    if test_id == "V01":
        assert "UNCLOSED SYNTHETIC CHEQUE PAYMENT" in hit["raw_row_text"]
        assert line_no == 3
    elif test_id in {"V02", "V03", "V04", "V05", "V06", "V10"}:
        assert line_no == 3
    elif test_id == "V08":
        assert line_no == 2
    elif test_id in {"V09", "G19"}:
        assert line_no == 1

    report_text = (run_dir / "04_validate" / "validation_report.json").read_text(encoding="utf-8")
    assert "raw_row_text" not in report_text
    assert "UNCLOSED SYNTHETIC" not in report_text
    assert_no_long_digits(report_text)


def test_E3_clean_end_to_end_passes_stage4(fixtures: FixtureBundle, ledger_fixtures: LedgerFixtureBundle, tmp_path: Path) -> None:
    proc = run_cli(
        "run",
        "--source",
        str(fixtures.good_pdf),
        "--control",
        str(fixtures.good_control),
        "--out",
        str(tmp_path / "runs"),
        "--ledger",
        str(ledger_fixtures.clean_xlsx),
        "--currency-decl",
        str(fixtures.currency_decl),
    )
    assert proc.returncode == 1  # stage 07 OPEN_ITEMS (PD-11)
    assert proc.stderr == ""
    assert "04_validate: PASS" in proc.stdout
    assert "headline: READY_FOR_APPROVAL" in proc.stdout
    assert "validate_rejections_total: 0" in proc.stdout
    assert "validate_rejections_by_reason: NONE" in proc.stdout

    run_dir = tmp_path / "runs" / proc.stdout.splitlines()[0].split(": ", 1)[1].strip()
    report = read_validation_report(run_dir)
    assert report["status"] == "PASS"
    assert report["headline"] == "READY_FOR_APPROVAL"
    assert report["exit_code"] == 0
    assert report["rejections"] == {"total": 0, "by_reason": {}}
    assert all(check["status"] == "PASS" for check in report["checks"].values())
    assert read_rejects(run_dir) == []

    manifest = load_run_manifest(run_dir)
    outputs = manifest["stages"]["04_validate"]["outputs"]
    assert set(outputs) == {"04_validate/reject_report.csv", "04_validate/validation_report.json"}
    for rel, digest in outputs.items():
        assert sha256_file(run_dir / rel) == digest
    assert recheck_run(run_dir)["status"] == "VALID"
    assert verify_log_chain(run_dir)[0]

    base_dir = create_base_run(tmp_path / "base", "CLEAN")
    base_status, _, base_report = run_validation(run_dir=base_dir, profile=BP_1)
    assert base_status == "PASS"
    assert base_report["rejections"]["total"] == 0


def test_E4_currency_declaration_rules(
    fixtures: FixtureBundle, ledger_fixtures: LedgerFixtureBundle, tmp_path: Path
) -> None:
    missing_exit, missing_manifest = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=tmp_path / "runs",
        ledger=ledger_fixtures.clean_xlsx,
    )
    assert missing_exit == 2
    missing_run = tmp_path / "runs" / missing_manifest["run_id"]
    assert "CURRENCY_UNDECLARED" in read_validation_report(missing_run)["rejections"]["by_reason"]

    unsigned_decl = tmp_path / "unsigned_decl.csv"
    write_currency_declaration(unsigned_decl, declared_by="")
    unsigned_exit, unsigned_manifest = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=tmp_path / "runs",
        ledger=ledger_fixtures.clean_xlsx,
        currency_decl=unsigned_decl,
    )
    assert unsigned_exit == 2
    unsigned_run = tmp_path / "runs" / unsigned_manifest["run_id"]
    unsigned_report = read_validation_report(unsigned_run)
    assert "CURRENCY_UNDECLARED" in unsigned_report["rejections"]["by_reason"]
    assert unsigned_report["currency_declaration"]["signed"] is False

    no_date_decl = tmp_path / "no_date_decl.csv"
    write_currency_declaration(no_date_decl, declared_on="")
    nodate_exit, nodate_manifest = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=tmp_path / "runs",
        ledger=ledger_fixtures.clean_xlsx,
        currency_decl=no_date_decl,
    )
    assert nodate_exit == 2
    assert "CURRENCY_UNDECLARED" in read_validation_report(tmp_path / "runs" / nodate_manifest["run_id"])["rejections"]["by_reason"]

    usd_decl = tmp_path / "usd_decl.csv"
    write_currency_declaration(usd_decl, currency="USD")
    usd_exit, usd_manifest = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=tmp_path / "runs",
        ledger=ledger_fixtures.clean_xlsx,
        currency_decl=usd_decl,
    )
    assert usd_exit == 2
    usd_run = tmp_path / "runs" / usd_manifest["run_id"]
    assert "CURRENCY_NOT_PKR" in read_validation_report(usd_run)["rejections"]["by_reason"]
    meta_header, meta_rows = read_csv_rows(usd_run / "02_extract" / "bank_meta.csv")
    assert "currency" in meta_header and meta_rows[0]["currency"] == "USD"

    disagree_dir = create_base_run(
        tmp_path / "disagree",
        "DECL_USD_META_PKR",
        declaration_kwargs={"currency": "USD"},
    )
    dis_status, _, dis_report = run_validation(run_dir=disagree_dir, profile=BP_1)
    assert dis_status == "FAIL"
    assert "CURRENCY_DECL_MISMATCH" in dis_report["rejections"]["by_reason"]
    assert "CURRENCY_NOT_PKR" not in dis_report["rejections"]["by_reason"]

    wrong_profile_decl = tmp_path / "wrong_profile.csv"
    write_currency_declaration(wrong_profile_decl, profile_id="BP-2")
    wp_exit, wp_manifest = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=tmp_path / "runs",
        ledger=ledger_fixtures.clean_xlsx,
        currency_decl=wrong_profile_decl,
    )
    assert wp_exit == 2
    assert "CURRENCY_UNDECLARED" in read_validation_report(tmp_path / "runs" / wp_manifest["run_id"])["rejections"]["by_reason"]

    g25_dir = build_register_case(tmp_path / "g25", "G25")
    _, _, g25_report = run_validation(run_dir=g25_dir, profile=BP_1)
    assert "CURRENCY_MISSING" in g25_report["rejections"]["by_reason"]
    assert g25_report["currency_declaration"]["meta_currency"] == ""


def test_E5_gate_tamper_blocks_stage4_and_non_pass_stage3_not_run(
    fixtures: FixtureBundle, ledger_fixtures: LedgerFixtureBundle, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exit_code, manifest = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=tmp_path / "runs",
        ledger=ledger_fixtures.clean_xlsx,
        currency_decl=fixtures.currency_decl,
    )
    assert exit_code == 1  # stage 07 OPEN_ITEMS (PD-11)
    run_dir = tmp_path / "runs" / manifest["run_id"]
    targets = [
        *manifest["stages"]["03_convert"]["outputs"].keys(),
        "02_extract/bank_meta.csv",
    ]
    for rel in targets:
        target = run_dir / rel
        original = target.read_bytes()
        try:
            with target.open("ab") as handle:
                handle.write(b" ")
            decision = check_predecessor(run_dir, "04_validate")
            assert not decision.allowed, rel
            assert decision.code == "OUTPUT_HASH_MISMATCH", rel
        finally:
            target.write_bytes(original)
    assert check_predecessor(run_dir, "04_validate").allowed
    assert verify_log_chain(run_dir)[0]

    def tamper_without_rehash(run_dir: Path) -> None:
        with (run_dir / "03_convert" / "ledger_meta.csv").open("ab") as handle:
            handle.write(b" ")

    corrupt_after_conversion(monkeypatch, tamper_without_rehash, update_hashes=False)
    blocked_exit, blocked_manifest = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=tmp_path / "runs",
        ledger=ledger_fixtures.clean_xlsx,
        currency_decl=fixtures.currency_decl,
    )
    assert blocked_exit == 1
    blocked_run = tmp_path / "runs" / blocked_manifest["run_id"]
    stage4 = blocked_manifest["stages"]["04_validate"]
    assert stage4["status"] == "NOT_RUN"
    assert stage4["gate_code"] == "OUTPUT_HASH_MISMATCH"
    assert not (blocked_run / "04_validate").exists()
    monkeypatch.undo()

    fail_exit, fail_manifest = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=tmp_path / "runs",
        ledger=ledger_fixtures.ti_empty_xlsx,
        currency_decl=fixtures.currency_decl,
    )
    assert fail_exit == 1
    fail_run = tmp_path / "runs" / fail_manifest["run_id"]
    assert fail_manifest["stages"]["03_convert"]["status"] == "FAIL"
    assert fail_manifest["stages"]["04_validate"]["status"] == "NOT_RUN"
    assert not (fail_run / "04_validate").exists()

    skip_exit, skip_manifest = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=tmp_path / "runs",
        currency_decl=fixtures.currency_decl,
    )
    assert skip_exit == 0
    skip_run = tmp_path / "runs" / skip_manifest["run_id"]
    assert skip_manifest["stages"]["03_convert"]["status"] == "SKIPPED_NOT_APPLICABLE"
    assert skip_manifest["stages"]["04_validate"]["status"] == "NOT_RUN"
    assert not (skip_run / "04_validate").exists()


def test_E6_decimal_only_float_artefact_rejected_not_rounded(tmp_path: Path) -> None:
    artefact = str(0.1 + 0.2)
    assert artefact == "0.3" + "0" * 15 + "4"
    value, error = classify_amount(artefact, allow_blank=False, allow_negative=True)
    assert value is None
    assert error == "EXCESS_DECIMALS"

    def mutate(run_dir: Path) -> None:
        rewrite_bank_cell(run_dir, 0, "canonical_amount", artefact)

    run_dir = create_base_run(tmp_path, "FLOAT_ARTEFACT", mutate=mutate)
    status, _, report = run_validation(run_dir=run_dir, profile=BP_1)
    assert status == "FAIL"
    assert report["rejections"]["by_reason"] == {"EXCESS_DECIMALS": 1}
    rejects = read_rejects(run_dir)
    assert len(rejects) == 1
    assert artefact in rejects[0]["raw_row_text"]
    assert "float(" not in inspect.getsource(validate_module)


def test_E7_console_and_report_never_print_raw_rows_and_masking_holds(
    fixtures: FixtureBundle, ledger_fixtures: LedgerFixtureBundle, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_account = str(7 * 10**13 + 321)
    secret_phrase = "SECRET_RAW_NARRATION_TOKEN"

    def corrupt(run_dir: Path) -> None:
        path = run_dir / "03_convert" / "bank_canonical.csv"
        _, rows = read_csv_rows(path)
        first_desc = rows[0]["description_raw"]
        assert first_desc and "," not in first_desc
        text = path.read_text(encoding="utf-8")
        from hmb_engine.util import write_text

        write_text(path, text.replace(first_desc, f'"{secret_phrase} ACCT {fake_account} {first_desc}', 1))

    corrupt_after_conversion(monkeypatch, corrupt)
    exit_code, manifest = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=tmp_path / "runs",
        ledger=ledger_fixtures.clean_xlsx,
        currency_decl=fixtures.currency_decl,
    )
    assert exit_code == 2
    run_dir = tmp_path / "runs" / manifest["run_id"]
    for line in pipeline_module.build_console_lines(run_dir, manifest):
        print(line)
    captured = capsys.readouterr()
    assert secret_phrase not in captured.out
    assert fake_account not in captured.out
    assert_no_long_digits(captured.out)
    assert "04_validate: FAIL" in captured.out
    assert "headline: REJECTED" in captured.out
    assert "MALFORMED_QUOTING=1" in captured.out

    rejects = read_rejects(run_dir)
    assert len(rejects) == 1
    assert rejects[0]["reason_code"] == "MALFORMED_QUOTING"
    assert secret_phrase in rejects[0]["raw_row_text"]
    assert fake_account in rejects[0]["raw_row_text"]

    report_text = (run_dir / "04_validate" / "validation_report.json").read_text(encoding="utf-8")
    assert secret_phrase not in report_text
    assert fake_account not in report_text
    assert_no_long_digits(report_text)

    cli_proc = run_cli(
        "run",
        "--source",
        str(fixtures.good_pdf),
        "--control",
        str(fixtures.good_control),
        "--out",
        str(tmp_path / "cli_runs"),
        "--ledger",
        str(ledger_fixtures.clean_xlsx),
        "--currency-decl",
        str(fixtures.currency_decl),
    )
    assert cli_proc.returncode == 1  # stage 07 OPEN_ITEMS (PD-11)
    assert_no_long_digits(cli_proc.stdout)
