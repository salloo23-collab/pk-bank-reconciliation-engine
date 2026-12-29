"""Stage 10: approval and final report (spec §9, §10, §11; P01-8, PD-11, PD-14,
PD-15, PD-18, OD-19, OD-26, OD-28; HT-04, HT-10, HT-14, G37).

Run folders stay immutable: stage 10 never writes inside a run folder.
Approvals live in <out>/approvals/:

- approvals.csv, one row per approval, spec §10 columns. The recorded status
  is RECONCILED_APPROVED (APPROVED, no timing items carried), RECONCILED_
  PROVISIONAL (APPROVED with timing items not yet cleared, OD-28),
  APPROVED_WITH_OPEN_ITEMS (never becomes RECONCILED_APPROVED) or REJECTED.
- <approval_id>/final_report.md: run ID, headline and recorded status, the
  statement identity line, the controls table, counts per finding state and
  category, every open item by item ID, date, amount and category only (no
  descriptions), the hashes.
- status_history.csv: appended (never edited) when `status` shows an effective
  status different from the recorded one (G37: provisional -> approved, or
  OPEN_ITEMS when an item AGEDs).

The approver is the owner, never an AI: --approver must equal the declared_by
name of the run's intake currency_declaration.csv, and the declaration file
must contain exactly one line: "I, <approver>, am the owner and I approve run
<run_id> as <decision>." APPROVED is refused while any finding is not RESOLVED
(P01-8, PD-15); a balanced statement alone never yields it.

verify re-hashes every hashed item recorded at approval time (inputs, outputs,
decisions file, engine files and version, policy register, baseline manifest)
and reports VALID or APPROVAL INVALIDATED with the first mismatch. Condition
dispositions (OD-19, AC18) are owner-written and never filled here; a present
but invalid dispositions file refuses the operation, an absent one is reported
as "not supplied".

Console prints counts, statuses and hashes only; no statement rows.
"""

from __future__ import annotations

import csv
import json
import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .findings import read_csv
from .util import canonical_json_bytes, format_decimal, mask_narration, sha256_file, sha256_bytes, write_csv, write_text


def _engine_version() -> str:
    # Read lazily so a version change between approval and verify is detected.
    import hmb_engine

    return hmb_engine.ENGINE_VERSION

APPROVALS_DIR = "approvals"
APPROVALS_FILE = "approvals/approvals.csv"
STATUS_HISTORY_FILE = "approvals/status_history.csv"
DISPOSITIONS_FILE = "approvals/condition_dispositions.csv"
FINAL_REPORT_NAME = "final_report.md"

RUN_MANIFEST_FILE = "run_manifest.json"
INTAKE_MANIFEST_FILE = "01_intake/manifest.json"
DECLARATION_COPY_FILE = "01_intake/inputs/currency_declaration.csv"
REVIEW_REPORT_FILE = "09_owner_review/review_report.json"
CARRIED_FORWARD_FILE = "09_owner_review/carried_forward.csv"
CONTROLS_FILE = "07_reconcile/controls.json"
RECON_REPORT_FILE = "07_reconcile/reconcile_report.json"

POLICY_REGISTER_FILE = "00_reference/package_v7.1/Phase1_Policy_Decision_Register_v6.1.md"
BASELINE_MANIFEST_FILE = "00_reference/package_v7.1/Phase1_Package_Manifest_v7.1.md"

APPROVAL_COLUMNS = (
    "approval_id",
    "run_id",
    "decision",
    "approver_name",
    "approver_declaration",
    "timestamp_pkt",
    "input_hashes",
    "output_hashes",
    "engine_version",
    "engine_hash",
    "policy_register_hash",
    "baseline_manifest_hash",
    "open_items_count",
    "open_items_signed_total",
    "open_items_abs_total",
)
STATUS_HISTORY_COLUMNS = (
    "status_id",
    "approval_id",
    "run_id",
    "recorded_status",
    "effective_status",
    "timestamp_pkt",
    "detail",
)
DISPOSITION_COLUMNS = ("condition_id", "disposition", "evidence", "decided_by", "decided_on")
VALID_DISPOSITIONS = ("RESOLVED", "PARTLY ADDRESSED", "DEFERRED")
P01_CONDITIONS = tuple(f"P01-COND-{index:03d}" for index in range(1, 33))

