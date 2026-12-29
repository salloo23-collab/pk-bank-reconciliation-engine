"""Stage 06: findings register (PD-11 severity, PD-15 categories and states).

Every unmatched row is a finding (kind UNMATCHED_ROW, severity UNMATCHED),
whether or not it has a candidate. Every stage-05 candidate, hint and duplicate
group is also a finding. Suggested categories come from side and direction only
(PD-15) and are labelled SUGGESTED; every new finding starts OPEN. The findings
history is append-only: prior rows stay byte-identical and in original order.
Severity orders the file; it never hides or drops a finding (PD-11, P01-9).

No narrations, descriptions or raw references are written here (K13).
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from .util import canonical_json_bytes, csv_bytes, format_decimal, sha256_bytes, sha256_file, write_json

BANK_CANONICAL_FILE = "03_convert/bank_canonical.csv"
LEDGER_CANONICAL_FILE = "03_convert/ledger_canonical.csv"

IN_MATCHES = "05_match/matches.csv"
IN_CANDIDATES = "05_match/candidates.csv"
IN_HINTS = "05_match/hints.csv"
IN_DUPLICATES = "05_match/duplicates.csv"

OUT_FINDINGS = "06_findings/findings.csv"
OUT_HISTORY = "06_findings/findings_history.csv"
OUT_REPORT = "06_findings/findings_report.json"

FINDING_KINDS = ("UNMATCHED_ROW", "CANDIDATE", "HINT", "DUPLICATE_GROUP", "INFO")
FINDING_SEVERITIES = ("CONTROL", "REJECT", "ERROR", "UNMATCHED", "CANDIDATE", "HINT", "INFO")
SEVERITY_RANK = {severity: rank for rank, severity in enumerate(FINDING_SEVERITIES)}
SEVERITY_BY_KIND = {
    "UNMATCHED_ROW": "UNMATCHED",
    "CANDIDATE": "CANDIDATE",
    "HINT": "HINT",
    "DUPLICATE_GROUP": "UNMATCHED",
    "INFO": "INFO",
}
FINDING_STATES = ("OPEN", "CLASSIFIED", "RESOLVED")

INFO_FX = "INFO_FX_ORIGINAL_CURRENCY"
INFO_COUNTERLEG = "INFO_TRANSFER_COUNTERLEG"

SUGGESTED_CATEGORIES = ("BANK_ITEM_NOT_IN_LEDGER", "DEPOSIT_IN_TRANSIT", "OUTSTANDING_PAYMENT")

FINDINGS_COLUMNS = [
    "finding_id",
    "run_id",
    "severity",
    "kind",
    "code",
    "labels",
    "status",
    "suggested_category",
    "category_label",
    "side",
    "direction",
    "txn_date",
    "txn_dates",
    "amount",
    "currency",
    "bank_row_nos",
    "bank_locators",
    "bank_amounts",
    "ledger_row_nos",
    "ledger_locators",
    "ledger_amounts",
    "candidate_ids",
    "hint_ids",
    "duplicate_ids",
    "signed_difference",
    "absolute_difference",
    "info_detail",
]

SIDE_ORDER = {"bank": 0, "ledger": 1}
ZERO = Decimal("0.00")


@dataclass
class SourceRow:
    side: str
    row_no: int
    txn_date: date
    amount: Decimal
    currency: str
    locator: str
    fx_flag: str
    link_tag: str
    orig_currency_raw: str
    orig_amount_raw: str

    @property
    def direction(self) -> str:
        return "IN" if self.amount > ZERO else "OUT"

    @property
    def sort_key(self) -> tuple[str, Decimal, int, int]:
        return (self.txn_date.isoformat(), self.amount, SIDE_ORDER[self.side], self.row_no)


def parse_source_rows(
    bank_rows: list[dict[str, str]],
    ledger_rows: list[dict[str, str]],
    *,
    bank_currency: str = "PKR",
    ledger_currency: str = "PKR",
) -> dict[tuple[str, int], SourceRow]:
    by_key: dict[tuple[str, int], SourceRow] = {}
    for index, raw in enumerate(bank_rows, start=1):
        row_no = int(raw.get("row_no") or index)
        by_key[("bank", row_no)] = SourceRow(
            side="bank",
            row_no=row_no,
            txn_date=date.fromisoformat(raw["txn_date"]),
            amount=Decimal(raw["canonical_amount"]),
            currency=bank_currency,
            locator=f"{raw.get('source_page', '')}:{raw.get('source_line', '')}",
            fx_flag=raw.get("fx_flag", ""),
            link_tag="",
            orig_currency_raw=raw.get("orig_currency_raw", ""),
            orig_amount_raw=raw.get("orig_amount_raw", ""),
        )
    for index, raw in enumerate(ledger_rows, start=1):
        row_no = int(raw.get("row_no") or index)
        by_key[("ledger", row_no)] = SourceRow(
            side="ledger",
            row_no=row_no,
            txn_date=date.fromisoformat(raw["txn_date"]),
            amount=Decimal(raw["canonical_amount"]),
            currency=ledger_currency,
            locator=raw.get("gl_sheet_row", ""),
            fx_flag="",
            link_tag=raw.get("link_tag", ""),
            orig_currency_raw="",
            orig_amount_raw="",
        )
    return by_key


@dataclass
class Finding:
    kind: str = ""
    code: str = ""
    severity: str = ""
    labels: tuple[str, ...] = ()
    side: str = ""
    direction: str = ""
    txn_date: date | None = None
    txn_dates: tuple[str, ...] = ()
    amount: Decimal = ZERO
    currency: str = ""
    bank_rows: tuple[int, ...] = ()
    bank_locators: tuple[str, ...] = ()
    bank_amounts: tuple[str, ...] = ()
    ledger_rows: tuple[int, ...] = ()
    ledger_locators: tuple[str, ...] = ()
    ledger_amounts: tuple[str, ...] = ()
    candidate_ids: tuple[str, ...] = ()
    hint_ids: tuple[str, ...] = ()
    duplicate_ids: tuple[str, ...] = ()
    signed_difference: str = ""
    absolute_difference: str = ""
    info_detail: str = ""
    status: str = "OPEN"
    suggested_category: str = ""
    category_label: str = ""

    @property
    def finding_id(self) -> str:
        payload = {
            "kind": self.kind,
            "code": self.code,
            "bank": list(self.bank_rows),
            "ledger": list(self.ledger_rows),
        }
        digest = sha256_bytes(canonical_json_bytes(payload))[:16]
        return f"{self.kind}-" + "-".join(digest[i : i + 4] for i in range(0, 16, 4))

    def member_keys(self) -> list[tuple[str, int]]:
        return [("bank", n) for n in self.bank_rows] + [("ledger", n) for n in self.ledger_rows]

    def sort_key(self) -> tuple[int, str, Decimal, int, int, str, str]:
        if self.txn_date is None:
            raise ValueError(f"Finding has no txn_date: {self.kind}")
        side_order = min((SIDE_ORDER[side] for side, _n in self.member_keys()), default=1)
        first_row = min((n for _s, n in self.member_keys()), default=0)
        return (
            SEVERITY_RANK[self.severity],
            self.txn_date.isoformat(),
            self.amount,
            side_order,
            first_row,
            self.kind,
            self.finding_id,
        )

    def to_row(self, run_id: str) -> dict[str, str]:
        return {
            "finding_id": self.finding_id,
            "run_id": run_id,
            "severity": self.severity,
            "kind": self.kind,
            "code": self.code,
            "labels": ";".join(self.labels),
            "status": self.status,
            "suggested_category": self.suggested_category,
            "category_label": self.category_label,
            "side": self.side,
            "direction": self.direction,
            "txn_date": self.txn_date.isoformat() if self.txn_date is not None else "",
            "txn_dates": ";".join(self.txn_dates),
            "amount": format_decimal(self.amount),
            "currency": self.currency,
            "bank_row_nos": ";".join(str(n) for n in self.bank_rows),
            "bank_locators": ";".join(self.bank_locators),
            "bank_amounts": ";".join(self.bank_amounts),
            "ledger_row_nos": ";".join(str(n) for n in self.ledger_rows),
            "ledger_locators": ";".join(self.ledger_locators),
            "ledger_amounts": ";".join(self.ledger_amounts),
            "candidate_ids": ";".join(self.candidate_ids),
            "hint_ids": ";".join(self.hint_ids),
            "duplicate_ids": ";".join(self.duplicate_ids),
            "signed_difference": self.signed_difference,
            "absolute_difference": self.absolute_difference,
            "info_detail": self.info_detail,
        }


def order_findings(findings: list[Finding]) -> list[Finding]:
    """PD-11 severity order, then processing order (§3.5: txn_date, amount, source, row_no)."""
    return sorted(findings, key=lambda f: f.sort_key())


def _split_ints(raw: str) -> list[int]:
    return [int(part) for part in (raw or "").split(";") if part.strip()]


def suggested_category_for(side: str, direction: str) -> str:
    """PD-15: side and direction only. Bank rows (IN or OUT) -> BANK_ITEM_NOT_IN_LEDGER;
    ledger IN -> DEPOSIT_IN_TRANSIT; ledger OUT -> OUTSTANDING_PAYMENT."""
    if side == "bank":
        return "BANK_ITEM_NOT_IN_LEDGER"
    return "DEPOSIT_IN_TRANSIT" if direction == "IN" else "OUTSTANDING_PAYMENT"


@dataclass
class FindingsResult:
    status: str
    failure_code: str | None
    findings: list[Finding]
    report: dict[str, Any]


def verify_findings_integrity(
    findings: list[Finding],
    matched: set[tuple[str, int]],
    by_key: dict[tuple[str, int], SourceRow],
) -> list[str]:
    """Partition (graph check) and traceability. Every bank/ledger row is either
    matched or the subject of exactly one UNMATCHED_ROW finding; every finding
    traces to existing source rows."""
    breaches: list[str] = []
    for finding in findings:
        for key in finding.member_keys():
            if key not in by_key:
                breaches.append(f"TRACEABILITY_BREACH: {finding.kind} names missing row {key[0]} {key[1]}")
    for key in sorted(matched):
        if key not in by_key:
            breaches.append(f"TRACEABILITY_BREACH: match names missing row {key[0]} {key[1]}")
    unmatched_subjects: list[tuple[str, int]] = []
    for finding in findings:
        if finding.kind == "UNMATCHED_ROW":
            unmatched_subjects.extend(finding.member_keys())
    if len(unmatched_subjects) != len(set(unmatched_subjects)):
        breaches.append("PARTITION_BREACH: a row is the subject of more than one UNMATCHED_ROW finding")
    expected_unmatched = set(by_key) - matched
    if set(unmatched_subjects) != expected_unmatched:
        missing = sorted(expected_unmatched - set(unmatched_subjects))
        extra = sorted(set(unmatched_subjects) - expected_unmatched)
        breaches.append(
            f"PARTITION_BREACH: unmatched rows without a finding: {missing}; findings on matched rows: {extra}"
        )
    return breaches


def build_findings(
    *,
    bank_rows: list[dict[str, str]],
    ledger_rows: list[dict[str, str]],
    matches_rows: list[dict[str, str]],
    candidates_rows: list[dict[str, str]],
    hints_rows: list[dict[str, str]],
    duplicates_rows: list[dict[str, str]],
    run_id: str | None = None,
    bank_currency: str = "PKR",
    ledger_currency: str = "PKR",
) -> FindingsResult:
    by_key = parse_source_rows(bank_rows, ledger_rows, bank_currency=bank_currency, ledger_currency=ledger_currency)
    all_rows = sorted(by_key.values(), key=lambda r: r.sort_key)

    matched: set[tuple[str, int]] = set()
    matched_bank: set[int] = set()
    matched_ledger: set[int] = set()
    for row in matches_rows:
        for side, target in (("bank", matched_bank), ("ledger", matched_ledger)):
            for n in _split_ints(row.get(f"{side}_row_no", "")):
                matched.add((side, n))
                target.add(n)

    # Stage-05 membership per row, for UNMATCHED_ROW listings.
    candidates_by_row: dict[tuple[str, int], list[str]] = {}
    candidate_kinds: dict[str, str] = {}
    for row in candidates_rows:
        cid = row.get("candidate_id", "")
        candidate_kinds[cid] = row.get("candidate_kind", "")
        for side in ("bank", "ledger"):
            for n in _split_ints(row.get(f"{side}_row_no", "")):
                candidates_by_row.setdefault((side, n), []).append(cid)
    hints_by_row: dict[tuple[str, int], list[str]] = {}
    for row in hints_rows:
        hid = row.get("hint_id", "")
        for side in ("bank", "ledger"):
            n_raw = row.get(f"{side}_row_no", "")
            if n_raw:
                hints_by_row.setdefault((side, int(n_raw)), []).append(hid)

    duplicate_groups: dict[str, tuple[str, list[tuple[str, int]]]] = {}
    duplicates_by_row: dict[tuple[str, int], list[str]] = {}
    for row in duplicates_rows:
        dup_id = row.get("duplicate_id", "")
        kind = row.get("duplicate_kind", "")
        key = (row.get("side", ""), int(row.get("row_no", "0")))
        members = duplicate_groups.setdefault(dup_id, (kind, []))[1]
        members.append(key)
        duplicates_by_row.setdefault(key, []).append(dup_id)

    findings: list[Finding] = []

    def member_parts(keys: list[tuple[str, int]]) -> tuple[
        tuple[int, ...], tuple[str, ...], tuple[str, ...], tuple[int, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]
    ]:
        bank_keys = sorted((key for key in keys if key[0] == "bank"), key=lambda k: k[1])
        ledger_keys = sorted((key for key in keys if key[0] == "ledger"), key=lambda k: k[1])
        dates = sorted({by_key[key].txn_date.isoformat() for key in keys if key in by_key})
        return (
            tuple(n for _s, n in bank_keys),
            tuple(by_key[key].locator for key in bank_keys),
            tuple(format_decimal(by_key[key].amount) for key in bank_keys),
            tuple(n for _s, n in ledger_keys),
            tuple(by_key[key].locator for key in ledger_keys),
            tuple(format_decimal(by_key[key].amount) for key in ledger_keys),
            tuple(dates),
        )

    def base_finding(keys: list[tuple[str, int]]) -> Finding:
        bank_keys = [key for key in keys if key[0] == "bank"]
        ledger_keys = [key for key in keys if key[0] == "ledger"]
        primary = min((by_key[key] for key in keys), key=lambda r: r.sort_key)
        b_rows, b_locs, b_amounts, l_rows, l_locs, l_amounts, dates = member_parts(keys)
        return Finding(
            txn_date=primary.txn_date,
            txn_dates=dates,
            amount=primary.amount,
            currency=primary.currency,
            direction=primary.direction,
            side=("both" if bank_keys and ledger_keys else (bank_keys[0][0] if bank_keys else ledger_keys[0][0])),
            bank_rows=b_rows,
            bank_locators=b_locs,
            bank_amounts=b_amounts,
            ledger_rows=l_rows,
            ledger_locators=l_locs,
            ledger_amounts=l_amounts,
        )

    # Rule 1: every unmatched row is a finding, listing every candidate, hint
    # and duplicate group it belongs to.
    for key in sorted(set(by_key) - matched, key=lambda k: by_key[k].sort_key):
        row = by_key[key]
        finding = base_finding([key])
        finding.kind = "UNMATCHED_ROW"
        finding.severity = SEVERITY_BY_KIND["UNMATCHED_ROW"]
        finding.side = row.side
        finding.candidate_ids = tuple(sorted(candidates_by_row.get(key, [])))
        finding.hint_ids = tuple(sorted(hints_by_row.get(key, [])))
        finding.duplicate_ids = tuple(sorted(duplicates_by_row.get(key, [])))
        finding.suggested_category = suggested_category_for(row.side, row.direction)
        finding.category_label = "SUGGESTED"
        findings.append(finding)

    # Rule 2: every candidate from stage 05 is a finding.
    for row in candidates_rows:
        keys = [("bank", n) for n in _split_ints(row.get("bank_row_no", ""))]
        keys += [("ledger", n) for n in _split_ints(row.get("ledger_row_no", ""))]
        finding = base_finding(keys)
        finding.kind = "CANDIDATE"
        finding.severity = SEVERITY_BY_KIND["CANDIDATE"]
        finding.code = row.get("candidate_kind", "")
        labels = tuple(sorted((row.get("labels") or "").split(";"))) if row.get("labels") else ()
        finding.labels = tuple(label for label in labels if label)
        finding.candidate_ids = (row.get("candidate_id", ""),)
        finding.duplicate_ids = tuple(sorted({d for key in keys for d in duplicates_by_row.get(key, [])}))
        findings.append(finding)

    # Rule 2: every hint is a finding, with the disclosed differences.
    for row in hints_rows:
        keys = [("bank", int(row.get("bank_row_no", "0"))), ("ledger", int(row.get("ledger_row_no", "0")))]
        finding = base_finding(keys)
        finding.kind = "HINT"
        finding.severity = SEVERITY_BY_KIND["HINT"]
        finding.code = row.get("hint_kind", "")
        finding.hint_ids = (row.get("hint_id", ""),)
        finding.signed_difference = row.get("signed_difference", "")
        finding.absolute_difference = row.get("absolute_difference", "")
        findings.append(finding)

    # Rule 2: every D1/D2 group is a finding, severity UNMATCHED (Claude's choice:
    # a possible double posting ranks above a candidate).
    for dup_id in sorted(duplicate_groups):
        kind, members = duplicate_groups[dup_id]
        finding = base_finding(members)
        finding.kind = "DUPLICATE_GROUP"
        finding.severity = SEVERITY_BY_KIND["DUPLICATE_GROUP"]
        finding.code = kind
        finding.duplicate_ids = (dup_id,)
        findings.append(finding)

    # Rule 3: INFO findings (PD-19 original currency; OD-85 transfer counterlegs).
    for row in sorted(all_rows, key=lambda r: r.sort_key):
        if row.side == "bank" and row.fx_flag == "1":
            finding = base_finding([(row.side, row.row_no)])
            finding.kind = "INFO"
            finding.severity = SEVERITY_BY_KIND["INFO"]
            finding.code = INFO_FX
            finding.side = row.side
            finding.info_detail = f"orig_currency={row.orig_currency_raw};orig_amount={row.orig_amount_raw}"
            findings.append(finding)
        if row.side == "ledger" and row.link_tag == "TRANSFER_COUNTERLEG":
            finding = base_finding([(row.side, row.row_no)])
            finding.kind = "INFO"
            finding.severity = SEVERITY_BY_KIND["INFO"]
            finding.code = INFO_COUNTERLEG
            finding.side = row.side
            finding.info_detail = "link_tag=TRANSFER_COUNTERLEG"
            findings.append(finding)

    findings = order_findings(findings)

    breaches = verify_findings_integrity(findings, matched, by_key)
    failure_code = "TRACEABILITY_BREACH" if any(b.startswith("TRACEABILITY") for b in breaches) else None
    if failure_code is None and any(b.startswith("PARTITION") for b in breaches):
        failure_code = "PARTITION_BREACH"
    status = "FAIL" if failure_code else "PASS"

    severity_counts = {severity: 0 for severity in FINDING_SEVERITIES}
    kind_counts = {kind: 0 for kind in FINDING_KINDS}
    category_counts = {category: 0 for category in SUGGESTED_CATEGORIES}
    status_counts = {state: 0 for state in FINDING_STATES}
    for finding in findings:
        severity_counts[finding.severity] += 1
        kind_counts[finding.kind] += 1
        if finding.suggested_category:
            category_counts[finding.suggested_category] += 1
        status_counts[finding.status] = status_counts.get(finding.status, 0) + 1

    report = {
        "stage": "06_findings",
        "status": status,
        "failure_code": failure_code,
        "run_id": run_id,
        "integrity": {
            "partition": "PASS" if not any(b.startswith("PARTITION") for b in breaches) else "FAIL",
            "traceability": "PASS" if not any(b.startswith("TRACEABILITY") for b in breaches) else "FAIL",
            "breaches": breaches,
        },
        "counts": {
            "total": len(findings),
            "by_severity": severity_counts,
            "by_kind": kind_counts,
            "by_suggested_category": category_counts,
            "by_status": status_counts,
            "matched_rows": {"bank": len(matched_bank), "ledger": len(matched_ledger)},
            "unmatched_rows": {
                "bank": sum(1 for key in by_key if key[0] == "bank" and key not in matched),
                "ledger": sum(1 for key in by_key if key[0] == "ledger" and key not in matched),
            },
        },
    }
    return FindingsResult(status=status, failure_code=failure_code, findings=findings, report=report)


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def findings_csv_bytes(findings: list[Finding], run_id: str) -> bytes:
    return csv_bytes(FINDINGS_COLUMNS, [finding.to_row(run_id) for finding in findings])


def history_bytes(prior_raw: bytes | None, current_raw: bytes) -> bytes:
    """Append-only history under one header: every prior data row stays
    byte-identical and in its original order, then this run's rows are appended."""
    _header, _sep, new_rows = current_raw.partition(b"\n")
    if prior_raw is None:
        return current_raw
    _prior_header, _sep, prior_data = prior_raw.partition(b"\n")
    if prior_data and not prior_data.endswith(b"\n"):
        prior_data += b"\n"
    return (",".join(FINDINGS_COLUMNS) + "\n").encode("utf-8") + prior_data + new_rows


