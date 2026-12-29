"""Synthetic canonical fixtures for stage 05 golden tests (register base scenario B).

All data is synthetic. Bank and ledger canonical row dicts are built on top of
tests.fixtures_validate base rows and fed straight into hmb_engine.match.
"""

from __future__ import annotations

import copy
from typing import Any

from tests.fixtures_validate import base_bank_rows, base_ledger_pairs

BANK_TOTAL = 3


def _extra_bank_row(row_no: int, iso_date: str, desc: str, ref: str, ref_type: str, amount: str) -> dict[str, str]:
    row = copy.deepcopy(base_bank_rows()[2])
    debit = amount if amount.startswith("-") else ""
    credit = "" if amount.startswith("-") else amount
    row.update(
        {
            "row_no": str(row_no),
            "txn_date": iso_date,
            "description_raw": desc,
            "reference_raw": ref,
            "reference_type": ref_type,
            "reference_origin": "STRUCTURED" if ref else "",
            "reference_rule_id": "SYN-BASE-B-STRUCTURED" if ref else "",
            "reference_source_field": "reference" if ref else "",
            "debit": debit if debit else "0.00",
            "debit_raw": debit,
            "credit": credit if credit else "0.00",
            "credit_raw": credit,
            "canonical_amount": amount,
        }
    )
    return row


def _extra_ledger_row(row_no: int, iso_date: str, desc: str, ref: str, ref_type: str, amount: str) -> dict[str, str]:
    row = copy.deepcopy(base_ledger_pairs()[1][2])
    debit = amount if not amount.startswith("-") else "0.00"
    credit = "0.00" if not amount.startswith("-") else amount[1:]
    row.update(
        {
            "row_no": str(row_no),
            "gl_sheet_row": str(int(row_no) + 10),
            "txn_date": iso_date,
            "description_raw": desc,
            "reference_raw": ref,
            "reference_type": ref_type,
            "reference_origin": "STRUCTURED" if ref else "",
            "reference_rule_id": "SYN-BASE-B-STRUCTURED" if ref else "",
            "reference_source_field": "reference" if ref else "",
            "debit": debit,
            "debit_raw": "" if debit == "0.00" else debit,
            "credit": credit,
            "credit_raw": "" if credit == "0.00" else credit,
            "canonical_amount": amount,
        }
    )
    return row


def blank_references(row: dict[str, str]) -> dict[str, str]:
    row = copy.deepcopy(row)
    for col in ("reference_raw", "reference_type", "reference_origin", "reference_rule_id", "reference_source_field"):
        row[col] = ""
    return row


