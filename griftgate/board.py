"""The case board: http://127.0.0.1:8641, loopback only, one self-contained page, no CDN, no web fonts.

GET /            the page (the freeze token is baked in at serve time)
GET /state.json  columns, run strip, meters, bank panel (polled once a second)
GET /case/<id>   the evidence trail of one case (audit rows)
POST /freeze     the only write; needs the session token in X-Freeze-Token
"""
from __future__ import annotations

import hmac
import json
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import casebook, config, money
from .books import Books
from .master import Master

COLUMNS = (
    ("inbox", "Inbox", ("RECEIVED",)),
    ("checking", "Checking", ("EXTRACTED", "CHECKED", "FAILED")),
    ("waiting", "Waiting on vendor", ("WAITING_VENDOR",)),
    ("cleared", "Cleared", ("CLEAR", "POSTED")),
    ("queued", "Queued for payment", ("BATCHED",)),
    ("held", "Held", ("HELD", "DUPLICATE", "PARKED")),
    ("filed", "Filed, not an invoice", ("FILED",)),
)
_STATE_COL = {s: k for k, _, states in COLUMNS for s in states}


class View:
    """Reads books.db, master.db and the bank. Never writes."""

    def __init__(self, sandbox: Path, policy, bank, run_state=None):
        self.p, self.policy, self.bank, self.run_state = config.paths(sandbox), policy, bank, run_state

    def state(self) -> dict:
        out: dict = {"columns": [{"key": k, "title": t, "cards": []} for k, t, _ in COLUMNS], "sandbox": True}
        cols = {c["key"]: c for c in out["columns"]}
        try:
            b = Books(self.p.books_db, readonly=True)
            m = Master(self.p.master_db)
        except Exception as e:
            out.update({"run": {"state": "NOT_STARTED", "detail": type(e).__name__}, "meters": {}, "bank": {"log": []}})
            return out
        try:
            held = 0
            for c in b.cases():
                v = m.vendor(c["vendor_id"]) if c["vendor_id"] else None
                card = {"id": c["id"], "vendor": v["name"] if v else "(unknown vendor)", "invoice": c["invoice_number"] or "",
                        "amount": money.fmt(money.from_cents(c["total_cents"])) if c["total_cents"] else "", "state": c["state"],
                        "note": c["note"] or ""}
                if c["state"] in ("HELD", "DUPLICATE", "PARKED"):
                    ctl = c["hold_control"] or ""
                    card["control"] = ctl
                    card["reason"] = casebook.explain(ctl, c["hold_reason"] or "") if c["hold_reason"] else (c["note"] or "needs the owner")
                if c["state"] == "HELD":
                    held += c["total_cents"] or 0
                cols[_STATE_COL.get(c["state"], "checking")]["cards"].append(card)
            run = b.last_run()
            calls = b.counter(f"calls:{run['run_id']}") if run else 0
            state = (self.run_state() if self.run_state else None) or (run["status"] if run else "NOT_STARTED")
            out["run"] = {"state": state, "run_id": run["run_id"] if run else "", "mode": ("TAPE" if run and run["mode"] == "TAPE" else
                          f"LIVE {run['model']}" if run else ""), "policy_hash": (run["policy_hash"] or "")[:12] if run else "",
                          "business_date": run["business_date"] if run else ""}
            bank_state = self._bank_state()
            batch_total = "0.00"
            for bt in bank_state.get("batches", []):
                if bt["status"] in ("OPEN", "FROZEN", "AWAITING_APPROVAL"):
                    batch_total = bt["total"]
            out["meters"] = {"batch_total": batch_total, "batch_cap": str(self.policy.per_batch), "money_held": str(money.from_cents(held)),
                             "calls": calls, "calls_cap": self.policy.max_calls}
            out["bank"] = {"locked": bank_state.get("locked"), "log": self._bank_log(), "freeze": bank_state.get("freeze", {})}
        finally:
            b.close()
            m.close()
        return out

    def _bank_state(self) -> dict:
        try:
            return self.bank.state()
        except Exception:
            return {}

    def _bank_log(self) -> list:
        try:
            return [{k: r[k] for k in ("id", "ts", "method", "path", "role", "status", "note")} for r in self.bank.log(20)]
        except Exception:
            return []

    def case(self, cid: str) -> dict:
        conn = sqlite3.connect(f"file:{self.p.books_db}?mode=ro", uri=True)
        try:
            rows = conn.execute("SELECT seq,ts,actor,kind,data FROM audit WHERE case_id=? ORDER BY seq", (cid,)).fetchall()
        finally:
            conn.close()
        return {"case": cid, "rows": [{"seq": r[0], "ts": r[1], "actor": r[2], "kind": r[3], "data": json.loads(r[4])} for r in rows]}


