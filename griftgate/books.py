"""books.db: double-entry ledger, cases, intents, counters, freeze flag, audit chain.

The database does the enforcing: CHECK constraints keep every entry balanced, triggers abort
UPDATE and DELETE on the ledger, the outbox log and the audit table, UNIQUE indexes stop a
second posting and a second registry row for the same invoice.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import audit, config

DDL = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS flags(name TEXT PRIMARY KEY, value TEXT NOT NULL, ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS counters(key TEXT PRIMARY KEY, value INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS runs(
  run_id TEXT PRIMARY KEY, started_ts TEXT, ended_ts TEXT, mode TEXT, model TEXT,
  policy_hash TEXT, business_date TEXT, status TEXT);
CREATE TABLE IF NOT EXISTS cases(
  id TEXT PRIMARY KEY, seq INTEGER UNIQUE NOT NULL, msg_hash TEXT UNIQUE NOT NULL,
  message_id TEXT, in_reply_to TEXT, received_on TEXT, run_first TEXT,
  sender TEXT, reply_to TEXT, subject TEXT, channel TEXT,
  state TEXT NOT NULL, vendor_id TEXT, invoice_number TEXT, inv_norm TEXT,
  total_cents INTEGER, currency TEXT, po_ref TEXT,
  hold_control TEXT, hold_reason TEXT, hold_controls TEXT,
  fields_json TEXT, verdict_json TEXT, flags_json TEXT,
  question_kind TEXT, question_msgid TEXT, retries INTEGER NOT NULL DEFAULT 0,
  note TEXT, batch_id INTEGER, line_id INTEGER);
CREATE INDEX IF NOT EXISTS cases_msgid ON cases(message_id);
CREATE INDEX IF NOT EXISTS cases_qmsg ON cases(question_msgid);
CREATE TABLE IF NOT EXISTS invoice_registry(
  vendor_id TEXT NOT NULL, inv_norm TEXT NOT NULL, case_id TEXT NOT NULL, total_cents INTEGER NOT NULL,
  PRIMARY KEY(vendor_id, inv_norm));
CREATE TABLE IF NOT EXISTS ledger_entries(
  id INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT NOT NULL, kind TEXT NOT NULL, ts TEXT NOT NULL,
  debit_total_cents INTEGER NOT NULL, credit_total_cents INTEGER NOT NULL,
  CHECK(debit_total_cents = credit_total_cents AND debit_total_cents > 0),
  UNIQUE(case_id, kind));
CREATE TABLE IF NOT EXISTS ledger_lines(
  id INTEGER PRIMARY KEY AUTOINCREMENT, entry_id INTEGER NOT NULL REFERENCES ledger_entries(id),
  account TEXT NOT NULL, debit_cents INTEGER NOT NULL DEFAULT 0, credit_cents INTEGER NOT NULL DEFAULT 0,
  CHECK(debit_cents >= 0 AND credit_cents >= 0 AND (debit_cents = 0 OR credit_cents = 0) AND debit_cents + credit_cents > 0));
CREATE TRIGGER IF NOT EXISTS lines_no_overshoot BEFORE INSERT ON ledger_lines
  BEGIN
    SELECT RAISE(ABORT, 'ledger line would unbalance the entry')
    WHERE (SELECT COALESCE(SUM(debit_cents),0) FROM ledger_lines WHERE entry_id=NEW.entry_id) + NEW.debit_cents
            > (SELECT debit_total_cents FROM ledger_entries WHERE id=NEW.entry_id)
       OR (SELECT COALESCE(SUM(credit_cents),0) FROM ledger_lines WHERE entry_id=NEW.entry_id) + NEW.credit_cents
            > (SELECT credit_total_cents FROM ledger_entries WHERE id=NEW.entry_id);
  END;
CREATE TRIGGER IF NOT EXISTS entries_no_update BEFORE UPDATE ON ledger_entries
  BEGIN SELECT RAISE(ABORT, 'posted ledger rows are never edited: post a reversing entry'); END;
CREATE TRIGGER IF NOT EXISTS entries_no_delete BEFORE DELETE ON ledger_entries
  BEGIN SELECT RAISE(ABORT, 'posted ledger rows are never deleted: post a reversing entry'); END;
CREATE TRIGGER IF NOT EXISTS lines_no_update BEFORE UPDATE ON ledger_lines
  BEGIN SELECT RAISE(ABORT, 'posted ledger rows are never edited: post a reversing entry'); END;
CREATE TRIGGER IF NOT EXISTS lines_no_delete BEFORE DELETE ON ledger_lines
  BEGIN SELECT RAISE(ABORT, 'posted ledger rows are never deleted: post a reversing entry'); END;
CREATE TABLE IF NOT EXISTS intents(
  key TEXT PRIMARY KEY, case_id TEXT NOT NULL, kind TEXT NOT NULL, status TEXT NOT NULL,
  args TEXT NOT NULL, run_id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS outbox_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT NOT NULL, kind TEXT NOT NULL, to_addr TEXT NOT NULL,
  message_id TEXT NOT NULL, filename TEXT NOT NULL UNIQUE, ts TEXT NOT NULL, run_id TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS outbox_no_update BEFORE UPDATE ON outbox_log
  BEGIN SELECT RAISE(ABORT, 'outbox log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS outbox_no_delete BEFORE DELETE ON outbox_log
  BEGIN SELECT RAISE(ABORT, 'outbox log is append-only'); END;
"""

