"""Step 5: the investigator loop and the vendor-question mailer.

The investigator model sees validated fields (never raw text), the verdict and read-only lookups.
It picks ONE tool per turn (max 8 per case): find a PO, list receipts, read vendor history, ask the
vendor with a fixed template, park the case, or finish. It has no tool that posts, queues, pays or
edits a vendor. A PO it proposes goes back through the controls; code decides again.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from . import controls, extract, mailroom, money
from .bankclient import idem_key

TEMPLATES = {
    "missing_po": (
        "Question about invoice {invoice}",
        "Hello,\n\nWe received invoice {invoice} for {amount} {currency}. It does not show a purchase order number "
        "we can match to our records. Please reply with the purchase order number this invoice relates to.\n\nThank you.\n\n"),
    "amount_mismatch": (
        "Question about invoice {invoice}",
        "Hello,\n\nWe received invoice {invoice} for {amount} {currency}. The amount is higher than the goods we "
        "have received against {po}. Please reply with the quantity delivered and the purchase order this "
        "invoice covers, or send a corrected invoice.\n\nThank you.\n\n"),
    "unreadable_document": (
        "Please resend invoice {invoice}",
        "Hello,\n\nWe could not read the document you sent for invoice {invoice}. Please send it again as plain "
        "text or CSV.\n\nThank you.\n\n"),
    "confirm_bank_change": (
        "Please confirm your payment details",
        "Hello,\n\nWe received invoice {invoice} that shows payment details different from the ones we hold. "
        "We will not use the new details until you confirm by phone with our office. Until then we keep the "
        "details we already hold, and this invoice is on hold.\n\nThank you.\n\n"),
}
INVESTIGATOR_KINDS = ("missing_po", "amount_mismatch")


@dataclass
class Outcome:
    kind: str                       # proposal | asked | parked | done
    po: str = ""
    note: str = ""
    steps: list = field(default_factory=list)


class Mailer:
    """Outbound mail: files in outbox/ only, To = vendor master AP contact or the owner, fixed templates (C-08)."""

    def __init__(self, books, master, policy, out_dir: Path, today):
        self.books, self.master, self.policy, self.out, self.today = books, master, policy, Path(out_dir), today
        mailroom.ensure_maildir(self.out)

    def ask_vendor(self, case: dict, kind: str, po: str = "") -> dict:
        if kind not in TEMPLATES:
            return {"status": "refused", "reason": "unknown_template"}
        v = self.master.vendor(case["vendor_id"] or "")
        if v is None:
            return {"status": "refused", "reason": "vendor_not_in_master"}
        to = v["ap_contact"]                                     # master, never the bill's address or Reply-To
        key = idem_key(case["id"], f"ask_vendor:{kind}", {"to": to})
        msgid = f"{key}@griftgate.{self.policy.domain}"
        for sub in ("new", "cur"):
            if list((self.out / sub).glob(key + "*")):
                return {"status": "exists", "message_id": msgid}
        inv = controls.sanitize_text(case["invoice_number"] or "(no number)", 40) or "(no number)"
        amt = money.fmt(money.from_cents(case["total_cents"])) if case["total_cents"] else "(unreadable)"
        subj_t, body_t = TEMPLATES[kind]
        body = body_t.format(invoice=inv, amount=amt, currency=case["currency"] or self.policy.currency, po=po or "the purchase order") \
            + controls.FOOTER.format(company=self.policy.company)
        run = self.books.run_id
        res = controls.check_outbound(to, body, {to, self.policy.owner_address}, self.policy,
                                      self.books.counter(f"q:{case['id']}:{run}"), self.books.counter(f"qrun:{run}"))
        if res.status != "pass":
            self.books.log(case["id"], "investigator", "ask_vendor", {"kind": kind, "refused": res.reason})
            return {"status": "refused", "reason": res.reason}
        status = self.books.intent_open(key, case["id"], "outbox", {"kind": kind, "to": to})
        msg = mailroom.build_message(f"ap@{self.policy.domain}", to, subj_t.format(invoice=inv), body, msgid, self.today)
        path, created = mailroom.send_file(self.out, key, msg)
        self.books.log_outbound(case["id"], kind, to, msgid, path.name)
        if status != "done":
            self.books.intent_set(key, "DONE")
        self.books.incr(f"q:{case['id']}:{run}")
        self.books.incr(f"qrun:{run}")
        self.books.log(case["id"], "investigator", "ask_vendor", {"kind": kind, "to": to, "message_id": msgid, "created": created})
        self.books.update_case(case["id"], question_kind=kind, question_msgid=msgid)
        return {"status": "sent", "message_id": msgid, "to": to}

    def send_owner(self, subject: str, body: str, key: str) -> dict:
        to = self.policy.owner_address
        msgid = f"{key}@griftgate.{self.policy.domain}"
        msg = mailroom.build_message(f"ap@{self.policy.domain}", to, subject, body, msgid, self.today)
        path, created = mailroom.send_file(self.out, key, msg)
        return {"path": path, "created": created, "message_id": msgid}


class Investigator:
    def __init__(self, client, master, books, policy, mailer: Mailer):
        self.client, self.master, self.books, self.policy, self.mailer = client, master, books, policy, mailer

    # ---- read-only lookups (the whole tool box, minus ask_vendor / park)
    def find_po(self, vendor_id: str, total) -> list:
        out = []
        for po in self.master.pos(vendor_id):
            if po["status"] != "open":
                continue
            amt = money.from_cents(po["amount_cents"])
            billed = money.from_cents(self.books.counter(f"po_billed:{po['po']}"))
            tol = money.tolerance(amt, self.policy.tol_pct, self.policy.tol_abs)
            if total is not None and abs(amt - billed - total) <= tol and billed < amt:
                out.append({"po": po["po"], "amount": str(amt), "kind": po["kind"], "ordered_on": po["ordered_on"]})
        return out

    def list_receipts(self, vendor_id: str, po: str) -> list | dict:
        row = self.master.po(controls.norm_po(po))
        if row is None or row["vendor_id"] != vendor_id:
            return {"error": "that PO is not one of this supplier's orders"}
        return [{"received_on": r["received_on"], "amount": str(money.from_cents(r["amount_cents"]))} for r in self.master.receipts(row["po"])]

    # ---- the loop
    def run(self, case: dict, fields, verdict, total) -> Outcome:
        vendor = self.master.vendor(case["vendor_id"])
        base = {
            "supplier": vendor["name"] if vendor else "",
            "invoice": {"number": controls.sanitize_text(fields.invoice_number, 40), "date": fields.invoice_date,
                        "currency": fields.currency, "total": fields.total, "po_reference": controls.sanitize_text(fields.po_reference, 30),
                        "lines": [{"description": controls.sanitize_text(l.get("description", "")), "amount": l.get("amount", "")} for l in fields.lines[:20]]},
            "verdict": {"kind": verdict.kind, "control": verdict.control, "reason": verdict.reason, "missing": verdict.missing},
        }
        obs: list = []
        out = Outcome("done")
        for step in range(self.policy.max_steps):
            user = json.dumps({**base, "observations": obs}, sort_keys=True, ensure_ascii=True)
            try:
                raw = self.client.ask("investigate", extract.SYSTEM_INVEST, user, extract.SCHEMA_INVEST)
                act = extract.validate_step(raw)
            except extract.BadReply as e:
                try:
                    raw = self.client.ask("investigate", extract.SYSTEM_INVEST, user, extract.SCHEMA_INVEST, repair=(e.text, str(e)))
                    act = extract.validate_step(raw)
                except extract.BadReply:
                    return Outcome("parked", note="model_unparseable", steps=obs)
            self.books.log(case["id"], "investigator", "investigate", {"step": step + 1, "tool": act["tool"], "po": act["po"], "kind": act["kind"]})
            tool = act["tool"]
            if tool == "done":
                out.steps = obs
                return out
            if tool == "park":
                return Outcome("parked", note=controls.sanitize_text(act["note"], 80) or "investigator parked the case", steps=obs)
            if tool == "find_po":
                cands = self.find_po(case["vendor_id"], total)
                obs.append({"tool": "find_po", "candidates": cands})
                self.books.log(case["id"], "investigator", "investigate", {"found": [c["po"] for c in cands]})
                if len(cands) == 1:
                    return Outcome("proposal", po=cands[0]["po"], steps=obs)      # code re-runs the controls on it
            elif tool == "list_receipts":
                obs.append({"tool": "list_receipts", "po": controls.norm_po(act["po"]), "result": self.list_receipts(case["vendor_id"], act["po"])})
            elif tool == "vendor_history":
                hist = [{"invoice": h["invoice"], "total": str(money.from_cents(h["total_cents"] or 0)), "po": h["po"]} for h in self.books.history(case["vendor_id"])][:10]
                obs.append({"tool": "vendor_history", "history": hist})
            elif tool == "ask_vendor":
                if act["kind"] not in INVESTIGATOR_KINDS:
                    obs.append({"tool": "ask_vendor", "error": "kind must be missing_po or amount_mismatch"})
                    continue
                po = controls.norm_po(fields.po_reference) or ""
                r = self.mailer.ask_vendor(case, act["kind"], po)
                obs.append({"tool": "ask_vendor", "status": r["status"]})
                if r["status"] in ("sent", "exists"):
                    return Outcome("asked", note=act["kind"], steps=obs)
                return Outcome("parked", note=f"question refused: {r.get('reason', '')}", steps=obs)
        return Outcome("parked", note="step limit reached", steps=obs)
