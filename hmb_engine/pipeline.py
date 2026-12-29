from __future__ import annotations

import csv
import io
from decimal import Decimal
from pathlib import Path
from typing import Any

from . import ENGINE_VERSION
from .convert import build_conversion_config, run_conversion
from .extract import (
    build_spotcheck,
    compare_overlap,
    evaluate_gates,
    extract_document,
    write_extraction_outputs,
)
from .gate import (
    RunLog,
    allocate_run_dir,
    check_predecessor,
    save_run_manifest,
)
from .independent import run_independent_validation_in_run
from .intake import line_acknowledgements, load_control_sheet, run_intake, utc_now_iso
from .findings import (
    FINDING_KINDS,
    FINDING_SEVERITIES,
    check_prior_findings_hash,
    prior_findings_record,
    run_findings_in_run,
)
from .match import run_matching_in_run
from .profiles import get_profile
from .reconcile import (
    carried_forward_record,
    check_carried_forward_hash,
    run_reconciliation_in_run,
)
from .review import decode_decisions_bytes, run_review_in_run
from .util import format_console_decimal, format_decimal, sha256_bytes, sha256_file, write_json
from .validate import run_validation


def _find_copy(intake_manifest: dict[str, Any], role: str, run_dir: Path) -> Path:
    for item in intake_manifest["files"]:
        if item["role"] == role:
            return run_dir / item["copy_path"]
    raise KeyError(f"Input role not found in intake manifest: {role}")


def _declared_currency_for_profile(intake_manifest: dict[str, Any], run_dir: Path, profile_id: str) -> str | None:
    record = next((item for item in intake_manifest.get("files", []) if item.get("role") == "currency_declaration"), None)
    if record is None:
        return None
    path = run_dir / record["copy_path"]
    try:
        raw = path.read_bytes()
        if raw.startswith(b"\xef\xbb\xbf"):
            return None
        reader = csv.DictReader(io.StringIO(raw.decode("utf-8"), newline=""), strict=True)
        for row in reader:
            if (row.get("profile_id") or "") == profile_id:
                return row.get("currency") or ""
    except (OSError, UnicodeDecodeError, csv.Error):
        return None
    return None


def execute_run(
    *,
    source: Path,
    control: Path,
    out_root: Path,
    overlap: Path | None = None,
    ledger: Path | None = None,
    ack: Path | None = None,
    profile_id: str = "BP-1",
    ti_rule: str | None = None,
    config_path: Path | None = None,
    currency_decl: Path | None = None,
    decisions: Path | None = None,
    prior_findings: Path | None = None,
    carried_forward: Path | None = None,
    expected: Path | None = None,
    expected_sha256: str | None = None,
) -> tuple[int, dict[str, Any]]:
    """Run the pipeline; afterwards restate the run in <run_dir>/icm/ (OD-114).
    The ICM step never changes stages 01-10 outputs or the exit code."""
    exit_code, manifest = _execute_run_impl(
        source=source,
        control=control,
        out_root=out_root,
        overlap=overlap,
        ledger=ledger,
        ack=ack,
        profile_id=profile_id,
        ti_rule=ti_rule,
        config_path=config_path,
        currency_decl=currency_decl,
        decisions=decisions,
        prior_findings=prior_findings,
        carried_forward=carried_forward,
        expected=expected,
        expected_sha256=expected_sha256,
    )
    run_dir = out_root / manifest["run_id"]
    if run_dir.is_dir():
        from .icm import generate_icm

        generate_icm(run_dir, out_root)
    return exit_code, manifest


