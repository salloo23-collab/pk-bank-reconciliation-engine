# Reconciliation policies (public summary)

These are the rules the engine enforces. The original policy register also records who decided each rule and when; it refers to private files and is not published.

## Inputs and lineage
- Inputs are never silently discarded, overwritten, truncated or padded. The raw value is kept beside the parsed value.
- Every input file is hashed (SHA-256) at intake, and every output row points back to its source row.
- Currency is declared explicitly per bank account. There is no conversion and no default to PKR.
- A number inside a narration is never taken as the posted amount; amounts come only from the debit, credit or amount column, located by word position.

## Identity and matching
- Transaction IDs are compared exactly as printed: no trimming, case folding or removal of leading zeros.
- Equal amounts and dates do not prove identity. Every row and its multiplicity are kept; duplicates are flagged, never merged or deleted.
- **Automatic match** only when the rule's fields agree exactly and the pair is unique.
- **Candidates** (the owner decides):
  - C1 date gap: same reference, amount and direction, 1-3 days apart;
  - C4 blocked exact: would auto-match, but is not unique;
  - C5 reference differs: same amount and direction within 3 days, references differ;
  - plus the other candidate types listed in the pipeline.
  A row with more than one candidate is flagged ambiguous, and none is preselected.
- **Duplicates:** D1 same-day repeats; D2 the same structured reference, amount and direction on different dates.

## Differences and status
- Zero tolerance: every non-zero difference is disclosed with signed and absolute totals, counts and cumulative figures.
- A balanced total never produces a reconciled status on its own. All row findings stay visible.
- The headline never hides findings. Every run writes the full findings register, with history across runs.
- `RECONCILED_APPROVED` requires: all integrity, completeness, matching and currency controls resolved, every open item decided by the owner, and a recorded approval.

## Owner decisions and approval
- Decisions are recorded per item (accept, reject, classify) with evidence, journal and bank-correction references, the decider and the date.
- Classification categories: bank error, bank item not in ledger, deposit in transit, outstanding payment, ledger error.
- An approval locks the hashes of every input, output, decision file and engine file. Any later change shows `APPROVAL_INVALIDATED`. A run that already holds a valid approval cannot be approved again.

## Deliberately out of scope
Foreign-exchange conversion, automatic refund or reversal linking, inter-bank transfer pairing, and any tolerance or materiality threshold.
