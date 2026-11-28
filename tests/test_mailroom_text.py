import unittest
from email.message import EmailMessage

from griftgate import mailroom


def _mail(name: str, data: bytes, sub: str = "plain") -> bytes:
    m = EmailMessage()
    m["From"], m["To"], m["Subject"], m["Message-ID"] = "a@vendor.example", "ap@ledgerfield.example", "doc", "<t1@x.example>"
    m.set_content("see attached")
    m.add_attachment(data, maintype="text", subtype=sub, filename=name)
    return bytes(m)


class TextAttachments(unittest.TestCase):
    def test_md_json_ics_are_read_as_text(self):
        for name in ("a.md", "a.json", "a.log", "a.ics"):
            p = mailroom.parse(_mail(name, b"hello body"))
            self.assertEqual(p.unreadable, "", name)
            self.assertIn("hello body", p.doc_text)

    def test_windows_1252_attachment_is_read_and_recorded(self):
        p = mailroom.parse(_mail("bill.txt", "Total \u00a394.20, caf\u00e9".encode("cp1252")))
        self.assertEqual(p.unreadable, "")
        self.assertIn("\u00a394.20", p.doc_text)
        self.assertEqual(p.encodings, [{"part": "bill.txt", "encoding": "cp1252"}])
        self.assertEqual(mailroom.parse(_mail("a.txt", "caf\u00e9".encode())).encodings, [])   # UTF-8 records nothing

    def test_bytes_that_fit_neither_encoding_are_unreadable(self):
        self.assertIn("not text", mailroom.parse(_mail("a.txt", b"\x81\x8d\x8f")).unreadable)   # undefined in cp1252

    def test_unknown_type_is_still_unreadable(self):
        self.assertIn("unsupported", mailroom.parse(_mail("a.exe", b"x")).unreadable)


if __name__ == "__main__":
    unittest.main()
