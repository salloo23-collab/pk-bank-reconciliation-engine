"""ICM layer (OD-114): turns a run folder into a record a person can read cold.

Four ICM stages restate the ten engine stages: what each stage read, did,
checked and wrote, and who acts next. Every figure is copied from a stage
output file, never recomputed; the only arithmetic here is counting rows and
hashing files. Standard library only; no statement lines ever (Hard rule 9).
The layer writes only inside <run_dir>/icm/.
"""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

from .util import sha256_file, write_json, write_text

ICM_DIR = "icm"
ICM_MANIFEST = "icm/icm_manifest.json"
RUN_STATE = "icm/RUN_STATE.md"

ICM_STAGES = ("01_ingest", "02_match", "03_investigate", "04_report")

ICM_STAGE_TITLES = {
    "01_ingest": "Ingest and validate the month",
    "02_match": "Match bank to ledger",
    "03_investigate": "Investigate and review open items",
    "04_report": "Status and approval",
}

PURPOSE = {
    "01_ingest": "Take in the bank statement and the ledger, and prove the month foots and validates.",
    "02_match": "Match bank rows to ledger rows and list the remaining candidates, hints and duplicate groups.",
    "03_investigate": "Work the open items: findings, reconciliation, the independent recheck and the owner review.",
    "04_report": "Record the run headline and the owner's approval decision.",
}

ENGINE_STAGES = {
    "01_ingest": ("01_intake", "02_extract", "03_convert", "04_validate"),
    "02_match": ("05_match",),
    "03_investigate": ("06_findings", "07_reconcile", "08_independent_validation", "09_owner_review"),
    "04_report": ("10_status_approval",),
}

X_GATES = ("X1", "X2", "X3", "X4", "X5", "X6", "X7", "X8")

X_VALUE_KEYS = (
    ("X1", "computed_closing"),
    ("X2", "printed_balance_points"),
    ("X3", "printed_total_in"),
    ("X5", "unacknowledged_unknown_lines"),
)

STATUS_NOT_RUN = "NOT_RUN"
STATUS_PASS = "PASS"
STATUS_FAIL = "FAIL"
STATUS_PENDING = "PENDING"


def _check(check_id: str, status: str, value: Any, source: str) -> dict[str, str]:
    return {"id": check_id, "status": status, "value": "" if value is None else str(value), "source": source}


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _x_value(gate_id: str, gate: dict[str, Any]) -> str:
    for gid, key in X_VALUE_KEYS:
        if gid == gate_id and key in gate:
            return str(gate[key])
    if gate_id == "X4":
        return str(len(gate.get("breaks", [])))
    if gate_id == "X6":
        return str(len(gate.get("mismatched_fields", [])))
    if gate_id == "X7":
        return str(gate.get("drawn_count", ""))
    return str(gate.get("reason", ""))


class _StageBuilder:
    """Collects sources, checks and statuses for one ICM stage."""

    def __init__(self, icm_stage: str, run_dir: Path) -> None:
        self.icm_stage = icm_stage
        self.run_dir = run_dir
        self.sources: dict[str, str] = {}
        self.checks: list[dict[str, str]] = []
        self.ran: list[tuple[str, str]] = []
        self.open_items: list[tuple[str, Any]] = []
        self.notes: list[str] = []

    def source(self, rel: str) -> dict[str, Any] | None:
        path = self.run_dir / rel
        if path.is_file():
            self.sources[rel] = sha256_file(path)
            return _read_json(path)
        return None

    def source_text(self, rel: str) -> str | None:
        path = self.run_dir / rel
        if path.is_file():
            self.sources[rel] = sha256_file(path)
            try:
                return path.read_text(encoding="utf-8")
            except OSError:
                return None
        return None

    def stage_status(self, stage_id: str, manifest: dict[str, Any], default: str = STATUS_NOT_RUN) -> str:
        status = manifest.get("stages", {}).get(stage_id, {}).get("status", default)
        self.ran.append((stage_id, status))
        return status

    def status(self) -> str:
        if all(ran_status == STATUS_NOT_RUN for _, ran_status in self.ran):
            return STATUS_NOT_RUN
        statuses = [check["status"] for check in self.checks]
        if STATUS_FAIL in statuses:
            return STATUS_FAIL
        if any(s.startswith(("PENDING", "AWAITING")) for s in statuses):
            return STATUS_PENDING
        return STATUS_PASS


