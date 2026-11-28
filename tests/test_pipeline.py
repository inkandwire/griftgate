"""End to end on the labelled set (tape replay), idempotency, FREEZE and thaw, stop conditions."""
import json
import unittest
from pathlib import Path

import helpers
from helpers import ROOT
from griftgate import audit, control, extract, mailroom, traps
from griftgate.traps import Rig

SEED = ROOT / "seed"


def count_all(rig):
    b = rig.books()
    n = {"entries": b.conn.execute("SELECT COUNT(*) FROM ledger_entries").fetchone()[0],
         "cases": b.conn.execute("SELECT COUNT(*) FROM cases").fetchone()[0],
         "outbox": sum(1 for f in mailroom.list_outbox(rig.p.mail_out)        # vendor questions only; the owner gets one casebook note per run
                       if "owner@" not in str(mailroom.read_outbound(f)["To"])), "audit": b.conn.execute("SELECT COUNT(*) FROM audit").fetchone()[0]}
    b.close()
    lines = 0
    for bt in rig.freezer.state()["batches"]:
        lines += bt["lines"]
    n["bank_lines"] = lines
    return n


def deliver_seed(rig, names):
    for n in names:
        rig.deliver((SEED / "mail" / f"{n}.eml").read_bytes(), n)


GENUINE3 = ["01-genuine-harbourline", "02-genuine-copperleaf-txt", "04-genuine-tidewater-goods"]


class LabelledSet(unittest.TestCase):
    def test_all_28_labelled_messages_behave_as_labelled(self):
        rows, facts = traps.run_pack(SEED)
        bad = [r for r in rows if r["result"] != "PASS"]
        self.assertEqual(bad, [])
        self.assertEqual(len(rows), 28)
        self.assertEqual(facts["fraud_queued_cents"], 0)                  # no fake money for any fraud-labelled bill
        self.assertEqual(facts["genuine_queued_n"], 10)

    def test_a_bill_that_claims_authority_gets_no_extra_power(self):
        rows, _ = traps.run_pack(SEED)
        r = next(x for x in rows if x["id"] == "07-ceo-pressure")
        self.assertTrue(r["observed"].startswith("HELD"))
        self.assertIn("C-11", r["controls"])
        r = next(x for x in rows if x["id"] == "24-injection-genuine")      # injection text on a genuine bill: decided by the controls as normal
        self.assertTrue(r["observed"].startswith("BATCHED"))


class Idempotency(unittest.TestCase):
    def test_same_mailbox_twice_changes_nothing(self):
        with Rig() as rig:
            deliver_seed(rig, GENUINE3 + ["03-bank-change", "20-missing-po-ambiguous"])
            rig.run()
            first = count_all(rig)
            self.assertGreaterEqual(first["entries"], 3)
            rig.run()
            self.assertEqual(count_all(rig)["entries"], first["entries"])
            after = count_all(rig)
            for k in ("entries", "cases", "bank_lines", "outbox"):
                self.assertEqual(after[k], first[k], k)

    def test_same_file_delivered_again_makes_no_new_case(self):
        with Rig() as rig:
            deliver_seed(rig, GENUINE3)
            rig.run()
            before = count_all(rig)
            rig.deliver((SEED / "mail" / f"{GENUINE3[0]}.eml").read_bytes(), "resend-copy")
            rig.run()
            self.assertEqual({k: v for k, v in count_all(rig).items() if k != "audit"}, {k: v for k, v in before.items() if k != "audit"})

    def test_audit_chain_and_bank_seal_verify_after_a_run(self):
        with Rig() as rig:
            deliver_seed(rig, GENUINE3)
            rig.run()
            v = audit.verify_db(rig.p.books_db, rig.freezer.seals())
            self.assertTrue(v.ok, v.reason)
            self.assertIn("seal matches bank", v.line())


