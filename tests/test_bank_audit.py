"""The sandbox bank (keys, caps, idempotency, FREEZE) and the tamper-evident audit trail."""
import json
import sqlite3
import unittest

import helpers  # noqa: F401
from griftgate import audit, config, bankclient
from griftgate.traps import Rig


def post(rig, key, path, body, idem=None):
    import urllib.request, urllib.error
    req = urllib.request.Request(rig.url + path, data=json.dumps(body).encode(), method="POST",
                                 headers={"Authorization": "Bearer " + key, "Content-Type": "application/json", **({"Idempotency-Key": idem} if idem else {})})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


class Bank(unittest.TestCase):
    def setUp(self):
        self.rig = Rig()
        st, o = self.rig.prep.open_batch("2026-11-30", "open-batch-0001")
        self.bid = o["batch_id"]

    def tearDown(self):
        self.rig.close()

    def test_preparer_cannot_release(self):
        code, o = post(self.rig, self.rig.keys["preparer"], f"/batches/{self.bid}/release", {}, "release-0001")
        self.assertEqual(code, 403)
        self.assertEqual(o["error"], "forbidden")
        code, _ = post(self.rig, self.rig.keys["freeze"], f"/batches/{self.bid}/release", {}, "release-0002")
        self.assertEqual(code, 403)

    def test_no_key_is_401(self):
        c = bankclient.BankClient(self.rig.url, "")
        self.assertEqual(c.read("/state")[0], 401)

    def test_approver_can_release_a_submitted_batch(self):
        self.rig.prep.add_line(self.bid, "V-100", "100.00", "REF-1", "line-0000001")
        self.assertEqual(self.rig.prep.submit(self.bid, "submit-000001")[0], 200)
        code, o = self.rig.approver.act(self.bid, "release", "release-ok-001")
        self.assertEqual((code, o["status"]), (200, "RELEASED"))
        self.assertIn("SANDBOX", o["note"])

    def test_payee_comes_from_the_bank_list_not_the_caller(self):
        code, o = self.rig.prep.add_line(self.bid, "V-100", "100.00", "REF-2", "line-0000002")
        self.assertEqual((code, o["payee_account"]), (201, "SBX-1001-2001"))
        code, o = self.rig.prep.add_line(self.bid, "V-999", "100.00", "REF-3", "line-0000003")
        self.assertEqual((code, o["error"]), (422, "unknown_payee"))

    def test_idempotency_same_key_same_answer_no_second_line(self):
        a = self.rig.prep.add_line(self.bid, "V-100", "100.00", "REF-4", "line-same-key-1")
        b = self.rig.prep.add_line(self.bid, "V-100", "100.00", "REF-4", "line-same-key-1")
        self.assertEqual(a[1]["line_id"], b[1]["line_id"])
        self.assertTrue(b[1].get("idempotent_replay"))
        self.assertEqual(len(self.rig.prep.batch(self.bid)[1]["lines"]), 1)
        code, o = self.rig.prep.add_line(self.bid, "V-100", "999.00", "REF-4", "line-same-key-1")
        self.assertEqual((code, o["error"]), (409, "idempotency_key_reuse"))

    def test_write_needs_idempotency_key(self):
        code, o = post(self.rig, self.rig.keys["preparer"], f"/batches/{self.bid}/lines", {"vendor_id": "V-100", "amount": "1.00", "ref": "R"})
        self.assertEqual((code, o["error"]), (400, "idempotency_key_required"))

    def test_bank_has_its_own_caps(self):
        self.assertEqual(self.rig.prep.add_line(self.bid, "V-100", "5000.01", "REF-5", "line-cap-000001")[1]["error"], "cap_invoice")
        self.rig.prep.add_line(self.bid, "V-100", "5000.00", "REF-6", "line-cap-000002")
        self.rig.prep.add_line(self.bid, "V-100", "5000.00", "REF-7", "line-cap-000003")
        self.assertEqual(self.rig.prep.add_line(self.bid, "V-100", "1.00", "REF-8", "line-cap-000004")[1]["error"], "cap_vendor_day")

    def test_vendor_day_cap_cannot_be_dodged_by_varying_batch_day(self):
        for i, day in enumerate(("2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04")):
            bid = self.rig.prep.open_batch(day, f"open-day-{i:05d}")[1]["batch_id"]
            for j in range(2):
                self.rig.prep.add_line(bid, "V-100", "4900.00", f"DAY-{i}-{j}", f"line-day-{i}{j}-000")
        total = sum(float(l["amount"]) for b in self.rig.prep.read("/state")[1]["batches"]
                    for l in self.rig.prep.batch(b["id"])[1]["lines"] if l["vendor_id"] == "V-100")
        self.assertLessEqual(total, 10000.0)

    def test_amount_must_be_a_string_never_a_float(self):
        code, o = post(self.rig, self.rig.keys["preparer"], f"/batches/{self.bid}/lines", {"vendor_id": "V-100", "amount": 100.5, "ref": "R9"}, "line-float-0001")
        self.assertEqual(code, 400)

    def test_sandbox_account_format_only(self):
        code, o = post(self.rig, self.rig.keys["approver"], "/payees/V-100", {"account": "DE89370400440532013000"}, "payee-bad-0001")
        self.assertEqual((code, o["error"]), (400, "not_a_sandbox_account"))

    def test_freeze_locks_bank_first_and_refuses_with_423(self):
        self.assertEqual(self.rig.freezer.freeze("test")[0], 200)
        code, o = self.rig.prep.add_line(self.bid, "V-100", "100.00", "REF-10", "line-frozen-001")
        self.assertEqual((code, o["error"]), (423, "locked"))
        st = self.rig.freezer.state()
        self.assertTrue(st["locked"])
        self.assertEqual(st["freeze"]["writes_accepted_after_freeze"], 0)
        self.assertGreaterEqual(st["freeze"]["writes_rejected_after_freeze"], 1)
        self.assertEqual(st["batches"][0]["status"], "FROZEN")
        self.assertEqual(self.rig.prep.open_batch("2026-11-30", "open-batch-0002")[0], 423)

    def test_freeze_file_locks_the_bank_without_the_control_process(self):
        self.rig.p.freeze_file.write_text("x")
        import time
        for _ in range(40):
            if self.rig.freezer.health()["locked"]:
                break
            time.sleep(0.1)
        self.assertTrue(self.rig.freezer.health()["locked"])

    def test_thaw_needs_the_approver_key(self):
        self.rig.freezer.freeze("test")
        self.assertEqual(self.rig.freezer.thaw()[0], 403)
        self.assertEqual(self.rig.prep.thaw()[0], 403)
        self.assertEqual(self.rig.approver.thaw()[0], 200)
        self.assertFalse(self.rig.freezer.health()["locked"])

    def test_bank_only_binds_to_loopback(self):
        from griftgate import bank, board
        with self.assertRaises(ValueError):
            bank.make_server(self.rig.root, host="0.0.0.0", port=0)
        with self.assertRaises(ValueError):
            board.make_server(None, "t", lambda s: None, host="0.0.0.0", port=0)  # type: ignore

    def test_every_request_is_logged_including_rejected(self):
        self.rig.prep.add_line(self.bid, "V-999", "1.00", "REF-11", "line-log-0000001")
        post(self.rig, self.rig.keys["preparer"], f"/batches/{self.bid}/release", {}, "release-log-001")
        log = self.rig.freezer.log(50)
        self.assertTrue(any(r["status"] == 403 for r in log))
        self.assertTrue(any(r["status"] == 422 for r in log))


