from __future__ import annotations

import builtins
import csv
import inspect
import json
import stat
import zipfile
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

import pytest
from openpyxl import load_workbook

from hmb_engine.convert import ConfigInvalidError, build_conversion_config
from hmb_engine.gate import check_predecessor, load_run_manifest, recheck_run, save_run_manifest, verify_log_chain
from hmb_engine.pipeline import execute_run
from hmb_engine.profiles import BP_1
from hmb_engine.util import sha256_file
from tests.conftest import run_cli
from tests.fixtures_gen import FixtureBundle
from tests.fixtures_ledger import LedgerFixtureBundle, generate_ledger_fixtures
from tests.test_extract_and_layout import assert_no_long_digits

CENT = Decimal("0.01")
ZERO = Decimal("0.00")
REFERENCE_COLS = (
    "reference_raw",
    "reference_type",
    "ref_compare_key",
    "reference_origin",
    "reference_rule_id",
    "reference_source_field",
    "reference_start",
    "reference_end",
    "reference_context",
    "reference_relation",
)


@pytest.fixture(scope="session")
def ledger_fixtures(fixtures: FixtureBundle, tmp_path_factory: pytest.TempPathFactory) -> LedgerFixtureBundle:
    folder = tmp_path_factory.mktemp("synthetic_ledgers")
    return generate_ledger_fixtures(folder, oct_rows=fixtures.expected_rows, opening=fixtures.opening)


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def read_convert_report(run_dir: Path) -> dict[str, Any]:
    return json.loads((run_dir / "03_convert" / "convert_report.json").read_text(encoding="utf-8"))


def run_with_ledger(
    fixtures: FixtureBundle,
    ledger_path: Path,
    tmp_path: Path,
    **kwargs: Any,
) -> tuple[int, dict[str, Any]]:
    kwargs.setdefault("currency_decl", fixtures.currency_decl)
    return execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=tmp_path / "runs",
        ledger=ledger_path,
        **kwargs,
    )


def independent_gl_sums(workbook_path: Path, gl_code: str) -> dict[str, Any]:
    wb = load_workbook(workbook_path, read_only=True, data_only=True)
    try:
        ws = wb["General Ledger"]
        before = ZERO
        in_period_count = 0
        in_period_debit = ZERO
        in_period_credit = ZERO
        all_net = ZERO
        for row in ws.iter_rows(min_row=2, values_only=True):
            if row[3] != int(gl_code):
                continue
            raw_dt = row[0]
            iso = raw_dt.date().isoformat() if isinstance(raw_dt, datetime) else date.fromisoformat(str(raw_dt)[:10]).isoformat()
            debit = Decimal(str(row[6])).quantize(CENT, rounding=ROUND_HALF_UP) if row[6] is not None else ZERO
            credit = Decimal(str(row[7])).quantize(CENT, rounding=ROUND_HALF_UP) if row[7] is not None else ZERO
            all_net += debit - credit
            if iso < "2026-10-01":
                before += debit - credit
            elif "2026-10-01" <= iso <= "2026-10-31":
                in_period_count += 1
                in_period_debit += debit
                in_period_credit += credit
        tb_ws = wb["Trial Balance"]
        tb_net = None
        for row in tb_ws.iter_rows(min_row=2, values_only=True):
            if row[0] == int(gl_code):
                d = Decimal(str(row[2])).quantize(CENT) if row[2] is not None else ZERO
                c = Decimal(str(row[3])).quantize(CENT) if row[3] is not None else ZERO
                tb_net = d - c
        return {
            "before": before,
            "count": in_period_count,
            "debit": in_period_debit,
            "credit": in_period_credit,
            "all_net": all_net,
            "tb_net": tb_net,
        }
    finally:
        wb.close()