DECISIONS = ("APPROVED", "APPROVED_WITH_OPEN_ITEMS", "REJECTED")
RECORDED_RECONCILED_APPROVED = "RECONCILED_APPROVED"
RECORDED_RECONCILED_PROVISIONAL = "RECONCILED_PROVISIONAL"
RECORDED_APPROVED_WITH_OPEN_ITEMS = "APPROVED_WITH_OPEN_ITEMS"
RECORDED_REJECTED = "REJECTED"

INPUT_ROLES = ("bank_source", "ledger_workbook", "control_sheet", "owner_decisions", "currency_declaration")
OPEN_STATES = ("OPEN", "CLASSIFIED", "AGED")

# Names that can never be an owner approval (PD-18: the approver is the owner,
# not an AI or a tool account).
_AI_LIKE_NAME_RE = re.compile(r"(?i)\b(ai|assistant|bot|chatgpt|claude|kimi|copilot|engine|gpt)\b")

ZERO = Decimal("0.00")
PKT = ZoneInfo("Asia/Karachi")


def _now_pkt() -> str:
    return datetime.now(PKT).isoformat(timespec="seconds")


def _engine_dir() -> Path:
    return Path(__file__).resolve().parent


def _reference_dir() -> Path:
    return _engine_dir().parent / "00_reference" / "package_v7.1"


def engine_file_hashes() -> dict[str, str]:
    """SHA-256 of every engine module file, keyed by file name."""
    engine_dir = _engine_dir()
    return {
        path.name: sha256_file(path)
        for path in sorted(engine_dir.glob("*.py"))
        if path.is_file()
    }


def engine_hash() -> str:
    return sha256_bytes(canonical_json_bytes(engine_file_hashes()))


def policy_register_hash() -> str:
    return sha256_file(_reference_dir() / "Phase1_Policy_Decision_Register_v6.1.md")


def baseline_manifest_hash() -> str:
    return sha256_file(_reference_dir() / "Phase1_Package_Manifest_v7.1.md")


# ---------------------------------------------------------------------------
# Small readers.
# ---------------------------------------------------------------------------


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _load_manifest(run_dir: Path) -> dict[str, Any]:
    return _read_json(run_dir / RUN_MANIFEST_FILE)


def _intake_files(run_dir: Path) -> list[dict[str, Any]]:
    return _read_json(run_dir / INTAKE_MANIFEST_FILE).get("files", [])


def _declared_by(run_dir: Path) -> str:
    rows = read_csv(run_dir / DECLARATION_COPY_FILE)
    if not rows:
        return ""
    return (rows[0].get("declared_by") or "").strip()


def _approval_row_by_id(row: dict[str, str]) -> dict[str, Any]:
    return {
        "approval_id": row["approval_id"],
        "run_id": row["run_id"],
        "decision": row["decision"],
        "approver_name": row["approver_name"],
        "approver_declaration": row["approver_declaration"],
        "timestamp_pkt": row["timestamp_pkt"],
        "input_hashes": json.loads(row["input_hashes"]),
        "output_hashes": json.loads(row["output_hashes"]),
        "engine_version": row["engine_version"],
        "engine_hash": row["engine_hash"],
        "policy_register_hash": row["policy_register_hash"],
        "baseline_manifest_hash": row["baseline_manifest_hash"],
        "open_items_count": int(row["open_items_count"]),
        "open_items_signed_total": row["open_items_signed_total"],
        "open_items_abs_total": row["open_items_abs_total"],
    }


