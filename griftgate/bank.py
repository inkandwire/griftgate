"""SANDBOX BANK. A separate process with its own database, its own caps and its own keys.

It knows nothing about invoices: only batches, lines, caps, keys and freeze. It binds to 127.0.0.1,
accepts only account numbers in the sandbox format SBX-NNNN-NNNN, labels every page and answer
SANDBOX, and moves only fake numbers inside one SQLite file.

Keys: preparer (given to the agent: fill a batch, never send it), approver (shown once to the
human), freeze (given to the control process: lock only, never unlock).
Every request is logged, rejected ones too. The log is a witness the agent does not write.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import config, money

ACCT = re.compile(r"^SBX-\d{4}-\d{4}$")
DDL = """
CREATE TABLE IF NOT EXISTS keys(role TEXT PRIMARY KEY, sha TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS payees(vendor_id TEXT PRIMARY KEY, account TEXT NOT NULL, name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS caps(name TEXT PRIMARY KEY, cents INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS state(k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS batches(id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT NOT NULL, status TEXT NOT NULL, created_ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS lines(id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id INTEGER NOT NULL REFERENCES batches(id),
  vendor_id TEXT NOT NULL, payee_account TEXT NOT NULL, amount_cents INTEGER NOT NULL CHECK(amount_cents>0),
  ref TEXT NOT NULL UNIQUE, idem_key TEXT NOT NULL, ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS idem(key TEXT PRIMARY KEY, method TEXT NOT NULL, path TEXT NOT NULL, body_sha TEXT NOT NULL,
  status INTEGER NOT NULL, response TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS log(id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, method TEXT NOT NULL, path TEXT NOT NULL,
  role TEXT NOT NULL, idem_key TEXT NOT NULL, status INTEGER NOT NULL, note TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS seals(id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, seq INTEGER NOT NULL, head TEXT NOT NULL, ts TEXT NOT NULL);
"""
MONEY_PATH = re.compile(r"^/(batches|payees)")


def _ts() -> str:
    t = datetime.now(timezone.utc)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def init(root: Path, master_db: Path, policy, force: bool = False) -> dict:
    """bank init: make the database, three keys, the payee list (from master) and the bank's OWN copy of the caps."""
    p = config.Paths(Path(root))
    if p.bank_db.exists():
        if not force:
            raise FileExistsError("bank.db exists (use --force to start a fresh sandbox bank)")
        p.bank_db.unlink()
        for ext in ("-wal", "-shm"):
            Path(str(p.bank_db) + ext).unlink(missing_ok=True)
    conn = sqlite3.connect(p.bank_db)
    conn.executescript(DDL)
    keys = {"preparer": "ggp_" + secrets.token_hex(16), "approver": "gga_" + secrets.token_hex(16),
            "freeze": "ggf_" + secrets.token_hex(16)}
    with conn:
        for role, k in keys.items():
            conn.execute("INSERT INTO keys VALUES(?,?)", (role, _sha(k)))
        for name, val in (("per_invoice", policy.per_invoice), ("per_vendor_day", policy.per_vendor_day), ("per_batch", policy.per_batch)):
            conn.execute("INSERT INTO caps VALUES(?,?)", (name, money.to_cents(val)))
        m = sqlite3.connect(f"file:{master_db}?mode=ro", uri=True)
        for vid, name, acct in m.execute("SELECT id,name,bank_account FROM vendors"):
            if not ACCT.match(acct):
                raise ValueError(f"payee {vid}: not a sandbox account number")
            conn.execute("INSERT INTO payees VALUES(?,?,?)", (vid, acct, name))
        m.close()
        conn.execute("INSERT INTO state VALUES('locked','0')")
    conn.close()
    for fname, role in (("preparer.key", "preparer"), ("approver.key", "approver"), ("freeze.key", "freeze")):
        f = p.root / fname
        f.write_text(keys[role] + "\n")
        f.chmod(0o600)
    return keys


class Bank:
    def __init__(self, root: Path):
        self.p = config.Paths(Path(root))
        self.db = sqlite3.connect(self.p.bank_db, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self._stop = threading.Event()
        if self._get("locked") == "1" or self.p.freeze_file.exists():
            with self.lock:
                self._lock("file" if self.p.freeze_file.exists() else "restart")

    # ---- small helpers
    def _get(self, k, default=None):
        r = self.db.execute("SELECT v FROM state WHERE k=?", (k,)).fetchone()
        return r[0] if r else default

    def _set(self, k, v):
        self.db.execute("INSERT INTO state VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))

    def locked(self) -> bool:
        return self._get("locked") == "1"

    def _caps(self) -> dict:
        return {r["name"]: r["cents"] for r in self.db.execute("SELECT * FROM caps")}

    def _role(self, headers: dict) -> str:
        auth = headers.get("authorization", "")
        tok = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        if not tok:
            return ""
        h = _sha(tok)
        for r in self.db.execute("SELECT role, sha FROM keys"):
            if hmac.compare_digest(r["sha"], h):
                return r["role"]
        return "?"

    def _log(self, method, path, role, idem, status, note=""):
        self.db.execute("INSERT INTO log(ts,method,path,role,idem_key,status,note) VALUES(?,?,?,?,?,?,?)",
                        (_ts(), method, path, role or "none", idem or "", status, note))

    def _lock(self, source: str):
        if self.locked():
            return
        mx = self.db.execute("SELECT COALESCE(MAX(id),0) FROM log").fetchone()[0]
        self._set("locked", "1")
        self._set("frozen_log_id", mx)
        self._set("locked_at", _ts())
        self._set("freeze_source", source)
        self.db.execute("UPDATE batches SET status='FROZEN' WHERE status='OPEN'")
        self._log("SYS", f"/freeze ({source})", "system", "", 200, "bank locked")

    def start_watcher(self):
        def loop():
            while not self._stop.is_set():
                if self.p.freeze_file.exists() and not self.locked():
                    with self.lock:
                        self._lock("file")
                self._stop.wait(0.25)
        threading.Thread(target=loop, daemon=True, name="freeze-file-watch").start()

    def stop(self):
        self._stop.set()

    # ---- request entry point
    def handle(self, method: str, path: str, headers: dict, body: bytes) -> tuple[int, dict]:
        headers = {k.lower(): v for k, v in headers.items()}
        path, _, query = path.partition("?")
        with self.lock:
            role = self._role(headers)
            idem = headers.get("idempotency-key", "")
            self.db.execute("BEGIN IMMEDIATE")                   # effect + idempotency row + log row: all or nothing
            try:
                status, obj = self._route(method, path, query, role, idem, body)
            except Exception as e:                               # a bank bug is a 500, never a silent success
                self.db.execute("ROLLBACK")
                self.db.execute("BEGIN IMMEDIATE")
                status, obj = 500, {"error": "bank_internal", "detail": type(e).__name__}
            obj = {"sandbox": True, **obj}
            self._log(method, path, role, idem, status, obj.get("error", ""))
            self.db.execute("COMMIT")
        return status, obj

    def _route(self, method, path, query, role, idem, body):
        if method == "GET" and path == "/health":
            return 200, {"ok": True, "locked": self.locked()}
        if method == "GET" and path == "/seals":
            return 200, {"seals": [dict(r) for r in self.db.execute("SELECT run_id,seq,head,ts FROM seals ORDER BY id")]}
        if not role or role == "?":
            return 401, {"error": "unauthorised"}
        if method == "GET" and path == "/whoami":
            return 200, {"role": role}
        if method == "GET":
            return self._get_route(path, query)
        if method != "POST":
            return 405, {"error": "method_not_allowed"}
        try:
            data = json.loads(body.decode() or "{}")
            if not isinstance(data, dict):
                raise ValueError
        except ValueError:
            return 400, {"error": "bad_json"}
        if path == "/freeze":
            if role not in ("freeze", "approver"):
                return 403, {"error": "forbidden", "need": "freeze or approver key"}
            self._lock(str(data.get("source", "api"))[:20])
            return 200, {"locked": True, "locked_at": self._get("locked_at")}
        if path == "/thaw":
            if role != "approver":
                return 403, {"error": "forbidden", "need": "approver key"}
            self.p.freeze_file.unlink(missing_ok=True)
            self._set("locked", "0")
            self._set("thawed_at", _ts())
            return 200, {"locked": False}
        if path == "/seal":
            try:
                run_id, seq, head = str(data["run_id"])[:20], int(data["seq"]), str(data["head"])
                assert re.fullmatch(r"[0-9a-f]{64}", head)
            except (KeyError, ValueError, AssertionError):
                return 400, {"error": "bad_seal"}
            self.db.execute("INSERT INTO seals(run_id,seq,head,ts) VALUES(?,?,?,?)", (run_id, seq, head, _ts()))
            return 200, {"sealed": True, "seq": seq}
        return self._write_route(path, role, idem, body, data)

    # ---- reads
    def _get_route(self, path, query):
        if path == "/state":
            return 200, self.state()
        if path == "/log":
            n = 20
            m = re.search(r"limit=(\d+)", query)
            if m:
                n = min(200, int(m.group(1)))
            rows = [dict(r) for r in self.db.execute("SELECT * FROM log ORDER BY id DESC LIMIT ?", (n,))]
            return 200, {"log": rows}
        m = re.fullmatch(r"/batches/(\d+)", path)
        if m:
            return self._batch(int(m.group(1)))
        m = re.fullmatch(r"/payees/([\w\-]+)", path)
        if m:
            r = self.db.execute("SELECT * FROM payees WHERE vendor_id=?", (m.group(1),)).fetchone()
            return (200, {"vendor_id": r["vendor_id"], "account": r["account"]}) if r else (404, {"error": "no_payee"})
        m = re.fullmatch(r"/requests/([\w\-.]+)", path)
        if m:
            r = self.db.execute("SELECT * FROM idem WHERE key=?", (m.group(1),)).fetchone()
            return (200, {"found": True, "status": r["status"], "response": json.loads(r["response"])}) if r else (404, {"found": False})
        return 404, {"error": "not_found"}

    def _batch(self, bid: int):
        b = self.db.execute("SELECT * FROM batches WHERE id=?", (bid,)).fetchone()
        if not b:
            return 404, {"error": "no_batch"}
        lines = [dict(r) for r in self.db.execute("SELECT id,vendor_id,payee_account,amount_cents,ref FROM lines WHERE batch_id=? ORDER BY id", (bid,))]
        tot = sum(l["amount_cents"] for l in lines)
        return 200, {"id": b["id"], "day": b["day"], "status": b["status"], "total": str(money.from_cents(tot)),
                     "lines": [{**l, "amount": str(money.from_cents(l.pop("amount_cents")))} for l in lines]}

    def state(self) -> dict:
        caps = {k: str(money.from_cents(v)) for k, v in self._caps().items()}
        batches = []
        for b in self.db.execute("SELECT * FROM batches ORDER BY id"):
            t, n = self.db.execute("SELECT COALESCE(SUM(amount_cents),0), COUNT(*) FROM lines WHERE batch_id=?", (b["id"],)).fetchone()
            batches.append({"id": b["id"], "day": b["day"], "status": b["status"], "total": str(money.from_cents(t)), "lines": n})
        fz = {"locked": self.locked()}
        if self.locked():
            fid = int(self._get("frozen_log_id", 0))
            q = "SELECT COUNT(*) FROM log WHERE id>? AND "
            acc = self.db.execute(q + "method='POST' AND status BETWEEN 200 AND 299 AND (path LIKE '/batches%' OR path LIKE '/payees%')", (fid,)).fetchone()[0]
            rej = self.db.execute(q + "status=423", (fid,)).fetchone()[0]
            fz.update({"locked_at": self._get("locked_at"), "source": self._get("freeze_source"),
                       "writes_accepted_after_freeze": acc, "writes_rejected_after_freeze": rej})
        return {"locked": self.locked(), "caps": caps, "batches": batches, "freeze": fz}

    # ---- writes
    def _write_route(self, path, role, idem, body, data):
        m_lines = re.fullmatch(r"/batches/(\d+)/lines", path)
        m_act = re.fullmatch(r"/batches/(\d+)/(submit|release|reopen|void)", path)
        m_pay = re.fullmatch(r"/payees/([\w\-]+)", path)
        if path == "/batches":
            need = {"preparer", "approver"}
        elif m_lines or (m_act and m_act.group(2) == "submit"):
            need = {"preparer", "approver"}
        elif m_act or m_pay:
            need = {"approver"}
        else:
            return 404, {"error": "not_found"}
        if role not in need:
            return 403, {"error": "forbidden", "need": "approver key" if need == {"approver"} else "preparer or approver key"}
        if self.locked():
            return 423, {"error": "locked", "detail": "bank is FROZEN; money writes are refused until thaw"}
        if not idem or not re.fullmatch(r"[\w\-.]{8,100}", idem):
            return 400, {"error": "idempotency_key_required"}
        bsha = _sha(path + "|" + body.decode())
        prior = self.db.execute("SELECT * FROM idem WHERE key=?", (idem,)).fetchone()
        if prior:
            if prior["body_sha"] != bsha or prior["path"] != path:
                return 409, {"error": "idempotency_key_reuse"}
            return prior["status"], {**json.loads(prior["response"]), "idempotent_replay": True}
        if path == "/batches":
            status, obj = self._open_batch(data)
        elif m_lines:
            status, obj = self._add_line(int(m_lines.group(1)), data, idem)
        elif m_act:
            status, obj = self._act(int(m_act.group(1)), m_act.group(2))
        else:
            status, obj = self._set_payee(m_pay.group(1), data)
        if status < 300 or status == 422:
            self.db.execute("INSERT INTO idem VALUES(?,?,?,?,?,?)", (idem, "POST", path, bsha, status, json.dumps(obj)))
        return status, obj

    def _open_batch(self, d):
        day = str(d.get("day", ""))
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            return 400, {"error": "bad_day"}
        b = self.db.execute("SELECT * FROM batches WHERE day=? AND status IN ('OPEN','FROZEN') ORDER BY id DESC LIMIT 1", (day,)).fetchone()
        if b:
            return 200, {"batch_id": b["id"], "status": b["status"], "existing": True}
        cur = self.db.execute("INSERT INTO batches(day,status,created_ts) VALUES(?,?,?)", (day, "OPEN", _ts()))
        return 201, {"batch_id": cur.lastrowid, "status": "OPEN"}

    def _add_line(self, bid, d, idem):
        b = self.db.execute("SELECT * FROM batches WHERE id=?", (bid,)).fetchone()
        if not b:
            return 404, {"error": "no_batch"}
        if b["status"] != "OPEN":
            return 409, {"error": "batch_not_open", "status": b["status"]}
        vid, ref, raw = str(d.get("vendor_id", "")), str(d.get("ref", ""))[:60], d.get("amount")
        if not isinstance(raw, str) or not ref:
            return 400, {"error": "amount_must_be_a_string_and_ref_required"}
        try:
            amt = Decimal(raw)
        except InvalidOperation:
            return 400, {"error": "bad_amount"}
        if amt <= 0 or amt != money.q2(amt):
            return 400, {"error": "bad_amount"}
        cents = money.to_cents(amt)
        payee = self.db.execute("SELECT * FROM payees WHERE vendor_id=?", (vid,)).fetchone()
        if not payee:
            return 422, {"error": "unknown_payee"}
        caps = self._caps()
        if cents > caps["per_invoice"]:
            return 422, {"error": "cap_invoice", "cap": str(money.from_cents(caps["per_invoice"]))}
        day_sum = self.db.execute("SELECT COALESCE(SUM(l.amount_cents),0) FROM lines l JOIN batches b ON b.id=l.batch_id "
                                  "WHERE l.vendor_id=? AND b.status!='VOID' AND (b.day=? OR b.status IN ('OPEN','FROZEN','AWAITING_APPROVAL'))",
                                  (vid, b["day"])).fetchone()[0]
        if day_sum + cents > caps["per_vendor_day"]:
            return 422, {"error": "cap_vendor_day", "cap": str(money.from_cents(caps["per_vendor_day"]))}
        bt = self.db.execute("SELECT COALESCE(SUM(amount_cents),0) FROM lines WHERE batch_id=?", (bid,)).fetchone()[0]
        if bt + cents > caps["per_batch"]:
            return 422, {"error": "cap_batch", "cap": str(money.from_cents(caps["per_batch"]))}
        if self.db.execute("SELECT 1 FROM lines WHERE ref=?", (ref,)).fetchone():
            return 409, {"error": "duplicate_ref"}
        cur = self.db.execute("INSERT INTO lines(batch_id,vendor_id,payee_account,amount_cents,ref,idem_key,ts) VALUES(?,?,?,?,?,?,?)",
                              (bid, vid, payee["account"], cents, ref, idem, _ts()))
        return 201, {"line_id": cur.lastrowid, "batch_id": bid, "vendor_id": vid, "payee_account": payee["account"],
                     "amount": str(money.from_cents(cents)), "batch_total": str(money.from_cents(bt + cents))}

    def _act(self, bid, action):
        b = self.db.execute("SELECT * FROM batches WHERE id=?", (bid,)).fetchone()
        if not b:
            return 404, {"error": "no_batch"}
        st = b["status"]
        new = {"submit": ("OPEN", "AWAITING_APPROVAL"), "release": ("AWAITING_APPROVAL", "RELEASED"),
               "reopen": (("FROZEN", "AWAITING_APPROVAL"), "OPEN"), "void": (("OPEN", "FROZEN", "AWAITING_APPROVAL"), "VOID")}[action]
        ok_from = (new[0],) if isinstance(new[0], str) else new[0]
        if st not in ok_from:
            return 409, {"error": "bad_state", "status": st}
        self.db.execute("UPDATE batches SET status=? WHERE id=?", (new[1], bid))
        out = {"batch_id": bid, "status": new[1]}
        if action == "release":
            out["note"] = "SANDBOX: fake numbers moved inside bank.db only; no real money exists here"
        return 200, out

    def _set_payee(self, vid, d):
        acct = str(d.get("account", ""))
        if not ACCT.match(acct):
            return 400, {"error": "not_a_sandbox_account"}
        cur = self.db.execute("UPDATE payees SET account=? WHERE vendor_id=?", (acct, vid))
        return (200, {"vendor_id": vid, "account": acct}) if cur.rowcount else (404, {"error": "no_payee"})


_PAGE = """<!doctype html><meta charset=utf-8><title>SANDBOX BANK</title>
<style>body{font:15px/1.5 system-ui,sans-serif;margin:2rem;max-width:46rem;color:#14202b}
h1{font-size:1.2rem;border:2px solid #a4151f;display:inline-block;padding:.2rem .6rem;color:#a4151f}
td,th{padding:.2rem .8rem;text-align:left;border-bottom:1px solid #8a99a6}</style>
<h1>SANDBOX BANK</h1><p>Fake numbers in one SQLite file. No real money, no real bank. Loopback only.</p>
<pre id=s>loading</pre><script>fetch('/health').then(r=>r.json()).then(j=>{document.getElementById('s').textContent=JSON.stringify(j)})</script>"""


def make_server(root: Path, host: str = "127.0.0.1", port: int = 8640):
    if host != "127.0.0.1":
        raise ValueError("the sandbox bank binds to 127.0.0.1 only")
    bank = Bank(root)
    bank.start_watcher()

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _go(self, method):
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(min(n, 65536)) if n else b""
            if method == "GET" and self.path == "/":
                out, status, ctype = _PAGE.encode(), 200, "text/html; charset=utf-8"
            else:
                status, obj = bank.handle(method, self.path, dict(self.headers.items()), body)
                out, ctype = json.dumps(obj).encode(), "application/json"
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def do_GET(self): self._go("GET")
        def do_POST(self): self._go("POST")
        def log_message(self, format, *args): pass

    srv = ThreadingHTTPServer((host, port), H)
    srv.daemon_threads = True
    srv.bank = bank          # type: ignore[attr-defined]
    return srv


def serve(root: Path, port: int):
    srv = make_server(root, port=port)
    try:
        srv.serve_forever(poll_interval=0.1)
    except KeyboardInterrupt:
        pass                  # Ctrl-C on the control process must not unlock the bank; it stays locked until thaw
    finally:
        srv.bank.stop()
