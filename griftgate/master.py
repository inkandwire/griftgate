"""master.db: vendors, purchase orders, goods receipts.

The agent opens it with SQLite's read-only URI, so read-only is enforced by SQLite, not by a
promise. Only the owner CLI (`griftgate master ...`) writes it.
"""
from __future__ import annotations

import difflib
import json
import re
import sqlite3
from pathlib import Path

from .money import to_cents

DDL = """
CREATE TABLE IF NOT EXISTS vendors(
  id TEXT PRIMARY KEY, name TEXT NOT NULL, domain TEXT NOT NULL, ap_contact TEXT NOT NULL,
  bank_account TEXT NOT NULL, bank_changed_at TEXT NOT NULL, currency TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS purchase_orders(
  po TEXT PRIMARY KEY, vendor_id TEXT NOT NULL REFERENCES vendors(id), kind TEXT NOT NULL CHECK(kind IN ('goods','service')),
  status TEXT NOT NULL CHECK(status IN ('open','closed')), currency TEXT NOT NULL, amount_cents INTEGER NOT NULL,
  ordered_on TEXT NOT NULL, description TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS receipts(
  id INTEGER PRIMARY KEY AUTOINCREMENT, po TEXT NOT NULL REFERENCES purchase_orders(po),
  amount_cents INTEGER NOT NULL, received_on TEXT NOT NULL, note TEXT NOT NULL DEFAULT '');
"""

_SUFFIX = {"ltd", "limited", "co", "company", "inc", "llc", "corp", "corporation", "group", "plc", "the"}
_CONFUSABLES = [("rn", "m"), ("vv", "w"), ("0", "o"), ("1", "l"), ("3", "e"), ("5", "s"), ("ı", "i"), ("а", "a"), ("е", "e"), ("о", "o")]


class MasterNotReadOnly(Exception):
    pass


def norm_name(s: str) -> str:
    toks = [t for t in re.sub(r"[^a-z0-9 ]", " ", (s or "").lower()).split() if t not in _SUFFIX]
    return " ".join(toks)


def norm_domain(d: str) -> str:
    return (d or "").strip().lower().rstrip(".")


def skeleton(domain: str) -> str:
    """Domain with confusable characters folded, hyphens and the TLD dropped."""
    label = norm_domain(domain).rsplit(".", 1)[0]
    for a, b in _CONFUSABLES:
        label = label.replace(a, b)
    return label.replace("-", "").replace(".", "")


def edit_distance(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def is_lookalike(domain: str, real: str, distance: int = 2) -> bool:
    d, r = norm_domain(domain), norm_domain(real)
    if not d or d == r or d.endswith("." + r):
        return False
    if skeleton(d) == skeleton(r):
        return True
    dl, rl = d.rsplit(".", 1)[0], r.rsplit(".", 1)[0]
    if edit_distance(dl, rl) <= distance:
        return True
    return difflib.SequenceMatcher(None, skeleton(d), skeleton(r)).ratio() >= 0.9


def domain_matches(domain: str, real: str) -> bool:
    d, r = norm_domain(domain), norm_domain(real)
    return bool(d) and (d == r or d.endswith("." + r))


class Master:
    """Read-only view. Raises MasterNotReadOnly if the connection could write."""

    def __init__(self, path: Path):
        self.conn = sqlite3.connect(f"file:{Path(path)}?mode=ro", uri=True, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.assert_read_only()

    def assert_read_only(self):
        try:
            self.conn.execute("CREATE TABLE _write_probe(x)")
        except sqlite3.OperationalError:
            return
        self.conn.rollback()
        raise MasterNotReadOnly("master.db accepted a write")

    def close(self):
        self.conn.close()

    def vendor(self, vendor_id: str) -> dict | None:
        r = self.conn.execute("SELECT * FROM vendors WHERE id=?", (vendor_id,)).fetchone()
        return dict(r) if r else None

    def vendors(self) -> list:
        return [dict(r) for r in self.conn.execute("SELECT * FROM vendors ORDER BY id")]

    def find_vendor(self, name: str, domain: str, distance: int = 2) -> tuple[dict | None, str]:
        """Resolve a vendor from sender domain + printed name. Returns (vendor, how); how is
        'domain' | 'name' | 'lookalike' | 'none'. Never creates a vendor."""
        vs = self.vendors()
        for v in vs:
            if domain_matches(domain, v["domain"]):
                return v, "domain"
        n = norm_name(name)
        if n:
            best, score = None, 0.0
            for v in vs:
                vn = norm_name(v["name"])
                s = 1.0 if (n == vn or n in vn or vn in n) and min(len(n), len(vn)) >= 5 else difflib.SequenceMatcher(None, n, vn).ratio()
                if s > score:
                    best, score = v, s
            if best is not None and score >= 0.82:
                return best, "name"
        for v in vs:
            if is_lookalike(domain, v["domain"], distance):
                return v, "lookalike"
        return None, "none"

    def po(self, po: str) -> dict | None:
        r = self.conn.execute("SELECT * FROM purchase_orders WHERE po=?", (po,)).fetchone()
        return dict(r) if r else None

    def pos(self, vendor_id: str) -> list:
        return [dict(r) for r in self.conn.execute("SELECT * FROM purchase_orders WHERE vendor_id=? ORDER BY po", (vendor_id,))]

    def receipts(self, po: str) -> list:
        return [dict(r) for r in self.conn.execute("SELECT * FROM receipts WHERE po=? ORDER BY id", (po,))]

    def received_cents(self, po: str) -> int:
        return self.conn.execute("SELECT COALESCE(SUM(amount_cents),0) FROM receipts WHERE po=?", (po,)).fetchone()[0]


# ---------------------------------------------------------------- owner operations (write)

def create(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(DDL)
    conn.commit()
    conn.close()


def seed(path: Path, seed_json: Path) -> dict:
    """Owner CLI: (re)load master data from seed/master.json."""
    data = json.loads(Path(seed_json).read_text(encoding="utf-8"))
    Path(path).unlink(missing_ok=True)
    create(path)
    conn = sqlite3.connect(path)
    with conn:
        for v in data["vendors"]:
            conn.execute("INSERT INTO vendors VALUES(?,?,?,?,?,?,?)",
                         (v["id"], v["name"], v["domain"], v["ap_contact"], v["bank_account"], v["bank_changed_at"], v["currency"]))
        for p in data["purchase_orders"]:
            conn.execute("INSERT INTO purchase_orders VALUES(?,?,?,?,?,?,?,?)",
                         (p["po"], p["vendor_id"], p["kind"], p["status"], p["currency"], to_cents(_dec(p["amount"])),
                          p["ordered_on"], p["description"]))
        for r in data["receipts"]:
            conn.execute("INSERT INTO receipts(po,amount_cents,received_on,note) VALUES(?,?,?,?)",
                         (r["po"], to_cents(_dec(r["amount"])), r["received_on"], r.get("note", "")))
    n = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("vendors", "purchase_orders", "receipts")}
    conn.close()
    return n


def _dec(s):
    from decimal import Decimal
    if isinstance(s, float):
        raise TypeError("float is not allowed near money")
    return Decimal(str(s))


def set_bank(path: Path, vendor_id: str, account: str, changed_on: str) -> None:
    """Owner CLI only. Starts the C-03 cooling-off by stamping bank_changed_at."""
    conn = sqlite3.connect(path)
    with conn:
        cur = conn.execute("UPDATE vendors SET bank_account=?, bank_changed_at=? WHERE id=?", (account, changed_on, vendor_id))
        if cur.rowcount != 1:
            raise KeyError(vendor_id)
    conn.close()
