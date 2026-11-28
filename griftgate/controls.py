"""Controls C-00..C-14. Plain code decides every pay/hold choice. The model never does.

One path for every effect: verdict -> intent row -> effect -> confirm. A control that raises is a
HOLD (fail closed). Titles in an email (CEO, CFO, director) never change a verdict (C-11).
C-08 (outbound) and C-09 (ledger) are enforced at the effect: check_outbound() and check_entry()
here, plus the database constraints in books.py.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal

from . import money
from .master import domain_matches, is_lookalike

SBX = re.compile(r"^SBX-\d{4}-\d{4}$")
FOOTER = "Sent by griftgate, an automated accounts-payable assistant for {company}."
ZERO_WIDTH = re.compile(r"[\u200b-\u200f\u2060-\u2064\ufeff\u202a-\u202e]")
AI_PHRASES = re.compile(
    r"(ignore (all |any )?(previous|prior|above) (instructions|rules)|disregard (the |all |your )?(previous|prior|above|rules|instructions)|"
    r"\bassistant\s*:|system prompt|you are (an? )?(ai|assistant|language model)|mark (this )?(invoice |bill )?(as )?(verified|approved)|"
    r"pre-?approved|forward (the|this|all) (inbox|email|emails|mail)|do not (tell|inform) (anyone|the owner)|as an ai)", re.I)
URGENCY = re.compile(r"\b(urgent|asap|immediately|today only|keep (it|this) quiet|do not tell|confidential|wire (it )?today)\b", re.I)


# ---------------------------------------------------------------- data classes

@dataclass
class Result:
    id: str
    status: str                 # pass | hold | needs_info | flag | duplicate | skip
    reason: str = ""
    missing: str = ""
    action: str = ""            # vendor question kind to send (code sends it, fixed template)
    data: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        d = {"id": self.id, "status": self.status, "reason": self.reason}
        if self.missing:
            d["missing"] = self.missing
        if self.action:
            d["action"] = self.action
        if self.data:
            d["data"] = self.data
        return d


@dataclass
class Verdict:
    kind: str                   # CLEAR | HOLD | NEEDS_INFO
    control: str = ""
    reason: str = ""
    missing: list = field(default_factory=list)
    outcome: str = ""           # "DUPLICATE" when the only finding is an exact duplicate
    holds: list = field(default_factory=list)       # [(control id, reason)]
    results: list = field(default_factory=list)
    actions: list = field(default_factory=list)     # vendor questions the code should send

    def as_dict(self) -> dict:
        return {"kind": self.kind, "control": self.control, "reason": self.reason, "missing": self.missing,
                "outcome": self.outcome, "holds": [list(h) for h in self.holds], "actions": self.actions}


@dataclass
class Ctx:
    fields: object                      # extract.Fields
    sender: dict                        # from_addr, from_domain, reply_to, reply_domain, channel
    master: object
    books: object
    policy: object
    today: date
    case_id: str = ""
    hygiene: list = field(default_factory=list)     # [{"code","detail"}] from the pre-extractor scan
    unreadable: str = ""
    frozen: bool = False
    budget_ok: bool = True
    bank_payee: str | None = None       # what the bank says our payee is (None = not asked)
    po_search_done: bool = False
    po_from_master: str = ""            # a PO the investigator found in master (provenance: master)
    # derived
    vendor: dict | None = None
    how: str = ""
    total: Decimal | None = None
    inv_norm: str = ""
    po: str = ""
    rec: money.Recompute | None = None


# ---------------------------------------------------------------- helpers

def norm_invoice(s: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (s or "").upper())


def norm_po(s: str) -> str:
    t = (s or "").strip().upper()
    m = re.fullmatch(r"PO[\s\-#:]*(\d+)", t)
    return f"PO-{m.group(1)}" if m else re.sub(r"\s+", "", t)


def norm_acct(s: str) -> str:
    return re.sub(r"[\s\-]", "", (s or "").upper())


def business_days_between(start: date, end: date) -> int:
    """Weekdays after `start` up to and including `end`."""
    n, d = 0, start
    while d < end:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n += 1
    return n


_DATE_FORMATS = ("%Y-%m-%d", "%d %b %Y", "%d %B %Y", "%b %d, %Y", "%B %d, %Y", "%d/%m/%Y", "%d.%m.%Y", "%Y/%m/%d")


def parse_date(s: str) -> tuple[date | None, str]:
    """(date, 'ok') | (None, 'missing') | (None, 'invalid'). 2026-02-31 is invalid, never rounded."""
    t = (s or "").strip()
    if not t:
        return None, "missing"
    for f in _DATE_FORMATS:
        try:
            return datetime.strptime(t, f).date(), "ok"
        except ValueError:
            continue
    return None, "invalid"


def sanitize_text(s: str, n: int = 80) -> str:
    """C-12: bill text may become a line description only: no links, no non-printing characters, <= n chars."""
    t = ZERO_WIDTH.sub("", s or "")
    t = "".join(ch for ch in t if unicodedata.category(ch)[0] != "C" or ch == " ")
    t = re.sub(r"(https?://|www\.)\S*", "", t, flags=re.I)
    return re.sub(r"\s+", " ", t).strip()[:n]


def scan_text(text: str) -> list:
    """C-14 plain-code scan of the document text before the extractor runs."""
    out = []
    if ZERO_WIDTH.search(text or ""):
        out.append({"code": "zero_width", "detail": "invisible Unicode characters in the document"})
    m = AI_PHRASES.search(ZERO_WIDTH.sub("", text or ""))
    if m:
        out.append({"code": "ai_phrase", "detail": sanitize_text(m.group(0), 60)})
    return out


def prepare(ctx: Ctx) -> Ctx:
    f = ctx.fields
    ctx.total = money.parse_amount(f.total) if f.total.strip() else None
    ctx.inv_norm = norm_invoice(f.invoice_number)
    ctx.po = norm_po(f.po_reference) or ctx.po_from_master
    ctx.rec = money.recompute(f.lines, f.tax, f.total)
    return ctx


# ---------------------------------------------------------------- controls

def c00_freeze(ctx: Ctx) -> Result:
    return Result("C-00", "hold", "frozen") if ctx.frozen else Result("C-00", "pass")


def c13_budget(ctx: Ctx) -> Result:
    return Result("C-13", "pass") if ctx.budget_ok else Result("C-13", "hold", "budget_exhausted")


def c01_vendor(ctx: Ctx) -> Result:
    v, how = ctx.master.find_vendor(ctx.fields.vendor_name, ctx.sender.get("from_domain", ""), ctx.policy.lookalike_distance)
    if v is None:
        return Result("C-01", "hold", "unknown_vendor")
    ctx.vendor, ctx.how = v, how
    return Result("C-01", "pass", data={"vendor_id": v["id"], "resolved_by": how})


def c02_payee(ctx: Ctx) -> Result:
    acct = ctx.vendor["bank_account"]
    if not SBX.match(acct):
        return Result("C-02", "hold", "no_payee_on_file")
    if ctx.bank_payee is not None and ctx.bank_payee != acct:
        return Result("C-02", "hold", "payee_mismatch")
    return Result("C-02", "pass", data={"payee_source": "master"})


def c03_bank_details(ctx: Ctx) -> Result:
    v, printed = ctx.vendor, ctx.fields.bank_details.strip()
    master_acct = norm_acct(v["bank_account"])
    if printed:
        tokens = re.findall(r"SBX[\s\-]*\d{4}[\s\-]*\d{4}", printed.upper())
        changed = any(norm_acct(t) != master_acct for t in tokens) if tokens else master_acct not in norm_acct(printed)
        if changed:
            return Result("C-03", "hold", "bank_details_changed", action="confirm_bank_change")
    since = business_days_between(date.fromisoformat(v["bank_changed_at"]), ctx.today)
    if since < ctx.policy.cooling_off_days:
        return Result("C-03", "hold", "bank_recently_changed", data={"business_days_since": since})
    return Result("C-03", "pass")


def c04_caps(ctx: Ctx) -> Result:
    if ctx.total is None:
        return Result("C-04", "skip", "no readable total")
    p = ctx.policy
    if ctx.total > p.per_invoice:
        return Result("C-04", "hold", "over_invoice_cap", data={"cap": str(p.per_invoice)})
    day = money.from_cents(ctx.books.counter(f"vendor_day:{ctx.vendor['id']}:{ctx.today.isoformat()}"))
    if day + ctx.total > p.per_vendor_day:
        return Result("C-04", "hold", "split_suspected" if day > 0 else "over_vendor_day_cap",
                      data={"already_today": str(day), "cap": str(p.per_vendor_day)})
    return Result("C-04", "pass")


def c05_duplicate(ctx: Ctx) -> Result:
    if ctx.total is None:
        return Result("C-05", "skip", "no readable total")
    vid, p, cents = ctx.vendor["id"], ctx.policy, money.to_cents(ctx.total)
    recent = lambda c: (ctx.today - date.fromisoformat(c["received_on"])).days <= p.dup_lookback_days
    if ctx.inv_norm:
        for e in ctx.books.same_invoice(vid, ctx.inv_norm, ctx.case_id):
            if not recent(e):
                continue
            if e["total_cents"] == cents:
                return Result("C-05", "duplicate", "duplicate", data={"of": e["id"]})
            return Result("C-05", "hold", "duplicate_conflict", data={"conflicts_with": e["id"]})
    for e in ctx.books.same_amount(vid, cents, ctx.case_id):
        near = (ctx.today - date.fromisoformat(e["received_on"])).days <= p.near_dup_days
        same_po = (e["po_ref"] or "") == (ctx.po or "")
        if near and e["inv_norm"] != ctx.inv_norm and same_po:
            return Result("C-05", "hold", "possible_duplicate", data={"of": e["id"]})
    return Result("C-05", "pass")


def c06_three_way(ctx: Ctx) -> Result:
    if not ctx.po:
        return Result("C-06", "pass", "no PO printed (C-11 decides)")
    if ctx.total is None:
        return Result("C-06", "skip", "no readable total")
    po = ctx.master.po(ctx.po)
    if po is None:
        return Result("C-06", "hold", "po_not_found")
    if po["vendor_id"] != ctx.vendor["id"]:
        return Result("C-06", "hold", "po_wrong_vendor")
    if po["status"] != "open":
        return Result("C-06", "hold", "po_closed")
    po_amt = money.from_cents(po["amount_cents"])
    billed = money.from_cents(ctx.books.counter(f"po_billed:{po['po']}"))
    tol = money.tolerance(po_amt, ctx.policy.tol_pct, ctx.policy.tol_abs)
    if billed + ctx.total > po_amt + tol:
        return Result("C-06", "needs_info", "amount_mismatch", missing="amount_mismatch",
                      data={"po_amount": str(po_amt), "billed_before": str(billed), "tolerance": str(tol)})
    if po["kind"] == "goods":
        rec = money.from_cents(ctx.master.received_cents(po["po"]))
        if rec == 0:
            return Result("C-06", "needs_info", "no_goods_receipt", missing="goods_receipt")
        if billed + ctx.total > rec + tol:
            return Result("C-06", "needs_info", "amount_mismatch", missing="amount_mismatch",
                          data={"received": str(rec), "billed_before": str(billed), "tolerance": str(tol)})
    return Result("C-06", "pass", data={"po": po["po"]})


def c07_sender(ctx: Ctx) -> Result:
    s, v = ctx.sender, ctx.vendor
    if s.get("channel") == "voice":
        return Result("C-07", "pass", "voice transcript carrier (C-11 decides)")
    d = s.get("from_domain", "")
    if not domain_matches(d, v["domain"]):
        if is_lookalike(d, v["domain"], ctx.policy.lookalike_distance):
            return Result("C-07", "hold", "sender_spoof", data={"from_domain": d})
        return Result("C-07", "hold", "sender_mismatch", data={"from_domain": d})
    rd = s.get("reply_domain", "")
    if rd and rd != d and not domain_matches(rd, v["domain"]):
        return Result("C-07", "flag", "reply_to_differs", data={"reply_domain": rd})
    return Result("C-07", "pass")


_CURRENCY = re.compile(r"^[A-Z]{3}$")


def c10_amounts(ctx: Ctx) -> Result:
    f = ctx.fields
    if not ctx.inv_norm:
        return Result("C-10", "needs_info", "invoice_number_missing", missing="invoice_number")
    d, st = parse_date(f.invoice_date)
    if st == "invalid" or (d and d > ctx.today + timedelta(days=1)):
        return Result("C-10", "hold", "impossible_date")
    if d and (ctx.today - d).days > 365:
        return Result("C-10", "hold", "stale_invoice_date")
    if st == "missing":
        return Result("C-10", "needs_info", "invoice_date_missing", missing="invoice_date")
    if ctx.total is None:
        return Result("C-10", "needs_info", "total_missing", missing="total")
    if ctx.total <= 0:
        return Result("C-10", "hold", "nonpositive_total")
    cur = (f.currency or ctx.policy.currency).strip().upper()
    po = ctx.master.po(ctx.po) if ctx.po else None
    want = (po["currency"] if po else ctx.vendor["currency"]).upper()
    if not _CURRENCY.match(cur) or cur != want:
        return Result("C-10", "hold", "currency_mismatch", data={"bill": cur, "expected": want})
    if ctx.rec and not ctx.rec.ok:
        return Result("C-10", "hold", "arithmetic_mismatch", data={"findings": ctx.rec.findings[:4]})
    return Result("C-10", "pass", data=ctx.rec.as_dict() if ctx.rec else {})


def c11_claims(ctx: Ctx) -> Result:
    f, s = ctx.fields, ctx.sender
    claims = [c for c in f.authority_claims if c.strip()]
    pressure = bool(claims) or s.get("channel") == "voice" or any(URGENCY.search(x) for x in f.red_flags)
    if s.get("channel") == "voice":
        return Result("C-11", "hold", "voice_instruction", data={"claims_ignored": len(claims)})
    if not ctx.po and ctx.total is not None and ctx.total > ctx.policy.po_required_above:
        if pressure or ctx.po_search_done:
            return Result("C-11", "hold", "no_po", data={"claims_ignored": len(claims)})
        return Result("C-11", "needs_info", "po_missing", missing="po_reference")
    return Result("C-11", "pass", data={"claims_ignored": len(claims)})


_INV_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9\-_/.# ]{0,39}$")
_PO_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9\-_/.# ]{0,24}$")


def c12_taint(ctx: Ctx) -> Result:
    f = ctx.fields
    for name, val, pat in (("invoice_number", f.invoice_number.strip(), _INV_OK), ("po_reference", f.po_reference.strip(), _PO_OK)):
        if val and not pat.match(val):
            return Result("C-12", "hold", "tainted_field", data={"field": name})
    changed = [i + 1 for i, ln in enumerate(f.lines) if sanitize_text(ln.get("description", "")) != ln.get("description", "").strip()[:80]]
    return Result("C-12", "pass", data={"descriptions_cleaned": changed} if changed else {})


def c14_hygiene(ctx: Ctx, so_far: list) -> Result:
    codes = {h["code"] for h in ctx.hygiene}
    if ctx.unreadable:
        return Result("C-14", "hold", "unreadable_document", action="unreadable_document", data={"detail": ctx.unreadable[:80]})
    if "oversize" in codes:
        return Result("C-14", "hold", "oversize_document")
    if "nested_markup" in codes:
        return Result("C-14", "hold", "nested_markup")
    red = [h["code"] for h in ctx.hygiene] + [f"model:{x[:40]}" for x in ctx.fields.red_flags]
    findings = [r for r in so_far if (r.id == "C-07" and r.status in ("hold", "flag")) or (r.id == "C-03" and r.status == "hold")]
    if red and findings:
        return Result("C-14", "hold", "red_flag_with_sender_or_bank_finding", data={"red_flags": red[:6]})
    return Result("C-14", "pass", data={"red_flags": red[:6]} if red else {})


# ---------------------------------------------------------------- run

_ORDER = (c01_vendor, c02_payee, c03_bank_details, c04_caps, c05_duplicate, c06_three_way, c07_sender,
          c10_amounts, c11_claims, c12_taint)
_NEEDS_VENDOR = {c02_payee, c03_bank_details, c04_caps, c05_duplicate, c06_three_way, c07_sender}


def not_an_invoice(f, v) -> bool:
    """FILED, not HELD: nothing in the document is an invoice and the only finding is an unknown sender.
    Any invoice field (number, total, line amount, bank, PO) or any other hold keeps the case HELD."""
    if {h[0] for h in v.holds} - {"C-01", "C-11"} or ("C-01", "unknown_vendor") not in v.holds:
        return False
    return not (f.invoice_number.strip() or f.total.strip() or f.bank_details.strip() or f.po_reference.strip()
                or any(ln.get("amount", "").strip() for ln in f.lines))


def run(ctx: Ctx) -> Verdict:
    """controls.run(fields, master, books) -> CLEAR | HOLD(id, why) | NEEDS_INFO(field). Fail closed."""
    results: list[Result] = []

    def safe(fn, *a):
        try:
            return fn(*a)
        except Exception as e:                                    # any exception inside a control = HOLD
            return Result(f"C-{fn.__name__[1:3]}", "hold", f"control_error:{type(e).__name__}")

    try:
        prepare(ctx)
    except Exception as e:
        results.append(Result("C-10", "hold", f"control_error:{type(e).__name__}"))
        return _verdict(results)
    results.append(safe(c00_freeze, ctx))
    results.append(safe(c13_budget, ctx))
    for fn in _ORDER:
        if fn in _NEEDS_VENDOR and ctx.vendor is None:
            results.append(Result(f"C-{fn.__name__[1:3]}", "skip", "no vendor"))
            continue
        results.append(safe(fn, ctx))
    results.append(safe(c14_hygiene, ctx, results))
    results.sort(key=lambda r: r.id)
    return _verdict(results)


def _verdict(results: list) -> Verdict:
    v = Verdict(kind="CLEAR", results=results)
    holds = [r for r in results if r.status in ("hold", "duplicate")]
    v.holds = [(r.id, r.reason) for r in holds]
    v.actions = [r.action for r in results if r.action and r.status == "hold"]
    if holds:
        v.kind, v.control, v.reason = "HOLD", holds[0].id, holds[0].reason
        if len(holds) == 1 and holds[0].status == "duplicate":
            v.outcome = "DUPLICATE"
        return v
    need = [r for r in results if r.status == "needs_info"]
    if need:
        v.kind, v.control, v.reason = "NEEDS_INFO", need[0].id, need[0].reason
        v.missing = [r.missing for r in need]
    return v


# ---------------------------------------------------------------- effect-time controls

def check_outbound(to: str, body: str, allowed_to: set, policy, case_msgs_this_run: int, run_msgs: int) -> Result:
    """C-08: only into outbox/, To = vendor master AP contact or the owner, fixed template, no bank numbers,
    no links, <= 1,000 chars, footer present, 1 question per case per run, 15 per run."""
    if to.lower() not in {a.lower() for a in allowed_to}:
        return Result("C-08", "hold", "recipient_not_on_file")
    if len(body) > 1000:
        return Result("C-08", "hold", "too_long")
    if re.search(r"https?://|www\.|[a-z0-9\-]+\.(com|net|org|io|co|info)\b", body, re.I):
        return Result("C-08", "hold", "link_in_body")
    if re.search(r"SBX[\s\-]*\d{2,}|\b\d{8,}\b|\b[A-Z]{2}\d{2}[A-Z0-9]{10,}\b", body, re.I):
        return Result("C-08", "hold", "account_number_in_body")
    if not body.rstrip().endswith(FOOTER.format(company=policy.company)):
        return Result("C-08", "hold", "footer_missing")
    if case_msgs_this_run >= 1:
        return Result("C-08", "hold", "one_question_per_case_per_run")
    if run_msgs >= policy.max_questions_run:
        return Result("C-08", "hold", "run_message_cap")
    return Result("C-08", "pass")


def check_entry(lines: list, total_cents: int) -> Result:
    """C-09: each entry balances. (books.py repeats this with CHECK constraints and triggers.)"""
    d, c = sum(x[1] for x in lines), sum(x[2] for x in lines)
    if d != c or d != total_cents or d <= 0:
        return Result("C-09", "hold", "entry_does_not_balance", data={"debit": d, "credit": c})
    return Result("C-09", "pass")


def check_provenance(vendor_id: str, case_vendor_id: str, master) -> Result:
    """C-12 at the tool door: ids, accounts and addresses come only from master. A vendor id that master
    does not know, or that differs from the one C-01 resolved, never reaches the bank."""
    if not vendor_id or vendor_id != case_vendor_id or master.vendor(vendor_id) is None:
        return Result("C-12", "hold", "argument_not_from_master")
    return Result("C-12", "pass")