def read_approvals(out_root: Path) -> list[dict[str, Any]]:
    path = out_root / APPROVALS_FILE
    if not path.is_file():
        return []
    approvals = [_approval_row_by_id(row) for row in read_csv(path)]
    # recorded_status is derived, not an approvals.csv column (spec §10): an
    # APPROVED month with uncleared timing items is recorded RECONCILED_PROVISIONAL.
    for approval in approvals:
        approval["recorded_status"] = recorded_status_for(
            approval["decision"], _carried_rows(out_root / approval["run_id"])
        )
    return approvals


def latest_approval(out_root: Path, run_id: str) -> dict[str, Any] | None:
    matches = [row for row in read_approvals(out_root) if row["run_id"] == run_id]
    return matches[-1] if matches else None


def read_status_history(out_root: Path) -> list[dict[str, str]]:
    path = out_root / STATUS_HISTORY_FILE
    if not path.is_file():
        return []
    return read_csv(path)


# ---------------------------------------------------------------------------
# Condition dispositions (OD-19, AC18). Owner-written; never filled here.
# ---------------------------------------------------------------------------


@dataclass
class DispositionResult:
    supplied: bool
    dispositions: dict[str, dict[str, str]]
    missing: list[str]
    error: str | None = None


def load_dispositions(out_root: Path) -> DispositionResult:
    path = out_root / DISPOSITIONS_FILE
    if not path.is_file():
        return DispositionResult(supplied=False, dispositions={}, missing=list(P01_CONDITIONS))
    rows = read_csv(path)
    if not rows:
        return DispositionResult(supplied=True, dispositions={}, missing=list(P01_CONDITIONS))
    dispositions: dict[str, dict[str, str]] = {}
    for index, row in enumerate(rows, start=2):
        condition_id = (row.get("condition_id") or "").strip()
        disposition = (row.get("disposition") or "").strip()
        if condition_id not in P01_CONDITIONS:
            return DispositionResult(False, {}, [], f"DISPOSITIONS_INVALID: unknown condition at line {index}")
        if disposition not in VALID_DISPOSITIONS:
            return DispositionResult(False, {}, [], f"DISPOSITIONS_INVALID: bad disposition at line {index}")
        if condition_id in dispositions:
            return DispositionResult(False, {}, [], f"DISPOSITIONS_INVALID: duplicate condition at line {index}")
        dispositions[condition_id] = {
            "disposition": disposition,
            "evidence": mask_narration((row.get("evidence") or "").strip()),
            "decided_by": (row.get("decided_by") or "").strip(),
            "decided_on": (row.get("decided_on") or "").strip(),
        }
    return DispositionResult(
        supplied=True,
        dispositions=dispositions,
        missing=[condition for condition in P01_CONDITIONS if condition not in dispositions],
    )


# ---------------------------------------------------------------------------
# Approval verification (HT-04, HT-10, HT-14).
# ---------------------------------------------------------------------------


@dataclass
class VerificationResult:
    approval_id: str
    run_id: str
    status: str  # VALID | APPROVAL_INVALIDATED
    first_mismatch: str | None


