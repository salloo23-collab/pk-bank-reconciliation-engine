# Architecture

## Layout
```
hmb_engine/      the engine (Python 3.12, standard library + pdfplumber, openpyxl)
tests/           pytest suite and synthetic data generators
demo/            one-command demo on synthetic data
00_reference/    public reference package (hashed by approvals)
docs/            this file and the policy summary
```

## Run folder
Each run writes `runs/<run_id>/` with one subfolder per stage (`01_intake` to `09_owner_review`), a `run_manifest.json` holding the SHA-256 of every file, and an `icm/` folder. The run id ends with a hash of the inputs, so the same inputs always give the same suffix.

## Gates
Stage 02 refuses to continue when the statement does not foot:
- X1 footing;
- X2 running balance on every row;
- X3 printed totals;
- X5 any line the profile cannot classify;
- X6 row counts;
- X7 an owner spot-check of sample rows against the PDF.

A failed gate stops the run with a reason. It never guesses.

## Independent recheck (stage 08)
Separate code re-reads the canonical files and recomputes matches, controls and totals (23 checks). If it disagrees with stages 05-07, the run cannot be approved.

## ICM layer
`icm/RUN_STATE.md` is the first file to open: the run's headline, the status of the four ICM stages and the single next action, with who takes it (OWNER or ENGINE). Each stage folder has:
- a `CONTEXT.md` (purpose, inputs with hashes, what ran, checks, outputs, open items, next action);
- a machine-readable `checks.json`.

Every figure is copied from a stage output, never recomputed. `python -m hmb_engine verify-icm --run <id> --out <root>` re-hashes the folder.

## Approval
`python -m hmb_engine approve` records an approval only when the run is ready, the approver matches the declared owner, and no valid approval exists yet. `verify` re-hashes everything the approval locked and reports `VALID` or `APPROVAL_INVALIDATED` with the first mismatch.

## Adding a bank
A bank profile (`hmb_engine/profiles.py`) declares the statement's column positions, date formats, row anchors, summary labels and footer text. A new profile needs a synthetic renderer of the same layout in `tests/` and must pass the extraction gates on a real statement before use.
