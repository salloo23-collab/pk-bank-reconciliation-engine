from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .intake import utc_now_iso
from .util import canonical_json_bytes, sha256_bytes, sha256_file

GENESIS_HASH = "0" * 64

STAGE_DEPENDENCIES: dict[str, list[str]] = {
    "01_intake": [],
    "02_extract": ["01_intake"],
    "03_convert": ["01_intake", "02_extract"],
    "04_validate": ["02_extract", "03_convert"],
    "05_match": ["03_convert", "04_validate"],
    "06_findings": ["05_match"],
    "07_reconcile": ["06_findings"],
    "08_independent_validation": ["07_reconcile"],
    "09_owner_review": ["08_independent_validation"],
}

ACCEPTED_PASS_STATUSES = {"PASS", "PASS_PENDING_X7"}


class GateRefused(Exception):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


class RunExistsError(Exception):
    pass


@dataclass
class GateDecision:
    allowed: bool
    code: str
    detail: str


def allocate_run_dir(out_root: Path, source_sha256: str, *, now: datetime | None = None) -> tuple[str, Path]:
    out_root.mkdir(parents=True, exist_ok=True)
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    for _ in range(86400):
        run_id = f"{stamp.strftime('%Y%m%dT%H%M%SZ')}-{source_sha256[:8]}"
        run_dir = out_root / run_id
        try:
            run_dir.mkdir(parents=False, exist_ok=False)
        except FileExistsError:
            stamp += timedelta(seconds=1)
            continue
        return run_id, run_dir
    raise RunExistsError("Could not allocate a unique run_id")


class RunLog:
    def __init__(self, run_dir: Path) -> None:
        self.path = run_dir / "run_log.jsonl"
        self.seq = 0
        self.prev_line_sha = GENESIS_HASH
        if self.path.exists():
            ok, reason, count, last_sha = verify_log_chain(self.path)
            if not ok:
                raise GateRefused("LOG_CHAIN_BROKEN", reason)
            self.seq = count
            self.prev_line_sha = last_sha

    def append(self, event: str, data: dict[str, Any]) -> dict[str, Any]:
        if self.path.exists():
            ok, reason, count, last_sha = verify_log_chain(self.path)
            if not ok:
                raise GateRefused("LOG_CHAIN_BROKEN", reason)
            self.seq = count
            self.prev_line_sha = last_sha
        entry: dict[str, Any] = {
            "seq": self.seq + 1,
            "timestamp_utc": utc_now_iso(),
            "event": event,
            "prev_hash": self.prev_line_sha,
            "data": data,
        }
        entry["entry_hash"] = sha256_bytes(self.prev_line_sha.encode("ascii") + b"\n" + canonical_json_bytes(entry))
        raw_line = canonical_json_bytes(entry) + b"\n"
        with self.path.open("ab") as handle:
            handle.write(raw_line)
            handle.flush()
        self.seq += 1
        self.prev_line_sha = sha256_bytes(raw_line)
        return entry