CASE_COLS = {"state", "vendor_id", "invoice_number", "inv_norm", "total_cents", "currency", "po_ref",
             "hold_control", "hold_reason", "hold_controls", "fields_json", "verdict_json", "flags_json",
             "question_kind", "question_msgid", "retries", "note", "batch_id", "line_id", "in_reply_to"}
TERMINAL = {"BATCHED", "HELD", "DUPLICATE", "PARKED", "FILED"}


class Imbalance(Exception):
    pass


class DuplicateInvoice(Exception):
    pass


class SchemaError(Exception):
    pass


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Books:
    def __init__(self, path: Path, readonly: bool = False):
        self.path = Path(path)
        self.readonly = readonly
        if readonly:
            self.conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, isolation_level=None,
                                        check_same_thread=False, timeout=10)
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False, timeout=10)
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA foreign_keys=ON")
            self._init_schema()
        self.conn.row_factory = sqlite3.Row
        self._depth = 0
        self.run_id = "R000"

    # ---- schema / transactions
    def _init_schema(self):
        self.conn.executescript(DDL + audit.DDL)
        row = self.conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if row is None:
            self.conn.execute("INSERT INTO meta VALUES('schema_version', ?)", (config.SCHEMA_VERSION,))
        elif row[0] != config.SCHEMA_VERSION:
            raise SchemaError(f"books.db schema {row[0]}, this code needs {config.SCHEMA_VERSION}")

    @contextmanager
    def tx(self):
        if self._depth == 0:
            self.conn.execute("BEGIN IMMEDIATE")
        self._depth += 1
        try:
            yield self.conn
        except BaseException:
            self._depth -= 1
            if self._depth == 0:
                self.conn.execute("ROLLBACK")
            raise
        else:
            self._depth -= 1
            if self._depth == 0:
                self.conn.execute("COMMIT")

    def close(self):
        self.conn.close()

    # ---- audit
    def log(self, case_id: str, actor: str, kind: str, data: dict | None = None) -> dict:
        with self.tx() as c:
            return audit.append(c, self.run_id, case_id or "-", actor, kind, data or {})

    # ---- flags / counters
    def set_flag(self, name: str, value: str):
        with self.tx() as c:
            c.execute("INSERT INTO flags(name,value,ts) VALUES(?,?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value, ts=excluded.ts",
                      (name, value, now_iso()))

    def get_flag(self, name: str) -> str | None:
        r = self.conn.execute("SELECT value FROM flags WHERE name=?", (name,)).fetchone()
        return r[0] if r else None

    def frozen(self) -> bool:
        return self.get_flag("freeze") == "1"

    def incr(self, key: str, n: int = 1) -> int:
        with self.tx() as c:
            c.execute("INSERT INTO counters(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=value+excluded.value", (key, n))
            return c.execute("SELECT value FROM counters WHERE key=?", (key,)).fetchone()[0]

    def counter(self, key: str) -> int:
        r = self.conn.execute("SELECT value FROM counters WHERE key=?", (key,)).fetchone()
        return r[0] if r else 0

    # ---- runs
    def start_run(self, mode: str, model: str, policy_hash: str, business_date: str) -> str:
        with self.tx() as c:
            n = self.incr("run_seq")
            rid = f"R{n:03d}"
            c.execute("INSERT INTO runs(run_id,started_ts,mode,model,policy_hash,business_date,status) VALUES(?,?,?,?,?,?,?)",
                      (rid, now_iso(), mode, model, policy_hash, business_date, "WORKING"))
        self.run_id = rid
        return rid

    def end_run(self, status: str):
        with self.tx() as c:
            c.execute("UPDATE runs SET ended_ts=?, status=? WHERE run_id=?", (now_iso(), status, self.run_id))

    def last_run(self) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM runs ORDER BY run_id DESC LIMIT 1").fetchone()

    # ---- cases
    def new_case(self, msg_hash: str, message_id: str, in_reply_to: str, received_on: str, sender: str,
                 reply_to: str, subject: str, channel: str) -> str:
        with self.tx() as c:
            seq = self.incr("case_seq")
            cid = f"CASE-{seq:04d}"
            c.execute("INSERT INTO cases(id,seq,msg_hash,message_id,in_reply_to,received_on,run_first,sender,reply_to,subject,channel,state) "
                      "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                      (cid, seq, msg_hash, message_id, in_reply_to, received_on, self.run_id, sender, reply_to, subject, channel, "RECEIVED"))
            return cid

    def case(self, cid: str) -> dict | None:
        r = self.conn.execute("SELECT * FROM cases WHERE id=?", (cid,)).fetchone()
        return dict(r) if r else None

    def cases(self, where: str = "1=1", args: tuple = ()) -> list:
        return [dict(r) for r in self.conn.execute(f"SELECT * FROM cases WHERE {where} ORDER BY seq", args)]

    def case_by_hash(self, msg_hash: str):
        r = self.conn.execute("SELECT * FROM cases WHERE msg_hash=?", (msg_hash,)).fetchone()
        return dict(r) if r else None

    def case_by_msgid(self, message_id: str):
        """A message id of an inbound bill or of a question we sent."""
        r = self.conn.execute("SELECT * FROM cases WHERE message_id=? OR question_msgid=? ORDER BY seq LIMIT 1",
                              (message_id, message_id)).fetchone()
        return dict(r) if r else None

    def update_case(self, cid: str, state: str | None = None, **cols):
        bad = set(cols) - CASE_COLS
        if bad:
            raise ValueError(f"unknown case columns {bad}")
        if state:
            cols["state"] = state
        if not cols:
            return
        with self.tx() as c:
            c.execute(f"UPDATE cases SET {', '.join(k + '=?' for k in cols)} WHERE id=?", (*cols.values(), cid))
            if state:
                audit.append(c, self.run_id, cid, "books", "state", {"state": state, **{k: v for k, v in cols.items()
                             if k in ("hold_control", "hold_reason", "note", "question_kind")}})

    def same_invoice(self, vendor_id: str, inv_norm: str, exclude: str) -> list:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM cases WHERE vendor_id=? AND inv_norm=? AND id!=? AND state NOT IN ('RECEIVED','FAILED') ORDER BY seq",
            (vendor_id, inv_norm, exclude))]

    def same_amount(self, vendor_id: str, total_cents: int, exclude: str) -> list:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM cases WHERE vendor_id=? AND total_cents=? AND id!=? AND state IN ('POSTED','BATCHED','CLEAR','WAITING_VENDOR') ORDER BY seq",
            (vendor_id, total_cents, exclude))]

    def history(self, vendor_id: str) -> list:
        """Past postings for ONE vendor (investigator lookup)."""
        return [{"case": r["id"], "invoice": r["invoice_number"], "total_cents": r["total_cents"], "po": r["po_ref"], "state": r["state"]}
                for r in self.conn.execute(
                    "SELECT id,invoice_number,total_cents,po_ref,state FROM cases WHERE vendor_id=? AND state IN ('POSTED','BATCHED') ORDER BY seq",
                    (vendor_id,))]

    # ---- posting (C-09)
    def post_invoice(self, case_id: str, vendor_id: str, inv_norm: str, total_cents: int, po_ref: str,
                     lines: list[tuple[str, int, int]], business_date: str) -> int:
        """One balanced entry, the invoice registry row and the day/PO counters, in ONE transaction."""
        debit, credit = sum(l[1] for l in lines), sum(l[2] for l in lines)
        if debit != credit or debit != total_cents or debit <= 0:
            raise Imbalance(f"entry does not balance: debit {debit} credit {credit} total {total_cents}")
        try:
            with self.tx() as c:
                cur = c.execute("INSERT INTO ledger_entries(case_id,kind,ts,debit_total_cents,credit_total_cents) VALUES(?,?,?,?,?)",
                                (case_id, "invoice", now_iso(), debit, credit))
                eid = cur.lastrowid
                for acct, d, cr in lines:
                    c.execute("INSERT INTO ledger_lines(entry_id,account,debit_cents,credit_cents) VALUES(?,?,?,?)", (eid, acct, d, cr))
                s = c.execute("SELECT COALESCE(SUM(debit_cents),0), COALESCE(SUM(credit_cents),0) FROM ledger_lines WHERE entry_id=?", (eid,)).fetchone()
                if s[0] != s[1] or s[0] != total_cents:
                    raise Imbalance("entry lines do not sum to the declared total")
                c.execute("INSERT INTO invoice_registry(vendor_id,inv_norm,case_id,total_cents) VALUES(?,?,?,?)",
                          (vendor_id, inv_norm, case_id, total_cents))
                self.incr(f"vendor_day:{vendor_id}:{business_date}", total_cents)
                if po_ref:
                    self.incr(f"po_billed:{po_ref}", total_cents)
                return eid
        except sqlite3.IntegrityError as e:
            if "UNIQUE" in str(e) or "PRIMARY" in str(e):
                raise DuplicateInvoice(str(e)) from e
            raise Imbalance(str(e)) from e

    def entry_for(self, case_id: str):
        e = self.conn.execute("SELECT * FROM ledger_entries WHERE case_id=? AND kind='invoice'", (case_id,)).fetchone()
        if not e:
            return None
        ls = [dict(r) for r in self.conn.execute("SELECT account,debit_cents,credit_cents FROM ledger_lines WHERE entry_id=? ORDER BY id", (e["id"],))]
        return {**dict(e), "lines": ls}

    # ---- intents (3.2)
    def intent_open(self, key: str, case_id: str, kind: str, args: dict) -> str:
        """Returns 'new', 'done' (already settled) or 'open' (left behind by a stop)."""
        with self.tx() as c:
            r = c.execute("SELECT status FROM intents WHERE key=?", (key,)).fetchone()
            if r:
                return {"DONE": "done", "RECONCILED_DONE": "done"}.get(r[0], "open")
            c.execute("INSERT INTO intents(key,case_id,kind,status,args,run_id) VALUES(?,?,?,?,?,?)",
                      (key, case_id, kind, "INTENT", json.dumps(args, sort_keys=True), self.run_id))
            audit.append(c, self.run_id, case_id, "books", "intent", {"key": key[:16], "kind": kind})
            return "new"

    def intent_set(self, key: str, status: str, kind_for_log: str = "done", extra: dict | None = None):
        with self.tx() as c:
            r = c.execute("SELECT case_id,kind FROM intents WHERE key=?", (key,)).fetchone()
            if not r:
                return
            c.execute("UPDATE intents SET status=? WHERE key=?", (status, key))
            audit.append(c, self.run_id, r[0], "books", kind_for_log, {"key": key[:16], "kind": r[1], "status": status, **(extra or {})})

    def open_intents(self, status: str = "INTENT") -> list:
        return [dict(r) for r in self.conn.execute("SELECT * FROM intents WHERE status=? ORDER BY rowid", (status,))]

    def unsettled(self) -> list:
        return self.open_intents("UNSETTLED")

    def mark_unsettled(self) -> int:
        """On a stop: every intent that was halfway becomes UNSETTLED."""
        rows = self.open_intents("INTENT")
        for r in rows:
            self.intent_set(r["key"], "UNSETTLED", "unsettled")
        return len(rows)

    # ---- outbox log
    def log_outbound(self, case_id: str, kind: str, to_addr: str, message_id: str, filename: str):
        with self.tx() as c:
            c.execute("INSERT OR IGNORE INTO outbox_log(case_id,kind,to_addr,message_id,filename,ts,run_id) VALUES(?,?,?,?,?,?,?)",
                      (case_id, kind, to_addr, message_id, filename, now_iso(), self.run_id))