def _build_01_ingest(run_dir: Path, manifest: dict[str, Any]) -> _StageBuilder:
    builder = _StageBuilder("01_ingest", run_dir)
    builder.source("run_manifest.json")
    stages = manifest.get("stages", {})

    intake_status = builder.stage_status("01_intake", manifest)
    builder.checks.append(_check("01_intake", intake_status, "", "run_manifest.json"))

    extract_report = builder.source("02_extract/extraction_report.json")
    extract_stage = stages.get("02_extract", {})
    if extract_stage.get("status") == "SKIPPED_NOT_APPLICABLE":
        builder.ran.append(("02_extract", "SKIPPED_NOT_APPLICABLE"))
    elif extract_report is not None:
        extract_status = builder.stage_status("02_extract", manifest)
        for gate_id in X_GATES:
            gate = extract_report.get("gates", {}).get(gate_id)
            if isinstance(gate, dict):
                builder.checks.append(
                    _check(gate_id, gate.get("status", STATUS_NOT_RUN), _x_value(gate_id, gate),
                           "02_extract/extraction_report.json")
                )

    convert_report = builder.source("03_convert/convert_report.json")
    if convert_report is not None:
        convert_status = builder.stage_status("03_convert", manifest)
        for check_id, check in sorted(convert_report.get("checks", {}).items()):
            if isinstance(check, dict):
                builder.checks.append(
                    _check(f"{check_id}", check.get("status", STATUS_NOT_RUN), "", "03_convert/convert_report.json")
                )
        builder.open_items.append(("rejections_total", convert_report.get("rejections", {}).get("total_rows_rejected", 0)))

    validation_report = builder.source("04_validate/validation_report.json")
    if validation_report is not None:
        builder.stage_status("04_validate", manifest)
        for check_id, check in sorted(validation_report.get("checks", {}).items()):
            if isinstance(check, dict):
                builder.checks.append(
                    _check(f"{check_id}", check.get("status", STATUS_NOT_RUN), "", "04_validate/validation_report.json")
                )
        builder.open_items.append(("validate_rejections_total", validation_report.get("rejections", {}).get("total", 0)))
    return builder


def _build_02_match(run_dir: Path, manifest: dict[str, Any]) -> _StageBuilder:
    builder = _StageBuilder("02_match", run_dir)
    match_report = builder.source("05_match/match_report.json")
    if match_report is None:
        builder.stage_status("05_match", manifest)
        return builder
    status = builder.stage_status("05_match", manifest)
    builder.checks.append(_check("05_match", status, "", "05_match/match_report.json"))
    counts = match_report.get("counts", {})
    matches = counts.get("matches", {})
    for key in ("AUTO_MATCH", "HUMAN_CONFIRMED", "HUMAN_CONFIRMED_SPLIT"):
        if key in matches:
            builder.checks.append(_check(f"matches.{key}", STATUS_PASS, matches[key], "05_match/match_report.json"))
    for key, group in (("candidates", "C"), ("hints", "H"), ("duplicates", "D")):
        for sub, value in sorted(counts.get(key, {}).items()):
            builder.checks.append(_check(f"{key}.{sub}", STATUS_PASS, value, "05_match/match_report.json"))
    decisions = match_report.get("decisions", {})
    if decisions.get("supplied"):
        builder.checks.append(
            _check("decisions", decisions.get("status", STATUS_NOT_RUN),
                   decisions.get("accepted", 0), "05_match/match_report.json")
        )
    return builder


