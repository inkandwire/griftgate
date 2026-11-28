import unittest

from griftgate import casebook


class ExplainTests(unittest.TestCase):
    def test_bank_detail_holds_are_not_called_bank_limit_refusals(self):
        for r in ("bank_details_changed", "bank_recently_changed"):
            self.assertNotIn("limit", casebook.explain("C-03", r))
        self.assertIn("differ", casebook.explain("C-03", "bank_details_changed"))

    def test_bank_limit_refusal_keeps_its_text(self):
        self.assertEqual(casebook.explain("C-09", "bank_cap_exceeded"), "The bank's own limit refused the line.")


if __name__ == "__main__":
    unittest.main()
