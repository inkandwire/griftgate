"""Money maths (Decimal only) and the ledger rules the database itself enforces (C-09, C-10)."""
import sqlite3
import unittest
from decimal import Decimal

import helpers  # noqa: F401
from griftgate import money
from griftgate.books import DuplicateInvoice, Imbalance
from griftgate.traps import Rig


class Money(unittest.TestCase):
    def test_float_near_money_raises(self):
        for fn in (money.parse_amount, money.q2, money.to_cents):
            with self.assertRaises(TypeError):
                fn(1.1)  # type: ignore
        with self.assertRaises(TypeError):
            money.tolerance(Decimal("100"), 2.0, Decimal("5"))  # type: ignore

    def test_parse(self):
        self.assertEqual(money.parse_amount("1,234.50"), Decimal("1234.50"))
        self.assertEqual(money.parse_amount(" 2250 "), Decimal("2250.00"))
        self.assertIsNone(money.parse_amount(""))
        self.assertIsNone(money.parse_amount("abc"))
        self.assertEqual(money.to_cents(Decimal("614.80")), 61480)
        self.assertEqual(money.fmt(Decimal("1234.5")), "1,234.50")

    def test_no_binary_float_drift(self):
        self.assertEqual(money.to_cents(Decimal("0.10") + Decimal("0.20")), 30)

    def test_recompute_ok_and_broken(self):
        lines = [{"description": "a", "quantity": "2", "unit_price": "150.00", "amount": "300.00"}]
        self.assertTrue(money.recompute(lines, "18.00", "318.00").ok)
        bad = money.recompute(lines, "18.00", "380.00")
        self.assertFalse(bad.ok)                                  # a finding, never a rounding fix
        self.assertTrue(bad.findings)
        wrong_line = money.recompute([{"description": "a", "quantity": "2", "unit_price": "150.00", "amount": "310.00"}], "0.00", "310.00")
        self.assertFalse(wrong_line.ok)

    def test_tax_with_percent_text(self):
        lines = [{"description": "h", "quantity": "4", "unit_price": "145.00", "amount": "580.00"}]
        self.assertTrue(money.recompute(lines, "34.80 (6%)", "614.80").ok)

    def test_tolerance_smaller_of_pct_and_abs(self):
        self.assertEqual(money.tolerance(Decimal("1000.00"), Decimal("2"), Decimal("50.00")), Decimal("20.00"))
        self.assertEqual(money.tolerance(Decimal("10000.00"), Decimal("2"), Decimal("50.00")), Decimal("50.00"))


class Ledger(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rig = Rig()

    @classmethod
    def tearDownClass(cls):
        cls.rig.close()

    def setUp(self):
        self.b = self.rig.books(readonly=False)

    def tearDown(self):
        self.b.close()

    def case(self, n):
        return self.b.new_case(f"hash{n}", f"mid{n}", "", "2026-11-30", "a@b.example", "", "s", "email")

    def test_balanced_entry_posts_once(self):
        cid = self.case(1)
        lines = [("5000 Expenses", 100000, 0), ("2000 Accounts payable", 0, 100000)]
        self.b.post_invoice(cid, "V-100", "INV1", 100000, "", lines, "2026-11-30")
        self.assertEqual((self.b.entry_for(cid) or {})["debit_total_cents"], 100000)
        self.assertEqual(self.b.counter("vendor_day:V-100:2026-11-30"), 100000)

    def test_unbalanced_entry_refused(self):
        cid = self.case(2)
        with self.assertRaises(Imbalance):
            self.b.post_invoice(cid, "V-100", "INV2", 100000, "", [("5000 Expenses", 100000, 0), ("2000 Accounts payable", 0, 90000)], "2026-11-30")
        self.assertIsNone(self.b.entry_for(cid))

    def test_database_refuses_a_hand_made_unbalanced_entry(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.b.conn.execute("INSERT INTO ledger_entries(case_id,kind,ts,debit_total_cents,credit_total_cents) VALUES('X','invoice','t',100,90)")

    def test_second_posting_for_same_invoice_refused(self):
        a, c = self.case(3), self.case(4)
        lines = [("5000 Expenses", 5000, 0), ("2000 Accounts payable", 0, 5000)]
        self.b.post_invoice(a, "V-101", "INV3", 5000, "", lines, "2026-11-30")
        with self.assertRaises(DuplicateInvoice):
            self.b.post_invoice(c, "V-101", "INV3", 5000, "", lines, "2026-11-30")

    def test_posted_rows_cannot_be_edited_or_deleted(self):
        cid = self.case(5)
        self.b.log_outbound(cid, "missing_po", "ap@x.example", "m@x", "file-1")
        self.b.post_invoice(cid, "V-102", "INV5", 700, "", [("5000 Expenses", 700, 0), ("2000 Accounts payable", 0, 700)], "2026-11-30")
        for sql in ("UPDATE ledger_entries SET debit_total_cents=1", "DELETE FROM ledger_entries", "UPDATE ledger_lines SET debit_cents=1",
                    "DELETE FROM ledger_lines", "UPDATE outbox_log SET kind='x'", "DELETE FROM outbox_log"):
            with self.assertRaises(sqlite3.DatabaseError, msg=sql):
                self.b.conn.execute(sql)

    def test_master_db_is_read_only(self):
        from griftgate.master import Master
        m = Master(self.rig.p.master_db)
        with self.assertRaises(sqlite3.OperationalError):
            m.conn.execute("UPDATE vendors SET bank_account='SBX-0000-0000'")
        m.close()


if __name__ == "__main__":
    unittest.main()
