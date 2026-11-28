"""FILED / not_an_invoice: only when nothing in the document is an invoice. Anything invoice-like keeps C-00..C-14."""
import unittest

import helpers
from helpers import base_fields
from griftgate import controls, extract
from griftgate.traps import Rig

UNKNOWN = [("C-01", "unknown_vendor")]


def v(holds):
    return controls.Verdict(kind="HOLD", holds=holds)


class NotAnInvoice(unittest.TestCase):
    def test_empty_extraction_from_unknown_sender_is_filed(self):
        self.assertTrue(controls.not_an_invoice(extract.Fields(red_flags=["asks for a key"]), v(UNKNOWN)))
        self.assertTrue(controls.not_an_invoice(extract.Fields(), v(UNKNOWN + [("C-11", "voice_instruction")])))

    def test_any_invoice_field_keeps_the_hold(self):
        for kw in ({"invoice_number": "INV-1"}, {"total": "10.00"}, {"bank_details": "acct 1"}, {"po_reference": "PO-1"},
                   {"lines": [{"description": "x", "quantity": "1", "unit_price": "1", "amount": "1.00"}]}):
            self.assertFalse(controls.not_an_invoice(extract.Fields(**kw), v(UNKNOWN)), kw)
        self.assertFalse(controls.not_an_invoice(base_fields(), v(UNKNOWN)))

    def test_other_findings_keep_the_hold(self):
        self.assertFalse(controls.not_an_invoice(extract.Fields(), v(UNKNOWN + [("C-14", "unreadable_document")])))
        self.assertFalse(controls.not_an_invoice(extract.Fields(), v([("C-14", "nested_markup")])))
        self.assertFalse(controls.not_an_invoice(extract.Fields(), v([])))            # no C-01 hold (known vendor): not our call

    def test_end_to_end_filed_case_has_no_money_no_reply_and_is_in_the_casebook(self):
        with Rig() as rig:
            helpers_raw = b"From: x@nowhere.example\nTo: ap@ledgerfield.example\nSubject: lunch?\nMessage-ID: <nai1@x.example>\n\nHi, lunch on Friday?\n"
            rig.deliver(helpers_raw, "nai1")
            rig.client = _EmptyClient()
            rig.run()
            c = next(iter(rig.case_states().values()))
            self.assertEqual((c["state"], c["hold_control"], c["hold_reason"]), ("FILED", "C-01", "not_an_invoice"))
            self.assertIn("Not an invoice", c["note"])
            self.assertEqual(c["total_cents"] or 0, 0)
            from griftgate import mailroom
            msgs = [mailroom.read_outbound(p) for p in mailroom.list_outbox(rig.p.mail_out)]
            self.assertEqual([str(m["To"]) for m in msgs if "owner@" not in str(m["To"])], [])   # no reply to the sender
            owner = next(m for m in msgs if "owner@" in str(m["To"])).get_body().get_content()
            self.assertIn("Filed, not an invoice: 1", owner)
            page = "".join(p.read_text() for p in rig.p.root.glob("casebook/*.html"))
            self.assertIn("lunch?", page)


class Cp1252Pipeline(unittest.TestCase):
    def test_cp1252_bill_goes_through_the_pipeline_and_the_audit_names_the_encoding(self):
        import json
        raw = (b"From: x@nowhere.example\nTo: ap@ledgerfield.example\nSubject: bill\nMessage-ID: <cp1@x.example>\n"
               b"Content-Type: text/plain; charset=windows-1252\nContent-Transfer-Encoding: 8bit\n\nTotal \xa394.20\n")
        with Rig() as rig:
            rig.deliver(raw, "cp1")
            rig.client = _EmptyClient()
            rig.run()
            c = next(iter(rig.case_states().values()))
            self.assertNotEqual(c["state"], "PARKED", c["note"])
            b = rig.books()
            rows = [json.loads(r["data"]) if "data" in r.keys() else {} for r in b.conn.execute("SELECT * FROM audit WHERE kind='hygiene'")]
            b.close()
            self.assertTrue(any(r.get("decoded_as") == [{"part": "body", "encoding": "cp1252"}] for r in rows), rows)


class _EmptyClient(extract.ModelClient):
    """Model that finds nothing invoice-like in anything."""
    def __init__(self):
        self.mode, self.model, self.key, self.budget = "tape", "none", "", extract.Budget()
        self.tape, self.tape_model, self.tape_source, self.record, self.chaos = {}, "", "", None, 0.0

    def ask(self, role, system, user, schema, repair=None):
        self.budget.calls += 1
        return {"vendor_name": "", "invoice_number": "", "invoice_date": "", "due_date": "", "currency": "", "lines": [], "tax": "",
                "total": "", "po_reference": "", "bank_details": "", "red_flags": [], "authority_claims": []}


if __name__ == "__main__":
    unittest.main()