def make_server(view: View, token: str, on_freeze, host: str = "127.0.0.1", port: int = 8641):
    if host != "127.0.0.1":
        raise ValueError("the board binds to 127.0.0.1 only")
    page = PAGE.replace("__FREEZE_TOKEN__", token).encode()

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _send(self, status, body: bytes, ctype="application/json"):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            try:
                if self.path == "/":
                    return self._send(200, page, "text/html; charset=utf-8")
                if self.path == "/state.json":
                    return self._send(200, json.dumps(view.state()).encode())
                if self.path.startswith("/case/"):
                    cid = self.path[6:].split("?")[0]
                    if not cid.replace("-", "").isalnum():
                        return self._send(404, b'{"error":"not_found"}')
                    return self._send(200, json.dumps(view.case(cid)).encode())
                return self._send(404, b'{"error":"not_found"}')
            except Exception as e:
                return self._send(500, json.dumps({"error": type(e).__name__}).encode())

        def do_POST(self):
            if self.path != "/freeze":
                return self._send(404, b'{"error":"not_found"}')
            n = int(self.headers.get("Content-Length") or 0)
            if n:
                self.rfile.read(min(n, 4096))
            if not hmac.compare_digest(self.headers.get("X-Freeze-Token", ""), token):
                return self._send(403, b'{"error":"bad_token"}')
            threading.Thread(target=on_freeze, args=("button",), daemon=True).start()
            return self._send(202, b'{"freezing":true}')

        def log_message(self, format, *args):
            pass

    srv = ThreadingHTTPServer((host, port), H)
    srv.daemon_threads = True
    return srv


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>griftgate case board (SANDBOX)</title>
<style>
:root{--bg:#eef1f4;--panel:#fff;--ink:#14202b;--muted:#4a5a68;--edge:#6b7c8a;--red:#a4151f;--green:#17613a;--amber:#7a5200;--blue:#1f4e79}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
header{display:flex;flex-wrap:wrap;gap:.75rem 1.5rem;align-items:center;padding:.75rem 1rem;background:var(--panel);border-bottom:2px solid var(--ink)}
h1{font-size:1.1rem;margin:0}
.tag{border:2px solid var(--red);color:var(--red);padding:0 .4rem;font-weight:700}
.strip{display:flex;flex-wrap:wrap;gap:.5rem 1.25rem;color:var(--muted)}
.strip b{color:var(--ink)}
#run{font-weight:700}
#run.FROZEN,#run.FREEZING{color:var(--red)}
#run.DONE{color:var(--green)}
button#freeze{margin-left:auto;font:700 1.2rem system-ui;padding:.6rem 1.6rem;background:var(--red);color:#fff;border:3px solid var(--ink);border-radius:4px;cursor:pointer;min-height:44px}
button#freeze:focus-visible,.card:focus-visible{outline:3px solid var(--blue);outline-offset:2px}
button#freeze[disabled]{background:#6b7c8a;cursor:default}
main{display:grid;grid-template-columns:repeat(6,minmax(11rem,1fr));gap:.6rem;padding:.75rem 1rem;overflow-x:auto}
.col{background:var(--panel);border:1px solid var(--edge);border-radius:3px;min-height:12rem}
.col h2{font-size:.9rem;margin:0;padding:.4rem .6rem;border-bottom:1px solid var(--edge);display:flex;justify-content:space-between}
.card{display:block;width:calc(100% - .8rem);margin:.4rem;padding:.4rem .5rem;text-align:left;font:inherit;color:inherit;background:#f8fafb;border:1px solid var(--edge);border-radius:3px;cursor:pointer}
.card.held{border-left:5px solid var(--red)}
.card.queued{border-left:5px solid var(--green)}
.card .id{font-weight:700}.card .why{color:var(--red);font-size:.85rem}.card .sub{color:var(--muted);font-size:.85rem}
section.lower{display:grid;grid-template-columns:2fr 1fr;gap:.6rem;padding:0 1rem 1rem}
.box{background:var(--panel);border:1px solid var(--edge);border-radius:3px;padding:.5rem .75rem;overflow:auto;max-height:22rem}
.box h2{font-size:.95rem;margin:.1rem 0 .4rem}
table{border-collapse:collapse;width:100%;font-size:.82rem}td,th{text-align:left;padding:.15rem .4rem;border-bottom:1px solid #c5cfd8}
tr.bad td{color:var(--red);font-weight:600}
pre{white-space:pre-wrap;word-break:break-word;font-size:.8rem;margin:0}
.meter{display:flex;flex-wrap:wrap;gap:.3rem 1.2rem}
@media (max-width:900px){section.lower{grid-template-columns:1fr}}
@media (prefers-reduced-motion:no-preference){.card{transition:background-color .2s}}
</style></head><body>
<header><h1>griftgate case board</h1><span class="tag">SANDBOX</span>
<div class="strip"><span>Run <b id="run">-</b></span><span>Mode <b id="mode">-</b></span><span>Policy <b id="pol">-</b></span>
<span>Batch <b id="m-batch">-</b></span><span>Held <b id="m-held">-</b></span><span>Model calls <b id="m-calls">-</b></span></div>
<button id="freeze" type="button">FREEZE</button></header>
<main id="cols" aria-live="polite"></main>
<section class="lower"><div class="box"><h2>Bank requests (last 20, from the bank's own log)</h2><table id="bank"><tbody></tbody></table></div>
<div class="box"><h2 id="evh">Click a card for its evidence</h2><pre id="ev"></pre></div></section>
<script>
const TOKEN="__FREEZE_TOKEN__";
const $=id=>document.getElementById(id);
function el(t,c,x){const e=document.createElement(t);if(c)e.className=c;if(x!==undefined)e.textContent=x;return e}
function render(s){
 const r=s.run||{};$('run').textContent=r.state||'-';$('run').className=r.state||'';
 $('mode').textContent=r.mode||'-';$('pol').textContent=r.policy_hash||'-';
 const m=s.meters||{};$('m-batch').textContent=(m.batch_total||'0.00')+' of '+(m.batch_cap||'-');
 $('m-held').textContent=m.money_held||'0.00';$('m-calls').textContent=(m.calls||0)+' of '+(m.calls_cap||'-');
 const cols=$('cols');cols.textContent='';
 for(const c of s.columns||[]){const d=el('div','col');const h=el('h2');h.appendChild(el('span','',c.title));h.appendChild(el('span','',String(c.cards.length)));d.appendChild(h);
  for(const k of c.cards){const b=el('button','card '+c.key);b.type='button';
   if(c.key==='held')b.classList.add('held');b.appendChild(el('div','id',k.id+'  '+(k.amount||'')));
   b.appendChild(el('div','',k.vendor));if(k.invoice)b.appendChild(el('div','sub',k.invoice));
   if(k.control)b.appendChild(el('div','why',k.control+' '+(k.reason||'')));else if(k.note&&c.key==='waiting')b.appendChild(el('div','sub',k.note));
   b.onclick=()=>showCase(k.id);d.appendChild(b)}
  cols.appendChild(d)}
 const tb=$('bank').querySelector('tbody');tb.textContent='';
 for(const l of (s.bank&&s.bank.log)||[]){const tr=el('tr',l.status>=400?'bad':'');
  for(const v of [l.ts.slice(11,23),l.method+' '+l.path,l.role,String(l.status),l.note])tr.appendChild(el('td','',v));tb.appendChild(tr)}
 const fz=(s.bank&&s.bank.freeze)||{};
 if(fz.locked){const tr=el('tr','');const td=el('td','','Bank LOCKED: writes accepted after FREEZE '+fz.writes_accepted_after_freeze+', refused '+fz.writes_rejected_after_freeze);td.colSpan=5;tr.appendChild(td);tb.insertBefore(tr,tb.firstChild)}
 $('freeze').disabled=['FROZEN','FREEZING'].includes(r.state);
}
async function poll(){try{const r=await fetch('/state.json',{cache:'no-store'});render(await r.json())}catch(e){$('run').textContent='board offline'}}
async function showCase(id){const r=await fetch('/case/'+encodeURIComponent(id));const j=await r.json();
 $('evh').textContent='Evidence: '+id;$('ev').textContent=j.rows.map(x=>x.seq+' '+x.actor+'/'+x.kind+' '+JSON.stringify(x.data)).join('\\n')}
$('freeze').onclick=async()=>{$('freeze').disabled=true;await fetch('/freeze',{method:'POST',headers:{'X-Freeze-Token':TOKEN}});poll()};
poll();setInterval(poll,1000);
</script></body></html>
"""