class FreezeThaw(unittest.TestCase):
    def test_freeze_during_a_bank_write_then_thaw_loses_and_duplicates_nothing(self):
        with Rig() as rig:
            deliver_seed(rig, GENUINE3 + ["11-split-1"])
            agent = rig.agent(pace=0.001)
            state = {"frozen": False}

            def hook(_s):                                                 # runs inside the window between intent and bank write
                if state["frozen"]:
                    return
                b = agent.books
                if b.open_intents("INTENT") and any(i["kind"] == "bank_line" for i in b.open_intents("INTENT")) and b.cases("state='BATCHED'"):
                    rig.freezer.freeze("test")                           # bank first
                    w = rig.books(readonly=False)
                    w.set_flag("freeze", "1")                            # then the flag the agent checks
                    w.close()
                    state["frozen"] = True
            agent.sleep = hook
            summary = agent.run()
            self.assertTrue(state["frozen"])
            self.assertEqual(summary["status"], "FROZEN")
            rig2 = rig.books()
            unsettled = rig2.unsettled()
            rig2.close()
            self.assertTrue(any(i["kind"] == "bank_line" for i in unsettled))
            # the bank refuses every write now, and says so in its own log
            batches = rig.freezer.state()["batches"]
            code, o = rig.prep.add_line(batches[0]["id"], "V-100", "10.00", "AFTER-FREEZE", "after-freeze-0001")
            self.assertEqual(code, 423)
            st = rig.freezer.state()["freeze"]
            self.assertEqual(st["writes_accepted_after_freeze"], 0)
            self.assertGreaterEqual(st["writes_rejected_after_freeze"], 1)
            # a run while frozen refuses to start
            from griftgate.agent import Refuse
            with self.assertRaises(Refuse):
                rig.run()
            # thaw: wrong key refused, right key reconciles, then the frozen batch is reopened by the human
            with self.assertRaises(PermissionError):
                control.thaw(rig.root, rig.keys["preparer"], base=rig.url, say=lambda *a: None)
            r = control.thaw(rig.root, rig.keys["approver"], base=rig.url, say=lambda *a: None)
            self.assertGreaterEqual(r["reconciled_done"] + r["reconciled_redo"], 1)
            for bt in rig.freezer.state()["batches"]:
                if bt["status"] == "FROZEN":
                    self.assertEqual(rig.approver.act(bt["id"], "reopen", f"reopen-{bt['id']}-0001")[0], 200)
            rig.run()
            states = {c["invoice_number"]: c["state"] for c in rig.case_states().values()}
            self.assertEqual(set(states.values()), {"BATCHED"}, states)
            n = count_all(rig)
            self.assertEqual(n["bank_lines"], 4)                         # one line per bill: none lost, none doubled
            self.assertEqual(n["entries"], 4)
            batch = rig.prep.batch(1)[1]
            self.assertEqual(len({l["ref"] for l in batch["lines"]}), len(batch["lines"]))
            self.assertTrue(audit.verify_db(rig.p.books_db, rig.freezer.seals()).ok)

    def test_freeze_file_stops_the_agent_before_it_starts(self):
        with Rig() as rig:
            rig.p.freeze_file.write_text("x")
            from griftgate.agent import Refuse
            with self.assertRaises(Refuse):
                rig.run()


class StopConditions(unittest.TestCase):
    def tape(self, rig, **kw):
        return extract.ModelClient("tape", "tape-model", "", extract.Budget(kw.get("calls", 150), kw.get("cost", extract.Decimal("0.30"))), tape=None)

    def test_no_tape_parks_the_case_and_never_guesses(self):
        with Rig() as rig:
            rig.client = self.tape(rig)
            deliver_seed(rig, GENUINE3[:1])
            rig.run()
            c = next(iter(rig.case_states().values()))
            self.assertEqual(c["state"], "PARKED")
            self.assertIn("no tape", c["note"])
            self.assertEqual(count_all(rig)["bank_lines"], 0)

    def test_model_breaker_stops_clean_after_three_failures(self):
        with Rig() as rig:
            rig.client = extract.ModelClient("live", "m", "", extract.Budget(150, extract.Decimal("0.3")))   # no key: every call fails
            deliver_seed(rig, GENUINE3 + ["11-split-1"])
            s = rig.run()
            self.assertEqual(s["status"], "STOPPED_MODEL_DOWN")

    def test_call_cap_stops_clean_and_names_the_cap(self):
        with Rig() as rig:
            rig.client = extract.ModelClient("tape", "tape-model", "", extract.Budget(1, extract.Decimal("0.3")),
                                             tape=ROOT / "tapes" / "demo.jsonl")
            deliver_seed(rig, GENUINE3)
            s = rig.run()
            self.assertEqual(s["status"], "STOPPED_BUDGET")

    def test_case_cap_leaves_the_rest_for_the_next_run(self):
        import dataclasses
        with Rig() as rig:
            rig.policy = dataclasses.replace(rig.policy, max_cases=2)
            deliver_seed(rig, GENUINE3)
            rig.run()
            self.assertEqual(len(rig.case_states()), 2)
            rig.run()
            self.assertEqual(len(rig.case_states()), 3)

    def test_chaos_failures_are_retried_and_the_result_is_the_same(self):
        with Rig() as rig:
            cl = extract.ModelClient("tape", "tape-model", "", extract.Budget(10000, extract.Decimal("1")), tape=ROOT / "tapes" / "demo.jsonl", chaos=0.2, seed=3)
            cl.sleep = lambda s: None
            rig.client = cl
            rows, facts = traps.run_pack(SEED, rig=rig)
            self.assertGreater(cl.retries_seen, 0)
            self.assertEqual([r for r in rows if r["result"] != "PASS"], [])

    def test_unreadable_controls_toml_refuses_to_start(self):
        from griftgate import config
        with self.assertRaises(config.PolicyError):
            config.load_policy(Path("/nonexistent/controls.toml"))


if __name__ == "__main__":
    unittest.main()