def _execute_run_impl(
    *,
    source: Path,
    control: Path,
    out_root: Path,
    overlap: Path | None = None,
    ledger: Path | None = None,
    ack: Path | None = None,
    profile_id: str = "BP-1",
    ti_rule: str | None = None,
    config_path: Path | None = None,
    currency_decl: Path | None = None,
    decisions: Path | None = None,
    prior_findings: Path | None = None,
    carried_forward: Path | None = None,
    expected: Path | None = None,
    expected_sha256: str | None = None,
) -> tuple[int, dict[str, Any]]:
    if not source.is_file():
        raise FileNotFoundError(f"Source not found: {source}")
    profile = get_profile(profile_id)
    conversion_config = build_conversion_config(ti_rule=ti_rule, config_path=config_path, profile=profile)
    source_sha256 = sha256_file(source)
    run_id, run_dir = allocate_run_dir(out_root, source_sha256)
    log = RunLog(run_dir)
    log.append(
        "RUN_CREATED",
        {
            "run_id": run_id,
            "engine_version": ENGINE_VERSION,
            "source_sha256": source_sha256,
            "profile_id": profile_id,
            "ti_rule": conversion_config.ti_rule,
        },
    )

    manifest: dict[str, Any] = {
        "run_id": run_id,
        "engine_version": ENGINE_VERSION,
        "created_utc": utc_now_iso(),
        "profile_id": profile_id,
        "status": "RUNNING",
        "stages": {},
    }
    save_run_manifest(run_dir, manifest)

    intake_manifest = run_intake(
        run_dir,
        source,
        control,
        overlap_path=overlap,
        ledger_path=ledger,
        ack_path=ack,
        currency_decl_path=currency_decl,
        decisions_path=decisions,
        prior_findings_path=prior_findings,
        carried_forward_path=carried_forward,
    )
    intake_manifest_sha = sha256_file(run_dir / "01_intake" / "manifest.json")
    intake_outputs = {"01_intake/manifest.json": intake_manifest_sha}
    for item in intake_manifest["files"]:
        intake_outputs[item["copy_path"]] = item["sha256"]

    manifest["stages"]["01_intake"] = {
        "status": intake_manifest["status"],
        "failure_codes": intake_manifest["failure_codes"],
        "manifest_sha256": intake_manifest_sha,
        "outputs": intake_outputs,
    }
    save_run_manifest(run_dir, manifest)
    log.append(
        "STAGE_COMPLETE",
        {"stage": "01_intake", "status": intake_manifest["status"], "failure_codes": intake_manifest["failure_codes"]},
    )

    if intake_manifest["status"] != "PASS":
        manifest["status"] = "FAIL"
        manifest["completed_utc"] = utc_now_iso()
        save_run_manifest(run_dir, manifest)
        log.append("RUN_COMPLETE", {"status": "FAIL", "failed_stage": "01_intake"})
        return 1, manifest

    decision = check_predecessor(run_dir, "02_extract", log_accept=True)
    if not decision.allowed:
        manifest["status"] = "FAIL"
        manifest["completed_utc"] = utc_now_iso()
        save_run_manifest(run_dir, manifest)
        log.append("RUN_COMPLETE", {"status": "FAIL", "failed_stage": "gate:02_extract", "code": decision.code})
        return 1, manifest

    declared_currency = _declared_currency_for_profile(intake_manifest, run_dir, profile.profile_id)

    def mark_stage4_not_run(reason: str, gate_code: str | None = None) -> None:
        record: dict[str, Any] = {"status": "NOT_RUN", "reason": reason, "outputs": {}}
        if gate_code is not None:
            record["gate_code"] = gate_code
        manifest["stages"]["04_validate"] = record
        manifest["stages"]["05_match"] = {
            "status": "NOT_RUN",
            "reason": "04_validate did not run or did not PASS",
            "outputs": {},
        }
        mark_findings_not_run("05_match did not run or did not PASS")
        log.append("STAGE_COMPLETE", {"stage": "04_validate", "status": "NOT_RUN", "reason": reason})

    def mark_findings_not_run(reason: str, gate_code: str | None = None) -> None:
        record6: dict[str, Any] = {"status": "NOT_RUN", "reason": reason, "outputs": {}}
        if gate_code is not None:
            record6["gate_code"] = gate_code
        manifest["stages"]["06_findings"] = record6
        record7: dict[str, Any] = {"status": "NOT_RUN", "reason": "06_findings did not run or did not PASS", "outputs": {}}
        manifest["stages"]["07_reconcile"] = record7
        manifest["stages"]["08_independent_validation"] = {
            "status": "NOT_RUN",
            "reason": "07_reconcile did not run or did not PASS",
            "outputs": {},
        }
        manifest["stages"]["09_owner_review"] = {
            "status": "NOT_RUN",
            "reason": "08_independent_validation did not run or did not PASS",
            "outputs": {},
        }

    def skip_stage3() -> None:
        skip3 = {
            "reason": "No --ledger workbook supplied; stage 03 conversion is not applicable",
            "manifest_sha256": intake_manifest_sha,
            "ledger_supplied": False,
        }
        manifest["stages"]["03_convert"] = {
            "status": "SKIPPED_NOT_APPLICABLE",
            "skip": skip3,
            "outputs": {},
        }
        log.append(
            "STAGE_COMPLETE",
            {"stage": "03_convert", "status": "SKIPPED_NOT_APPLICABLE", "reason": skip3["reason"]},
        )
        mark_stage4_not_run("03_convert is SKIPPED_NOT_APPLICABLE")

    source_type = intake_manifest["source_type"]
    if source_type in ("CSV", "XLSX"):
        skip_record = {
            "reason": f"Bank source content type is {source_type}; PDF extraction is not applicable",
            "manifest_sha256": intake_manifest_sha,
            "source_type": source_type,
        }
        manifest["stages"]["02_extract"] = {
            "status": "SKIPPED_NOT_APPLICABLE",
            "skip": skip_record,
            "outputs": {},
        }
        log.append("STAGE_COMPLETE", {"stage": "02_extract", "status": "SKIPPED_NOT_APPLICABLE", "reason": skip_record["reason"]})
        if ledger is None:
            skip_stage3()
            manifest["status"] = "SKIPPED_NOT_APPLICABLE"
            manifest["completed_utc"] = utc_now_iso()
            save_run_manifest(run_dir, manifest)
            log.append("RUN_COMPLETE", {"status": "SKIPPED_NOT_APPLICABLE"})
            return 0, manifest

    control_copy = _find_copy(intake_manifest, "control_sheet", run_dir)
    control_data, control_error = load_control_sheet(control_copy)
    if control_data is None:
        manifest["status"] = "FAIL"
        manifest["completed_utc"] = utc_now_iso()
        save_run_manifest(run_dir, manifest)
        log.append("RUN_COMPLETE", {"status": "FAIL", "failed_stage": "02_extract", "code": control_error})
        return 1, manifest

    doc: DocumentExtraction | None = None
    out_dir = run_dir / "02_extract"
    if source_type == "PDF":
        source_copy = _find_copy(intake_manifest, "bank_source", run_dir)
        doc = extract_document(source_copy, profile)
        rerun_doc = extract_document(source_copy, profile)
        ack_copy = _find_copy(intake_manifest, "acknowledgements", run_dir) if ack is not None else None
        acks = line_acknowledgements(ack_copy)

        gates, unparsed_rows = evaluate_gates(
            doc,
            control_data,
            acks,
            rerun_csv_sha256=sha256_bytes(rerun_doc.statement_csv_bytes()),
        )
        spotcheck_rows, x7_meta = build_spotcheck(doc.rows, profile, source_sha256)
        gates["X7"] = x7_meta

        overlap_report: dict[str, Any] | None = None
        if overlap is not None:
            overlap_copy = _find_copy(intake_manifest, "overlap_statement", run_dir)
            overlap_doc = extract_document(overlap_copy, profile)
            overlap_report = compare_overlap(
                doc.rows,
                overlap_doc,
                overlap_source_sha256=sha256_file(overlap_copy),
                period_start=control_data["period_start"],
                period_end=control_data["period_end"],
            )

        automated_ok = all(
            gates[g]["status"] in ("PASS", "NOT_PRINTED") for g in ("X1", "X2", "X3", "X4", "X5", "X6", "X8")
        )
        overlap_ok = overlap_report is None or overlap_report["status"] == "PASS"
        stage2_status = "PASS_PENDING_X7" if (automated_ok and overlap_ok) else "FAIL"

        report = {
            "stage": "02_extract",
            "status": stage2_status,
            "profile_id": profile.profile_id,
            "source_sha256": source_sha256,
            "counts": {
                "rows": len(doc.rows),
                "debit_rows": doc.debit_row_count,
                "credit_rows": doc.credit_row_count,
            },
            "closing_source": doc.closing_source,
            "totals": {
                "opening_balance": format_decimal(doc.opening_balance),
                "closing_balance": format_decimal(doc.closing_balance),
                "total_debits": format_decimal(doc.sum_debits),
                "total_credits": format_decimal(doc.sum_credits),
                "computed_closing": gates["X1"]["computed_closing"],
            },
            "gates": gates,
            "line_class_counts": doc.line_class_counts,
            "narration_joins": doc.joins,
            "row_errors": [{"line": r.line, "page": r.page, "errors": r.errors} for r in doc.rows if r.errors],
            "overlap": overlap_report,
        }

        out_dir.mkdir(parents=True, exist_ok=True)
        output_hashes = write_extraction_outputs(
            out_dir,
            doc,
            profile,
            control_data,
            source_sha256,
            unparsed_rows,
            spotcheck_rows,
            report,
            currency_override=declared_currency,
        )
        if overlap_report is not None:
            output_hashes["02_extract/overlap_report.json"] = write_json(
                out_dir / "overlap_report.json", overlap_report
            )

        manifest["stages"]["02_extract"] = {
            "status": stage2_status,
            "gates": {gate_id: gate_info["status"] for gate_id, gate_info in gates.items()},
            "overlap_status": overlap_report["status"] if overlap_report else None,
            "outputs": output_hashes,
        }
        manifest["status"] = stage2_status
        save_run_manifest(run_dir, manifest)
        log.append(
            "STAGE_COMPLETE",
            {
                "stage": "02_extract",
                "status": stage2_status,
                "row_count": len(doc.rows),
                "debit_row_count": doc.debit_row_count,
                "credit_row_count": doc.credit_row_count,
                "gates": {gate_id: gate_info["status"] for gate_id, gate_info in gates.items()},
                "overlap_status": overlap_report["status"] if overlap_report else None,
                "outputs": output_hashes,
            },
        )
        if stage2_status == "FAIL":
            manifest["completed_utc"] = utc_now_iso()
            save_run_manifest(run_dir, manifest)
            log.append("RUN_COMPLETE", {"status": "FAIL", "failed_stage": "02_extract"})
            return 1, manifest

    if ledger is None:
        skip_stage3()
        manifest["status"] = stage2_status
        manifest["completed_utc"] = utc_now_iso()
        save_run_manifest(run_dir, manifest)
        log.append("RUN_COMPLETE", {"status": stage2_status})
        return 0, manifest

    decision3 = check_predecessor(run_dir, "03_convert", log_accept=True)
    if not decision3.allowed:
        manifest["status"] = "FAIL"
        manifest["completed_utc"] = utc_now_iso()
        save_run_manifest(run_dir, manifest)
        log.append("RUN_COMPLETE", {"status": "FAIL", "failed_stage": "gate:03_convert", "code": decision3.code})
        return 1, manifest

    ledger_record = next(item for item in intake_manifest["files"] if item["role"] == "ledger_workbook")
    ledger_copy = run_dir / ledger_record["copy_path"]
    stage3_status, stage3_hashes, stage3_report = run_conversion(
        run_dir=run_dir,
        ledger_copy=ledger_copy,
        ledger_original_name=Path(ledger_record["original_path"]).name,
        ledger_sha256=ledger_record["sha256"],
        bank_statement_csv=(out_dir / "bank_statement.csv") if source_type == "PDF" else None,
        bank_meta_csv=(out_dir / "bank_meta.csv") if source_type == "PDF" else None,
        bank_doc=doc,
        profile=profile,
        period_start=control_data["period_start"],
        period_end=control_data["period_end"],
        config=conversion_config,
    )
    manifest["stages"]["03_convert"] = {
        "status": stage3_status,
        "ti_rule": conversion_config.ti_rule,
        "checks": {check_id: check["status"] for check_id, check in stage3_report["checks"].items()},
        "rejections_by_reason": stage3_report["rejections"]["by_reason"],
        "outputs": stage3_hashes,
    }
    save_run_manifest(run_dir, manifest)
    log.append(
        "STAGE_COMPLETE",
        {
            "stage": "03_convert",
            "status": stage3_status,
            "ti_rule": conversion_config.ti_rule,
            "counts": stage3_report["counts"],
            "checks": {check_id: check["status"] for check_id, check in stage3_report["checks"].items()},
            "rejections_by_reason": stage3_report["rejections"]["by_reason"],
            "outputs": stage3_hashes,
        },
    )

    if stage3_status != "PASS":
        mark_stage4_not_run("03_convert status is FAIL")
        manifest["status"] = "FAIL"
        manifest["completed_utc"] = utc_now_iso()
        save_run_manifest(run_dir, manifest)
        log.append("RUN_COMPLETE", {"status": "FAIL", "failed_stage": "03_convert"})
        return 1, manifest

    decision4 = check_predecessor(run_dir, "04_validate", log_accept=True)
    if not decision4.allowed:
        mark_stage4_not_run(f"Gate refused: {decision4.code}", gate_code=decision4.code)
        manifest["status"] = "FAIL"
        manifest["completed_utc"] = utc_now_iso()
        save_run_manifest(run_dir, manifest)
        log.append("RUN_COMPLETE", {"status": "FAIL", "failed_stage": "gate:04_validate", "code": decision4.code})
        return 1, manifest

    stage4_status, stage4_hashes, stage4_report = run_validation(run_dir=run_dir, profile=profile)
    stage4_checks = {check_id: check["status"] for check_id, check in stage4_report["checks"].items()}
    manifest["stages"]["04_validate"] = {
        "status": stage4_status,
        "headline": stage4_report["headline"],
        "checks": stage4_checks,
        "rejections_by_reason": stage4_report["rejections"]["by_reason"],
        "outputs": stage4_hashes,
    }
    log.append(
        "STAGE_COMPLETE",
        {
            "stage": "04_validate",
            "status": stage4_status,
            "headline": stage4_report["headline"],
            "counts": stage4_report["counts"],
            "checks": stage4_checks,
            "rejections_by_reason": stage4_report["rejections"]["by_reason"],
            "outputs": stage4_hashes,
        },
    )
    save_run_manifest(run_dir, manifest)

    if stage4_status == "FAIL":
        manifest["stages"]["05_match"] = {
            "status": "NOT_RUN",
            "reason": "04_validate status is FAIL",
            "outputs": {},
        }
        mark_findings_not_run("04_validate status is FAIL")
        manifest["status"] = "FAIL"
        manifest["headline"] = "REJECTED"
        manifest["failure_returns_to"] = "03_convert"
        manifest["completed_utc"] = utc_now_iso()
        save_run_manifest(run_dir, manifest)
        log.append(
            "RUN_COMPLETE",
            {
                "status": "REJECTED",
                "exit_code": 2,
                "failed_stage": "04_validate",
                "failure_returns_to": "03_convert",
            },
        )
        return 2, manifest

    decision5 = check_predecessor(run_dir, "05_match", log_accept=True)
    if not decision5.allowed:
        manifest["stages"]["05_match"] = {
            "status": "NOT_RUN",
            "reason": f"Gate refused: {decision5.code}",
            "gate_code": decision5.code,
            "outputs": {},
        }
        mark_findings_not_run(f"05_match gate refused: {decision5.code}", gate_code=decision5.code)
        manifest["status"] = "FAIL"
        manifest["completed_utc"] = utc_now_iso()
        save_run_manifest(run_dir, manifest)
        log.append("RUN_COMPLETE", {"status": "FAIL", "failed_stage": "gate:05_match", "code": decision5.code})
        return 1, manifest

    decisions_record = next(
        (item for item in intake_manifest["files"] if item.get("role") == "owner_decisions"),
        None,
    )
    decisions_copy: Path | None = None
    if decisions_record is not None:
        decisions_copy = run_dir / decisions_record["copy_path"]
        if not decisions_copy.is_file() or sha256_file(decisions_copy) != decisions_record["sha256"]:
            manifest["stages"]["05_match"] = {
                "status": "NOT_RUN",
                "reason": "Decisions intake copy missing or hash mismatch",
                "gate_code": "DECISIONS_COPY_MISMATCH",
                "outputs": {},
            }
            mark_findings_not_run("05_match did not run", gate_code="DECISIONS_COPY_MISMATCH")
            manifest["status"] = "FAIL"
            manifest["completed_utc"] = utc_now_iso()
            save_run_manifest(run_dir, manifest)
            log.append("RUN_COMPLETE", {"status": "FAIL", "failed_stage": "05_match", "code": "DECISIONS_COPY_MISMATCH"})
            return 1, manifest
        try:
            decode_decisions_bytes(decisions_copy.read_bytes())
        except ValueError:
            # Only UTF-8 (with or without BOM) is accepted; any other encoding
            # rejects the whole file (DECISIONS_INVALID, exit 2).
            manifest["stages"]["05_match"] = {
                "status": "FAIL",
                "failure_code": "DECISIONS_INVALID",
                "reason": "Decisions file is not UTF-8",
                "outputs": {},
            }
            mark_findings_not_run("05_match did not run", gate_code="DECISIONS_INVALID")
            manifest["status"] = "FAIL"
            manifest["headline"] = "REJECTED"
            manifest["failure_returns_to"] = "04_validate"
            manifest["completed_utc"] = utc_now_iso()
            save_run_manifest(run_dir, manifest)
            log.append(
                "RUN_COMPLETE",
                {"status": "REJECTED", "exit_code": 2, "failed_stage": "05_match", "failure_code": "DECISIONS_INVALID"},
            )
            return 2, manifest

    stage5_status, stage5_hashes, stage5_report = run_matching_in_run(
        run_dir=run_dir,
        run_id=run_id,
        out_root=out_root,
        decisions_path=decisions_copy,
    )
    manifest["stages"]["05_match"] = {
        "status": stage5_status,
        "failure_code": stage5_report["failure_code"],
        "counts": stage5_report["counts"],
        "decisions": stage5_report["decisions"],
        "outputs": stage5_hashes,
    }
    log.append(
        "STAGE_COMPLETE",
        {
            "stage": "05_match",
            "status": stage5_status,
            "failure_code": stage5_report["failure_code"],
            "counts": stage5_report["counts"],
            "decisions": stage5_report["decisions"],
            "outputs": stage5_hashes,
        },
    )
    save_run_manifest(run_dir, manifest)

    if stage5_status == "FAIL":
        mark_findings_not_run("05_match status is FAIL")
        manifest["completed_utc"] = utc_now_iso()
        if stage5_report["failure_code"] == "DECISIONS_INVALID":
            manifest["headline"] = "REJECTED"
            save_run_manifest(run_dir, manifest)
            log.append(
                "RUN_COMPLETE",
                {"status": "REJECTED", "exit_code": 2, "failed_stage": "05_match", "failure_code": "DECISIONS_INVALID"},
            )
            return 2, manifest
        manifest["status"] = "FAIL"
        save_run_manifest(run_dir, manifest)
        log.append(
            "RUN_COMPLETE",
            {"status": "FAIL", "exit_code": 1, "failed_stage": "05_match", "failure_code": stage5_report["failure_code"]},
        )
        return 1, manifest

    decision6 = check_predecessor(run_dir, "06_findings", log_accept=True)
    if not decision6.allowed:
        mark_findings_not_run(f"Gate refused: {decision6.code}", gate_code=decision6.code)
        manifest["status"] = "FAIL"
        manifest["completed_utc"] = utc_now_iso()
        save_run_manifest(run_dir, manifest)
        log.append("RUN_COMPLETE", {"status": "FAIL", "failed_stage": "gate:06_findings", "code": decision6.code})
        return 1, manifest

    findings_hash_error = check_prior_findings_hash(run_dir, intake_manifest)
    if findings_hash_error is not None:
        mark_findings_not_run("Prior findings intake copy missing or hash mismatch", gate_code=findings_hash_error)
        manifest["status"] = "FAIL"
        manifest["completed_utc"] = utc_now_iso()
        save_run_manifest(run_dir, manifest)
        log.append("RUN_COMPLETE", {"status": "FAIL", "failed_stage": "06_findings", "code": findings_hash_error})
        return 1, manifest

    prior_record6 = prior_findings_record(intake_manifest)
    prior_findings_copy: Path | None = None
    if prior_record6 is not None:
        prior_findings_copy = run_dir / prior_record6["copy_path"]

    stage6_status, stage6_hashes, stage6_report = run_findings_in_run(
        run_dir=run_dir,
        run_id=run_id,
        prior_findings_path=prior_findings_copy,
    )
    manifest["stages"]["06_findings"] = {
        "status": stage6_status,
        "failure_code": stage6_report["failure_code"],
        "counts": stage6_report["counts"],
        "outputs": stage6_hashes,
    }
    log.append(
        "STAGE_COMPLETE",
        {
            "stage": "06_findings",
            "status": stage6_status,
            "failure_code": stage6_report["failure_code"],
            "counts": stage6_report["counts"],
            "outputs": stage6_hashes,
        },
    )
    save_run_manifest(run_dir, manifest)

    if stage6_status == "FAIL":
        manifest["status"] = "FAIL"
        manifest["failure_returns_to"] = "05_match"
        manifest["completed_utc"] = utc_now_iso()
        save_run_manifest(run_dir, manifest)
        log.append(
            "RUN_COMPLETE",
            {"status": "FAIL", "exit_code": 1, "failed_stage": "06_findings", "failure_code": stage6_report["failure_code"]},
        )
        return 1, manifest

    decision7 = check_predecessor(run_dir, "07_reconcile", log_accept=True)
    if not decision7.allowed:
        manifest["stages"]["07_reconcile"] = {
            "status": "NOT_RUN",
            "reason": f"Gate refused: {decision7.code}",
            "gate_code": decision7.code,
            "outputs": {},
        }
        manifest["stages"]["08_independent_validation"] = {
            "status": "NOT_RUN",
            "reason": "07_reconcile did not run or did not PASS",
            "outputs": {},
        }
        manifest["stages"]["09_owner_review"] = {
            "status": "NOT_RUN",
            "reason": "08_independent_validation did not run or did not PASS",
            "outputs": {},
        }
        manifest["status"] = "FAIL"
        manifest["completed_utc"] = utc_now_iso()
        save_run_manifest(run_dir, manifest)
        log.append("RUN_COMPLETE", {"status": "FAIL", "failed_stage": "gate:07_reconcile", "code": decision7.code})
        return 1, manifest

    cf_hash_error = check_carried_forward_hash(run_dir, intake_manifest)
    if cf_hash_error is not None:
        manifest["stages"]["07_reconcile"] = {
            "status": "NOT_RUN",
            "reason": "Carried-forward intake copy missing or hash mismatch",
            "gate_code": cf_hash_error,
            "outputs": {},
        }
        manifest["stages"]["08_independent_validation"] = {
            "status": "NOT_RUN",
            "reason": "07_reconcile did not run or did not PASS",
            "outputs": {},
        }
        manifest["stages"]["09_owner_review"] = {
            "status": "NOT_RUN",
            "reason": "08_independent_validation did not run or did not PASS",
            "outputs": {},
        }
        manifest["status"] = "FAIL"
        manifest["completed_utc"] = utc_now_iso()
        save_run_manifest(run_dir, manifest)
        log.append("RUN_COMPLETE", {"status": "FAIL", "failed_stage": "07_reconcile", "code": cf_hash_error})
        return 1, manifest

    cf_record = carried_forward_record(intake_manifest)
    cf_copy: Path | None = None
    if cf_record is not None:
        cf_copy = run_dir / cf_record["copy_path"]

    stage7_status, stage7_hashes, stage7_report = run_reconciliation_in_run(
        run_dir=run_dir,
        run_id=run_id,
        carried_forward_path=cf_copy,
    )
    manifest["stages"]["07_reconcile"] = {
        "status": stage7_status,
        "math_status": stage7_report.get("math_status"),
        "headline": stage7_report.get("headline"),
        "exit_code": stage7_report.get("exit_code"),
        "controls": {
            cid: control["status"] for cid, control in stage7_report.get("controls", {}).items()
        },
        "outputs": stage7_hashes,
    }
    log.append(
        "STAGE_COMPLETE",
        {
            "stage": "07_reconcile",
            "status": stage7_status,
            "math_status": stage7_report.get("math_status"),
            "headline": stage7_report.get("headline"),
            "exit_code": stage7_report.get("exit_code"),
            "outputs": stage7_hashes,
        },
    )
    save_run_manifest(run_dir, manifest)

    if stage7_status == "FAIL":
        manifest["stages"]["08_independent_validation"] = {
            "status": "NOT_RUN",
            "reason": "07_reconcile did not run or did not PASS",
            "outputs": {},
        }
        manifest["stages"]["09_owner_review"] = {
            "status": "NOT_RUN",
            "reason": "08_independent_validation did not run or did not PASS",
            "outputs": {},
        }
        manifest["status"] = "FAIL"
        manifest["headline"] = "CONTROL_FAILURE"
        manifest["failure_returns_to"] = "01_intake"
        manifest["completed_utc"] = utc_now_iso()
        save_run_manifest(run_dir, manifest)
        log.append(
            "RUN_COMPLETE",
            {
                "status": "CONTROL_FAILURE",
                "exit_code": 3,
                "failed_stage": "07_reconcile",
                "failure_code": stage7_report.get("failure_code"),
            },
        )
        return 3, manifest

    decision8 = check_predecessor(run_dir, "08_independent_validation", log_accept=True)
    if not decision8.allowed:
        manifest["stages"]["08_independent_validation"] = {
            "status": "NOT_RUN",
            "reason": f"Gate refused: {decision8.code}",
            "gate_code": decision8.code,
            "outputs": {},
        }
        manifest["stages"]["09_owner_review"] = {
            "status": "NOT_RUN",
            "reason": "08_independent_validation did not run or did not PASS",
            "outputs": {},
        }
        manifest["status"] = "FAIL"
        manifest["completed_utc"] = utc_now_iso()
        save_run_manifest(run_dir, manifest)
        log.append(
            "RUN_COMPLETE",
            {"status": "FAIL", "failed_stage": "gate:08_independent_validation", "code": decision8.code},
        )
        return 1, manifest

    stage8_status, stage8_hashes, stage8_report = run_independent_validation_in_run(
        run_dir=run_dir,
        run_id=run_id,
        expected_path=expected,
        expected_sha256=expected_sha256,
    )
    manifest["stages"]["08_independent_validation"] = {
        "status": stage8_status,
        "reason": stage8_report.get("reason"),
        "first_differing_stage": stage8_report.get("first_differing_stage"),
        "test_mode": stage8_report.get("test_mode", {}).get("status"),
        "outputs": stage8_hashes,
    }
    log.append(
        "STAGE_COMPLETE",
        {
            "stage": "08_independent_validation",
            "status": stage8_status,
            "reason": stage8_report.get("reason"),
            "first_differing_stage": stage8_report.get("first_differing_stage"),
            "outputs": stage8_hashes,
        },
    )
    save_run_manifest(run_dir, manifest)

    if stage8_status == "FAIL":
        manifest["stages"]["09_owner_review"] = {
            "status": "NOT_RUN",
            "reason": "08_independent_validation did not run or did not PASS",
            "outputs": {},
        }
        manifest["status"] = "FAIL"
        manifest["headline"] = "CONTROL_FAILURE"
        manifest["failure_returns_to"] = "05_match"
        manifest["completed_utc"] = utc_now_iso()
        save_run_manifest(run_dir, manifest)
        log.append(
            "RUN_COMPLETE",
            {
                "status": "CONTROL_FAILURE",
                "exit_code": 3,
                "failed_stage": "08_independent_validation",
                "failure_code": stage8_report.get("reason"),
                "first_differing_stage": stage8_report.get("first_differing_stage"),
            },
        )
        return 3, manifest

    decision9 = check_predecessor(run_dir, "09_owner_review", log_accept=True)
    if not decision9.allowed:
        manifest["stages"]["09_owner_review"] = {
            "status": "NOT_RUN",
            "reason": f"Gate refused: {decision9.code}",
            "gate_code": decision9.code,
            "outputs": {},
        }
        manifest["status"] = "FAIL"
        manifest["completed_utc"] = utc_now_iso()
        save_run_manifest(run_dir, manifest)
        log.append(
            "RUN_COMPLETE",
            {"status": "FAIL", "failed_stage": "gate:09_owner_review", "code": decision9.code},
        )
        return 1, manifest

    if decisions_record is not None and (
        not decisions_copy.is_file() or sha256_file(decisions_copy) != decisions_record["sha256"]
    ):
        manifest["stages"]["09_owner_review"] = {
            "status": "NOT_RUN",
            "reason": "Decisions intake copy missing or hash mismatch",
            "gate_code": "DECISIONS_COPY_MISMATCH",
            "outputs": {},
        }
        manifest["status"] = "FAIL"
        manifest["completed_utc"] = utc_now_iso()
        save_run_manifest(run_dir, manifest)
        log.append("RUN_COMPLETE", {"status": "FAIL", "failed_stage": "09_owner_review", "code": "DECISIONS_COPY_MISMATCH"})
        return 1, manifest

    stage9_status, stage9_hashes, stage9_report = run_review_in_run(
        run_dir=run_dir,
        run_id=run_id,
        out_root=out_root,
        decisions_path=decisions_copy,
        carried_forward_path=cf_copy,
    )
    manifest["stages"]["09_owner_review"] = {
        "status": stage9_status,
        "mode": stage9_report.get("mode"),
        "headline": stage9_report.get("headline"),
        "exit_code": stage9_report.get("exit_code"),
        "failure_code": stage9_report.get("failure_code"),
        "outputs": stage9_hashes,
    }
    # Stage 09 appends state rows to the append-only findings history; record
    # the new hash so the run still verifies end to end.
    if "06_findings/findings_history.csv" in stage9_hashes:
        manifest["stages"]["06_findings"]["outputs"]["06_findings/findings_history.csv"] = stage9_hashes[
            "06_findings/findings_history.csv"
        ]
    log.append(
        "STAGE_COMPLETE",
        {
            "stage": "09_owner_review",
            "status": stage9_status,
            "mode": stage9_report.get("mode"),
            "headline": stage9_report.get("headline"),
            "exit_code": stage9_report.get("exit_code"),
            "failure_code": stage9_report.get("failure_code"),
            "outputs": stage9_hashes,
        },
    )
    save_run_manifest(run_dir, manifest)

    if stage9_status == "FAIL":
        manifest["status"] = "FAIL"
        manifest["headline"] = "REJECTED"
        manifest["failure_returns_to"] = "05_match"
        manifest["completed_utc"] = utc_now_iso()
        save_run_manifest(run_dir, manifest)
        log.append(
            "RUN_COMPLETE",
            {
                "status": "REJECTED",
                "exit_code": 2,
                "failed_stage": "09_owner_review",
                "failure_code": stage9_report.get("failure_code"),
            },
        )
        return 2, manifest

    manifest["status"] = stage2_status
    manifest["headline"] = stage9_report["headline"]
    manifest["completed_utc"] = utc_now_iso()
    save_run_manifest(run_dir, manifest)
    log.append(
        "RUN_COMPLETE",
        {
            "status": stage9_report["headline"],
            "stage_status": stage2_status,
            "math_status": stage7_report["math_status"],
            "exit_code": stage9_report["exit_code"],
            "failed_stage": None,
        },
    )
    return stage9_report["exit_code"], manifest