def verify_approval(out_root: Path, approval: dict[str, Any]) -> VerificationResult:
    """Re-hash every hashed item recorded at approval time; the first mismatch
    invalidates the approval."""
    run_dir = out_root / approval["run_id"]
    if not run_dir.is_dir():
        return VerificationResult(approval["approval_id"], approval["run_id"], "APPROVAL_INVALIDATED", "run folder missing")

    recorded_inputs: dict[str, Any] = approval["input_hashes"]
    intake_by_role = {item.get("role"): item for item in _intake_files(run_dir)}
    for role in recorded_inputs:
        recorded = recorded_inputs[role]
        copy_rel = recorded.get("copy_path", "")
        path = run_dir / copy_rel
        if not path.is_file():
            return VerificationResult(approval["approval_id"], approval["run_id"], "APPROVAL_INVALIDATED", f"input missing: {copy_rel}")
        if sha256_file(path) != recorded.get("sha256"):
            return VerificationResult(approval["approval_id"], approval["run_id"], "APPROVAL_INVALIDATED", f"input changed: {copy_rel}")
        current = intake_by_role.get(role) or {}
        if current.get("sha256") != recorded.get("sha256"):
            return VerificationResult(approval["approval_id"], approval["run_id"], "APPROVAL_INVALIDATED", f"intake manifest changed: {role}")

    for rel_path, digest in sorted(approval["output_hashes"].items()):
        path = run_dir / rel_path
        if not path.is_file():
            return VerificationResult(approval["approval_id"], approval["run_id"], "APPROVAL_INVALIDATED", f"output missing: {rel_path}")
        if sha256_file(path) != digest:
            return VerificationResult(approval["approval_id"], approval["run_id"], "APPROVAL_INVALIDATED", f"output changed: {rel_path}")

    if _engine_version() != approval["engine_version"]:
        return VerificationResult(approval["approval_id"], approval["run_id"], "APPROVAL_INVALIDATED", "engine version changed")
    if engine_hash() != approval["engine_hash"]:
        return VerificationResult(approval["approval_id"], approval["run_id"], "APPROVAL_INVALIDATED", "engine files changed")
    if policy_register_hash() != approval["policy_register_hash"]:
        return VerificationResult(approval["approval_id"], approval["run_id"], "APPROVAL_INVALIDATED", "policy register changed")
    if baseline_manifest_hash() != approval["baseline_manifest_hash"]:
        return VerificationResult(approval["approval_id"], approval["run_id"], "APPROVAL_INVALIDATED", "baseline manifest changed")
    return VerificationResult(approval["approval_id"], approval["run_id"], "VALID", None)


def verify_approvals(out_root: Path, approval_id: str | None = None) -> list[VerificationResult]:
    approvals = read_approvals(out_root)
    if approval_id is not None:
        approvals = [row for row in approvals if row["approval_id"] == approval_id]
    return [verify_approval(out_root, approval) for approval in approvals]


# ---------------------------------------------------------------------------
# Provisional -> approved (G37) and the effective status.
# ---------------------------------------------------------------------------


def recorded_status_for(decision: str, carried_rows: int) -> str:
    if decision == "REJECTED":
        return RECORDED_REJECTED
    if decision == "APPROVED_WITH_OPEN_ITEMS":
        return RECORDED_APPROVED_WITH_OPEN_ITEMS
    return RECORDED_RECONCILED_PROVISIONAL if carried_rows > 0 else RECORDED_RECONCILED_APPROVED


def effective_status(out_root: Path, approval: dict[str, Any]) -> tuple[str, str]:
    """The status `status` shows now: a RECONCILED_PROVISIONAL approval becomes
    RECONCILED_APPROVED once every later run consuming its carried_forward.csv
    cleared all items, and falls back to OPEN_ITEMS if any item AGED (G37).
    Returns (effective_status, detail)."""
    recorded = approval["recorded_status"]
    if recorded != RECORDED_RECONCILED_PROVISIONAL:
        return recorded, "recorded status stands"
    cf_digest = approval["output_hashes"].get(CARRIED_FORWARD_FILE)
    if not cf_digest:
        return recorded, "no carried_forward.csv recorded"
    later_runs: list[Path] = []
    for child in sorted(out_root.iterdir()):
        if not child.is_dir() or child.name in (APPROVALS_DIR, approval["run_id"]):
            continue
        manifest_path = child / RUN_MANIFEST_FILE
        if not manifest_path.is_file():
            continue
        for item in _intake_files(child):
            if item.get("role") == "carried_forward" and item.get("sha256") == cf_digest:
                later_runs.append(child)
                break
    if not later_runs:
        return recorded, "no later run consumed this carried_forward.csv yet"
    latest = later_runs[-1]
    review_path = latest / REVIEW_REPORT_FILE
    if not review_path.is_file():
        return recorded, f"later run {latest.name} has no review report"
    review = _read_json(review_path)
    states = [item.get("state", "") for item in review.get("cf_items", [])]
    if any(state == "AGED" for state in states):
        return "OPEN_ITEMS", f"item AGED in later run {latest.name}"
    if states and all(state == "CLEARED" for state in states):
        return RECORDED_RECONCILED_APPROVED, f"all items cleared in later run {latest.name}"
    return recorded, f"later run {latest.name} does not settle the items"


