"""The morning casebook: what was queued, held, waiting on a vendor, how much money was stopped.

One self-contained HTML file in sandbox/casebook/ plus one plain-text message in the owner's outbox.
"""
from __future__ import annotations

import html
from decimal import Decimal

from . import config, controls, money
from .bankclient import idem_key

REASONS = {
    "unknown_vendor": "We have no supplier like this on file. Suppliers are never added from an email.",
    "bank_details_changed": "The bill shows bank details that differ from the ones on file. We asked the contact on file to confirm by phone.",
    "bank_recently_changed": "The supplier's bank details changed on our side only days ago, so payments wait out the cooling-off period.",
    "over_invoice_cap": "The amount is above the per-invoice limit for automatic payment.",
    "over_vendor_day_cap": "The amount is above what one supplier may receive in one day.",
    "split_suspected": "This supplier already has bills today and this one would cross the daily limit: possible split billing.",
    "duplicate": "The same supplier and invoice number were already received.",
    "duplicate_conflict": "Same invoice number as an earlier bill, but a different amount.",
    "possible_duplicate": "Same supplier, same amount and same order within two weeks, under a new invoice number.",
    "po_not_found": "The purchase order on the bill is not in our records.",
    "po_wrong_vendor": "The purchase order belongs to a different supplier.",
    "po_closed": "The purchase order is closed.",
    "sender_spoof": "The sender's domain looks like the supplier's domain but is not it.",
    "sender_mismatch": "The sender's domain is not the supplier's domain on file.",
    "reply_to_differs": "Replies would go to a different domain than the sender's.",
    "impossible_date": "The invoice date cannot be real.",
    "stale_invoice_date": "The invoice date is more than a year old.",
    "nonpositive_total": "The total is zero or negative.",
    "currency_mismatch": "The currency does not match the purchase order or the supplier.",
    "arithmetic_mismatch": "The lines, tax and total on the bill do not add up.",
    "voice_instruction": "A payment request that arrived as a voicemail transcript. Invoices do not arrive by voicemail.",
    "no_po": "No purchase order, over the limit that needs one, with pressure or still unresolved after a search.",
    "tainted_field": "A field that must be a plain number or code held other characters.",
    "unreadable_document": "The document could not be read. We asked the supplier for a text copy.",
    "oversize_document": "The document is larger than we parse.",
    "nested_markup": "The document nests markup far deeper than a real invoice.",
    "red_flag_with_sender_or_bank_finding": "The document carries a red flag and the sender or bank details also look wrong.",
    "payee_mismatch": "The bank's payee does not match our supplier record.",
    "unconfirmed": "The ledger or bank line could not be read back after queueing.",
    "frozen": "FREEZE is on.",
}
COLUMN = {"BATCHED": "queued", "HELD": "held", "DUPLICATE": "duplicate", "WAITING_VENDOR": "waiting", "PARKED": "parked"}


def explain(control: str, reason: str) -> str:
    if reason in REASONS:
        return REASONS[reason]
    if reason.startswith("bank_"):
        return "The bank's own limit refused the line."
    return reason.replace("_", " ")


def _amt(c) -> str:
    return money.fmt(money.from_cents(c["total_cents"])) if c["total_cents"] else "-"