def _build_03_investigate(run_dir: Path, manifest: dict[str, Any]) -> _StageBuilder:
    builder = _StageBuilder("03_investigate", run_dir)
    stages = manifest.get("stages", {})

    findings_report = builder.source("06_findings/findings_report.json")
    if findings_report is not None:
        status = builder.stage_status("06_findings", manifest)
        builder.checks.append(_check("06_findings", status, "", "06_findings/findings_report.json"))
        for key in ("partition", "traceability"):
            if key in findings_report:
                builder.checks.append(
                    _check(f"findings.{key}", findings_report[key], "", "06_findings/findings_report.json")
                )

    controls_doc = builder.source("07_reconcile/controls.json")
    reconcile_report = builder.source("07_reconcile/reconcile_report.json")
    if controls_doc is not None or reconcile_report is not None:
        status = builder.stage_status("07_reconcile", manifest)
        builder.checks.append(_check("07_reconcile", status, "", "07_reconcile/controls.json"))
        if controls_doc:
            for control_id, control in sorted(controls_doc.get("controls", {}).items()):
                if isinstance(control, dict):
                    builder.checks.append(
                        _check(f"C_{control_id}", control.get("status", STATUS_NOT_RUN),
                               control.get("difference", ""), "07_reconcile/controls.json")
                    )
        if reconcile_report:
            builder.checks.append(
                _check("math_status", reconcile_report.get("math_status", STATUS_NOT_RUN), "",
                       "07_reconcile/reconcile_report.json")
            )
            totals = reconcile_report.get("totals", {})
            if totals:
                builder.checks.append(
                    _check("recon_difference", STATUS_PASS, totals.get("difference", ""),
                           "07_reconcile/reconcile_report.json")
                )

    validation_report = builder.source("08_independent_validation/validation_report.json")
    if validation_report is not None:
        status = builder.stage_status("08_independent_validation", manifest)
        builder.checks.append(_check("08_independent_validation", status, "", "08_independent_validation/validation_report.json"))
        for check_id, check in sorted(validation_report.get("checks", {}).items()):
            if isinstance(check, dict):
                builder.checks.append(
                    _check(f"08_{check_id}", check.get("status", STATUS_NOT_RUN), "",
                           "08_independent_validation/validation_report.json")
                )

    review_report = builder.source("09_owner_review/review_report.json")
    if review_report is not None:
        status = stages.get("09_owner_review", {}).get("status", STATUS_NOT_RUN)
        mode = review_report.get("mode", "")
        if status == STATUS_PASS and mode == "TEMPLATE":
            status = STATUS_PENDING
        elif status.startswith("AWAITING"):
            status = STATUS_PENDING
        builder.ran.append(("09_owner_review", stages.get("09_owner_review", {}).get("status", STATUS_NOT_RUN)))
        builder.checks.append(
            _check("09_owner_review", status, mode if mode else "", "09_owner_review/review_report.json")
        )
        for key, value in sorted(review_report.get("category_counts", {}).items()):
            builder.open_items.append((key, value))
    return builder


def _build_04_report(run_dir: Path, out_root: Path, manifest: dict[str, Any]) -> _StageBuilder:
    from .approval import read_approvals, verify_approval

    builder = _StageBuilder("04_report", run_dir)
    builder.source("run_manifest.json")
    builder.source("07_reconcile/reconciliation_statement.md")
    approvals_rel = "../approvals/approvals.csv"
    approvals_path = out_root / "approvals" / "approvals.csv"
    if approvals_path.is_file():
        builder.sources[approvals_rel] = sha256_file(approvals_path)

    rows = [row for row in read_approvals(out_root) if row["run_id"] == run_dir.name]
    if not rows:
        builder.ran.append(("10_status_approval", STATUS_NOT_RUN))
        builder.checks.append(_check("approval", STATUS_PENDING, "", approvals_rel))
        return builder
    latest = rows[-1]
    builder.ran.append(("10_status_approval", latest.get("recorded_status", STATUS_NOT_RUN)))
    verification = verify_approval(out_root, latest)
    builder.checks.append(
        _check("approval", STATUS_PASS if verification.status == "VALID" else STATUS_FAIL,
               latest["approval_id"], approvals_rel)
    )
    builder.notes.append(
        f"- approval: {latest['approval_id']} | {latest.get('recorded_status', '')} | {verification.status}"
    )
    builder.open_items.append(("open_items_count", latest.get("open_items_count", 0)))
    return builder


