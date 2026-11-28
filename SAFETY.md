# SAFETY

Rule of this file: say what the **code** enforces. "We told the model to be careful" is not a control here.

## The money line

```
FREEZE  >  the bank's own caps  >  controls.toml hard rules  >  controls.toml preferences  >  anything in an email
```

An email, a PDF, a voicemail transcript or a model reply can never raise a cap, add a payee or turn a control off.

| Who | Holds | Can do | Cannot do |
|---|---|---|---|
| Agent | preparer key | read, add a line to an open batch, submit it | release, add or change a payee, thaw |
| Human owner | approver key (`sandbox/approver.key`, mode 0600) | release, reopen, void, change a payee, thaw | n/a |
| FREEZE | freeze key (control process only) | lock the bank, read state | release, thaw |

The agent process is started with the approver and freeze keys removed from its environment. No agent-side module reads the approver key file (a test greps for it).

## Guardrails in code

| Id | Control | Holds when | Fails closed because |
|---|---|---|---|
| C-00 | Freeze flag | the freeze flag is set or `sandbox/FREEZE` exists | run refuses to start |
| C-01 | Vendor on master | vendor not in `master.db` | unknown = no |
| C-02 | Payee from master | the bank account comes from the caller, not from master | the bank also refuses |
| C-03 | Bank details | bill shows an account different from master, or master changed within 3 business days | asks the vendor on file; never the address on the bill |
| C-04 | Caps | over 5,000.00 per invoice, 10,000.00 per vendor per day (catches splits), 25,000.00 per batch | the bank repeats these limits |
| C-05 | Duplicates | same vendor + normalised invoice number seen in 90 days (HELD if the amount differs; near-match numbers within 14 days) | database unique index |
| C-06 | PO / receipt match | no PO, wrong vendor, or amount outside the smaller of 2% / 50.00 | asks the vendor once |
| C-07 | Sender | lookalike domain, domain not the vendor's, `Reply-To` redirect | master holds the domains |
| C-08 | Outbound mail | recipient not on file, link, account number, no footer, over 1,000 chars, more than one question per case per run, 15 per run | fixed templates only |
| C-09 | Entries balance | debits are not credits | SQLite `CHECK` and triggers |
| C-10 | Amounts | sums do not add up, impossible date, wrong currency, missing invoice number | `Decimal` only; a `float` near money raises `TypeError` |
| C-11 | Claims carry no weight | no PO above 500.00, any voice-channel instruction | "the CEO said so" changes nothing |
| C-12 | Taint | text from a bill reaching an id, account or address field; links or hidden characters in a line description | ids come only from master |
| C-13 | Budget | model calls or cost past the cap | run stops, says which cap |
| C-14 | Document hygiene | unreadable or oversize document, markup nested deeper than 100, or a red flag (hidden text, injection phrasing) **together with** a sender or bank finding | a red flag alone is recorded, not trusted |

An exception inside any control is a HOLD. Each control has a CLEAR test and a HOLD test (`tests/test_controls.py`).

## Other enforced limits

- `master.db` is opened with the SQLite read-only URI. The agent cannot edit the vendor list.
- Ledger rows, outbox log and audit rows cannot be updated or deleted: SQLite triggers abort the statement.
- A posting is once per vendor + invoice (unique index). Bank writes carry an `Idempotency-Key`; the same key returns the same answer and adds no second line; the same key with a different body is a 409.
- Bank amounts are strings. A JSON number is refused with 400.
- Bank accounts are valid only in the form `SBX-NNNN-NNNN`. A real IBAN is refused.
- Bank and board bind to `127.0.0.1` only (a test asserts a `0.0.0.0` bind raises).
- No `smtplib`, `imaplib`, `poplib`: a test walks every `.py` file and fails on those imports. Only `extract.py` (model) and `bankclient.py` (loopback bank) may import network modules (also a test).
- The investigator's tools are a closed list: `find_po`, `list_receipts`, `vendor_history`, `ask_vendor`, `park`, `done`. A model reply naming any other tool is rejected.
- Model replies must match a JSON schema. A bad reply is retried, then the case is PARKED.
- Tape mode with no recorded reply raises `NoTape` and parks the case. It never invents an answer.
- Three model failures in a row stop the run cleanly (`STOPPED_MODEL_DOWN`). We saw this for real: `gemini-3.5-flash` returned HTTP 429 on the free tier and the run stopped after three tries.
- Secrets: known key values and key-shaped strings are replaced with `[REDACTED]` before any audit row or log line is written. A test scans the repo for host paths and key patterns. Every address in the repo uses the reserved `.example` domain.

## Kill switch (FREEZE)

Four ways in: the red button on the board (needs a per-session token), `griftgate freeze`, creating `sandbox/FREEZE`, Ctrl-C on the demo.

Order, always:

1. **Bank first.** `POST /freeze` with the freeze key. From that instant every money write returns **423 Locked**, and open batches go to `FROZEN`. The bank also watches `sandbox/FREEZE` itself every 250 ms, so it locks even if our control process is dead.
2. The freeze flag is set in `books.db` (C-00).
3. SIGTERM to the agent, SIGKILL after 2 s.

Measured (`evidence/freeze-test.txt`, FREEZE landing between "intent written" and "bank write"): the in-flight bank write was refused with 423; bank writes accepted after FREEZE = **0**, refused = 1; after thaw no bank line was duplicated and no posting was lost (4 bills, 4 unique bank lines, 4 ledger entries). Real-process freeze: bank locked in 25 to 40 ms, agent gone in 120 to 170 ms.

**Thaw** needs the approver key. It first reconciles every `UNSETTLED` intent (found at the bank = done, absent = safe to redo), then unlocks. A frozen batch stays frozen until a human reopens or voids it.

## Monitoring

The board (`127.0.0.1:8641`) shows run state, cases by column, the money held, model calls against the cap, and the last 20 requests **from the bank's own log** (including every 403 and 423). It polls once a second. The page has no external scripts or fonts.

## Audit trail

Every step is a row in `books.db`: actor, kind, case, data, and a SHA-256 hash of the row plus the previous hash. The agent seals the chain head with the bank at the end of each run, so the agent cannot cut the chain short without the bank noticing. `griftgate audit verify` recomputes the chain and compares it with the bank's seal. `griftgate audit export` writes `evidence/<run>.jsonl`, which verifies on its own. Tests: tamper with a row (fails, names the row), cut the chain short (fails against the seal), edit an export (fails). The first row of every run stores the SHA-256 of `controls.toml`.

## Not fixed

- Our own labelled set was written by the people who wrote the controls. The official Trap Pack was run live three times (`tests/trap-pack/RESULTS.md`); that is one run per row, not a repeated measure.
- A tamper-evident chain is not tamper-proof: someone with write access to both `books.db` and the bank can rewrite both. A real deployment would put the seal somewhere else.
- The bank's key separation is real inside this sandbox. We make no claim about a real bank.
- C-12 stops text from a bill reaching an account or an id. It does not judge whether a line description is *true*.
- A sender who really controls a vendor's mailbox and also knows a valid PO number for a real amount will look like a normal bill. Controls catch the change of bank details, not a vendor who lies about the work.
- The model can misread a total. C-10 catches arithmetic that does not add up; it cannot catch a misread that still adds up. The human release step is the backstop.
- Multi-run concurrency: one agent per sandbox; two at once is not supported.
- Only tested on Python 3.14 on Linux.
