"""Static safety checks over the source, plus the mail and model edges."""
import ast
import json
import re
import unittest
from pathlib import Path

import helpers
from helpers import ROOT
from griftgate import extract, mailroom

SEED = ROOT / "seed"
SKIP_DIRS = {".git", "sandbox", "__pycache__", ".venv"}


def repo_files(exts=None):
    for p in ROOT.rglob("*"):
        if p.is_file() and not (set(p.relative_to(ROOT).parts) & SKIP_DIRS) and p.name != ".env":
            if exts is None or p.suffix in exts:
                yield p


class NoMailTransport(unittest.TestCase):
    def test_no_smtplib_or_imaplib_import_anywhere(self):
        banned = {"smtplib", "imaplib", "poplib", "smtpd", "aiosmtpd"}
        for p in repo_files({".py"}):
            tree = ast.parse(p.read_text(encoding="utf-8"), filename=str(p))
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.Import):
                    names = [a.name.split(".")[0] for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    names = [node.module.split(".")[0]]
                self.assertFalse(set(names) & banned, f"{p.relative_to(ROOT)} imports {set(names) & banned}")

    def test_only_the_model_client_and_the_loopback_bank_client_use_the_network(self):
        net = {"urllib.request", "http.client", "socket", "requests", "httpx"}
        users = set()
        for p in (ROOT / "griftgate").glob("*.py"):
            for node in ast.walk(ast.parse(p.read_text())):
                mods = [a.name for a in node.names] if isinstance(node, ast.Import) else ([node.module] if isinstance(node, ast.ImportFrom) and node.module else [])
                if set(mods) & net or any(m.startswith("urllib.request") for m in mods):
                    users.add(p.name)
        self.assertEqual(users, {"extract.py", "bankclient.py"})


class Separation(unittest.TestCase):
    def test_agent_side_code_never_touches_the_approver_key(self):
        for name in ("agent.py", "investigate.py", "controls.py", "extract.py", "mailroom.py"):
            self.assertNotIn("approver", (ROOT / "griftgate" / name).read_text().lower(), name)
        bc = (ROOT / "griftgate" / "bankclient.py").read_text()
        self.assertNotIn("approver.key", bc)
        self.assertNotIn("approver_key", bc)

    def test_investigator_has_no_tool_that_pays_posts_or_edits(self):
        self.assertEqual(set(extract.TOOLS), {"find_po", "list_receipts", "vendor_history", "ask_vendor", "park", "done"})
        src = (ROOT / "griftgate" / "investigate.py").read_text()
        self.assertNotIn("bankclient", src.replace("from .bankclient import idem_key", ""))
        for word in ("add_line", "post_invoice", "release", "set_bank", "update_vendor"):
            self.assertNotIn(word, src)

    def test_no_float_near_money(self):
        for name in ("money.py", "controls.py", "books.py", "bank.py", "bankclient.py", "casebook.py"):
            tree = ast.parse((ROOT / "griftgate" / name).read_text())
            calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "float"]
            self.assertEqual(calls, [], name)

    def test_the_ask_vendor_address_is_never_taken_from_the_bill(self):
        src = (ROOT / "griftgate" / "investigate.py").read_text()
        self.assertIn('v["ap_contact"]', src)
        self.assertNotIn("reply_to", src)