def verify_log_chain(path_or_run_dir: Path) -> tuple[bool, str, int, str]:
    path = path_or_run_dir / "run_log.jsonl" if path_or_run_dir.is_dir() else path_or_run_dir
    if not path.is_file():
        return False, "run_log.jsonl missing", 0, GENESIS_HASH
    raw = path.read_bytes()
    if not raw:
        return False, "run_log.jsonl empty", 0, GENESIS_HASH
    lines = raw.split(b"\n")
    if lines[-1] != b"":
        return False, "run_log.jsonl missing trailing newline", 0, GENESIS_HASH
    lines = lines[:-1]
    prev_line_sha = GENESIS_HASH
    for index, raw_line in enumerate(lines, start=1):
        try:
            entry = json.loads(raw_line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return False, f"invalid JSON at log line {index}", index - 1, prev_line_sha
        if entry.get("seq") != index:
            return False, f"sequence mismatch at log line {index}", index - 1, prev_line_sha
        if entry.get("prev_hash") != prev_line_sha:
            return False, f"prev_hash mismatch at log line {index}", index - 1, prev_line_sha
        recorded = entry.get("entry_hash")
        unsigned = {k: v for k, v in entry.items() if k != "entry_hash"}
        expected = sha256_bytes(prev_line_sha.encode("ascii") + b"\n" + canonical_json_bytes(unsigned))
        if recorded != expected:
            return False, f"entry_hash mismatch at log line {index}", index - 1, prev_line_sha
        prev_line_sha = sha256_bytes(raw_line + b"\n")
    return True, "OK", len(lines), prev_line_sha


def load_run_manifest(run_dir: Path) -> dict[str, Any]:
    return json.loads((run_dir / "run_manifest.json").read_text(encoding="utf-8"))


def save_run_manifest(run_dir: Path, manifest: dict[str, Any]) -> str:
    from .util import write_json

    return write_json(run_dir / "run_manifest.json", manifest)


def check_predecessor(run_dir: Path, target_stage: str, *, log_accept: bool = False) -> GateDecision:
    log = RunLog(run_dir)

    def refuse(code: str, detail: str) -> GateDecision:
        log.append("GATE_REFUSED", {"target_stage": target_stage, "code": code, "detail": detail})
        return GateDecision(False, code, detail)

    chain_ok, chain_reason, _, _ = verify_log_chain(run_dir)
    if not chain_ok:
        return refuse("LOG_CHAIN_BROKEN", chain_reason)

    manifest = load_run_manifest(run_dir)
    stages = manifest.get("stages", {})
    predecessors = STAGE_DEPENDENCIES.get(target_stage)
    if predecessors is None:
        return refuse("UNKNOWN_STAGE", target_stage)

    intake_manifest_path = run_dir / "01_intake" / "manifest.json"
    intake_record = stages.get("01_intake", {})
    if intake_record.get("status") == "PASS":
        recorded_manifest_sha = intake_record.get("manifest_sha256")
        if not intake_manifest_path.is_file() or sha256_file(intake_manifest_path) != recorded_manifest_sha:
            return refuse("OUTPUT_HASH_MISMATCH", "01_intake/manifest.json changed")
    intake_manifest = json.loads(intake_manifest_path.read_text(encoding="utf-8")) if intake_manifest_path.is_file() else {}

    for pred in predecessors:
        record = stages.get(pred)
        if not record:
            return refuse("PREDECESSOR_MISSING", pred)
        status = record.get("status")
        if status == "SKIPPED_NOT_APPLICABLE":
            if pred not in ("02_extract", "03_convert"):
                return refuse("SKIP_NOT_ALLOWED", f"{pred} cannot be skipped")
            skip_record = record.get("skip", {})
            recorded_hash = skip_record.get("manifest_sha256")
            actual_hash = sha256_file(intake_manifest_path) if intake_manifest_path.is_file() else None
            if not recorded_hash or recorded_hash != actual_hash or skip_record.get("manifest_sha256") != actual_hash:
                return refuse("SKIP_MANIFEST_MISMATCH", "skip record manifest hash does not match 01_intake/manifest.json")
            if pred == "02_extract":
                source_type = intake_manifest.get("source_type")
                if source_type not in ("CSV", "XLSX") or skip_record.get("source_type") != source_type:
                    return refuse("SKIP_REFUSED_FOR_SOURCE_TYPE", f"source_type={source_type}")
            elif pred == "03_convert":
                has_ledger = any(item.get("role") == "ledger_workbook" for item in intake_manifest.get("files", []))
                if has_ledger or skip_record.get("ledger_supplied") is not False:
                    return refuse("SKIP_REFUSED_FOR_LEDGER_SUPPLIED", "ledger workbook supplied at intake")
        elif status in ACCEPTED_PASS_STATUSES:
            if pred == "02_extract" and status == "PASS_PENDING_X7":
                gates = record.get("gates", {})

                def gate_status(value: Any) -> Any:
                    return value.get("status") if isinstance(value, dict) else value

                automated_ok = all(
                    gate_status(gates.get(g)) in ("PASS", "NOT_PRINTED")
                    for g in ("X1", "X2", "X3", "X4", "X5", "X6", "X8")
                )
                if not automated_ok or gate_status(gates.get("X7")) != "PENDING_OWNER":
                    return refuse("PREDECESSOR_NOT_PASS", f"{pred} has failing gates")
            for rel_path, expected_sha in record.get("outputs", {}).items():
                out_file = run_dir / rel_path
                if not out_file.is_file() or sha256_file(out_file) != expected_sha:
                    return refuse("OUTPUT_HASH_MISMATCH", f"{rel_path} changed")
        else:
            return refuse("PREDECESSOR_NOT_PASS", f"{pred} status={status}")

    if log_accept:
        log.append("GATE_ACCEPTED", {"target_stage": target_stage})
    return GateDecision(True, "OK", "predecessors verified")


def recheck_run(run_dir: Path) -> dict[str, Any]:
    reasons: list[str] = []
    chain_ok, chain_reason, _, _ = verify_log_chain(run_dir)
    if not chain_ok:
        reasons.append(f"LOG_CHAIN_BROKEN: {chain_reason}")
    if not (run_dir / "run_manifest.json").is_file():
        reasons.append("RUN_MANIFEST_MISSING")
        return {"status": "VOID", "reasons": reasons}

    manifest = load_run_manifest(run_dir)
    for stage_id, stage in manifest.get("stages", {}).items():
        for rel_path, expected_sha in stage.get("outputs", {}).items():
            out_file = run_dir / rel_path
            if not out_file.is_file() or sha256_file(out_file) != expected_sha:
                reasons.append(f"OUTPUT_CHANGED: {rel_path}")
        if stage.get("manifest_sha256"):
            rel_manifest = f"{stage_id}/manifest.json"
            m_path = run_dir / rel_manifest
            if not m_path.is_file() or sha256_file(m_path) != stage["manifest_sha256"]:
                reasons.append(f"OUTPUT_CHANGED: {rel_manifest}")

    intake_manifest_path = run_dir / "01_intake" / "manifest.json"
    if intake_manifest_path.is_file():
        intake_manifest = json.loads(intake_manifest_path.read_text(encoding="utf-8"))
        for item in intake_manifest.get("files", []):
            original = Path(item["original_path"])
            recorded = item["sha256"]
            if not original.is_file():
                reasons.append(f"INPUT_MISSING: {item['role']}")
            elif sha256_file(original) != recorded:
                if item["role"] == "control_sheet":
                    reasons.append("CONTROL_CHANGED_AFTER_RUN")
                else:
                    reasons.append(f"INPUT_CHANGED: {item['role']}")
            copy_file = run_dir / item["copy_path"]
            if not copy_file.is_file() or sha256_file(copy_file) != recorded:
                reasons.append(f"INPUT_COPY_CHANGED: {item['role']}")

    return {"status": "VOID" if reasons else "VALID", "reasons": reasons}