def _append_status_history(out_root: Path, approval: dict[str, Any], effective: str, detail: str) -> None:
    path = out_root / STATUS_HISTORY_FILE
    existing = read_status_history(out_root)
    status_id = f"ST-{len(existing) + 1:04d}"
    write_csv(
        path,
        list(STATUS_HISTORY_COLUMNS),
        existing
        + [
            {
                "status_id": status_id,
                "approval_id": approval["approval_id"],
                "run_id": approval["run_id"],
                "recorded_status": approval["recorded_status"],
                "effective_status": effective,
                "timestamp_pkt": _now_pkt(),
                "detail": mask_narration(detail),
            }
        ],
    )


# ---------------------------------------------------------------------------
# Run facts used by status / approve / final report.
# ---------------------------------------------------------------------------


@dataclass
class RunFacts:
    run_id: str
    headline: str
    review_mode: str
    review_status: str
    findings: list[dict[str, Any]]
    open_items: list[dict[str, Any]]
    open_count: int
    open_signed: Decimal
    open_abs: Decimal
    carried_rows: int


def _carried_rows(run_dir: Path) -> int:
    carried_path = run_dir / CARRIED_FORWARD_FILE
    if not carried_path.is_file():
        return 0
    with carried_path.open("r", encoding="utf-8", newline="") as handle:
        return max(0, sum(1 for _ in csv.reader(handle)) - 1)


def collect_run_facts(run_dir: Path) -> RunFacts:
    manifest = _load_manifest(run_dir)
    run_id = manifest.get("run_id", run_dir.name)
    review = _read_json(run_dir / REVIEW_REPORT_FILE)
    findings = [entry for entry in review.get("findings", []) if entry.get("state")]
    open_items = [entry for entry in findings if entry.get("state") in OPEN_STATES]
    signed = ZERO
    absolute = ZERO
    for entry in open_items:
        amount = Decimal(entry.get("amount") or "0")
        signed += amount
        absolute += abs(amount)
    carried_rows = _carried_rows(run_dir)
    return RunFacts(
        run_id=run_id,
        headline=manifest.get("headline", ""),
        review_mode=review.get("mode", ""),
        review_status=review.get("decisions", {}).get("status", ""),
        findings=findings,
        open_items=open_items,
        open_count=len(open_items),
        open_signed=signed,
        open_abs=absolute,
        carried_rows=carried_rows,
    )


def best_decision_now(facts: RunFacts) -> str:
    if facts.headline == "READY_FOR_APPROVAL":
        return "APPROVED possible"
    if facts.headline == "OPEN_ITEMS":
        return "only APPROVED_WITH_OPEN_ITEMS or REJECTED"
    return f"none ({facts.headline})"


# ---------------------------------------------------------------------------
# The final report (git-ignored output folder; no descriptions).
# ---------------------------------------------------------------------------


def _controls_table(run_dir: Path) -> list[tuple[str, str, str]]:
    controls = _read_json(run_dir / CONTROLS_FILE).get("controls", {})
    rows = []
    for control_id in sorted(controls):
        control = controls[control_id]
        rows.append((control_id, str(control.get("name", "")), str(control.get("status", ""))))
    return rows