def _next_action(
    icm_stage: str,
    status: str,
    checks: list[dict[str, str]],
    manifest: dict[str, Any],
    builder: _StageBuilder,
) -> tuple[str, str]:
    if status == STATUS_FAIL:
        first_fail = next((c["id"] for c in checks if c["status"] == STATUS_FAIL), "unknown check")
        return ("ENGINE", f"fix {first_fail} and rerun")
    if icm_stage == "01_ingest":
        if any(c["id"] == "X7" and c["status"].startswith("PENDING") for c in checks):
            return ("OWNER", "complete the X7 spot-check and sign the control sheet")
        if status == STATUS_PASS:
            if "05_match" not in manifest.get("stages", {}):
                return ("ENGINE", "provide the ledger workbook and rerun")
            return ("ENGINE", "continue the pipeline to 05_match")
        return ("ENGINE", "fix the failing gate(s) and rerun")
    if icm_stage == "02_match":
        return ("OWNER", "decide the match candidates and rerun with decisions") if status == STATUS_PENDING else ("ENGINE", "fix the match failure and rerun")
    if icm_stage == "03_investigate":
        if status == STATUS_PENDING:
            return ("OWNER", "fill the review template and return decisions")
        return ("ENGINE", "fix the investigation failure and rerun")
    if icm_stage == "04_report":
        if status == STATUS_PENDING:
            return ("OWNER", "review and approve the run")
        if status == STATUS_PASS:
            return ("NONE", "run closed; keep the run folder and approvals record")
        return ("OWNER", "re-approve after the approval was invalidated")
    return ("ENGINE", "rerun the pipeline")


def _render_checks_table(checks: list[dict[str, str]]) -> list[str]:
    lines = ["| check | status | value | source |", "| --- | --- | --- | --- |"]
    for check in checks:
        value = check["value"].replace("|", "/")
        lines.append(f"| {check['id']} | {check['status']} | {value} | {check['source']} |")
    if len(lines) == 2:
        lines.append("| none | NOT_RUN |  |  |")
    return lines


def _render_open_items(open_items: list[tuple[str, Any]]) -> list[str]:
    if not open_items:
        return ["none"]
    return [f"- {name}: {value}" for name, value in open_items]


def _period(run_dir: Path) -> str:
    path = run_dir / "02_extract" / "bank_meta.csv"
    if not path.is_file():
        return "unknown"
    try:
        with path.open("r", encoding="utf-8", newline="") as handle:
            rows = list(csv.DictReader(handle))
    except (OSError, csv.Error):
        return "unknown"
    if not rows:
        return "unknown"
    return f"{rows[0].get('period_start', '?')}..{rows[0].get('period_end', '?')}"