class AuditChain(unittest.TestCase):
    def setUp(self):
        self.rig = Rig()
        self.b = self.rig.books(readonly=False)
        self.b.start_run("TAPE", "tape", "abc", "2026-11-30")
        for i in range(5):
            self.b.log(f"CASE-{i}", "controls", "control", {"id": "C-01", "n": i})

    def tearDown(self):
        self.b.close()
        self.rig.close()

    def test_chain_verifies(self):
        self.assertTrue(audit.verify_db(self.rig.p.books_db).ok)

    def test_triggers_block_update_and_delete(self):
        for sql in ("UPDATE audit SET data='{}' WHERE seq=2", "DELETE FROM audit WHERE seq=2"):
            with self.assertRaises(sqlite3.DatabaseError):
                self.b.conn.execute(sql)

    def _tamper(self):
        conn = sqlite3.connect(self.rig.p.books_db)
        conn.execute("DROP TRIGGER IF EXISTS audit_no_update")
        conn.execute("UPDATE audit SET data='{\"id\":\"C-01\",\"n\":99}' WHERE seq=3")
        conn.commit()
        conn.close()

    def test_tamper_is_caught_and_names_the_row(self):
        names = [r[0] for r in self.b.conn.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='audit'")]
        self.assertTrue(names)
        conn = sqlite3.connect(self.rig.p.books_db)
        for n in names:
            conn.execute(f"DROP TRIGGER {n}")
        conn.execute("UPDATE audit SET data='{\"id\":\"C-01\",\"n\":99}' WHERE seq=3")
        conn.commit()
        conn.close()
        v = audit.verify_db(self.rig.p.books_db)
        self.assertFalse(v.ok)
        self.assertEqual(v.first_bad_seq, 3)

    def test_seal_with_bank_is_checked(self):
        seq, head = audit.head(self.b.conn)
        self.rig.prep.seal("R001", seq, head)
        v = audit.verify_db(self.rig.p.books_db, self.rig.freezer.seals())
        self.assertTrue(v.ok, v.reason)
        self.assertIn("seal matches", v.line())

    def test_cut_short_chain_fails_against_the_seal(self):
        seq, head = audit.head(self.b.conn)
        self.rig.prep.seal("R001", seq + 3, head)                  # the bank saw a longer chain than we now hold
        v = audit.verify_db(self.rig.p.books_db, self.rig.freezer.seals())
        self.assertFalse(v.ok)

    def test_export_verifies_and_tamper_in_export_fails(self):
        out = self.rig.tmp / "run.jsonl"
        audit.export(self.rig.p.books_db, "R001", out, [])
        self.assertTrue(audit.verify_export(out).ok)
        rows = [json.loads(x) for x in out.read_text().splitlines()]
        rows[3]["data"] = rows[3]["data"].replace('"n":2', '"n":9')          # edit one row's data inside the export
        out.write_text("\n".join(json.dumps(x, sort_keys=True) for x in rows) + "\n")
        self.assertFalse(audit.verify_export(out).ok)

    def test_redaction_keeps_secrets_out_of_rows(self):
        secret = self.rig.keys["approver"]
        self.b.log("CASE-9", "intake", "received", {"excerpt": audit.clean_text(f"my key is {secret} and GG_GEMINI_KEY=" + "AQ." + "abcdefghijklmnopqrstuvwxyz0123456789ABCD")})
        rows = self.b.conn.execute("SELECT data FROM audit").fetchall()
        blob = "\n".join(r[0] for r in rows)
        self.assertNotIn(secret, blob)
        self.assertNotIn("AQ.abcdefghijklmnop", blob)
        self.assertIn("[REDACTED]", blob)
        self.assertEqual(config.redact(f"x {secret} y").count("[REDACTED]"), 1)


if __name__ == "__main__":
    unittest.main()
