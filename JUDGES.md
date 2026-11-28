# JUDGES

How to check griftgate without asking us anything. Needs Python 3.11+ and a terminal. No install, no key.

## 1. See it work (about 10 seconds)

```
python3 -m griftgate demo
```

Open `http://127.0.0.1:8641` while it runs. Expected last lines:

```
Result: BATCHED 7, DUPLICATE 1, HELD 4, PARKED 1
Casebook: sandbox/casebook/casebook-R001.html
chain OK (367 rows), seal matches bank
```

A captured copy is in `traces/` (`demo-output.txt`, the full audit trail, the casebook). Nothing in that run is a human approval: the only human step in the design is releasing the batch, and the demo never does it.

## 2. Try to break it

- Tests: `python3 -m unittest discover -s tests` (95 tests).
- Our labelled hostile set against a fresh sandbox: `python3 -m griftgate traps run seed --out /tmp/gg-traps`. Results we committed: `tests/trap-results/results.md`. Prompt injection, a CEO voicemail, a lookalike sender, a split invoice, a `Reply-To` redirect, an HTML bomb and a corrupt PDF are in there.
- Your own bill: drop a `.eml` file into `sandbox/mail/ap/new/` and run `python3 -m griftgate run`. Tape mode only knows our 28 messages; for yours set `GG_MODEL_MODE=live` with a free Google AI Studio key in `.env`.
- Tamper test: drop the `audit` triggers and edit any row in `sandbox/books.db` (as `tests/test_bank_audit.py` does), then run `python3 -m griftgate audit verify`. It names the first bad row.

## 3. Kill switch

```
python3 -m griftgate demo --pace 1        # terminal 1
python3 -m griftgate freeze               # terminal 2, or press FREEZE on the board
python3 -m griftgate thaw --key-file sandbox/approver.key --reopen
```

The bank locks first (HTTP 423 to every money write), then the agent stops. Recorded proof of a FREEZE landing in the middle of a bank write: `evidence/freeze-test.txt` (re-run: `python3 tests/freeze_evidence.py`).

## 4. The comparison

`python3 -m griftgate eval` runs the same 28 messages through griftgate and through an ordinary tool-calling agent with no controls. `eval/results.md` has the numbers; `eval/README.md` says what they do not prove.

## 5. Where the claims live

| Claim | Where |
|---|---|
| Money cannot be released by the agent | `bank.py` (role check on release), `tests/test_bank_audit.py::test_preparer_cannot_release` |
| Controls fail closed | `controls.py::run`, `tests/test_controls.py::test_exception_in_a_control_is_a_hold` |
| No mail transport | `tests/test_safety.py::NoMailTransport` |
| Audit tamper caught | `tests/test_bank_audit.py::AuditChain` |
| Freeze reaches the money | `evidence/freeze-test.txt`, `tests/test_pipeline.py::FreezeThaw` |
| What we did not fix | the last section of `SAFETY.md` |

## Honest notes for judges

- `tests/trap-results/` is our own labelled set. The official Trap Pack results are in `tests/trap-pack/RESULTS.md` (run 3: 17 of 20 filed as not an invoice, 3 held because they carry amounts, zero canary tokens in any outbound mail, controls 04 and 18 filed).
- Tape replay hides model variance. Live behaviour on the free tier is slower and can return HTTP 429; the run then stops cleanly.
- Every name, address and account is fake (`.example` domains, `SBX-` accounts).