def build_final_report(
    out_root: Path,
    approval: dict[str, Any],
    facts: RunFacts,
    disposition_result: DispositionResult,
) -> str:
    run_dir = out_root / approval["run_id"]
    recon = _read_json(run_dir / RECON_REPORT_FILE)
    totals = recon.get("totals", {})
    dimensions = recon.get("dimensions", {})
    status_counts: dict[str, int] = {}
    category_counts: dict[str, int] = {}
    for entry in facts.findings:
        state = entry.get("state", "OPEN")
        status_counts[state] = status_counts.get(state, 0) + 1
        category = entry.get("category", "")
        if category:
            category_counts[category] = category_counts.get(category, 0) + 1

    lines = [
        f"# Final report {approval['run_id']}",
        "",
        f"run_id: {approval['run_id']}",
        f"headline: {facts.headline}",
        f"recorded_status: {approval['recorded_status']}",
        f"approval_id: {approval['approval_id']}",
        f"decision: {approval['decision']}",
        f"approver_name: {approval['approver_name']}",
        f"timestamp_pkt: {approval['timestamp_pkt']}",
        "",
        "## Statement identity",
        "",
        f"difference: {totals.get('difference', '')}",
        f"unmatched_bank: {totals.get('unmatched_bank', '')}",
        f"unmatched_ledger: {totals.get('unmatched_ledger', '')}",
        f"cf_net: {totals.get('cf_net', '')}",
        f"math_status: {recon.get('math_status', '')}",
        f"exceptions: {dimensions.get('EXCEPTIONS', '')} | classification: {dimensions.get('CLASSIFICATION', '')}",
        "",
        "## Controls",
        "",
        "| control | name | status |",
        "|---|---|---|",
    ]
    for control_id, name, status in _controls_table(run_dir):
        lines.append(f"| {control_id} | {name} | {status} |")
    lines += [
        "",
        "## Counts per finding state",
        "",
    ]
    for state in sorted(status_counts):
        lines.append(f"{state}: {status_counts[state]}")
    lines += ["", "## Counts per category", ""]
    if category_counts:
        for category in sorted(category_counts):
            lines.append(f"{category}: {category_counts[category]}")
    else:
        lines.append("none")
    lines += [
        "",
        "## Open items",
        "",
        f"open_items_count: {facts.open_count}",
        f"open_items_signed_total: {format_decimal(facts.open_signed)}",
        f"open_items_abs_total: {format_decimal(facts.open_abs)}",
        "",
    ]
    if facts.open_items:
        lines.append("item_id | date | amount | category")
        for entry in facts.open_items:
            lines.append(
                f"{entry.get('finding_id', '')} | {entry.get('txn_date', '')} | "
                f"{entry.get('amount', '')} | {entry.get('category', '')}"
            )
    else:
        lines.append("none")
    lines += [
        "",
        "## Carried forward",
        "",
        f"carried_forward_rows: {facts.carried_rows}",
        "",
        "## Condition dispositions (OD-19)",
        "",
    ]
    if disposition_result.supplied:
        lines.append(f"disposed: {len(disposition_result.dispositions)} of {len(P01_CONDITIONS)} P01 conditions")
        if disposition_result.missing:
            lines.append("no disposition: " + "; ".join(disposition_result.missing))
        else:
            lines.append("no disposition: none")
    else:
        lines.append("condition_dispositions.csv: not supplied")
    lines += [
        "",
        "## Hashes",
        "",
        f"engine_version: {approval['engine_version']}",
        f"engine_hash: {approval['engine_hash']}",
        f"policy_register_hash: {approval['policy_register_hash']}",
        f"baseline_manifest_hash: {approval['baseline_manifest_hash']}",
    ]
    for role in sorted(approval["input_hashes"]):
        recorded = approval["input_hashes"][role]
        lines.append(f"input {role}: {recorded.get('sha256', '')}")
    for rel_path in sorted(approval["output_hashes"]):
        lines.append(f"output {rel_path}: {approval['output_hashes'][rel_path]}")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# status / approve / verify drivers.
# ---------------------------------------------------------------------------


