from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from hmb_engine.gate import (
    GateRefused,
    allocate_run_dir,
    check_predecessor,
    load_run_manifest,
    recheck_run,
    save_run_manifest,
    verify_log_chain,
)
from hmb_engine.pipeline import execute_run
from hmb_engine.selftest import verify_package_hashes
from hmb_engine.util import sha256_file
from tests.conftest import ROOT, run_cli
from tests.fixtures_gen import FixtureBundle


def snapshot_tree(folder: Path) -> dict[str, str]:
    return {
        p.relative_to(folder).as_posix(): sha256_file(p)
        for p in sorted(folder.rglob("*"))
        if p.is_file()
    }


@pytest.mark.skipif("public edition" in (ROOT / "00_reference" / "package_v7.1" / "Phase1_Package_Manifest_v7.1.md").read_text(encoding="utf-8").lower(), reason="public edition: the private reference package is not published")
def test_K0_package_hashes_match_manifest() -> None:
    ok, problems = verify_package_hashes()
    assert ok, problems


def test_K1_HT12_git_hygiene() -> None:
    tracked = subprocess.run(
        ["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=True
    ).stdout.splitlines()
    assert tracked, "git ls-files must not be empty; stage project files first"
    remotes = subprocess.run(
        ["git", "remote", "-v"], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=True
    ).stdout.strip()
    assert remotes == ""
    for path in tracked:
        parts = Path(path).parts
        assert not any(part.startswith("runs") for part in parts), path
        assert not path.lower().endswith(".xlsx"), path
        assert not any(part in {"data_real", "runs_real", "real_data"} for part in parts), path


def test_K2_HT09_input_hashes_unchanged(fixtures: FixtureBundle, tmp_path: Path) -> None:
    inputs = [
        fixtures.good_pdf,
        fixtures.good_control,
        fixtures.overlap_pdf,
        fixtures.ledger_xlsx,
    ]
    before = {p: sha256_file(p) for p in inputs}
    exit_code, manifest = execute_run(
        source=fixtures.good_pdf,
        control=fixtures.good_control,
        out_root=tmp_path / "runs",
        overlap=fixtures.overlap_pdf,
        ledger=fixtures.ledger_xlsx,
        currency_decl=fixtures.currency_decl,
    )
    assert exit_code == 1  # stage 07 OPEN_ITEMS (PD-11): with-ledger run reaches stage 07
    after = {p: sha256_file(p) for p in inputs}
    assert before == after
    run_dir = tmp_path / "runs" / manifest["run_id"]
    intake = json.loads((run_dir / "01_intake" / "manifest.json").read_text(encoding="utf-8"))
    assert intake["ledger_parsed"] is False
    for item in intake["files"]:
        copy_path = run_dir / item["copy_path"]
        assert sha256_file(copy_path) == item["sha256"]
        assert not (copy_path.stat().st_mode & stat.S_IWUSR)


def test_K3_HT13_control_tamper_unsigned_and_source_mismatch(
    fixtures: FixtureBundle, tmp_path: Path
) -> None:
    control_copy = tmp_path / "control_sheet.csv"
    shutil.copyfile(fixtures.good_control, control_copy)
    exit_code, manifest = execute_run(
        source=fixtures.good_pdf, control=control_copy, out_root=tmp_path / "runs"
    )
    assert exit_code == 0
    run_dir = tmp_path / "runs" / manifest["run_id"]
    assert recheck_run(run_dir)["status"] == "VALID"

    original_text = control_copy.read_text(encoding="utf-8")
    control_copy.write_text(original_text.replace("row_count,60", "row_count,61"), encoding="utf-8")
    recheck = recheck_run(run_dir)
    assert recheck["status"] == "VOID"
    assert "CONTROL_CHANGED_AFTER_RUN" in recheck["reasons"]

    unsigned_exit, unsigned_manifest = execute_run(
        source=fixtures.good_pdf, control=fixtures.unsigned_control, out_root=tmp_path / "runs"
    )
    assert unsigned_exit == 1
    assert unsigned_manifest["stages"]["01_intake"]["status"] == "FAIL"
    assert "CONTROL_UNSIGNED" in unsigned_manifest["stages"]["01_intake"]["failure_codes"]
    assert "02_extract" not in unsigned_manifest["stages"]

    mismatch_exit, mismatch_manifest = execute_run(
        source=fixtures.good_pdf, control=fixtures.wrong_source_control, out_root=tmp_path / "runs"
    )
    assert mismatch_exit == 1
    assert "CONTROL_SOURCE_MISMATCH" in mismatch_manifest["stages"]["01_intake"]["failure_codes"]


def test_K4_PX02_PX03_image_only_and_encrypted_no_password_prompt(
    fixtures: FixtureBundle, tmp_path: Path
) -> None:
    img_proc = run_cli(
        "run",
        "--source",
        str(fixtures.image_only_pdf),
        "--control",
        str(fixtures.good_control),
        "--out",
        str(tmp_path / "runs"),
    )
    assert img_proc.returncode == 1
    assert "NO_TEXT_LAYER" in img_proc.stdout
    assert img_proc.stderr == ""

    enc_proc = run_cli(
        "run",
        "--source",
        str(fixtures.encrypted_pdf),
        "--control",
        str(fixtures.good_control),
        "--out",
        str(tmp_path / "runs"),
    )
    assert enc_proc.returncode == 1
    assert "ENCRYPTED" in enc_proc.stdout
    assert "password" not in enc_proc.stdout.lower()
    assert enc_proc.stderr == ""

    for run_folder in (tmp_path / "runs").iterdir():
        for artifact in run_folder.rglob("*"):
            if artifact.is_file():
                content = artifact.read_bytes()
                assert b"synthetic-owner-pass" not in content


def test_K5_content_type_detection_despite_misleading_extensions(
    fixtures: FixtureBundle, tmp_path: Path
) -> None:
    pdf_exit, pdf_manifest = execute_run(
        source=fixtures.pdf_named_csv, control=fixtures.good_control, out_root=tmp_path / "runs"
    )
    assert pdf_exit == 0
    intake = json.loads(
        (tmp_path / "runs" / pdf_manifest["run_id"] / "01_intake" / "manifest.json").read_text(encoding="utf-8")
    )
    assert intake["source_type"] == "PDF"
    assert pdf_manifest["stages"]["02_extract"]["status"] == "PASS_PENDING_X7"

    xlsx_exit, xlsx_manifest = execute_run(
        source=fixtures.xlsx_named_pdf, control=fixtures.xlsx_control, out_root=tmp_path / "runs"
    )
    assert xlsx_exit == 0
    intake_x = json.loads(
        (tmp_path / "runs" / xlsx_manifest["run_id"] / "01_intake" / "manifest.json").read_text(encoding="utf-8")
    )
    assert intake_x["source_type"] == "XLSX"
    assert xlsx_manifest["stages"]["02_extract"]["status"] == "SKIPPED_NOT_APPLICABLE"


def test_K6_HT15_HT16_skip_rules(fixtures: FixtureBundle, tmp_path: Path) -> None:
    csv_exit, csv_manifest = execute_run(
        source=fixtures.bank_csv, control=fixtures.bank_csv_control, out_root=tmp_path / "runs"
    )
    assert csv_exit == 0
    csv_run = tmp_path / "runs" / csv_manifest["run_id"]
    stage2 = csv_manifest["stages"]["02_extract"]
    assert stage2["status"] == "SKIPPED_NOT_APPLICABLE"
    assert stage2["outputs"] == {}
    assert stage2["skip"]["reason"]
    assert not (csv_run / "02_extract").exists()
    intake_manifest_path = csv_run / "01_intake" / "manifest.json"
    assert stage2["skip"]["manifest_sha256"] == sha256_file(intake_manifest_path)
    decision = check_predecessor(csv_run, "03_convert")
    assert decision.allowed

    pdf_exit, pdf_manifest = execute_run(
        source=fixtures.good_pdf, control=fixtures.good_control, out_root=tmp_path / "runs"
    )
    assert pdf_exit == 0
    pdf_run = tmp_path / "runs" / pdf_manifest["run_id"]
    run_manifest = load_run_manifest(pdf_run)
    run_manifest["stages"]["02_extract"] = {
        "status": "SKIPPED_NOT_APPLICABLE",
        "skip": {
            "reason": "forced skip in test",
            "manifest_sha256": sha256_file(pdf_run / "01_intake" / "manifest.json"),
            "source_type": "PDF",
        },
        "outputs": {},
    }
    save_run_manifest(pdf_run, run_manifest)
    refused = check_predecessor(pdf_run, "03_convert")
    assert not refused.allowed
    assert refused.code == "SKIP_REFUSED_FOR_SOURCE_TYPE"
    log_lines = [
        json.loads(line)
        for line in (pdf_run / "run_log.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert any(
        entry["event"] == "GATE_REFUSED" and entry["data"]["code"] == "SKIP_REFUSED_FOR_SOURCE_TYPE"
        for entry in log_lines
    )
    assert verify_log_chain(pdf_run)[0]


def test_K7_HT05_stage_gate_refuses_failed_or_tampered_predecessor(
    fixtures: FixtureBundle, tmp_path: Path
) -> None:
    fail_exit, fail_manifest = execute_run(
        source=fixtures.good_pdf, control=fixtures.unsigned_control, out_root=tmp_path / "runs"
    )
    assert fail_exit == 1
    fail_run = tmp_path / "runs" / fail_manifest["run_id"]
    gate_fail = check_predecessor(fail_run, "02_extract")
    assert not gate_fail.allowed
    assert gate_fail.code == "PREDECESSOR_NOT_PASS"

    ok_exit, ok_manifest = execute_run(
        source=fixtures.good_pdf, control=fixtures.good_control, out_root=tmp_path / "runs"
    )
    assert ok_exit == 0
    ok_run = tmp_path / "runs" / ok_manifest["run_id"]
    target = ok_run / "01_intake" / "inputs" / "control_sheet.csv"
    os.chmod(target, stat.S_IRUSR | stat.S_IWUSR)
    with target.open("ab") as handle:
        handle.write(b"\n")
    tampered = check_predecessor(ok_run, "02_extract")
    assert not tampered.allowed
    assert tampered.code == "OUTPUT_HASH_MISMATCH"
    assert verify_log_chain(ok_run)[0]

    ok2_exit, ok2_manifest = execute_run(
        source=fixtures.good_pdf, control=fixtures.good_control, out_root=tmp_path / "runs"
    )
    assert ok2_exit == 0
    ok2_run = tmp_path / "runs" / ok2_manifest["run_id"]
    stmt = ok2_run / "02_extract" / "bank_statement.csv"
    with stmt.open("ab") as handle:
        handle.write(b" ")
    tampered2 = check_predecessor(ok2_run, "03_convert")
    assert not tampered2.allowed
    assert tampered2.code == "OUTPUT_HASH_MISMATCH"


def test_K8_9_2_HT08_HT11_rerun_immutability_and_log_chain(
    fixtures: FixtureBundle, tmp_path: Path
) -> None:
    out_root = tmp_path / "runs"
    exit1, m1 = execute_run(source=fixtures.good_pdf, control=fixtures.good_control, out_root=out_root)
    exit2, m2 = execute_run(source=fixtures.good_pdf, control=fixtures.good_control, out_root=out_root)
    assert exit1 == exit2 == 0
    assert m1["run_id"] != m2["run_id"]
    run1 = out_root / m1["run_id"]
    run2 = out_root / m2["run_id"]
    snap1 = snapshot_tree(run1)

    source_sha = sha256_file(fixtures.good_pdf)
    stamp = datetime.now(timezone.utc)
    with pytest.raises(FileExistsError):
        (out_root / m1["run_id"]).mkdir()
    allocated_id, _ = allocate_run_dir(out_root, source_sha, now=stamp)
    assert allocated_id != m1["run_id"]

    assert snapshot_tree(run1) == snap1
    csv1 = (run1 / "02_extract" / "bank_statement.csv").read_bytes()
    csv2 = (run2 / "02_extract" / "bank_statement.csv").read_bytes()
    assert csv1 == csv2

    log_path = run2 / "run_log.jsonl"
    raw_lines = log_path.read_bytes().split(b"\n")
    entry = json.loads(raw_lines[1].decode("utf-8"))
    entry["data"]["profile_id"] = "TAMPERED"
    raw_lines[1] = json.dumps(entry, sort_keys=True, separators=(",", ":")).encode("utf-8")
    log_path.write_bytes(b"\n".join(raw_lines))
    chain_ok, reason, _, _ = verify_log_chain(run2)
    assert not chain_ok
    assert "log line 2" in reason
    with pytest.raises(GateRefused):
        check_predecessor(run2, "03_convert")