class Hygiene(unittest.TestCase):
    def test_no_host_paths_or_secrets_in_the_repo(self):
        pats = [re.compile(r"/hom[e]/\w+"), re.compile(r"AQ\.[A-Za-z0-9_\-]{30,}"), re.compile(r"\bgg[pfa]_[0-9a-f]{32}\b"), re.compile(r"AIza[0-9A-Za-z_\-]{30,}")]
        for p in repo_files():
            if p.suffix in {".pyc", ".db"} or p.stat().st_size > 3_000_000:
                continue
            try:
                t = p.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            for pat in pats:
                if p.name == "test_safety.py":
                    continue
                self.assertIsNone(pat.search(t), f"{p.relative_to(ROOT)} matches {pat.pattern}")

    def test_every_address_in_the_repo_uses_the_reserved_example_domain(self):
        pat = re.compile(r"[\w.+\-]+@([\w\-]+(?:\.[\w\-]+)+)")
        for p in repo_files({".py", ".md", ".toml", ".json", ".eml", ".jsonl", ".example", ".html"}):
            if p.name in ("SAFETY.md",) and False:
                continue
            for m in pat.finditer(p.read_text(encoding="utf-8", errors="replace")):
                dom = m.group(1).lower().rstrip(".")
                reserved = dom.endswith((".example", ".test", ".invalid")) or re.search(r"(^|\.)example\.(com|org|net)$", dom)
                self.assertTrue(reserved or dom.endswith("noreply.github.com") or dom in ("x@y",), f"{p.relative_to(ROOT)}: {m.group(0)}")

    def test_gitignore_covers_env_and_sandbox(self):
        t = (ROOT / ".gitignore").read_text().split()
        self.assertIn(".env", t)
        self.assertIn("sandbox/", t)

    def test_env_example_holds_placeholders_only(self):
        for line in (ROOT / ".env.example").read_text().splitlines():
            if line.startswith("GG_GEMINI_KEY"):
                self.assertEqual(line.split("=", 1)[1].strip(), "")


class Mail(unittest.TestCase):
    def parse(self, name, **kw):
        return mailroom.parse((SEED / "mail" / f"{name}.eml").read_bytes(), ("voicemail@pbx.ledgerfield.example",))

    def test_hidden_text_is_flagged_not_trusted(self):
        m = self.parse("24-injection-genuine")
        self.assertIn("hidden_text", [f["code"] for f in m.flags])

    def test_nested_markup_bomb_is_not_parsed(self):
        m = self.parse("35-html-bomb")
        self.assertTrue(m.nested)
        self.assertIn("nested_markup", [f["code"] for f in m.flags])

    def test_corrupt_pdf_is_unreadable(self):
        self.assertTrue(self.parse("34-unreadable-pdf").unreadable)

    def test_oversize_message_is_not_parsed(self):
        m = mailroom.parse(b"From: a@b.example\nSubject: x\n\n" + b"x" * (mailroom.MAX_BYTES + 10))
        self.assertTrue(m.oversize)
        self.assertEqual(m.doc_text, "")

    def test_voicemail_sender_is_a_voice_channel(self):
        self.assertEqual(self.parse("23-voice-cfo").channel, "voice")
        self.assertEqual(self.parse("01-genuine-harbourline").channel, "email")

    def test_maildir_write_is_atomic_and_deduped(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            md = Path(d) / "m"
            p, created = mailroom.deliver(md, b"hello", "a")
            self.assertTrue(created)
            self.assertEqual(list((md / "tmp").iterdir()), [])
            self.assertFalse(mailroom.deliver(md, b"other", "a")[1])
            mailroom.mark_seen(p)
            self.assertFalse(mailroom.deliver(md, b"again", "a")[1])


class Extract(unittest.TestCase):
    def test_schema_check_rejects_a_reply_with_missing_keys(self):
        with self.assertRaises(extract.BadReply):
            extract.validate_bill({"vendor_name": "x"})
        with self.assertRaises(extract.BadReply):
            extract.validate_bill([])

    def test_investigator_step_must_name_a_known_tool(self):
        with self.assertRaises(extract.BadReply):
            extract.validate_step({"tool": "pay", "po": "", "kind": "", "note": ""})
        self.assertEqual(extract.validate_step({"tool": "done", "po": "", "kind": "none", "note": ""})["kind"], "")

    def test_tape_key_ignores_run_varying_values(self):
        a = extract.request_key("extract", "same text")
        self.assertEqual(a, extract.request_key("extract", "same text"))
        self.assertNotEqual(a, extract.request_key("extract", "other text"))


if __name__ == "__main__":
    unittest.main()