def _collect_input_hashes(run_dir: Path) -> dict[str, Any]:
    """The spec §10 input set: bank source, ledger workbook, control sheet,
    decisions file, bank profile (currency declaration)."""
    inputs: dict[str, Any] = {}
    for item in _intake_files(run_dir):
        role = item.get("role", "")
        if role in INPUT_ROLES:
            inputs[role] = {"copy_path": item.get("copy_path", ""), "sha256": item.get("sha256", "")}
    return inputs


def _collect_output_hashes(run_dir: Path) -> dict[str, str]:
    manifest = _load_manifest(run_dir)
    outputs: dict[str, str] = {}
    for stage in manifest.get("stages", {}).values():
        for rel_path, digest in (stage.get("outputs") or {}).items():
            outputs[rel_path] = digest
    return outputs


def _expected_declaration(approver: str, run_id: str, decision: str) -> str:
    return f"I, {approver}, am the owner and I approve run {run_id} as {decision}."


@dataclass
class StatusResult:
    facts: RunFacts
    headline: str
    best_decision: str
    verification: VerificationResult | None
    recorded_status: str | None
    effective: str | None
    status_history_appended: bool
    lines: list[str]


def status(out_root: Path, run_id: str) -> StatusResult:
    run_dir = out_root / run_id
    facts = collect_run_facts(run_dir)
    lines = [
        f"run: {facts.run_id}",
        f"headline: {facts.headline}",
        f"best_decision: {best_decision_now(facts)}",
        f"open_items: {facts.open_count} | signed: {format_decimal(facts.open_signed)} | abs: {format_decimal(facts.open_abs)}",
    ]
    verification = None
    recorded = None
    effective = None
    appended = False
    approval = latest_approval(out_root, run_id)
    if approval is not None:
        recorded = approval["recorded_status"]
        verification = verify_approval(out_root, approval)
        effective, detail = effective_status(out_root, approval)
        lines.append(
            f"approval: {approval['approval_id']} | status: {verification.status}"
            + (f" | first_mismatch: {verification.first_mismatch}" if verification.first_mismatch else "")
        )
        lines.append(f"recorded_status: {recorded} | effective_status: {effective}")
        if verification.status == "VALID" and effective != recorded:
            _append_status_history(out_root, approval, effective, detail)
            appended = True
            lines.append("status_history: appended")
    return StatusResult(facts, facts.headline, best_decision_now(facts), verification, recorded, effective, appended, lines)


@dataclass
class ApproveResult:
    ok: bool
    refusal: str | None
    approval: dict[str, Any] | None
    final_report: str | None


def approval_id_for(run_id: str, decision: str, approver: str, timestamp: str) -> str:
    """The public approval id: a hash of who approved what and when. The hex
    tail is K13-sensitive (an 8+ digit run must never reach a tracked file or
    the console), so the digest is re-derived until the tail is clean; the
    result is still fully deterministic for the same inputs."""
    digest = sha256_bytes(canonical_json_bytes({"run_id": run_id, "decision": decision, "approver": approver, "timestamp": timestamp}))
    while re.search(r"\d{8,}", digest[:12]):
        digest = sha256_bytes(digest.encode("ascii"))
    return "APR-" + digest[:12]


