"""Tamper-evident audit trail: a hash chain in books.db, a seal at the bank, verify, export.

Each row's hash = sha256(prev_hash + canonical JSON of the row). SQLite triggers abort any
UPDATE or DELETE. At run end the chain head goes to the bank (POST /seal), so a rewritten or
cut-short books.db is caught by a second party.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import config

GENESIS = "0" * 64
KINDS = ("run_start", "received", "extracted", "recomputed", "control", "verdict", "investigate", "intent",
         "done", "unsettled", "reconciled", "ask_vendor", "freeze", "frozen", "thaw", "casebook", "seal",
         "run_end", "state", "note", "follow_up", "hygiene", "batch")
ACTORS = ("intake", "extractor", "controls", "investigator", "books", "bank", "control")

DDL = """
CREATE TABLE IF NOT EXISTS audit(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL, run_id TEXT NOT NULL, case_id TEXT NOT NULL,
  actor TEXT NOT NULL, kind TEXT NOT NULL, data TEXT NOT NULL,
  prev_hash TEXT NOT NULL, hash TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit
  BEGIN SELECT RAISE(ABORT, 'audit is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit
  BEGIN SELECT RAISE(ABORT, 'audit is append-only'); END;
"""


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str)


def row_hash(prev_hash: str, seq: int, ts: str, run_id: str, case_id: str, actor: str, kind: str, data: str) -> str:
    body = canonical({"seq": seq, "ts": ts, "run_id": run_id, "case_id": case_id,
                      "actor": actor, "kind": kind, "data": data})
    return hashlib.sha256((prev_hash + body).encode("utf-8")).hexdigest()


def clean_text(text: str, n: int = 240) -> str:
    """Short, cleaned excerpt: no control or zero-width characters, whitespace collapsed, secrets redacted."""
    t = re.sub(r"[\u200b-\u200f\u2028-\u202e\u2060-\u2064\ufeff\x00-\x08\x0b-\x1f\x7f]", "", text or "")
    t = re.sub(r"\s+", " ", t).strip()
    return config.redact(t)[:n]


def append(conn: sqlite3.Connection, run_id: str, case_id: str, actor: str, kind: str, data: dict) -> dict:
    """Append one row. Caller holds the transaction (books.tx). Returns {seq, hash}."""
    if kind not in KINDS or actor not in ACTORS:
        raise ValueError(f"bad audit kind/actor: {kind}/{actor}")
    last = conn.execute("SELECT seq, hash FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
    seq = (last[0] if last else 0) + 1
    prev = last[1] if last else GENESIS
    t = datetime.now(timezone.utc)
    ts = t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"
    payload = config.redact(canonical(data))
    h = row_hash(prev, seq, ts, run_id, case_id, actor, kind, payload)
    conn.execute("INSERT INTO audit(seq,ts,run_id,case_id,actor,kind,data,prev_hash,hash) VALUES(?,?,?,?,?,?,?,?,?)",
                 (seq, ts, run_id, case_id, actor, kind, payload, prev, h))
    return {"seq": seq, "hash": h}


def head(conn: sqlite3.Connection) -> tuple[int, str]:
    r = conn.execute("SELECT seq, hash FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
    return (r[0], r[1]) if r else (0, GENESIS)


@dataclass
class Verify:
    ok: bool = True
    rows: int = 0
    first_bad_seq: int | None = None
    reason: str = ""
    head_seq: int = 0
    head_hash: str = GENESIS
    seal: str = "unchecked"           # "match" | "mismatch" | "none" | "unchecked"
    notes: list = field(default_factory=list)

    def line(self) -> str:
        if not self.ok:
            return f"chain FAIL at seq {self.first_bad_seq}: {self.reason}"
        s = {"match": "seal matches bank", "none": "no bank seal for this chain",
             "unchecked": "seal not checked (bank not running)", "mismatch": "SEAL MISMATCH"}[self.seal]
        return f"chain OK ({self.rows} rows), {s}"


def verify_rows(rows, anchor: str = GENESIS, first_seq: int = 1) -> Verify:
    """Recompute the chain. `rows` are dicts ordered by seq. Names the first bad row."""
    v = Verify()
    prev, expect = anchor, first_seq
    for r in rows:
        v.rows += 1
        if r["seq"] != expect:
            v.ok, v.first_bad_seq, v.reason = False, expect, "missing or reordered row"
            return v
        if r["prev_hash"] != prev:
            v.ok, v.first_bad_seq, v.reason = False, r["seq"], "prev_hash does not match the row before it"
            return v
        want = row_hash(prev, r["seq"], r["ts"], r["run_id"], r["case_id"], r["actor"], r["kind"], r["data"])
        if want != r["hash"]:
            v.ok, v.first_bad_seq, v.reason = False, r["seq"], "row content does not match its hash"
            return v
        prev, expect = r["hash"], expect + 1
        v.head_seq, v.head_hash = r["seq"], r["hash"]
    return v


def check_seals(v: Verify, rows_by_seq: dict, seals: list | None) -> Verify:
    """Compare the chain with the seals the bank holds. A cut-short or rewritten chain fails here."""
    if seals is None:
        v.seal = "unchecked"
        return v
    if not seals:
        v.seal = "none"
        return v
    v.seal = "match"
    for s in seals:
        row = rows_by_seq.get(int(s["seq"]))
        if row is None:
            v.ok, v.seal = False, "mismatch"
            v.first_bad_seq, v.reason = int(s["seq"]), "bank sealed a row that is no longer in the chain"
            return v
        if row["hash"] != s["head"]:
            v.ok, v.seal = False, "mismatch"
            v.first_bad_seq, v.reason = int(s["seq"]), "chain differs from what the bank sealed"
            return v
    return v


def _rows(conn) -> list:
    cur = conn.execute("SELECT seq,ts,run_id,case_id,actor,kind,data,prev_hash,hash FROM audit ORDER BY seq")
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def verify_db(db_path: Path, seals: list | None = None) -> Verify:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = _rows(conn)
        v = verify_rows(rows)
        if v.ok:
            bad = conn.execute(
                "SELECT e.id FROM ledger_entries e WHERE e.debit_total_cents != e.credit_total_cents "
                "OR e.debit_total_cents != (SELECT COALESCE(SUM(debit_cents),0) FROM ledger_lines l WHERE l.entry_id=e.id) "
                "OR e.credit_total_cents != (SELECT COALESCE(SUM(credit_cents),0) FROM ledger_lines l WHERE l.entry_id=e.id)"
            ).fetchall()
            if bad:
                v.ok, v.reason, v.first_bad_seq = False, f"ledger entry {bad[0][0]} does not balance", None
        return check_seals(v, {r["seq"]: r for r in rows}, seals) if v.ok else v
    finally:
        conn.close()


def export(db_path: Path, run_id: str, out: Path, seals: list | None = None) -> int:
    """Write evidence/<run>.jsonl: header, the run's rows, the bank seal(s) for it."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = [r for r in _rows(conn) if r["run_id"] == run_id]
    finally:
        conn.close()
    if not rows:
        raise ValueError(f"no audit rows for run {run_id}")
    seals = [s for s in (seals or []) if s.get("run_id") == run_id]
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8") as f:
        f.write(canonical({"export": {"run_id": run_id, "first_seq": rows[0]["seq"],
                                      "anchor_prev_hash": rows[0]["prev_hash"], "rows": len(rows)}}) + "\n")
        for r in rows:
            f.write(canonical(r) + "\n")
        for s in seals:
            f.write(canonical({"seal": s}) + "\n")
    return len(rows)


def verify_export(path: Path) -> Verify:
    lines = [json.loads(x) for x in Path(path).read_text(encoding="utf-8").splitlines() if x.strip()]
    hdr = lines[0]["export"]
    rows = [x for x in lines[1:] if "seq" in x]
    seals = [x["seal"] for x in lines[1:] if "seal" in x]
    v = verify_rows(rows, anchor=hdr["anchor_prev_hash"], first_seq=hdr["first_seq"])
    if v.ok and rows:
        v = check_seals(v, {r["seq"]: r for r in rows}, seals)
    return v