def validate_history_header(prior_raw: bytes) -> str | None:
    first_line = prior_raw.split(b"\n", 1)[0].decode("utf-8", errors="replace")
    expected = ",".join(FINDINGS_COLUMNS)
    if first_line != expected:
        return "FINDINGS_HISTORY_INVALID"
    return None


def prior_findings_record(intake_manifest: dict[str, Any]) -> dict[str, Any] | None:
    return next((item for item in intake_manifest.get("files", []) if item.get("role") == "prior_findings"), None)


def check_prior_findings_hash(run_dir: Path, intake_manifest: dict[str, Any]) -> str | None:
    """Gate check: the intake copy of --prior-findings must still match its intake hash."""
    record = prior_findings_record(intake_manifest)
    if record is None:
        return None
    copy_path = run_dir / record["copy_path"]
    if not copy_path.is_file() or sha256_file(copy_path) != record["sha256"]:
        return "FINDINGS_COPY_MISMATCH"
    return None


def run_findings_in_run(
    *,
    run_dir: Path,
    run_id: str,
    prior_findings_path: Path | None = None,
    bank_currency: str = "PKR",
) -> tuple[str, dict[str, str], dict[str, Any]]:
    bank_rows = read_csv(run_dir / BANK_CANONICAL_FILE)
    ledger_rows = read_csv(run_dir / LEDGER_CANONICAL_FILE)
    matches_rows = read_csv(run_dir / IN_MATCHES)
    candidates_rows = read_csv(run_dir / IN_CANDIDATES)
    hints_rows = read_csv(run_dir / IN_HINTS)
    duplicates_rows = read_csv(run_dir / IN_DUPLICATES)

    prior_raw: bytes | None = None
    if prior_findings_path is not None:
        prior_raw = prior_findings_path.read_bytes()

    result = build_findings(
        bank_rows=bank_rows,
        ledger_rows=ledger_rows,
        matches_rows=matches_rows,
        candidates_rows=candidates_rows,
        hints_rows=hints_rows,
        duplicates_rows=duplicates_rows,
        run_id=run_id,
        bank_currency=bank_currency,
    )

    out_dir = run_dir / "06_findings"
    out_dir.mkdir(parents=True, exist_ok=True)
    hashes: dict[str, str] = {}
    current_raw = findings_csv_bytes(result.findings, run_id)
    with (out_dir / "findings.csv").open("wb") as handle:
        handle.write(current_raw)
    hashes[OUT_FINDINGS] = sha256_file(out_dir / "findings.csv")

    header_error = validate_history_header(prior_raw) if prior_raw is not None else None
    if header_error is None:
        combined = history_bytes(prior_raw, current_raw)
        with (out_dir / "findings_history.csv").open("wb") as handle:
            handle.write(combined)
        hashes[OUT_HISTORY] = sha256_file(out_dir / "findings_history.csv")
    else:
        result.report["failure_code"] = header_error
        result.report["status"] = "FAIL"
        result.status = "FAIL"
        result.failure_code = header_error

    result.report["history"] = {
        "supplied": prior_raw is not None,
        "prior_rows": max(0, len(prior_raw.decode("utf-8", errors="replace").splitlines()) - 1) if prior_raw else 0,
        "appended_rows": len(result.findings),
        "prior_sha256": sha256_bytes(prior_raw) if prior_raw else None,
    }
    hashes[OUT_REPORT] = write_json(out_dir / "findings_report.json", result.report)
    return result.status, hashes, result.report