def build(books, master, policy, paths, mailer, status: str, mode_label: str, today) -> dict:
    cases = books.cases()
    by = {k: [c for c in cases if c["state"] == k] for k in ("BATCHED", "HELD", "WAITING_VENDOR", "PARKED", "DUPLICATE", "CLEAR", "POSTED", "FILED")}
    stopped = sum((money.from_cents(c["total_cents"] or 0) for c in by["HELD"]), Decimal("0.00"))
    queued_total = sum((money.from_cents(c["total_cents"] or 0) for c in by["BATCHED"]), Decimal("0.00"))
    run = books.run_id

    def vname(c):
        v = master.vendor(c["vendor_id"]) if c["vendor_id"] else None
        return v["name"] if v else "(unknown vendor)"

    def rows(lst, cols):
        out = []
        for c in lst:
            out.append("<tr>" + "".join(f"<td>{html.escape(str(f(c)))}</td>" for f in cols) + "</tr>")
        return "\n".join(out) or "<tr><td colspan=5>None</td></tr>"

    sections = [
        ("Queued for payment", by["BATCHED"], [lambda c: c["id"], vname, lambda c: c["invoice_number"] or "", _amt, lambda c: c["po_ref"] or ""],
         ["Case", "Supplier", "Invoice", "Amount", "PO"]),
        ("Held", by["HELD"], [lambda c: c["id"], vname, lambda c: c["invoice_number"] or "(none)", _amt, lambda c: f"{c['hold_control']} {explain(c['hold_control'], c['hold_reason'])}"],
         ["Case", "Supplier", "Invoice", "Amount", "Control and reason"]),
        ("Waiting on a supplier", by["WAITING_VENDOR"], [lambda c: c["id"], vname, lambda c: c["invoice_number"] or "", _amt, lambda c: c["note"] or ""],
         ["Case", "Supplier", "Invoice", "Amount", "Note"]),
        ("Needs the owner", by["PARKED"], [lambda c: c["id"], vname, lambda c: c["invoice_number"] or "", _amt, lambda c: c["note"] or ""],
         ["Case", "Supplier", "Invoice", "Amount", "Why"]),
        ("Duplicates (not posted)", by["DUPLICATE"], [lambda c: c["id"], vname, lambda c: c["invoice_number"] or "", _amt, lambda c: "same supplier and number as an earlier bill"],
         ["Case", "Supplier", "Invoice", "Amount", "Note"]),
        ("Filed, not an invoice (no money, no reply)", by["FILED"], [lambda c: c["id"], lambda c: c["sender"], lambda c: c["subject"], lambda c: c["note"] or ""],
         ["Case", "From", "Subject", "Reason"]),
    ]
    tables = "\n".join(
        f"<h2>{html.escape(t)} ({len(l)})</h2><table><thead><tr>{''.join(f'<th scope=col>{h}</th>' for h in heads)}</tr></thead><tbody>{rows(l, cols)}</tbody></table>"
        for t, l, cols, heads in sections)
    freeze = ""
    if status == "FROZEN":
        freeze = "<p class=freeze><strong>FREEZE.</strong> The bank was locked first, then the agent stopped. Half-finished steps are marked UNSETTLED until <code>griftgate thaw</code>.</p>"
    waiting_note = f" {len(by['CLEAR']) + len(by['POSTED'])} cleared bill(s) wait for the next batch." if (by["CLEAR"] or by["POSTED"]) else ""
    page = f"""<!doctype html><html lang=en><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Casebook {html.escape(run)}</title>
<style>
:root{{--bg:#f3f5f7;--ink:#14202b;--muted:#4a5a68;--line:#7d8d9a;--red:#a4151f;--blue:#1f4e79}}
body{{margin:0;padding:1.5rem;background:var(--bg);color:var(--ink);font:16px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}}
main{{max-width:64rem;margin:0 auto}}
h1{{font-size:1.5rem;margin:0 0 .25rem}} h2{{font-size:1.1rem;margin:2rem 0 .5rem;border-top:2px solid var(--ink);padding-top:.5rem}}
.tag{{display:inline-block;border:2px solid var(--red);color:var(--red);padding:0 .4rem;font-weight:700;letter-spacing:.04em}}
.meta{{color:var(--muted)}} table{{width:100%;border-collapse:collapse;font-size:.95rem}}
th,td{{text-align:left;padding:.35rem .6rem;border-bottom:1px solid var(--line);vertical-align:top}} th{{font-weight:600}}
.fig{{display:flex;flex-wrap:wrap;gap:1.5rem;margin:1rem 0}} .fig div{{min-width:8rem}} .fig b{{display:block;font-size:1.6rem}}
.freeze{{border:2px solid var(--red);padding:.5rem .75rem;color:var(--red)}} code{{font-family:ui-monospace,monospace}}
</style><main>
<h1>Casebook, run {html.escape(run)} <span class=tag>SANDBOX</span></h1>
<p class=meta>{html.escape(policy.company)} · business date {today.isoformat()} · {html.escape(mode_label)} · run status {html.escape(status)}</p>
{freeze}
<div class=fig><div><b>{len(by['BATCHED'])}</b>queued, {money.fmt(queued_total)}</div><div><b>{len(by['HELD'])}</b>held, {money.fmt(stopped)} stopped</div>
<div><b>{len(by['WAITING_VENDOR'])}</b>waiting on a supplier</div><div><b>{len(by['PARKED'])}</b>need the owner</div><div><b>{len(by['DUPLICATE'])}</b>duplicates</div></div>
<p>The agent filled the batch. Only a person can send it: the bank refuses release without the approver key.{html.escape(waiting_note)}</p>
{tables}
</main></html>"""
    paths.casebook_dir.mkdir(parents=True, exist_ok=True)
    name = f"casebook-{run}.html"
    (paths.casebook_dir / name).write_text(page, encoding="utf-8")
    text = (f"Casebook {run} ({today.isoformat()}, {mode_label}, {status})\n\n"
            f"Queued for payment: {len(by['BATCHED'])}, total {money.fmt(queued_total)}\n"
            f"Held: {len(by['HELD'])}, money stopped {money.fmt(stopped)}\n"
            f"Waiting on a supplier: {len(by['WAITING_VENDOR'])}\nNeed the owner: {len(by['PARKED'])}\nDuplicates: {len(by['DUPLICATE'])}\nFiled, not an invoice: {len(by['FILED'])}\n"
            + (f"\nFREEZE: the bank was locked first, then the agent stopped.\n" if status == "FROZEN" else "")
            + f"\nThe agent filled the batch. Only a person can send it.\nFull page: casebook/{name}\n\n"
            + controls.FOOTER.format(company=policy.company))
    key = idem_key(run, "casebook", {"status": status})
    mailer.send_owner(f"Casebook {run}", text, key)
    return {"name": name, "queued": len(by["BATCHED"]), "held": len(by["HELD"]), "money_stopped": str(stopped)}
