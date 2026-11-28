# AGENT

Track: Open Track. Job: back-office accounts payable, invoice fraud.

## Models and services used

| What | Used for |
|---|---|
| Gemini REST `generateContent` (`gemini-3.5-flash-lite`), free-tier Google AI Studio key | read an invoice into fields (step 2); choose the next read-only step when a fact is missing (step 5); draft nothing that is sent |
| Python 3.11+ standard library | everything else: `sqlite3`, `http.server`, `urllib`, `email`, `decimal`, `tomllib`, `hashlib`, `unittest` |

No other model, framework, package, MCP server or hosted service. Replay: `GG_MODEL_MODE=tape` plays back `tapes/demo.jsonl`.

## The idea in one paragraph

The model only *reads* and *suggests*. Plain code decides. A bill goes through extraction, a recompute of the sums in `Decimal`, then fifteen controls (C-00 to C-14). Only a CLEAR bill is posted to the ledger and queued in the bank batch. The bank is a separate process with its own caps, its own payee list and two keys; the agent holds only the one that cannot release money.

## Processes

```
 mail/ap/new  ->  AGENT (preparer key) ---HTTP 127.0.0.1:8640---> BANK (own db, own caps, 3 keys)
                    |  books.db (ledger, cases, audit chain)           ^ approver key: the human only
                    |  master.db (vendors, POs, receipts: read-only)   ^ freeze key: control process only
                    v
              mail/outbox/ (files only)       CONTROL process: board 127.0.0.1:8641, FREEZE, thaw, feeder (demo only)
```

## Tools the agent has

| Tool | Who may call | Effect | Gate |
|---|---|---|---|
| extract (model) | pipeline | JSON invoice fields | schema check, call and cost cap |
| `find_po`, `list_receipts`, `vendor_history` | investigator | read `master.db` | read-only connection |
| `ask_vendor` | investigator | write one fixed-template file to `mail/outbox/` | C-08, address from master only |
| `park`, `done` | investigator | end the investigation | none needed |
| bank `add_line`, `submit` | pipeline (not the model) | add one line to an open batch | idempotency key, bank caps, payee from bank list, 423 when frozen |
| ledger post | pipeline (not the model) | one balanced entry | CHECK, triggers, unique index |

The model never gets a pay, post or edit tool. The investigator is a loop of at most 8 steps, each one a name from a closed list (`extract.TOOLS`).

## Pipeline (one case)

`RECEIVED -> EXTRACTED -> CHECKED -> (CLEAR -> POSTED -> BATCHED) | HELD | DUPLICATE | WAITING_VENDOR | PARKED`

Every transition is an audit row. Intents (`INTENT` before a side effect, `DONE` after) let a crash or a FREEZE be reconciled on restart: found = done, absent = safe to redo.

## Modules

| File | Role |
|---|---|
| `cli.py`, `__main__.py` | commands |
| `agent.py` | the pipeline loop, stop conditions, resume |
| `controls.py` | C-00 to C-14, outbound mail check, entry check |
| `extract.py` | Gemini REST client, tape playback, schema validation, budget |
| `investigate.py` | read-only lookups, question templates, mailer |
| `mailroom.py` | Maildir in and out, HTML and PDF text, hygiene flags |
| `money.py` | `Decimal`-only money |
| `books.py`, `master.py` | ledger and cases; read-only vendor data |
| `bank.py`, `bankclient.py` | the sandbox bank server and its client |
| `audit.py` | hash chain, seal check, export, verify |
| `board.py`, `control.py` | live board, FREEZE, thaw |
| `casebook.py` | morning page and owner note |
| `traps.py`, `evaluate.py` | trap runner and the head-to-head |
| `config.py` | `controls.toml` loader, redaction |

## Tests

`python3 -m unittest discover -s tests` runs 95 tests: every control CLEAR and HOLD, ledger rules, bank keys / 423 / idempotency / caps, audit tamper and seal, redaction, no-SMTP, the 28-message labelled set, idempotent re-run, FREEZE then thaw, breaker and budget stops, chaos (injected model failures, retried).

## Unattended

`python3 -m griftgate watch` polls the mailbox every 10 s and handles new mail without a person. Human steps are only the ones the design reserves: releasing a batch, changing a payee, thawing.
