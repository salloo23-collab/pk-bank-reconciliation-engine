# pk-bank-reconciliation-engine

A bank-to-ledger reconciliation engine for Pakistani bank statements, built so that **every match can be checked and every approval can be proven later**.

It reads a bank statement PDF and the general ledger workbook, matches them, explains every difference, rechecks its own work with an independent second pass, and records the owner's approval in a tamper-evident audit trail.

> **This repository contains synthetic data only.** The engine was built and verified on real statements from five Pakistani banks, but no real statement, ledger, account number or balance is in this repository or its history.

## Why it is built this way

| Principle | What the engine does |
|---|---|
| Python does the matching, not AI | Matching rules are fixed and deterministic. No language model reads or decides on financial data. |
| Equal amounts do not prove identity | Same amount and date is never enough on its own; uncertain pairs become *candidates* for the owner to accept or reject. |
| Zero tolerance | Every non-zero difference is shown, with signed and absolute totals. Nothing is hidden by a materiality threshold. |
| A balanced total is not a reconciliation | A run is only `RECONCILED_APPROVED` after every open item is resolved **and** the owner approves it. |
| Independent recheck | Stage 08 recomputes the result from the raw files with separate code (23 checks) and must agree. |
| Tamper-evident approval | An approval locks the SHA-256 of every input, output and engine file. Change any of them and the approval shows `APPROVAL_INVALIDATED`. |
| Readable by a person | Every run gets an `icm/` folder: four stages, each with a `CONTEXT.md` saying what was read, checked and written, and who acts next. |

## Bank layouts supported

| Profile | Statement layout |
|---|---|
| BP-1 | Habib Metropolitan Bank |
| BP-2 | Bank Alfalah |
| BP-3 | Askari Bank |
| BP-4 | Meezan Bank |
| BP-5 | Standard Chartered |

Each profile was verified against the bank's real statement layout; the tests use synthetic statements drawn to the same layouts.

## Quick start (Windows or Linux, Python 3.12)

```
pip install -r requirements.txt
python -m pytest -q
python demo/demo_run.py --engine . --out demo_runs
```

The demo generates synthetic statements and ledgers for four bank layouts, plants a few typical errors (a missing bank charge, a typo in an amount, an uncleared payment, a deposit in transit), runs the full engine, applies sample owner decisions and approves the result. Open `demo_runs/runs/<run_id>/icm/RUN_STATE.md` first.

## The pipeline

```
01 intake      hash every input, check the signed control sheet
02 extract     read the PDF by word position; footing, running-balance and printed-total gates
03 convert     ledger workbook -> canonical rows
04 validate    schema, dates, currency, completeness
05 match       automatic matches, candidates (C1-C6), duplicate groups (D1, D2)
06 findings    every unmatched or doubtful row, with history
07 reconcile   controls C1-C9, reconciliation statement
08 recheck     independent recomputation, 23 checks
09 review      owner decisions: accept, reject, classify
10 approve     status, approval record, verification
```

The same run is summarised as four ICM stages (ingest, match, investigate, report) in `icm/`.

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and [docs/POLICIES.md](docs/POLICIES.md).

## What it is not

- Not tax or accounting advice. Classifications are the owner's decisions; the engine only records them.
- Not an AI product. AI assistants were used as builders and reviewers during development, under written task files and test gates; none of them is in the runtime.

## Licence

Copyright (c) 2026 Salahuddin Saeed. All rights reserved. You may read and run this code to evaluate it. Any other use needs written permission. See [LICENSE](LICENSE).