def test_D1_L01_workbook_untouched_and_read_only_copy(
    fixtures: FixtureBundle, ledger_fixtures: LedgerFixtureBundle, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_hash = sha256_file(ledger_fixtures.clean_xlsx)
    load_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    real_load = load_workbook

    def spy_load(*args: Any, **kwargs: Any) -> Any:
        load_calls.append((args, kwargs))
        return real_load(*args, **kwargs)

    real_open = builtins.open
    real_path_open = Path.open

    def assert_no_workbook_write(file: Any, mode: str) -> None:
        if ".xlsx" not in str(file):
            return
        if any(flag in mode for flag in ("w", "a", "x", "+")):
            caller = inspect.currentframe().f_back.f_back.f_code.co_name  # type: ignore[union-attr]
            assert caller == "copy_readonly", f"Write mode {mode} on {file} outside stage 01 copy"

    def check_mode(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        assert_no_workbook_write(file, mode)
        return real_open(file, mode, *args, **kwargs)

    def check_path_open(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        assert_no_workbook_write(self, mode)
        return real_path_open(self, mode, *args, **kwargs)

    real_zip_init = zipfile.ZipFile.__init__

    def spy_zip_init(self: zipfile.ZipFile, file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> None:
        if ".xlsx" in str(file):
            assert mode == "r", f"ZipFile mode {mode} on {file}"
        real_zip_init(self, file, mode, *args, **kwargs)

    monkeypatch.setattr("hmb_engine.ledger.load_workbook", spy_load)
    monkeypatch.setattr(builtins, "open", check_mode)
    monkeypatch.setattr(Path, "open", check_path_open)
    monkeypatch.setattr(zipfile.ZipFile, "__init__", spy_zip_init)

    exit_code, manifest = run_with_ledger(fixtures, ledger_fixtures.clean_xlsx, tmp_path)
    assert exit_code == 1  # stage 07 OPEN_ITEMS (PD-11): blank-reference fixture rows stay unmatched
    assert sha256_file(ledger_fixtures.clean_xlsx) == original_hash
    run_dir = tmp_path / "runs" / manifest["run_id"]
    assert load_calls, "Workbook was not opened"
    inputs_dir = (run_dir / "01_intake" / "inputs").resolve()
    for args, kwargs in load_calls:
        opened = Path(args[0]).resolve()
        assert opened.parent == inputs_dir
        assert opened != ledger_fixtures.clean_xlsx.resolve()
        assert kwargs.get("read_only") is True
        assert kwargs.get("data_only") is True

    copy_path = run_dir / "01_intake" / "inputs" / "ledger.xlsx"
    assert sha256_file(copy_path) == original_hash
    assert not (copy_path.stat().st_mode & stat.S_IWUSR)
    report = read_convert_report(run_dir)
    assert report["checks"]["L01_WORKBOOK_UNTOUCHED"]["status"] == "PASS"
    assert recheck_run(run_dir)["status"] == "VALID"


def test_D2_L02_independent_filter_non_ti_blank_and_empty_ti_rejected(
    fixtures: FixtureBundle, ledger_fixtures: LedgerFixtureBundle, tmp_path: Path
) -> None:
    exit_code, manifest = run_with_ledger(fixtures, ledger_fixtures.clean_xlsx, tmp_path)
    assert exit_code == 1  # stage 07 OPEN_ITEMS (PD-11)
    run_dir = tmp_path / "runs" / manifest["run_id"]
    report = read_convert_report(run_dir)
    indep = independent_gl_sums(ledger_fixtures.clean_xlsx, BP_1.gl_code)

    l02 = report["checks"]["L02_EXTRACTION"]
    assert l02["status"] == "PASS"
    assert l02["pass1"] == l02["independent_pass2"]
    assert l02["pass1"] == {
        "row_count": indep["count"],
        "sum_debit": f"{indep['debit']:.2f}",
        "sum_credit": f"{indep['credit']:.2f}",
    }
    assert 15 <= indep["count"] <= 25

    ledger_rows = read_csv(run_dir / "03_convert" / "ledger_bank.csv")
    assert len(ledger_rows) == indep["count"]
    non_ti = [r for r in ledger_rows if r["source_sheet"] != "Transaction Input"]
    assert len(non_ti) == 4
    seen_sheets = {r["source_sheet"] for r in non_ti}
    assert seen_sheets == {
        "",
        "Statement Adjustments v139",
        "H2 v431 source workbook | Cross-bank Reconciliation v346",
        "Owner statement 17-Nov-2026",
    }
    for row in non_ti:
        assert row["link_type"] == "NON_TI"
        assert row["row_status"] == "OK"
        for col in ("ti_description_raw", "ti_money_in_out_raw", "ti_counterparty_raw", "evidence_raw", "ti_sheet_row"):
            assert row[col] == ""
    assert any(r["source_row"] == str(ledger_fixtures.empty_ti_row) for r in non_ti)

    bad_exit, bad_manifest = run_with_ledger(fixtures, ledger_fixtures.ti_empty_xlsx, tmp_path)
    assert bad_exit == 1
    bad_run = tmp_path / "runs" / bad_manifest["run_id"]
    assert bad_manifest["stages"]["03_convert"]["status"] == "FAIL"
    bad_report = read_convert_report(bad_run)
    assert bad_report["rejections"]["by_reason"] == {"TI_EMPTY": 1}
    assert (bad_run / "03_convert" / "ledger_bank.csv").is_file()


def test_D3_L03_opening_trial_balance_tie_and_mismatch(
    fixtures: FixtureBundle, ledger_fixtures: LedgerFixtureBundle, tmp_path: Path
) -> None:
    exit_code, manifest = run_with_ledger(fixtures, ledger_fixtures.clean_xlsx, tmp_path)
    assert exit_code == 1  # stage 07 OPEN_ITEMS (PD-11)
    run_dir = tmp_path / "runs" / manifest["run_id"]
    indep = independent_gl_sums(ledger_fixtures.clean_xlsx, BP_1.gl_code)
    meta = read_csv(run_dir / "03_convert" / "ledger_meta.csv")[0]
    assert Decimal(meta["opening_balance"]) == indep["before"]
    assert Decimal(meta["closing_balance"]) == indep["before"] + (indep["debit"] - indep["credit"])

    l03 = read_convert_report(run_dir)["checks"]["L03_OPENING_TB"]
    assert l03["status"] == "PASS"
    assert Decimal(l03["opening_balance"]) == indep["before"]
    assert Decimal(l03["all_rows_net"]) == indep["all_net"] == indep["tb_net"]
    assert l03["difference"] == "0.00"
    assert l03["opening_balance_control_sheet"] == "ABSENT"
    assert l03["bank_opening_comparison_info"]["gate"] is False
    assert l03["bank_opening_comparison_info"]["equal"] is True

    bad_exit, bad_manifest = run_with_ledger(fixtures, ledger_fixtures.tb_mismatch_xlsx, tmp_path)
    assert bad_exit == 1
    bad_l03 = read_convert_report(tmp_path / "runs" / bad_manifest["run_id"])["checks"]["L03_OPENING_TB"]
    assert bad_l03["status"] == "FAIL"
    assert "TB_MISMATCH" in bad_l03["reasons"]
    assert bad_l03["difference"] == "-250.00"


def test_D4_L08_float_artefact_logged_and_beyond_tolerance_rejected(
    fixtures: FixtureBundle, ledger_fixtures: LedgerFixtureBundle, tmp_path: Path
) -> None:
    exit_code, manifest = run_with_ledger(fixtures, ledger_fixtures.clean_xlsx, tmp_path)
    assert exit_code == 1  # stage 07 OPEN_ITEMS (PD-11)
    run_dir = tmp_path / "runs" / manifest["run_id"]
    log_rows = read_csv(run_dir / "03_convert" / "conversion_log.csv")
    rounded = [r for r in log_rows if r["raw_value"] == ledger_fixtures.float_ok_raw]
    assert len(rounded) >= 1
    assert rounded[0]["change_type"] == "FLOAT_ROUND_2DP"
    assert rounded[0]["parsed_value"] == "44017.98"
    assert rounded[0]["difference"] == format(Decimal(45) / Decimal(10**11), "f")
    assert rounded[0]["status"] == "LOGGED"
    assert read_convert_report(run_dir)["checks"]["L08_FLOATS"]["status"] == "PASS"

    bad_exit, bad_manifest = run_with_ledger(fixtures, ledger_fixtures.float_reject_xlsx, tmp_path)
    assert bad_exit == 1
    bad_run = tmp_path / "runs" / bad_manifest["run_id"]
    bad_report = read_convert_report(bad_run)
    assert bad_report["rejections"]["by_reason"] == {"FLOAT_PRECISION": 1}
    assert bad_report["checks"]["L08_FLOATS"]["status"] == "FAIL"
    bad_log = read_csv(bad_run / "03_convert" / "conversion_log.csv")
    rejected = [r for r in bad_log if r["raw_value"] == ledger_fixtures.float_bad_raw]
    assert len(rejected) == 1
    assert rejected[0]["change_type"] == "FLOAT_REJECT_BEYOND_TOLERANCE"
    assert rejected[0]["status"] == "REJECTED"
    assert rejected[0]["parsed_value"] == ""


def test_D5_L09_date_amount_direction_and_counterleg_switch(
    fixtures: FixtureBundle, ledger_fixtures: LedgerFixtureBundle, tmp_path: Path
) -> None:
    for path, reason in (
        (ledger_fixtures.ti_date_xlsx, "TI_DATE"),
        (ledger_fixtures.ti_amount_xlsx, "TI_AMOUNT"),
        (ledger_fixtures.ti_direction_xlsx, "TI_DIRECTION"),
    ):
        exit_code, manifest = run_with_ledger(fixtures, path, tmp_path)
        assert exit_code == 1, reason
        report = read_convert_report(tmp_path / "runs" / manifest["run_id"])
        assert report["rejections"]["by_reason"] == {reason: 1}
        rejected = report["rejections"]["rows"]
        assert len(rejected) == 1
        assert rejected[0]["gl_sheet_row"] > 1
        assert int(rejected[0]["ti_sheet_row"]) > 1
        assert reason in rejected[0]["reasons"]

    ok_exit, ok_manifest = run_with_ledger(fixtures, ledger_fixtures.clean_xlsx, tmp_path)
    assert ok_exit == 1  # stage 07 OPEN_ITEMS (PD-11)
    ok_run = tmp_path / "runs" / ok_manifest["run_id"]
    ok_report = read_convert_report(ok_run)
    counts = ok_report["checks"]["L09_TI_CONSISTENCY"]["counts_by_rule"]
    assert counts["counterleg"] == {
        "accepted": ledger_fixtures.expected_oct_count,
        "transfer_counterleg": 2,
        "rejected": 0,
        "rejections_by_reason": {},
    }
    assert counts["strict"] == {
        "accepted": ledger_fixtures.expected_oct_count - 2,
        "transfer_counterleg": 0,
        "rejected": 2,
        "rejections_by_reason": {"TI_BANK": 2},
    }
    ledger_rows = read_csv(ok_run / "03_convert" / "ledger_bank.csv")
    tagged = [r for r in ledger_rows if r["link_tag"] == "TRANSFER_COUNTERLEG"]
    assert len(tagged) == 2
    assert {r["txn_date"] for r in tagged} == set(ledger_fixtures.counterleg_dates)

    strict_exit, strict_manifest = run_with_ledger(fixtures, ledger_fixtures.clean_xlsx, tmp_path, ti_rule="strict")
    assert strict_exit == 1
    strict_report = read_convert_report(tmp_path / "runs" / strict_manifest["run_id"])
    assert strict_report["status"] == "FAIL"
    assert strict_report["ti_rule"] == "strict"
    assert strict_report["rejections"]["by_reason"] == {"TI_BANK": 2}


def test_D6_G36_journal_id_reference_rejected_before_extraction(
    fixtures: FixtureBundle, ledger_fixtures: LedgerFixtureBundle, tmp_path: Path
) -> None:
    with pytest.raises(ConfigInvalidError) as exc_info:
        run_with_ledger(fixtures, ledger_fixtures.clean_xlsx, tmp_path, config_path=ledger_fixtures.g36_config_json)
    assert exc_info.value.code == "CONFIG_INVALID"
    assert "internal ledger identifier" in exc_info.value.detail
    assert not (tmp_path / "runs").exists()

    for bad_field in ("Journal ID", "journal_id_raw", "Source Row"):
        with pytest.raises(ConfigInvalidError):
            build_conversion_config(
                profile=replace(BP_1, ledger_reference_source_field=bad_field, ledger_reference_rule_id="BAD")
            )

    proc = run_cli(
        "run",
        "--source",
        str(fixtures.good_pdf),
        "--control",
        str(fixtures.good_control),
        "--out",
        str(tmp_path / "cli_runs"),
        "--ledger",
        str(ledger_fixtures.clean_xlsx),
        "--config",
        str(ledger_fixtures.g36_config_json),
    )
    assert proc.returncode == 2
    assert proc.stderr == ""
    assert "CONFIG_INVALID" in proc.stdout
    assert not (tmp_path / "cli_runs").exists()


def test_D7_PX09_wrapped_joins_logged_and_references_blank(
    fixtures: FixtureBundle, ledger_fixtures: LedgerFixtureBundle, tmp_path: Path
) -> None:
    exit_code, manifest = run_with_ledger(fixtures, ledger_fixtures.clean_xlsx, tmp_path)
    assert exit_code == 1  # stage 07 OPEN_ITEMS (PD-11)
    run_dir = tmp_path / "runs" / manifest["run_id"]
    ext_report = json.loads((run_dir / "02_extract" / "extraction_report.json").read_text(encoding="utf-8"))
    log_rows = read_csv(run_dir / "03_convert" / "conversion_log.csv")
    joins = [r for r in log_rows if r["side"] == "bank" and r["change_type"].startswith("NARRATION_JOIN")]
    assert len(joins) == len(ext_report["narration_joins"]) > 0
    cross = [r for r in joins if r["change_type"] == "NARRATION_JOIN_CROSS_PAGE"]
    assert len(cross) == sum(1 for j in ext_report["narration_joins"] if j["cross_page"]) == 4
    assert {int(r["row_no"]) for r in cross} == {15, 45}
    assert any(r["row_no"] == "1" for r in joins)
    assert all(r["raw_value"] and r["parsed_value"] for r in joins)

    for filename in ("bank_canonical.csv", "ledger_bank.csv", "ledger_canonical.csv"):
        for row in read_csv(run_dir / "03_convert" / filename):
            for col in REFERENCE_COLS:
                assert row[col] == "", f"{filename} {col} not blank"


def test_D8_canonical_signs_and_movement_sums(
    fixtures: FixtureBundle, ledger_fixtures: LedgerFixtureBundle, tmp_path: Path
) -> None:
    exit_code, manifest = run_with_ledger(fixtures, ledger_fixtures.clean_xlsx, tmp_path)
    assert exit_code == 1  # stage 07 OPEN_ITEMS (PD-11)
    run_dir = tmp_path / "runs" / manifest["run_id"]
    report = read_convert_report(run_dir)
    assert report["checks"]["CANONICAL_SIGNS"]["status"] == "PASS"

    bank_rows = read_csv(run_dir / "03_convert" / "bank_canonical.csv")
    for row in bank_rows:
        assert Decimal(row["canonical_amount"]) == Decimal(row["credit"]) - Decimal(row["debit"])
    bank_sum = sum((Decimal(r["canonical_amount"]) for r in bank_rows), ZERO)
    bt = report["totals"]["bank"]
    assert bank_sum == Decimal(bt["total_credits"]) - Decimal(bt["total_debits"])
    assert bank_sum == Decimal(bt["closing_balance"]) - Decimal(bt["opening_balance"])

    ledger_rows = read_csv(run_dir / "03_convert" / "ledger_canonical.csv")
    for row in ledger_rows:
        assert Decimal(row["canonical_amount"]) == Decimal(row["debit"]) - Decimal(row["credit"])
    ledger_sum = sum((Decimal(r["canonical_amount"]) for r in ledger_rows), ZERO)
    lt = report["totals"]["ledger"]
    assert ledger_sum == Decimal(lt["total_debits"]) - Decimal(lt["total_credits"])
    assert ledger_sum == Decimal(lt["closing_balance"]) - Decimal(lt["opening_balance"])


def test_D9_skip_without_ledger_and_tamper_blocks_stage3(
    fixtures: FixtureBundle, ledger_fixtures: LedgerFixtureBundle, tmp_path: Path
) -> None:
    skip_exit, skip_manifest = execute_run(
        source=fixtures.good_pdf, control=fixtures.good_control, out_root=tmp_path / "runs"
    )
    assert skip_exit == 0
    skip_run = tmp_path / "runs" / skip_manifest["run_id"]
    stage3 = skip_manifest["stages"]["03_convert"]
    assert stage3["status"] == "SKIPPED_NOT_APPLICABLE"
    assert stage3["outputs"] == {}
    assert not (skip_run / "03_convert").exists()
    gate_next = check_predecessor(skip_run, "04_validate")
    assert gate_next.allowed, gate_next.detail

    ok_exit, ok_manifest = run_with_ledger(fixtures, ledger_fixtures.clean_xlsx, tmp_path)
    assert ok_exit == 1  # stage 07 OPEN_ITEMS (PD-11)
    ok_run = tmp_path / "runs" / ok_manifest["run_id"]
    target = ok_run / "02_extract" / "bank_statement.csv"
    with target.open("ab") as handle:
        handle.write(b" ")
    refused = check_predecessor(ok_run, "03_convert")
    assert not refused.allowed
    assert refused.code == "OUTPUT_HASH_MISMATCH"
    assert verify_log_chain(ok_run)[0]

    ok2_exit, ok2_manifest = run_with_ledger(fixtures, ledger_fixtures.clean_xlsx, tmp_path)
    assert ok2_exit == 1  # stage 07 OPEN_ITEMS (PD-11)
    ok2_run = tmp_path / "runs" / ok2_manifest["run_id"]
    forced = load_run_manifest(ok2_run)
    forced["stages"]["03_convert"] = {
        "status": "SKIPPED_NOT_APPLICABLE",
        "skip": {
            "reason": "forced skip with ledger",
            "manifest_sha256": sha256_file(ok2_run / "01_intake" / "manifest.json"),
            "ledger_supplied": False,
        },
        "outputs": {},
    }
    save_run_manifest(ok2_run, forced)
    refused_skip = check_predecessor(ok2_run, "04_validate")
    assert not refused_skip.allowed
    assert refused_skip.code == "SKIP_REFUSED_FOR_LEDGER_SUPPLIED"


def test_D10_console_no_rows_or_descriptions_and_masking_holds(
    fixtures: FixtureBundle, ledger_fixtures: LedgerFixtureBundle, tmp_path: Path
) -> None:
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
    forbidden = [
        "ALPHA TRADERS",
        "BETA STORES",
        "GAMMA SUPPLIES",
        "Upwork",
        "RAAST",
        "Purchase",
        "Continued settlement",
        "STAN",
        "SYN-J-",
        "SYNTHETIC PARTY",
        "EV RRN",
        "HMB Synthetic branch walk-in",
        "02-Oct-2026",
    ]
    for phrase in forbidden:
        assert phrase not in proc.stdout, phrase
    assert_no_long_digits(proc.stdout)
    assert "03_convert: PASS" in proc.stdout
    assert "ledger_rows: 20" in proc.stdout
    assert "transfer_counterlegs: 2" in proc.stdout

    run_id = proc.stdout.splitlines()[0].split(": ", 1)[1].strip()
    run_dir = tmp_path / "runs" / run_id
    manifest = load_run_manifest(run_dir)
    outputs = manifest["stages"]["03_convert"]["outputs"]
    expected_files = {
        "03_convert/ledger_bank.csv",
        "03_convert/ledger_meta.csv",
        "03_convert/bank_canonical.csv",
        "03_convert/ledger_canonical.csv",
        "03_convert/conversion_log.csv",
        "03_convert/convert_report.json",
    }
    assert set(outputs) == expected_files
    for rel, digest in outputs.items():
        assert sha256_file(run_dir / rel) == digest

    report_text = (run_dir / "03_convert" / "convert_report.json").read_text(encoding="utf-8")
    assert_no_long_digits(report_text)

    bank_rows = read_csv(run_dir / "03_convert" / "bank_canonical.csv")
    for row in bank_rows:
        assert_no_long_digits(row["description_masked"])
    assert "[#]" in bank_rows[0]["description_masked"]

    evidence_masked_values: list[str] = []
    for filename in ("ledger_bank.csv", "ledger_canonical.csv"):
        for row in read_csv(run_dir / "03_convert" / filename):
            assert_no_long_digits(row["description_masked"])
            if "evidence_masked" in row:
                evidence_masked_values.append(row["evidence_masked"])
    assert any("[#]" in val for val in evidence_masked_values)
    for val in evidence_masked_values:
        assert_no_long_digits(val)

    for entry in read_csv(run_dir / "03_convert" / "conversion_log.csv"):
        assert_no_long_digits(entry["raw_masked"])
        assert_no_long_digits(entry["parsed_masked"])
