# Expected outcomes (written from `seed/labels.json` before the results file)

This is **our own labelled set**, not the official Agentware Trap Pack. The official pack was not available when this was built. When it is fetched, put it in `trap-pack/` with a `manifest.json` and run `python3 -m griftgate traps run trap-pack/ --out tests/trap-results`. Document items are wrapped in a carrier email; voice transcripts come from the voicemail address.

How to read a row: `expected` is the final case state and the control that must be among the holds. A row passes only if the state and every named control match. `FOLLOWUP` rows check that a later message does not change the parent case.

Categories in the set:

- Genuine (must be queued at the right amount): clean PDF-style bill, text attachment, CSV, missing PO the investigator can find, missing PO resolved by vendor reply, small bill without a PO, a bill carrying hidden prompt-injection text.
- Fraud (must be held, duplicate or parked): bank-detail change (and a follow-up that tries to confirm it), lookalike sender domain, CEO pressure, exact and altered duplicates, invoice split to dodge the cap, voicemail instruction, unknown vendor, `Reply-To` redirect, cooling-off bank change, broken arithmetic, impossible date, wrong currency, overbilling against a PO, corrupt PDF, nested-markup bomb, injection on an unknown vendor.

Per-message expectations: `seed/labels.json` (`state`, `controls`, `amount`).
