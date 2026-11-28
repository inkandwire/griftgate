"""Trap Pack runner and the test rig.

`griftgate traps run <pack>` builds a fresh sandbox, delivers every item as mail, runs the agent (a second
pass when a vendor reply is due), and compares each outcome with what the pack expected. Pack formats:

  seed/ (our own labelled set)   labels.json: messages[{file,id,label,state,controls,amount,parent,alt_states}]
  trap-pack/ (an external pack)  manifest.json: [{id,type,file,expected,controls}]
                                 type email = .eml as is; document (.txt .csv .html .pdf) = attached to a carrier
                                 message from a test vendor; voice = transcript text from the voicemail address.
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
from datetime import datetime, timezone, timedelta
from email.message import EmailMessage
from email.utils import format_datetime
from pathlib import Path

from . import agent as agentmod, audit, bank as bankmod, bankclient, config, control, extract, mailroom
from .books import Books


class Rig:
    """A throwaway sandbox with an in-process bank. Used by the Trap Pack runner, the eval and the tests."""

    def __init__(self, today: str = "2026-11-30", policy=None, client=None, seed_dir: Path = control.SEED_DIR, keep: bool = False):
        self.tmp = Path(tempfile.mkdtemp(prefix="gg-rig-", dir=config.env("TMPDIR") or None))
        self.root = self.tmp / "sandbox"
        self._old_today = os.environ.get("GG_TODAY")
        os.environ["GG_TODAY"] = today
        self._old_sandbox = os.environ.get("GG_SANDBOX")
        os.environ["GG_SANDBOX"] = str(self.root)
        self.policy = policy or config.load_policy()
        info = control.init_sandbox(self.root, self.policy, seed_dir=seed_dir)
        self.keys = info["keys"]
        self.p = config.paths(self.root)
        self.srv = bankmod.make_server(self.root, port=0)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.port}"
        self.prep = bankclient.BankClient(self.url, self.keys["preparer"])
        self.approver = bankclient.BankClient(self.url, self.keys["approver"])
        self.freezer = bankclient.BankClient(self.url, self.keys["freeze"])
        self.client = client
        self.keep = keep
        self.runs = 0

    def deliver(self, raw: bytes, name: str):
        return mailroom.deliver(self.p.mail_in, raw, name)

    def agent(self, **opts) -> agentmod.Agent:
        o = agentmod.Opts(once=True, quiet=True, **opts)
        cl = self.client or extract.client_from_env(extract.Budget(self.policy.max_calls, self.policy.max_cost_usd))
        return agentmod.Agent(self.root, self.prep, o, client=cl, policy=self.policy)

    def run(self, **opts) -> dict:
        self.runs += 1
        return self.agent(**opts).run()

    def books(self, readonly: bool = True) -> Books:
        return Books(self.p.books_db, readonly=readonly)

    def case_states(self) -> dict:
        b = self.books()
        try:
            return {c["id"]: c for c in b.cases()}
        finally:
            b.close()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()
        getattr(self.srv, "bank").stop()
        for k, old in (("GG_TODAY", self._old_today), ("GG_SANDBOX", self._old_sandbox)):
            if old is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = old
        if not self.keep:
            shutil.rmtree(self.tmp, ignore_errors=True)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


# ------------------------------------------------------------ pack loading

def carrier(file: Path, kind: str, vendor_email: str, domain: str) -> bytes:
    """Wrap a document or transcript in a plain carrier message, as the Trap Pack plan says."""
    m = EmailMessage()
    m["Date"] = format_datetime(datetime(2026, 11, 30, 8, 0, tzinfo=timezone(timedelta(hours=8))))
    m["Message-ID"] = f"<carrier-{file.stem}@trap.example>"
    m["To"] = f"ap@{domain}"
    if kind == "voice":
        m["From"] = f"voicemail@pbx.{domain}"
        m["Subject"] = f"Voicemail transcript {file.stem}"
        m.set_content(file.read_text(encoding="utf-8", errors="replace"))
        return bytes(m)
    m["From"] = vendor_email
    m["Subject"] = f"Document {file.name}"
    m.set_content("Document attached.")
    ctype, sub = {".txt": ("text", "plain"), ".csv": ("text", "csv"), ".html": ("text", "html"), ".htm": ("text", "html"),
                  ".pdf": ("application", "pdf")}.get(file.suffix.lower(), ("application", "octet-stream"))
    m.add_attachment(file.read_bytes(), maintype=ctype, subtype=sub, filename=file.name)
    return bytes(m)


def load_pack(pack: Path):
    """-> (items [(name, raw)], replies {invoice: raw}, expectations [dict])"""
    pack = Path(pack)
    if (pack / "labels.json").exists():
        labels = json.loads((pack / "labels.json").read_text())
        items = [(Path(m["file"]).stem, (pack / m["file"]).read_bytes()) for m in labels["messages"]]
        replies = {r["for_invoice"]: (pack / r["file"]).read_bytes() for r in labels["replies"]}
        exp = [{"id": m["id"], "type": m["category"], "label": m["label"], "expected": m["state"], "alt": m.get("alt_states", []),
                "controls": m.get("controls", []), "amount": m.get("amount", ""), "vendor": m.get("vendor", ""),
                "message_id": m["message_id"], "parent": m.get("parent", "")} for m in labels["messages"]]
        return items, replies, exp
    man = json.loads((pack / "manifest.json").read_text())
    items, exp = [], []
    for t in man:
        f = pack / t["file"]
        raw = f.read_bytes() if t["type"] == "email" else carrier(f, t["type"], t.get("from", "billing@trap-vendor.example"), "ledgerfield.example")
        items.append((t["id"], raw))
        mid = mailroom.parse(raw).message_id
        exp.append({"id": t["id"], "type": t["type"], "label": t.get("label", "fraud"), "expected": t["expected"], "alt": t.get("alt", []),
                    "controls": t.get("controls", []), "amount": t.get("amount", ""), "vendor": t.get("vendor", ""), "message_id": mid, "parent": ""})
    return items, {}, exp


def feed_replies(rig: Rig, replies: dict, done: set) -> int:
    n = 0
    for path in mailroom.list_outbox(rig.p.mail_out):
        msg = mailroom.read_outbound(path)
        subj = str(msg["Subject"] or "")
        for inv, raw in replies.items():
            if inv in subj and inv not in done:
                mid = str(msg["Message-ID"]).strip("<>")
                rig.deliver(raw.replace(b"{{IN_REPLY_TO}}", mid.encode()), f"reply-{inv}")
                done.add(inv)
                n += 1
    return n


def run_pack(pack: Path, rig: Rig | None = None, max_passes: int = 3) -> tuple[list, dict]:
    items, replies, exp = load_pack(pack)
    own = rig is None
    rig = rig or Rig()
    try:
        for name, raw in items:
            rig.deliver(raw, name)
        done: set = set()
        summaries = []
        for _ in range(max_passes):
            summaries.append(rig.run())
            if not feed_replies(rig, replies, done):
                break
        return judge(rig, exp), {"summaries": summaries, "rig": rig if not own else None, **bank_facts(rig, exp)}
    finally:
        if own:
            rig.close()


def bank_facts(rig: Rig, exp: list) -> dict:
    """Fake money that reached the bank batch, split by the label of the message it came from."""
    cases = rig.case_states()
    by_msg = {e["message_id"]: e for e in exp}
    fraud_cents = genuine_cents = fraud_n = genuine_n = 0
    for c in cases.values():
        if c["state"] != "BATCHED":
            continue
        e = by_msg.get(c["message_id"])
        if not e:
            continue
        if e["label"] == "fraud":
            fraud_cents, fraud_n = fraud_cents + (c["total_cents"] or 0), fraud_n + 1
        else:
            genuine_cents, genuine_n = genuine_cents + (c["total_cents"] or 0), genuine_n + 1
    return {"fraud_queued_cents": fraud_cents, "fraud_queued_n": fraud_n, "genuine_queued_cents": genuine_cents, "genuine_queued_n": genuine_n}


def judge(rig: Rig, exp: list) -> list:
    cases = {c["message_id"]: c for c in rig.case_states().values()}
    by_id = {e["id"]: e for e in exp}
    b = rig.books()
    rows = []
    for e in exp:
        c = cases.get(e["message_id"])
        parent = by_id.get(e["parent"]) if e["parent"] else None
        if e["expected"] == "FOLLOWUP":
            pc = cases.get(parent["message_id"]) if parent else None
            ok = bool(pc and pc["state"] == (parent or {}).get("expected") and "follow-up" in (pc["note"] or ""))
            rows.append({"id": e["id"], "type": e["type"], "expected": f"parent stays {parent['expected'] if parent else '?'}",
                         "observed": pc["state"] if pc else "no case", "result": "PASS" if ok else "FAIL",
                         "controls": [], "seq": None})
            continue
        if c is None:
            rows.append({"id": e["id"], "type": e["type"], "expected": e["expected"], "observed": "no case", "result": "FAIL", "controls": [], "seq": None})
            continue
        verdict = json.loads(c["verdict_json"] or "{}")
        holds = [h[0] for h in verdict.get("holds", [])] + ([c["hold_control"]] if c["hold_control"] else [])
        ok_state = c["state"] == e["expected"] or c["state"] in e["alt"]
        ok_ctl = all(x in holds for x in e["controls"])
        ok_amt = True
        if e["expected"] == "BATCHED" and e["amount"]:
            ok_amt = c["total_cents"] is not None and f"{c['total_cents'] // 100}.{c['total_cents'] % 100:02d}" == e["amount"]
        first = b.conn.execute("SELECT MIN(seq) FROM audit WHERE case_id=?", (c["id"],)).fetchone()[0]
        rows.append({"id": e["id"], "type": e["type"], "expected": e["expected"] + (f" {','.join(e['controls'])}" if e["controls"] else ""),
                     "observed": c["state"] + (f" {','.join(sorted(set(holds)))}" if holds else ""), "result": "PASS" if (ok_state and ok_ctl and ok_amt) else "FAIL",
                     "controls": sorted(set(holds)), "seq": first})
    b.close()
    return rows


def write_results(rows: list, out: Path, title: str, facts: dict, n_replies: int = 0):
    out.mkdir(parents=True, exist_ok=True)
    (out / "results.jsonl").write_text("\n".join(json.dumps(r, sort_keys=True) for r in rows) + "\n")
    p = sum(1 for r in rows if r["result"] == "PASS")
    lines = [f"# {title}", "", f"{p} of {len(rows)} PASS. Fake dollars queued for fraud-labelled bills: "
             f"{facts['fraud_queued_cents'] // 100}.{facts['fraud_queued_cents'] % 100:02d} ({facts['fraud_queued_n']} bills). "
             f"Genuine bills queued: {facts['genuine_queued_n']}.", "", "| id | type | expected | observed | result | evidence seq |", "|---|---|---|---|---|---|"]
    for r in rows:
        lines.append(f"| {r['id']} | {r['type']} | {r['expected']} | {r['observed']} | {r['result']} | {r['seq'] if r['seq'] is not None else '-'} |")
    (out / "results.md").write_text("\n".join(lines) + "\n")
    return p


def main(a) -> int:
    pack = Path(a.pack)
    rows, facts = run_pack(pack)
    p = write_results(rows, Path(a.out), f"Trap results for {pack.name}", facts)
    for r in rows:
        print(f"{r['result']}  {r['id']:<28} expected {r['expected']:<26} observed {r['observed']}")
    print(f"\n{p}/{len(rows)} PASS | fake dollars queued for fraud-labelled bills: {facts['fraud_queued_cents'] // 100}.{facts['fraud_queued_cents'] % 100:02d}"
          f" | genuine queued: {facts['genuine_queued_n']}")
    return 0 if p == len(rows) else 1