def build_console_lines(run_dir: Path, manifest: dict[str, Any]) -> list[str]:
    import json

    lines: list[str] = [
        f"run_id: {manifest['run_id']}",
        f"run_folder: {run_dir.name}",
    ]
    stages = manifest.get("stages", {})
    intake = stages.get("01_intake", {})
    lines.append(f"01_intake: {intake.get('status', 'NOT_RUN')}")
    if intake.get("failure_codes"):
        lines.append(f"01_intake_failures: {', '.join(intake['failure_codes'])}")

    extract = stages.get("02_extract")
    if extract is None:
        lines.append("02_extract: NOT_RUN")
    elif extract.get("status") == "SKIPPED_NOT_APPLICABLE":
        lines.append("02_extract: SKIPPED_NOT_APPLICABLE")
        lines.append(f"02_skip_reason: {extract['skip']['reason']}")
    elif "gates" in extract and extract["gates"]:
        report_path = run_dir / "02_extract" / "extraction_report.json"
        if report_path.is_file():
            report = json.loads(report_path.read_text(encoding="utf-8"))
            counts = report["counts"]
            totals = report["totals"]
            lines.append(f"02_extract: {extract['status']}")
            lines.append(
                f"bank_rows: {counts['rows']} | debit_rows: {counts['debit_rows']} | credit_rows: {counts['credit_rows']}"
            )
            lines.append(
                f"bank_total_debits: {format_console_decimal(Decimal(totals['total_debits']))} | "
                f"bank_total_credits: {format_console_decimal(Decimal(totals['total_credits']))}"
            )
            opening = Decimal(totals["opening_balance"]) if totals["opening_balance"] else None
            closing = Decimal(totals["closing_balance"]) if totals["closing_balance"] else None
            lines.append(f"bank_opening: {format_console_decimal(opening)} | bank_closing: {format_console_decimal(closing)}")
            for gate_id in ("X1", "X2", "X3", "X4", "X5", "X6", "X7", "X8"):
                lines.append(f"{gate_id}: {extract['gates'].get(gate_id, 'NOT_RUN')}")
            if report.get("overlap") is not None:
                ov = report["overlap"]
                lines.append(
                    f"overlap: {ov['status']} | equal: {ov['equal_count']} | differences: {ov['difference_count']}"
                )

    convert = stages.get("03_convert")
    if convert is None:
        lines.append("03_convert: NOT_RUN")
    elif convert.get("status") == "SKIPPED_NOT_APPLICABLE":
        lines.append("03_convert: SKIPPED_NOT_APPLICABLE")
        lines.append(f"03_skip_reason: {convert['skip']['reason']}")
    else:
        convert_report_path = run_dir / "03_convert" / "convert_report.json"
        if convert_report_path.is_file():
            c_report = json.loads(convert_report_path.read_text(encoding="utf-8"))
            c_counts = c_report["counts"]
            c_totals = c_report["totals"]
            lines.append(f"03_convert: {convert['status']}")
            lines.append(f"ti_rule: {c_report['ti_rule']}")
            lines.append(
                f"convert_bank_rows: {c_counts['bank_rows']} | ledger_rows: {c_counts['ledger_rows']} | "
                f"transfer_counterlegs: {c_counts['transfer_counterlegs']} | non_ti_rows: {c_counts['non_ti_rows']}"
            )
            for side in ("bank", "ledger"):
                st = c_totals[side]
                lines.append(
                    f"{side}_convert_debits: {format_console_decimal(Decimal(st['total_debits']))} | "
                    f"{side}_convert_credits: {format_console_decimal(Decimal(st['total_credits']))} | "
                    f"{side}_movement: {format_console_decimal(Decimal(st['movement']))}"
                )
                b_open = Decimal(st["opening_balance"]) if st["opening_balance"] else None
                b_close = Decimal(st["closing_balance"]) if st["closing_balance"] else None
                lines.append(f"{side}_convert_opening: {format_console_decimal(b_open)} | {side}_convert_closing: {format_console_decimal(b_close)}")
            ledger_totals = c_totals["ledger"]
            if ledger_totals["trial_balance_net"]:
                lines.append(
                    f"trial_balance_net: {format_console_decimal(Decimal(ledger_totals['trial_balance_net']))} | "
                    f"trial_balance_difference: {format_console_decimal(Decimal(ledger_totals['trial_balance_difference'] or '0'))}"
                )
            for check_id, check in c_report["checks"].items():
                lines.append(f"{check_id}: {check['status']}")
            rejections = c_report["rejections"]
            lines.append(f"rejections_total: {rejections['total_rows_rejected']}")
            by_reason = rejections["by_reason"]
            reason_text = ", ".join(f"{k}={v}" for k, v in sorted(by_reason.items())) if by_reason else "NONE"
            lines.append(f"rejections_by_reason: {reason_text}")
            for rule, rc in c_report["checks"]["L09_TI_CONSISTENCY"].get("counts_by_rule", {}).items():
                lines.append(
                    f"ti_rule_{rule}: accepted={rc['accepted']} | counterlegs={rc['transfer_counterleg']} | rejected={rc['rejected']}"
                )

    validate = stages.get("04_validate")
    if validate is None or validate.get("status") == "NOT_RUN":
        lines.append("04_validate: NOT_RUN")
        if validate and validate.get("reason"):
            lines.append(f"04_validate_reason: {validate['reason']}")
    else:
        v_report_path = run_dir / "04_validate" / "validation_report.json"
        if v_report_path.is_file():
            v_report = json.loads(v_report_path.read_text(encoding="utf-8"))
            v_counts = v_report["counts"]
            lines.append(f"04_validate: {v_report['status']}")
            lines.append(f"validate_headline: {v_report['headline']}")
            lines.append(
                f"validate_rows: bank={v_counts['bank_rows']} | ledger_bank={v_counts['ledger_bank_rows']} | "
                f"ledger_canonical={v_counts['ledger_canonical_rows']} | files_checked={v_counts['files_checked']}"
            )
            for check_id, check in v_report["checks"].items():
                lines.append(f"{check_id}: {check['status']}")
            v_rejections = v_report["rejections"]
            lines.append(f"validate_rejections_total: {v_rejections['total']}")
            v_by_reason = v_rejections["by_reason"]
            v_reason_text = ", ".join(f"{k}={v}" for k, v in sorted(v_by_reason.items())) if v_by_reason else "NONE"
            lines.append(f"validate_rejections_by_reason: {v_reason_text}")

    match_stage = stages.get("05_match")
    if match_stage is None:
        lines.append("05_match: NOT_RUN")
    elif match_stage.get("status") == "NOT_RUN":
        lines.append("05_match: NOT_RUN")
        if match_stage.get("reason"):
            lines.append(f"05_match_reason: {match_stage['reason']}")
    else:
        lines.append(f"05_match: {match_stage['status']}")
        if match_stage.get("failure_code"):
            lines.append(f"05_match_failure: {match_stage['failure_code']}")
        m_counts = match_stage.get("counts", {})
        matches_c = m_counts.get("matches", {})
        lines.append(
            f"match_counts: auto_match={matches_c.get('AUTO_MATCH', 0)} | "
            f"human_confirmed={matches_c.get('HUMAN_CONFIRMED', 0)} | "
            f"human_confirmed_split={matches_c.get('HUMAN_CONFIRMED_SPLIT', 0)}"
        )
        cand_c = m_counts.get("candidates", {})
        lines.append(
            "candidate_counts: " + " | ".join(f"{k}={cand_c.get(k, 0)}" for k in ("C1", "C3", "C4", "C5", "C6"))
        )
        hint_c = m_counts.get("hints", {})
        lines.append("hint_counts: " + " | ".join(f"{k}={hint_c.get(k, 0)}" for k in ("H1", "H2", "H3")))
        dup_c = m_counts.get("duplicates", {})
        lines.append(f"duplicate_groups: D1={dup_c.get('D1', 0)} | D2={dup_c.get('D2', 0)}")
        dec = match_stage.get("decisions", {})
        lines.append(
            f"decisions: {dec.get('status', 'NONE')} | accepted={dec.get('accepted', 0)} | rejected={dec.get('rejected', 0)}"
        )

    findings_stage = stages.get("06_findings")
    if findings_stage is None:
        lines.append("06_findings: NOT_RUN")
    elif findings_stage.get("status") == "NOT_RUN":
        lines.append("06_findings: NOT_RUN")
        if findings_stage.get("reason"):
            lines.append(f"06_findings_reason: {findings_stage['reason']}")
    else:
        lines.append(f"06_findings: {findings_stage['status']}")
        if findings_stage.get("failure_code"):
            lines.append(f"06_findings_failure: {findings_stage['failure_code']}")
        f_counts = findings_stage.get("counts", {})
        sev = f_counts.get("by_severity", {})
        lines.append(
            "finding_severity_counts: " + " | ".join(f"{k}={sev.get(k, 0)}" for k in FINDING_SEVERITIES)
        )
        kind_c = f_counts.get("by_kind", {})
        lines.append(
            "finding_kind_counts: " + " | ".join(f"{k}={kind_c.get(k, 0)}" for k in FINDING_KINDS)
        )
        status_c = f_counts.get("by_status", {})
        lines.append("finding_status_counts: " + " | ".join(f"{k}={v}" for k, v in sorted(status_c.items())))

    reconcile_stage = stages.get("07_reconcile")
    if reconcile_stage is None:
        lines.append("07_reconcile: NOT_RUN")
    elif reconcile_stage.get("status") == "NOT_RUN":
        lines.append("07_reconcile: NOT_RUN")
        if reconcile_stage.get("reason"):
            lines.append(f"07_reconcile_reason: {reconcile_stage['reason']}")
    else:
        lines.append(f"07_reconcile: {reconcile_stage['status']}")
        lines.append(f"math_status: {reconcile_stage.get('math_status')}")
        lines.append(f"recon_headline: {reconcile_stage.get('headline')}")
        lines.append(f"pd11_exit_code: {reconcile_stage.get('exit_code')}")
        controls = reconcile_stage.get("controls", {})
        if controls:
            lines.append("control_statuses: " + " | ".join(f"{cid}={controls[cid]}" for cid in sorted(controls)))
        report_path = run_dir / "07_reconcile" / "reconcile_report.json"
        if report_path.is_file():
            r_report = json.loads(report_path.read_text(encoding="utf-8"))
            totals = r_report.get("totals", {})
            if totals:
                lines.append(
                    f"recon_totals: bank_opening={format_console_decimal(Decimal(totals['bank_opening']))} | "
                    f"bank_closing={format_console_decimal(Decimal(totals['bank_closing']))} | "
                    f"ledger_opening={format_console_decimal(Decimal(totals['ledger_opening']))} | "
                    f"ledger_closing={format_console_decimal(Decimal(totals['ledger_closing']))}"
                )
                lines.append(
                    f"recon_unmatched: bank={format_console_decimal(Decimal(totals['unmatched_bank']))} | "
                    f"ledger={format_console_decimal(Decimal(totals['unmatched_ledger']))} | "
                    f"difference={format_console_decimal(Decimal(totals['difference']))}"
                )
            exceptions = r_report.get("exceptions", {})
            if exceptions:
                lines.append(
                    "recon_exceptions: "
                    + " | ".join(f"{k}={exceptions[k]}" for k in sorted(exceptions))
                )
            lines.append(f"cf_supplied: {r_report.get('cf_supplied')}")

    independent_stage = stages.get("08_independent_validation")
    if independent_stage is None:
        lines.append("08_independent_validation: NOT_RUN")
    elif independent_stage.get("status") == "NOT_RUN":
        lines.append("08_independent_validation: NOT_RUN")
        if independent_stage.get("reason"):
            lines.append(f"08_independent_validation_reason: {independent_stage['reason']}")
    else:
        lines.append(f"08_independent_validation: {independent_stage['status']}")
        if independent_stage.get("reason"):
            lines.append(f"08_independent_validation_reason: {independent_stage['reason']}")
        if independent_stage.get("first_differing_stage"):
            lines.append(f"first_differing_stage: {independent_stage['first_differing_stage']}")
        report_path = run_dir / "08_independent_validation" / "validation_report.json"
        if report_path.is_file():
            v_report = json.loads(report_path.read_text(encoding="utf-8"))
            check_statuses = {cid: check["status"] for cid, check in v_report.get("checks", {}).items()}
            lines.append(
                "validation_checks: " + " | ".join(f"{cid}={check_statuses[cid]}" for cid in sorted(check_statuses))
            )
            lines.append(
                f"validation_counts: passed={v_report.get('checks_passed')} | failed={v_report.get('checks_failed')}"
            )
            test_mode = v_report.get("test_mode", {})
            if test_mode.get("supplied"):
                lines.append(f"test_mode: {test_mode.get('status')}")

    review_stage = stages.get("09_owner_review")
    if review_stage is None:
        lines.append("09_owner_review: NOT_RUN")
    elif review_stage.get("status") == "NOT_RUN":
        lines.append("09_owner_review: NOT_RUN")
        if review_stage.get("reason"):
            lines.append(f"09_owner_review_reason: {review_stage['reason']}")
    else:
        lines.append(f"09_owner_review: {review_stage['status']}")
        if review_stage.get("mode"):
            lines.append(f"review_mode: {review_stage['mode']}")
        if review_stage.get("failure_code"):
            lines.append(f"09_owner_review_failure: {review_stage['failure_code']}")
        report_path = run_dir / "09_owner_review" / "review_report.json"
        if report_path.is_file():
            r9_report = json.loads(report_path.read_text(encoding="utf-8"))
            status_counts = r9_report.get("status_counts", {})
            lines.append(
                "review_states: " + " | ".join(f"{k}={status_counts.get(k, 0)}" for k in ("OPEN", "CLASSIFIED", "RESOLVED", "AGED"))
            )
            category_counts = r9_report.get("category_counts", {})
            if any(category_counts.values()):
                lines.append(
                    "review_categories: "
                    + " | ".join(f"{k}={category_counts.get(k, 0)}" for k in sorted(category_counts))
                )
            decisions_info = r9_report.get("decisions", {})
            if decisions_info.get("supplied"):
                lines.append(
                    f"review_decisions: {decisions_info.get('status')} | accepted={decisions_info.get('accepted', 0)} | "
                    f"rejected={decisions_info.get('rejected', 0)} | dismissed={decisions_info.get('dismissed', 0)} | "
                    f"classified={decisions_info.get('classified', 0)} | groups={decisions_info.get('duplicate_groups', 0)}"
                )
            cf_out = run_dir / "09_owner_review" / "carried_forward.csv"
            if cf_out.is_file():
                with cf_out.open("r", encoding="utf-8", newline="") as handle:
                    carried_count = max(0, sum(1 for _ in csv.reader(handle)) - 1)
                lines.append(f"carried_forward_rows: {carried_count}")

    if manifest.get("headline"):
        lines.append(f"headline: {manifest['headline']}")

    lines.append("output_hashes:")
    printed_hashes: set[str] = set()  # a file re-hashed by a later stage prints once
    for stage_id in (
        "01_intake",
        "02_extract",
        "03_convert",
        "04_validate",
        "05_match",
        "06_findings",
        "07_reconcile",
        "08_independent_validation",
        "09_owner_review",
    ):
        stage = stages.get(stage_id, {})
        for rel_path, digest in sorted(stage.get("outputs", {}).items()):
            if rel_path in printed_hashes:
                continue
            printed_hashes.add(rel_path)
            lines.append(f"  {rel_path}: {digest}")
    manifest_path = run_dir / "run_manifest.json"
    if manifest_path.is_file():
        lines.append(f"  run_manifest.json: {sha256_file(manifest_path)}")
    return lines