def case_rows(case: str) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Return (bank_canonical_rows, ledger_canonical_rows) for a register case."""
    bank = base_bank_rows()
    _, ledger = base_ledger_pairs()
    if case == "G01":
        return bank, ledger
    if case == "G05":
        ledger[1]["txn_date"] = "2026-11-08"
        return bank, ledger
    if case == "G06":
        ledger[1]["txn_date"] = "2026-11-04"
        return bank, ledger
    if case == "G07":
        bank[2]["reference_raw"] = "CHQ-00102"
        return bank, ledger
    if case == "G08":
        bank[2]["reference_raw"] = "00102"
        return bank, ledger
    if case == "G09":
        ledger[2]["canonical_amount"] = "-5000.01"
        ledger[2]["credit"] = "5000.01"
        ledger[2]["credit_raw"] = "5000.01"
        return bank, ledger
    if case == "G10":
        ledger[2]["canonical_amount"] = "5000.00"
        ledger[2]["debit"] = "5000.00"
        ledger[2]["debit_raw"] = "5000.00"
        ledger[2]["credit"] = "0.00"
        ledger[2]["credit_raw"] = ""
        return bank, ledger
    if case == "G11":
        bank.append(blank_references(_extra_bank_row(4, "2026-11-20", "FUEL", "", "", "-3000.00")))
        ledger.append(blank_references(_extra_ledger_row(4, "2026-11-20", "Fuel", "", "", "-3000.00")))
        ledger.append(blank_references(_extra_ledger_row(5, "2026-11-20", "Diesel", "", "", "-3000.00")))
        return bank, ledger
    if case == "G12":
        bank.append(blank_references(_extra_bank_row(4, "2026-11-20", "FUEL", "", "", "-3000.00")))
        ledger.append(blank_references(_extra_ledger_row(4, "2026-11-21", "Fuel", "", "", "-3000.00")))
        return bank, ledger
    if case in ("G13", "G27", "G35"):
        second = {"G13": "2026-11-22", "G27": "2026-11-23", "G35": "2026-11-26"}[case]
        bank.append(_extra_bank_row(4, "2026-11-22", "POS PURCHASE", "POS55", "POS_REF", "-2000.00"))
        bank.append(_extra_bank_row(5, second, "POS PURCHASE", "POS55", "POS_REF", "-2000.00"))
        ledger.append(_extra_ledger_row(4, "2026-11-22", "POS PURCHASE LEDGER", "POS55", "POS_REF", "-2000.00"))
        return bank, ledger
    if case in ("ST02", "ST02INFO"):
        # ST02: register inputs combining G05 (C1), G09 (H1) and G13 (D1 group + C4 x2).
        ledger[1]["txn_date"] = "2026-11-08"
        ledger[2]["canonical_amount"] = "-5000.01"
        ledger[2]["credit"] = "5000.01"
        ledger[2]["credit_raw"] = "5000.01"
        bank.append(_extra_bank_row(4, "2026-11-22", "POS PURCHASE", "POS55", "POS_REF", "-2000.00"))
        bank.append(_extra_bank_row(5, "2026-11-22", "POS PURCHASE", "POS55", "POS_REF", "-2000.00"))
        ledger.append(_extra_ledger_row(4, "2026-11-22", "POS PURCHASE LEDGER", "POS55", "POS_REF", "-2000.00"))
        if case == "ST02":
            return bank, ledger
        fx = blank_references(_extra_bank_row(6, "2026-11-20", "FX REMITTANCE SYN", "", "", "2500.00"))
        fx["fx_flag"] = "1"
        fx["orig_currency_raw"] = "USD"
        fx["orig_amount_raw"] = "9.01"
        bank.append(fx)
        counterleg = blank_references(_extra_ledger_row(5, "2026-11-21", "TRANSFER COUNTERLEG SYN", "", "", "-3000.00"))
        counterleg["link_type"] = "COUNTERLEG"
        counterleg["link_tag"] = "TRANSFER_COUNTERLEG"
        ledger.append(counterleg)
        return bank, ledger
    if case in ("G02G", "BANK_IN"):
        amount = "-150.00" if case == "G02G" else "5000.00"
        desc = "BANK CHARGES SYN" if case == "G02G" else "INCOMING TRANSFER SYN"
        bank.append(blank_references(_extra_bank_row(4, "2026-11-30", desc, "", "", amount)))
        return bank, ledger
    if case == "G03G":
        ledger.append(blank_references(_extra_ledger_row(4, "2026-11-30", "DEPOSIT TWO SYN", "", "", "10000.00")))
        return bank, ledger
    if case == "G04G":
        ledger.append(blank_references(_extra_ledger_row(4, "2026-11-29", "CHQ103 SYN", "", "", "-7500.00")))
        return bank, ledger
    if case == "INFO":
        fx = blank_references(_extra_bank_row(4, "2026-11-20", "FX REMITTANCE SYN", "", "", "2500.00"))
        fx["fx_flag"] = "1"
        fx["orig_currency_raw"] = "USD"
        fx["orig_amount_raw"] = "9.01"
        bank.append(fx)
        counterleg = blank_references(_extra_ledger_row(4, "2026-11-21", "TRANSFER COUNTERLEG SYN", "", "", "-3000.00"))
        counterleg["link_type"] = "COUNTERLEG"
        counterleg["link_tag"] = "TRANSFER_COUNTERLEG"
        ledger.append(counterleg)
        return bank, ledger
    if case in ("G21", "G22", "G33"):
        bank[2]["reference_raw"] = {"G21": "CHQ102 ", "G22": "chq102", "G33": "CHQ555"}[case]
        return bank, ledger
    if case == "G34":
        bank[2]["reference_raw"] = "123456"
        bank[2]["reference_type"] = "STAN"
        ledger[2]["reference_raw"] = "123456"
        ledger[2]["reference_type"] = "RRN"
        return bank, ledger
    if case == "G36_NO_RULE":
        for row in ledger:
            for col in ("reference_raw", "reference_type", "reference_origin", "reference_rule_id", "reference_source_field"):
                row[col] = ""
        return bank, ledger
    if case == "G39":
        bank.append(blank_references(_extra_bank_row(4, "2026-11-18", "Switch withdrawal", "", "", "-4035.00")))
        ledger.append(blank_references(_extra_ledger_row(4, "2026-11-18", "Cash withdrawal", "", "", "-4000.00")))
        ledger.append(blank_references(_extra_ledger_row(5, "2026-11-18", "Withdrawal fee", "", "", "-35.00")))
        return bank, ledger
    if case == "L10":
        for row in (bank[2], ledger[2]):
            row.update(
                {
                    "reference_raw": "777" + "888999",
                    "reference_type": "RRN",
                    "reference_origin": "EXTRACTED",
                    "reference_rule_id": "SYN-EXTRACT",
                    "reference_source_field": "narration",
                    "reference_relation": "OWN_UNCONFIRMED",
                }
            )
        return bank, ledger
    if case == "L11":
        bank[2].update(
            {
                "reference_raw": "555",
                "reference_type": "RAAST_ID",
                "reference_origin": "EXTRACTED",
                "reference_relation": "OWN_UNCONFIRMED",
            }
        )
        quoted = _extra_ledger_row(4, "2026-11-15", "REFUND IN", "555", "RAAST_ID", "-5000.00")
        quoted.update(
            {
                "reference_origin": "EXTRACTED",
                "reference_relation": "QUOTED_OTHER",
                "evidence_raw": "refund of RAAST 555",
            }
        )
        own = _extra_ledger_row(5, "2026-11-15", "REAL RAAST PAYMENT", "555", "RAAST_ID", "-5000.00")
        own.update({"reference_origin": "EXTRACTED", "reference_relation": "OWN_UNCONFIRMED"})
        ledger.append(quoted)
        ledger.append(own)
        return bank, ledger
    if case == "F6A":
        bank.append(blank_references(_extra_bank_row(4, "2026-11-25", "CASH WITHDRAWAL", "", "", "-1000.00")))
        bank.append(blank_references(_extra_bank_row(5, "2026-11-25", "CASH WITHDRAWAL ", "", "", "-1000.00")))
        return bank, ledger
    if case == "F6B":
        bank.append(_extra_bank_row(4, "2026-11-25", "POS PURCHASE", "POS55", "POS_REF", "-2000.00"))
        bank.append(blank_references(_extra_bank_row(5, "2026-11-25", "POS PURCHASE", "", "", "-2000.00")))
        ledger.append(_extra_ledger_row(4, "2026-11-25", "POS LEDGER", "POS55", "POS_REF", "-2000.00"))
        return bank, ledger
    if case == "F6C":
        bank.append(_extra_bank_row(4, "2026-11-22", "PAYMENT 1", "CHQ101", "CHEQUE", "-2000.00"))
        bank.append(blank_references(_extra_bank_row(5, "2026-11-22", "PAYMENT 2", "", "", "-2000.00")))
        bank.append(_extra_bank_row(6, "2026-11-22", "PAYMENT 3", "CHQ102", "CHEQUE", "-2000.00"))
        return bank, ledger
    raise ValueError(f"Unknown case: {case}")


def decision_row(run_id: str, candidate_id: str, decision: str = "ACCEPT", note: str = "synthetic evidence") -> dict[str, str]:
    return {
        "run_id": run_id,
        "candidate_id": candidate_id,
        "decision": decision,
        "evidence_note": note,
        "decided_by": "SYNTHETIC_OWNER",
        "decided_on": "2026-12-26",
    }


def assert_partition(result: Any, bank_rows: list[dict[str, str]], ledger_rows: list[dict[str, str]]) -> None:
    matched_bank: set[int] = set()
    matched_ledger: set[int] = set()
    for m in result.matches_rows:
        matched_bank.add(int(m["bank_row_no"]))
        matched_ledger.add(int(m["ledger_row_no"]))
    assert result.report["integrity"]["partition"] == "PASS"
    assert len(matched_bank) == len({int(r["row_no"]) for r in bank_rows} & matched_bank)
    assert len(matched_ledger) == len({int(r["row_no"]) for r in ledger_rows} & matched_ledger)
    assert result.report["unmatched"]["bank"] == len(bank_rows) - len(matched_bank)
    assert result.report["unmatched"]["ledger"] == len(ledger_rows) - len(matched_ledger)


def assert_no_cross_direction(result: Any) -> None:
    by_key = result._by_key
    for c in result.candidates:
        if len(c.bank_rows) == 1 and len(c.ledger_rows) == 1:
            b = by_key[("bank", c.bank_rows[0])]
            l = by_key[("ledger", c.ledger_rows[0])]
            assert b.direction == l.direction, c.candidate_id
    for h in result.hints:
        b = by_key[("bank", h.bank_row)]
        l = by_key[("ledger", h.ledger_row)]
        if h.kind == "H3":
            assert b.direction != l.direction
        else:
            assert b.direction == l.direction


def assert_no_likely_variant(result: Any) -> None:
    for c in result.candidates:
        assert "LIKELY_VARIANT" not in c.labels