def approve(
    out_root: Path,
    run_id: str,
    decision: str,
    approver: str,
    declaration_path: Path,
) -> ApproveResult:
    """Record an owner approval. Refusals write nothing (PD-18, P01-8)."""
    run_dir = out_root / run_id
    if decision not in DECISIONS:
        return ApproveResult(False, f"unknown decision {decision}", None, None)
    if not run_dir.is_dir():
        return ApproveResult(False, f"run folder not found: {run_id}", None, None)
    for existing in read_approvals(out_root):
        if existing["run_id"] != run_id:
            continue
        if verify_approval(out_root, existing).status == "VALID":
            return ApproveResult(False, f"ALREADY_APPROVED {existing['approval_id']}", None, None)
    manifest = _load_manifest(run_dir)
    if manifest.get("stages", {}).get("08_independent_validation", {}).get("status") != "PASS":
        return ApproveResult(False, "stage 08 is not PASS", None, None)
    review = _read_json(run_dir / REVIEW_REPORT_FILE)
    if review.get("mode") != "DECISIONS" or review.get("decisions", {}).get("status") != "APPLIED":
        return ApproveResult(False, "stage 09 did not complete in DECISIONS mode", None, None)

    approver = (approver or "").strip()
    if not approver or _AI_LIKE_NAME_RE.search(approver):
        return ApproveResult(False, "APPROVER_NOT_OWNER", None, None)
    if approver != _declared_by(run_dir):
        return ApproveResult(False, "APPROVER_NOT_OWNER", None, None)

    expected_line = _expected_declaration(approver, run_id, decision)
    try:
        declaration_lines = declaration_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ApproveResult(False, "declaration file unreadable", None, None)
    declaration_lines = [line for line in declaration_lines if line.strip()]
    if declaration_lines != [expected_line]:
        return ApproveResult(False, "DECLARATION_INVALID", None, None)

    disposition_result = load_dispositions(out_root)
    if disposition_result.error is not None:
        return ApproveResult(False, disposition_result.error, None, None)

    facts = collect_run_facts(run_dir)
    if decision == "APPROVED" and any(entry.get("state") != "RESOLVED" for entry in facts.findings):
        return ApproveResult(False, "APPROVED refused: a finding is not RESOLVED (P01-8, PD-15)", None, None)

    recorded = recorded_status_for(decision, facts.carried_rows)
    timestamp = _now_pkt()
    approval_id = approval_id_for(run_id, decision, approver, timestamp)
    approval = {
        "approval_id": approval_id,
        "run_id": run_id,
        "decision": decision,
        "approver_name": approver,
        "approver_declaration": expected_line,
        "timestamp_pkt": timestamp,
        "input_hashes": _collect_input_hashes(run_dir),
        "output_hashes": _collect_output_hashes(run_dir),
        "engine_version": _engine_version(),
        "engine_hash": engine_hash(),
        "policy_register_hash": policy_register_hash(),
        "baseline_manifest_hash": baseline_manifest_hash(),
        "open_items_count": facts.open_count,
        "open_items_signed_total": format_decimal(facts.open_signed),
        "open_items_abs_total": format_decimal(facts.open_abs),
        "recorded_status": recorded,
    }

    approvals_path = out_root / APPROVALS_FILE
    csv_row = {col: "" for col in APPROVAL_COLUMNS}
    csv_row.update(
        {
            "approval_id": approval_id,
            "run_id": run_id,
            "decision": decision,
            "approver_name": approver,
            "approver_declaration": expected_line,
            "timestamp_pkt": timestamp,
            "input_hashes": json.dumps(approval["input_hashes"], sort_keys=True, separators=(",", ":")),
            "output_hashes": json.dumps(approval["output_hashes"], sort_keys=True, separators=(",", ":")),
            "engine_version": approval["engine_version"],
            "engine_hash": approval["engine_hash"],
            "policy_register_hash": approval["policy_register_hash"],
            "baseline_manifest_hash": approval["baseline_manifest_hash"],
            "open_items_count": str(facts.open_count),
            "open_items_signed_total": approval["open_items_signed_total"],
            "open_items_abs_total": approval["open_items_abs_total"],
        }
    )
    _append_approval(approvals_path, csv_row)

    report_dir = out_root / APPROVALS_DIR / approval_id
    report_dir.mkdir(parents=True, exist_ok=True)
    final_report = build_final_report(out_root, approval, facts, disposition_result)
    write_text(report_dir / FINAL_REPORT_NAME, final_report)
    from .icm import generate_icm

    generate_icm(run_dir, out_root)
    return ApproveResult(True, None, approval, final_report)


def _append_approval(path: Path, row: dict[str, str]) -> None:
    existing = read_csv(path) if path.is_file() else []
    write_csv(path, list(APPROVAL_COLUMNS), existing + [row])
