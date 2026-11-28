"""The agent: one run of intake -> extract -> recompute -> controls -> investigate -> post -> queue -> confirm.

The agent holds the PREPARER key only. Its last money action is bank.add_line on the sandbox bank.
Posting and queueing are plain code paths that run only on a CLEAR verdict. Every state change is
one audit row. FREEZE (SIGTERM, the FREEZE file, the books flag, or a 423 from the bank) stops it
at the next step and tags any half-finished effect UNSETTLED.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from . import audit, bankclient, casebook, config, controls, extract, investigate, mailroom, money
from .books import Books, DuplicateInvoice, Imbalance, SchemaError
from .master import Master, MasterNotReadOnly

PENDING = ("EXTRACTED", "CHECKED", "CLEAR", "POSTED", "FAILED")


class Frozen(Exception):
    pass


NOT_INVOICE_NOTE = "Not an invoice: no invoice number, total, line amount, bank details or PO, and no known supplier. Filed; no money, no reply."


class Stop(Exception):
    def __init__(self, status: str, why: str = ""):
        super().__init__(why or status)
        self.status = status


class Refuse(Exception):
    pass


@dataclass
class Opts:
    pace: float = 0.0
    chaos: float = 0.0
    seed: int = 0
    once: bool = True
    poll: float = 10.0
    idle_exit: float = 0.0
    quiet: bool = False


def git_commit() -> str:
    try:
        r = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=3, cwd=config.REPO_ROOT)
        return r.stdout.strip() or "uncommitted"
    except Exception:
        return "uncommitted"


class Agent:
    def __init__(self, sandbox: Path, bank: bankclient.BankClient, opts: Opts | None = None, client=None, policy=None):
        self.p = config.paths(sandbox)
        self.opts = opts or Opts()
        self.policy = policy or config.load_policy()
        self.today = config.today()
        try:
            self.books = Books(self.p.books_db)
            self.master = Master(self.p.master_db)
        except (SchemaError, MasterNotReadOnly, OSError) as e:
            raise Refuse(f"refusing to start: {e}") from e
        self.bank = bank
        self.client = client or extract.client_from_env(
            extract.Budget(self.policy.max_calls, self.policy.max_cost_usd), self.opts.chaos, self.opts.seed)
        self.mailer = investigate.Mailer(self.books, self.master, self.policy, self.p.mail_out, self.today)
        self.invest = investigate.Investigator(self.client, self.master, self.books, self.policy, self.mailer)
        mailroom.ensure_maildir(self.p.mail_in)
        self.batch_id: int | None = None
        self.batch_note = ""
        self.sleep = time.sleep
        self.processed = 0
        self._synced_calls = self.client.budget.calls
        self.summary: dict = {}

    # ------------------------------------------------------------ small helpers
    def case(self, cid: str) -> dict:
        c = self.books.case(cid)
        if c is None:
            raise KeyError(cid)
        return c

    def say(self, text: str):
        if not self.opts.quiet:
            print(f"[{self.books.run_id}] {text}", flush=True)

    def guard(self):
        """C-00, checked before every step and every tool call."""
        if self.books.frozen() or self.p.freeze_file.exists():
            raise Frozen("freeze flag set")

    def pace(self):
        self.guard()
        if self.opts.pace > 0:
            self.sleep(self.opts.pace)
            self.guard()

    def sync_calls(self):
        d = self.client.budget.calls - self._synced_calls
        if d:
            self.books.incr(f"calls:{self.books.run_id}", d)
            self._synced_calls = self.client.budget.calls

    def auto_freeze(self, why: str):
        """An unknown state on a money path is a stop: pull FREEZE on ourselves."""
        self.books.set_flag("freeze", "1")
        self.books.log("-", "control", "freeze", {"source": "agent", "why": why})
        try:
            self.p.freeze_file.write_text(why[:80])
        except OSError:
            pass
        raise Frozen(why)

    def _on_term(self, signum, frame):
        raise Frozen("SIGTERM")

    # ------------------------------------------------------------ run
    def run(self) -> dict:
        pol = self.policy
        if self.books.frozen() or self.p.freeze_file.exists():
            raise Refuse("FROZEN: run `griftgate thaw` first")
        mode = "TAPE" if self.client.mode == "tape" else "LIVE"
        rid = self.books.start_run(mode, self.client.model_id, pol.sha256, self.today.isoformat())
        self.books.log("-", "control", "run_start", {
            "commit": git_commit(), "policy_hash": pol.sha256, "model": self.client.model_id, "mode": mode,
            "business_date": self.today.isoformat(), "python": sys.version.split()[0],
            "caps": {"invoice": str(pol.per_invoice), "vendor_day": str(pol.per_vendor_day), "batch": str(pol.per_batch)}})
        self.p.agent_pid.write_text(str(os.getpid()))
        old = signal.signal(signal.SIGTERM, self._on_term)
        status = "DONE"
        try:
            self.say(f"run start: mode {mode}, model {self.client.model_id}, business date {self.today}")
            status = self._loop()
        except Frozen as e:
            status = "FROZEN"
            n = self.books.mark_unsettled()
            self.books.log("-", "control", "frozen", {"reason": str(e), "unsettled": n})
            self.say(f"FROZEN ({e}); {n} half-finished effect(s) tagged UNSETTLED")
        except Stop as e:
            status = e.status
            self.say(f"stopped clean: {status} ({e})")
        finally:
            signal.signal(signal.SIGTERM, old)
        return self._finish(status)

    def _loop(self) -> str:
        idle_since = time.time()
        self._resume()                                   # pick up what an earlier run or a FREEZE left half done
        while True:
            self.guard()
            handled = self._scan_inbox()
            if self.opts.once:
                return "DONE"
            if handled:
                idle_since = time.time()
            done_feed = self.p.feed_done.exists() and not mailroom.new_messages(self.p.mail_in)
            if done_feed and not handled:
                return "DONE"
            if self.opts.idle_exit and time.time() - idle_since > self.opts.idle_exit:
                return "DONE"
            self.sleep(self.opts.poll)

    def _scan_inbox(self) -> int:
        n = 0
        for path in mailroom.new_messages(self.p.mail_in):
            if self.processed >= self.policy.max_cases:
                self.say(f"case cap {self.policy.max_cases} reached; the rest wait for the next run")
                break
            self.guard()
            raw = path.read_bytes()
            mail = mailroom.parse(raw, self.policy.voice_senders)
            existing = self.books.case_by_hash(mail.raw_sha)
            if existing and existing["state"] != "RECEIVED":
                self.books.log(existing["id"], "intake", "received", {"redelivered": True, "sha256": mail.raw_sha[:16]})
                mailroom.mark_seen(path)
                continue
            parent = self.books.case_by_msgid(mail.in_reply_to) if mail.in_reply_to else None
            if existing:
                cid = existing["id"]
            elif parent:
                self._follow_up(parent, mail)
                mailroom.mark_seen(path)
                n += 1
                continue
            else:
                cid = self.books.new_case(mail.raw_sha, mail.message_id, mail.in_reply_to, self.today.isoformat(),
                                          mail.from_addr, mail.reply_to, mail.subject, mail.channel)
                self.books.log(cid, "intake", "received", {
                    "sha256": mail.raw_sha, "from": mail.from_addr, "reply_to": mail.reply_to, "message_id": mail.message_id,
                    "channel": mail.channel, "excerpt": audit.clean_text(mail.doc_text)})
                self.say(f"{cid} received: {mail.subject[:50]}")
            self.processed += 1
            n += 1
            self._process(cid, mail, path)
        return n

    def _resume(self) -> int:
        n = 0
        for c in self.books.cases(f"state IN ({','.join('?' * len(PENDING))})", PENDING):
            if c["state"] == "FAILED" and c["retries"] >= 2:
                self.books.update_case(c["id"], "PARKED", note="failed twice; owner needed")
                continue
            self.guard()
            self._process(c["id"], None, None)
            n += 1
        return n

    # ------------------------------------------------------------ per-case state machine
    def _process(self, cid: str, mail, path: Path | None):
        try:
            self._step(cid, mail, path)
        except (Frozen, Stop):
            raise
        except extract.NoTape:
            self.books.update_case(cid, "PARKED", note="no tape for this input")
            self.say(f"{cid} PARKED: no tape for this input")
        except extract.BadReply as e:
            self.books.update_case(cid, "PARKED", note="model_unparseable")
            self.say(f"{cid} PARKED: model_unparseable ({e})")
        except extract.ModelDown as e:
            raise Stop("STOPPED_MODEL_DOWN", str(e)) from e
        except extract.BudgetExceeded as e:
            raise Stop("STOPPED_BUDGET", str(e)) from e
        except extract.ModelError as e:
            self._fail(cid, f"model: {e}")
        except bankclient.BankUnknown as e:
            self.auto_freeze(f"unknown bank state: {e}")
        except Exception as e:                                   # a bug in one case never takes the run down
            self._fail(cid, f"{type(e).__name__}: {e}")
        finally:
            self.sync_calls()

    def _fail(self, cid: str, why: str):
        c = self.case(cid)
        r = (c["retries"] or 0) + 1
        self.books.update_case(cid, "FAILED" if r < 2 else "PARKED", retries=r, note=audit.clean_text(why, 120))
        self.say(f"{cid} {'FAILED (will retry)' if r < 2 else 'PARKED after 2 failures'}: {audit.clean_text(why, 80)}")

    def _fields(self, c: dict) -> extract.Fields:
        return extract.Fields(**json.loads(c["fields_json"]))

    def _ctx(self, c: dict, f: extract.Fields, **kw) -> controls.Ctx:
        hy = json.loads(c["flags_json"] or "{}")
        sender = {"from_addr": c["sender"], "from_domain": c["sender"].rsplit("@", 1)[-1] if "@" in c["sender"] else "",
                  "reply_to": c["reply_to"] or "", "reply_domain": (c["reply_to"] or "").rsplit("@", 1)[-1] if c["reply_to"] else "",
                  "channel": c["channel"]}
        return controls.Ctx(fields=f, sender=sender, master=self.master, books=self.books, policy=self.policy, today=self.today,
                            case_id=c["id"], hygiene=hy.get("flags", []), unreadable=hy.get("unreadable", ""),
                            frozen=self.books.frozen() or self.p.freeze_file.exists(), budget_ok=self.client.budget.ok(), **kw)

    def _step(self, cid: str, mail, path):
        c = self.case(cid)
        # --- RECEIVED -> EXTRACTED
        if c["state"] == "RECEIVED":
            if mail is None:
                return
            self.pace()
            hy = list(mail.flags) + controls.scan_text(mail.doc_text)
            if hy or mail.unreadable or mail.encodings:
                self.books.log(cid, "intake", "hygiene", {"flags": hy, "unreadable": mail.unreadable, **({"decoded_as": mail.encodings} if mail.encodings else {})})
            self.books.update_case(cid, flags_json=json.dumps({"flags": hy, "unreadable": mail.unreadable}))
            if mail.unreadable or mail.oversize or mail.nested:
                f = extract.Fields()                              # not parsed, not shown to the model
            else:
                self.client.budget.check()
                f = extract.extract(self.client, mail.doc_text)
            self.books.log(cid, "extractor", "extracted", {"fields": f.as_dict(), "model": self.client.model_id, "mode": self.client.mode})
            self.books.update_case(cid, "EXTRACTED", fields_json=json.dumps(f.as_dict()), invoice_number=controls.sanitize_text(f.invoice_number, 40),
                                   currency=f.currency.upper()[:3])
            if path is not None and path.exists():
                mailroom.mark_seen(path)
            c = self.case(cid)
        # --- EXTRACTED -> CHECKED
        if c["state"] == "EXTRACTED":
            self.pace()
            self._check(c)
            c = self.case(cid)
        if c["state"] == "CHECKED":
            self._dispatch(c)
            c = self.case(cid)
        if c["state"] == "CLEAR":
            self._post(c)
            c = self.case(cid)
        if c["state"] == "POSTED":
            self._queue(c)
        if c["state"] == "FAILED":
            c = self.case(cid)
            self._process_failed(c)

    def _process_failed(self, c):
        # FAILED means a step raised; retry from the last good state next time round
        st = "EXTRACTED" if c["fields_json"] else "RECEIVED"
        if self.books.entry_for(c["id"]):
            st = "POSTED"
        self.books.update_case(c["id"], st)

    # ---- controls
    def _check(self, c: dict, po_from_master: str = "", search_done: bool = False) -> controls.Verdict:
        f = self._fields(c)
        ctx = self._ctx(c, f, po_from_master=po_from_master, po_search_done=search_done)
        v = controls.run(ctx)
        self.books.log(c["id"], "controls", "recomputed", ctx.rec.as_dict() if ctx.rec else {})
        for r in v.results:
            self.books.log(c["id"], "controls", "control", r.as_dict())
        self.books.log(c["id"], "controls", "verdict", v.as_dict())
        cents = money.to_cents(ctx.total) if ctx.total is not None else None
        self.books.update_case(
            c["id"], "CHECKED", vendor_id=ctx.vendor["id"] if ctx.vendor else None, invoice_number=controls.sanitize_text(f.invoice_number, 40),
            inv_norm=ctx.inv_norm, total_cents=cents, currency=(f.currency or self.policy.currency).upper()[:3],
            po_ref=ctx.po if v.kind == "CLEAR" or po_from_master else (controls.norm_po(f.po_reference) or None),
            verdict_json=json.dumps(v.as_dict()))
        return v

    def _verdict(self, c) -> controls.Verdict:
        d = json.loads(c["verdict_json"])
        return controls.Verdict(kind=d["kind"], control=d["control"], reason=d["reason"], missing=d["missing"], outcome=d["outcome"],
                                holds=[tuple(h) for h in d["holds"]], actions=d["actions"])

    def _dispatch(self, c: dict):
        v = self._verdict(c)
        cid = c["id"]
        if v.kind == "HOLD" and v.control == "C-00":
            raise Frozen("C-00")
        if v.kind == "HOLD":
            if v.outcome == "DUPLICATE":
                self.books.update_case(cid, "DUPLICATE", hold_control="C-05", hold_reason="duplicate", note="no posting")
                self.say(f"{cid} DUPLICATE (C-05)")
                return
            if controls.not_an_invoice(self._fields(c), v):
                self.books.update_case(cid, "FILED", hold_control="C-01", hold_reason="not_an_invoice", note=NOT_INVOICE_NOTE)
                self.say(f"{cid} FILED not_an_invoice")
                return
            self._hold(c, v)
        elif v.kind == "NEEDS_INFO":
            self._investigate(c, v)
        else:
            self.books.update_case(cid, "CLEAR")
            self.say(f"{cid} CLEAR")

    def _hold(self, c: dict, v: controls.Verdict, note: str = ""):
        cid = c["id"]
        self.books.update_case(cid, "HELD", hold_control=v.control, hold_reason=v.reason, hold_controls=json.dumps([list(h) for h in v.holds]), note=note)
        self.say(f"{cid} HELD {v.control} {v.reason}")
        if ("duplicate_conflict" in [h[1] for h in v.holds]):
            for r in v.results:
                other = r.data.get("conflicts_with") if r.id == "C-05" else None
                oc = self.books.case(other) if other else None
                if oc and oc["state"] in ("CLEAR", "CHECKED", "EXTRACTED", "PARKED"):
                    self.books.update_case(other, "HELD", hold_control="C-05", hold_reason="duplicate_conflict", note=f"same number as {cid}, different amount")
        fresh = self.case(cid)
        if fresh["vendor_id"]:
            for kind in v.actions:
                self.pace()
                r = self.mailer.ask_vendor(fresh, kind)
                self.say(f"{cid} question {kind}: {r['status']}")

    def _investigate(self, c: dict, v: controls.Verdict):
        cid, f = c["id"], self._fields(c)
        self.pace()
        total = money.parse_amount(f.total) if f.total.strip() else None
        out = self.invest.run(c, f, v, total)
        self.say(f"{cid} investigated: {out.kind} {out.po or out.note}")
        if out.kind == "proposal":
            c2 = self.case(cid)
            nv = self._check(c2, po_from_master=out.po, search_done=True)
            if nv.kind == "CLEAR":
                self.books.update_case(cid, "CLEAR", po_ref=out.po, note=f"PO {out.po} found in master by the investigator; controls re-run")
                self.say(f"{cid} CLEAR after PO match")
            elif nv.kind == "HOLD":
                self._hold(self.case(cid), nv)
            else:
                self.books.update_case(cid, "PARKED", note=f"still needs {', '.join(nv.missing)} after PO match")
        elif out.kind == "asked":
            self.books.update_case(cid, "WAITING_VENDOR", note=f"question {out.note} sent to the vendor contact on file")
        elif out.kind == "parked":
            self.books.update_case(cid, "PARKED", note=out.note)
        else:                                                        # done with no answer
            self.books.update_case(cid, "PARKED", note="investigator finished without settling it")

    # ---- follow-ups and vendor replies
    def _follow_up(self, parent: dict, mail):
        cid = parent["id"]
        self.books.log(cid, "intake", "follow_up", {"message_id": mail.message_id, "from": mail.from_addr, "state": parent["state"],
                                                    "excerpt": audit.clean_text(mail.doc_text)})
        vendor = self.master.vendor(parent["vendor_id"]) if parent["vendor_id"] else None
        from .master import domain_matches
        if vendor is None or not domain_matches(mail.from_domain, vendor["domain"]):
            self.books.log(cid, "controls", "note", {"ignored_follow_up": "sender is not the vendor domain on file"})
            self.say(f"{cid} follow-up ignored: sender is not the vendor on file")
            return
        if mail.unreadable or mail.oversize or mail.nested:
            return
        f = extract.extract(self.client, mail.doc_text)
        self.sync_calls()
        if parent["state"] == "WAITING_VENDOR" and parent["question_kind"] == "missing_po":
            po = controls.norm_po(f.po_reference)
            own = self._fields(parent)
            if po and controls._PO_OK.match(f.po_reference.strip()):
                own.po_reference = f.po_reference            # only the field that was missing; never bank, vendor or amount
                self.books.update_case(cid, "EXTRACTED", fields_json=json.dumps(own.as_dict()), note="vendor reply supplied the PO number")
                self.say(f"{cid} vendor replied with a PO number; controls re-run")
                self._process(cid, None, None)
            else:
                self.books.update_case(cid, "PARKED", note="vendor replied without a usable PO number")
        elif parent["state"] == "WAITING_VENDOR":
            self.books.update_case(cid, "PARKED", note="vendor replied; amounts and bank details never change by email, owner needed")
            self.say(f"{cid} PARKED: vendor replied, owner needed")
        else:
            changed = bool(f.bank_details.strip())
            self.books.update_case(cid, note="follow-up received" + ("; it repeats a bank-detail change, still held" if changed else ""))
            self.say(f"{cid} follow-up noted ({parent['state']}); master data unchanged")

    # ---- post (ledger)
    def _post(self, c: dict):
        cid = c["id"]
        f = self._fields(c)
        rec = money.recompute(f.lines, f.tax, f.total)
        total_c = c["total_cents"]
        tax_c = money.to_cents(rec.tax)
        po = self.master.po(c["po_ref"]) if c["po_ref"] else None
        asset = "1300 Inventory" if po and po["kind"] == "goods" else "5000 Expenses"
        lines = [(asset, total_c - tax_c, 0)] + ([("1450 Tax receivable", tax_c, 0)] if tax_c else []) + [("2000 Accounts payable", 0, total_c)]
        res = controls.check_entry(lines, total_c)
        if res.status != "pass":
            self.auto_freeze(f"ledger imbalance on {cid}")
        # batch headroom first: a CLEAR bill that does not fit waits as CLEAR for the next batch
        b = self._batch()
        if b is None:
            self.books.update_case(cid, note=f"waiting: {self.batch_note}")
            return
        headroom = self.policy.per_batch - Decimal(b["total"])
        if money.from_cents(total_c) > headroom:
            self.books.update_case(cid, note="waiting for the next batch (batch cap)")
            self.say(f"{cid} waits as CLEAR: batch cap")
            return
        key = bankclient.idem_key(cid, "ledger_post", {"total": total_c, "vendor": c["vendor_id"]})
        st = self.books.intent_open(key, cid, "ledger_post", {"total_cents": total_c})
        self.pace()
        if self.books.entry_for(cid) is None:
            try:
                self.books.post_invoice(cid, c["vendor_id"], c["inv_norm"], total_c, c["po_ref"] or "", lines, self.today.isoformat())
            except DuplicateInvoice:
                self.books.intent_set(key, "DONE", extra={"result": "duplicate"})
                self.books.update_case(cid, "DUPLICATE", hold_control="C-05", hold_reason="duplicate", note="registry refused a second posting")
                return
            except Imbalance as e:
                self.auto_freeze(f"ledger refused entry: {e}")
        if st != "done":
            self.books.intent_set(key, "DONE")
        self.books.update_case(cid, "POSTED")
        self.say(f"{cid} POSTED {money.fmt(money.from_cents(total_c))}")

    # ---- queue (bank)
    def _batch(self) -> dict | None:
        """The open batch for today; None if the bank's batch for today is not open (FROZEN / awaiting approval)."""
        if self.batch_id is None:
            key = bankclient.idem_key("batch", "open", {"day": self.today.isoformat(), "run": self.books.run_id})
            st, o = self.bank.open_batch(self.today.isoformat(), key)
            if st == 423:
                raise Frozen("bank locked")
            if st not in (200, 201):
                self.auto_freeze(f"bank would not open a batch: {st}")
            if o.get("status") != "OPEN":
                self.batch_note = f"bank batch is {o.get('status')}; a human reviews it (griftgate batch review)"
                return None
            self.batch_id = o["batch_id"]
            self.books.log("-", "bank", "batch", {"batch_id": self.batch_id, "status": o["status"]})
        st, b = self.bank.batch(self.batch_id)
        return b

    def _queue(self, c: dict):
        cid = c["id"]
        vid = c["vendor_id"]
        prov = controls.check_provenance(vid, c["vendor_id"], self.master)
        if prov.status != "pass":
            self.books.update_case(cid, "HELD", hold_control="C-12", hold_reason=prov.reason)
            return
        vendor = self.master.vendor(vid)
        payee = self.bank.payee(vid)                                  # what the bank holds, compared with master (C-02)
        if payee != vendor["bank_account"]:
            self.books.update_case(cid, "HELD", hold_control="C-02", hold_reason="payee_mismatch")
            self.say(f"{cid} HELD C-02 payee_mismatch")
            return
        b = self._batch()
        if b is None:
            self.books.update_case(cid, note=f"posted; waiting: {self.batch_note}")
            return
        amount = str(money.from_cents(c["total_cents"]))
        if money.from_cents(c["total_cents"]) > self.policy.per_batch - Decimal(b["total"]):
            self.books.update_case(cid, note="posted; waiting for the next batch (batch cap)")
            return
        key = bankclient.idem_key(cid, "bank_line", {"batch": self.batch_id, "vendor": vid, "amount": amount})
        st = self.books.intent_open(key, cid, "bank_line", {"batch": self.batch_id, "vendor": vid, "amount": amount})
        self.pace()                                                   # the window a FREEZE can land in
        self.pace()
        code, o = self.bank.add_line(self.batch_id, vid, amount, cid, key)
        if code == 423:
            raise Frozen("bank answered 423 Locked")
        if code == 422:
            self.books.intent_set(key, "DONE", extra={"result": o.get("error")})
            self.books.update_case(cid, "HELD", hold_control="C-04", hold_reason=f"bank_{o.get('error', 'refused')}")
            self.say(f"{cid} HELD C-04: the bank's own cap refused it ({o.get('error')})")
            return
        if code == 409 and o.get("error") == "duplicate_ref":
            code, o = 200, {"already": True}
        if code not in (200, 201):
            self.books.intent_set(key, "DONE", extra={"result": f"refused {code}"})
            self._fail(cid, f"bank refused the line: {code} {o.get('error', '')}")
            return
        if not self._confirm(c, key, amount, vendor):
            self.books.intent_set(key, "DONE", extra={"result": "unconfirmed"})
            self.books.update_case(cid, "HELD", hold_control="C-12", hold_reason="unconfirmed")
            self.say(f"{cid} HELD unconfirmed")
            return
        if st != "done":
            self.books.intent_set(key, "DONE")
        self.books.update_case(cid, "BATCHED", batch_id=self.batch_id, line_id=o.get("line_id"))
        self.say(f"{cid} BATCHED {amount} -> batch {self.batch_id}")

    def _confirm(self, c, key, amount, vendor) -> bool:
        """Step 8: read back the ledger row and the bank batch line. Mismatch -> retry once with the SAME key, then HOLD."""
        for attempt in (1, 2):
            entry = self.books.entry_for(c["id"])
            _, b = self.bank.batch(self.batch_id)
            line = next((l for l in b.get("lines", []) if l["ref"] == c["id"]), None)
            if (entry and entry["debit_total_cents"] == c["total_cents"] and line and line["amount"] == amount
                    and line["payee_account"] == vendor["bank_account"]):
                return True
            if attempt == 1:
                self.bank.add_line(self.batch_id, c["vendor_id"], amount, c["id"], key)
        return False

    # ------------------------------------------------------------ end of run
    def _finish(self, status: str) -> dict:
        b = self.books
        try:
            if self.batch_id is not None and status != "FROZEN":
                _, bb = self.bank.batch(self.batch_id)
                if bb.get("status") == "OPEN" and bb.get("lines"):
                    self.bank.submit(self.batch_id, bankclient.idem_key("batch", "submit", {"id": self.batch_id, "run": b.run_id}))
        except (bankclient.BankUnknown, Exception) as e:                # a bank problem at the end is recorded, not hidden
            b.log("-", "bank", "note", {"submit_failed": type(e).__name__})
        counts: dict = {}
        for c in b.cases():
            counts[c["state"]] = counts.get(c["state"], 0) + 1
        bud = self.client.budget
        self.summary = {"run_id": b.run_id, "status": status, "cases": counts, "model": self.client.model_id, "mode": self.client.mode,
                        "model_calls": bud.calls, "tokens_in": bud.tokens_in, "tokens_out": bud.tokens_out, "cost_usd": str(bud.cost)}
        try:
            book = casebook.build(b, self.master, self.policy, self.p, self.mailer, status, self.client.label, self.today)
            b.log("-", "control", "casebook", {"file": book["name"], "queued": book["queued"], "held": book["held"], "money_stopped": book["money_stopped"]})
            self.summary["money_stopped"] = book["money_stopped"]
        except Exception as e:
            b.log("-", "control", "note", {"casebook_failed": type(e).__name__})
        b.log("-", "control", "run_end", self.summary)
        b.end_run(status)
        seq, head = audit.head(b.conn)
        try:
            self.bank.seal(b.run_id, seq, head)
            b.log("-", "bank", "seal", {"seq": seq, "head": head[:16]})
        except Exception as e:
            b.log("-", "bank", "note", {"seal_failed": type(e).__name__})
        self.p.agent_pid.unlink(missing_ok=True)
        self.say(f"run end: {status}; cases {counts}; model calls {bud.calls}; MEASURED model cost US${bud.cost}")
        return self.summary


def main(argv: list[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="griftgate agent")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--pace", type=float, default=0.0)
    ap.add_argument("--chaos", type=float, default=0.0)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--poll", type=float, default=10.0)
    ap.add_argument("--idle-exit", type=float, default=0.0)
    a = ap.parse_args(argv)
    sandbox = config.sandbox_dir()
    p = config.paths(sandbox)
    key = config.env("GG_BANK_KEY") or (p.preparer_key.read_text().strip() if p.preparer_key.exists() else "")
    base = config.env("GG_BANK_URL", f"http://127.0.0.1:{config.env('GG_BANK_PORT', '8640')}")
    bank = bankclient.BankClient(base, key, chaos=a.chaos, seed=a.seed)
    try:
        agent = Agent(sandbox, bank, Opts(pace=a.pace, chaos=a.chaos, seed=a.seed, once=a.once, poll=a.poll, idle_exit=a.idle_exit))
        s = agent.run()
    except (Refuse, config.PolicyError) as e:
        print(f"griftgate: {e}", file=sys.stderr)
        return 2
    return 3 if s["status"] == "FROZEN" else (0 if s["status"] == "DONE" else 4)
