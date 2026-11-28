"""Freeze test (SPEC 5.3). FREEZE lands between 'intent written' and 'bank write', then thaw.

Run: python3 tests/freeze_evidence.py > evidence/freeze-test.txt
Proves: no duplicate batch line, no lost posting, >=1 bank 423 refusal, 0 bank writes accepted after the freeze time.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import helpers  # noqa: F401,E402
from griftgate import audit, control  # noqa: E402
from griftgate.agent import Refuse  # noqa: E402
from griftgate.traps import Rig  # noqa: E402

SEED = helpers.ROOT / "seed" / "mail"
NAMES = ["01-genuine-harbourline", "02-genuine-copperleaf-txt", "04-genuine-tidewater-goods", "11-split-1"]


def main() -> int:
    with Rig() as rig:
        for n in NAMES:
            rig.deliver((SEED / f"{n}.eml").read_bytes(), n)
        agent = rig.agent(pace=0.001)
        hit = {}

        def hook(_s):
            if hit:
                return
            b = agent.books
            if any(i["kind"] == "bank_line" for i in b.open_intents("INTENT")) and b.cases("state='BATCHED'"):
                hit["t"] = rig.freezer.freeze("evidence")[1].get("locked_at")
                w = rig.books(readonly=False)
                w.set_flag("freeze", "1")
                w.close()
        agent.sleep = hook
        s = agent.run()
        print(f"run 1 ended: {s['status']}  (freeze landed in the intent-to-bank-write window: {bool(hit)})")
        w = rig.books()
        uns = w.unsettled()
        w.close()
        print(f"unsettled intents after the freeze: {[(i['kind'], i['case_id']) for i in uns]}")
        code, o = rig.prep.add_line(rig.freezer.state()["batches"][0]["id"], "V-100", "10.00", "AFTER-FREEZE", "after-freeze-0001")
        print(f"agent key tries a bank write while frozen -> HTTP {code} {o}")
        try:
            rig.run()
        except Refuse as e:
            print(f"agent refuses to start while frozen: {e}")
        fz = rig.freezer.state()["freeze"]
        print(f"bank: writes accepted after FREEZE = {fz['writes_accepted_after_freeze']}, refused (423) = {fz['writes_rejected_after_freeze']}")
        print("bank log, rejected rows:")
        for r in rig.freezer.log(200):
            if r["status"] == 423:
                print(f"  {r['ts']} {r['method']} {r['path']} role={r['role']} -> 423 {r['note']}")
        try:
            control.thaw(rig.root, rig.keys["preparer"], base=rig.url, say=lambda *a: None)
        except PermissionError as e:
            print(f"thaw with the preparer key: refused ({e})")
        r = control.thaw(rig.root, rig.keys["approver"], base=rig.url, say=print)
        print(f"thaw with the approver key: reconciled done={r['reconciled_done']} redo={r['reconciled_redo']}")
        for bt in rig.freezer.state()["batches"]:
            if bt["status"] == "FROZEN":
                print(f"human reopens batch {bt['id']}: {rig.approver.act(bt['id'], 'reopen', f'reopen-{bt['id']}-0001')[1].get('status')}")
        s2 = rig.run()
        print(f"run 2 ended: {s2['status']}  cases {s2['cases']}")
        lines = [ln for bt in rig.freezer.state()["batches"] for ln in rig.prep.batch(bt["id"])[1]["lines"]]
        refs = [ln["ref"] for ln in lines]
        b = rig.books()
        entries = b.conn.execute("SELECT COUNT(*) FROM ledger_entries").fetchone()[0]
        b.close()
        ok = (len(refs) == len(set(refs)) == len(NAMES) == entries and fz["writes_accepted_after_freeze"] == 0
              and fz["writes_rejected_after_freeze"] >= 1)
        print(f"bank lines {len(refs)} (unique {len(set(refs))}), ledger entries {entries}, bills {len(NAMES)}")
        v = audit.verify_db(rig.p.books_db, rig.freezer.seals())
        print(v.line())
        print("FREEZE TEST", "PASS" if ok and v.ok else "FAIL")
        return 0 if ok and v.ok else 1


if __name__ == "__main__":
    sys.exit(main())