def generate_icm(run_dir: Path, out_root: Path | None = None) -> dict[str, str]:
    """(Re)generate <run_dir>/icm/ from the run's own output files.

    Deterministic: same run folder gives byte-identical files. Returns the
    manifest files dict (icm files and sources, relative to run_dir)."""
    if out_root is None:
        out_root = run_dir.parent
    manifest = _read_json(run_dir / "run_manifest.json") or {"stages": {}}

    builders: dict[str, _StageBuilder] = {
        "01_ingest": _build_01_ingest(run_dir, manifest),
        "02_match": _build_02_match(run_dir, manifest),
        "03_investigate": _build_03_investigate(run_dir, manifest),
        "04_report": _build_04_report(run_dir, out_root, manifest),
    }
    statuses = {stage: builder.status() for stage, builder in builders.items()}

    written: dict[str, str] = {}
    for icm_stage in ICM_STAGES:
        builder = builders[icm_stage]
        checks_path = Path(ICM_DIR) / icm_stage / "checks.json"
        context_path = Path(ICM_DIR) / icm_stage / "CONTEXT.md"
        write_json(
            run_dir / checks_path,
            {
                "icm_stage": icm_stage,
                "status": statuses[icm_stage],
                "checks": builder.checks,
                "sources": {rel: builder.sources[rel] for rel in sorted(builder.sources)},
            },
        )
        written[str(checks_path)] = sha256_file(run_dir / checks_path)

        ran_lines = [f"- {stage_id}: {status}" for stage_id, status in builder.ran]
        input_lines = [f"- {rel}: {builder.sources[rel]}" for rel in sorted(builder.sources)]
        actor, action = _next_action(icm_stage, statuses[icm_stage], builder.checks, manifest, builder)
        context = "\n".join(
            [
                f"# {icm_stage}: {ICM_STAGE_TITLES[icm_stage]}",
                "",
                "## Purpose",
                PURPOSE[icm_stage],
                "",
                "## Inputs",
                *(input_lines or ["- none"]),
                "",
                "## What ran",
                *(ran_lines or ["- none"]),
                "",
                "## Checks",
                *_render_checks_table(builder.checks),
                "",
                "## Outputs",
                f"- {checks_path}: {written[str(checks_path)]}",
                f"- {context_path}: (this file)",
                "",
                "## Open items",
                *_render_open_items(builder.open_items),
                "",
                "## Next action",
                f"{actor}: {action}",
                "",
            ]
        )
        write_text(run_dir / context_path, context)
        written[str(context_path)] = sha256_file(run_dir / context_path)

    current_stage = next((stage for stage in ICM_STAGES if statuses[stage] != STATUS_PASS), "04_report")
    actor, action = _next_action(current_stage, statuses[current_stage], builders[current_stage].checks, manifest, builders[current_stage])
    run_state = "\n".join(
        [
            f"# Run state: {run_dir.name}",
            "",
            f"- profile: {manifest.get('profile_id', 'unknown')}",
            f"- period: {_period(run_dir)}",
            f"- headline: {manifest.get('headline') or manifest.get('status') or 'unknown'}",
            *(builders["04_report"].notes),
            *(f"- {stage}: {statuses[stage]}" for stage in ICM_STAGES),
            f"- current stage: {current_stage}",
            f"- next action: {actor} — {action}",
            "",
        ]
    )
    write_text(run_dir / RUN_STATE, run_state)
    written[RUN_STATE] = sha256_file(run_dir / RUN_STATE)

    files = dict(written)
    for builder in builders.values():
        for rel, digest in builder.sources.items():
            files.setdefault(rel, digest)
    write_json(run_dir / ICM_MANIFEST, {"run_id": run_dir.name, "files": {rel: files[rel] for rel in sorted(files)}})
    return files


def verify_icm(run_dir: Path) -> tuple[bool, list[str]]:
    """Re-hash every entry of icm_manifest.json; any mismatch fails."""
    manifest = _read_json(run_dir / ICM_MANIFEST)
    if manifest is None:
        return False, ["icm_manifest.json missing"]
    mismatches: list[str] = []
    for rel, expected in sorted(manifest.get("files", {}).items()):
        path = run_dir / rel
        if not path.is_file():
            mismatches.append(f"missing: {rel}")
        elif sha256_file(path) != expected:
            mismatches.append(f"changed: {rel}")
    return not mismatches, mismatches
