"""Shared test helpers. Everything here is fake data in a throwaway sandbox."""
import os
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.environ.setdefault("GG_MODEL_MODE", "tape")
for _k in ("GG_GEMINI_KEY", "GG_TAPE_RECORD"):
    os.environ.pop(_k, None)

from griftgate import config, controls, extract  # noqa: E402
from griftgate.traps import Rig  # noqa: E402

TODAY = date(2026, 11, 30)


def base_fields(**kw) -> extract.Fields:
    f = extract.Fields(vendor_name="Harbourline Freight Ltd", invoice_number="INV-9001", invoice_date="2026-11-26", due_date="2026-12-26",
                       currency="USD", lines=[{"description": "Pallet freight", "quantity": "15", "unit_price": "150.00", "amount": "2250.00"}],
                       tax="0.00", total="2250.00", po_reference="PO-7015", bank_details="Pay to account SBX-1001-2001")
    for k, v in kw.items():
        setattr(f, k, v)
    return f


def sender(domain="harbourline-freight.example", **kw) -> dict:
    d = {"from_addr": f"accounts@{domain}", "from_domain": domain, "reply_to": "", "reply_domain": "", "channel": "email"}
    d.update(kw)
    return d


def run_controls(rig: Rig, fields=None, snd=None, **kw) -> controls.Verdict:
    b = rig.books(readonly=False)
    from griftgate.master import Master
    m = Master(rig.p.master_db)
    ctx = controls.Ctx(fields=fields or base_fields(), sender=snd or sender(), master=m, books=b, policy=rig.policy, today=TODAY,
                       case_id=kw.pop("case_id", "CASE-T000"), **kw)
    try:
        return controls.run(ctx)
    finally:
        b.close()
        m.close()


def result(v: controls.Verdict, cid: str) -> controls.Result:
    return next(r for r in v.results if r.id == cid)
