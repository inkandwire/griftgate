"""griftgate command line. Standard library only.

  demo [--pace S] [--all] [--keep]      fresh sandbox, bank, board and one unattended run
  init | agent | run | watch            owner and agent entry points
  freeze | thaw                         the kill switch and its undo
  bank init|serve | batch review|reopen|void|release | master show|set-bank
  audit verify|export | traps run | eval | status
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import secrets
import signal
import sys
import time
from pathlib import Path

from . import audit, bankclient, config, control, mailroom
from .books import Books

DEFAULT_TODAY = "2026-11-30"


def _policy():
    return config.load_policy()


def _client(role_file: str = "freeze", key: str = "") -> bankclient.BankClient:
    p = config.paths()
    k = key or control.read_key(getattr(p, f"{role_file}_key"))
    return bankclient.BankClient(control.bank_url(), k)


def _approver_key(args) -> str:
    k = config.env("GG_APPROVER_KEY")
    if not k and getattr(args, "key_file", None):
        k = Path(args.key_file).read_text().strip()
    if not k:
        k = getpass.getpass("Approver key (input hidden): ").strip()
    return k


def load_seed(all_msgs: bool, seed_dir: Path = control.SEED_DIR):
    labels = json.loads((seed_dir / "labels.json").read_text())
    items = []
    for m in labels["messages"]:
        if all_msgs or m.get("demo"):
            items.append((Path(m["file"]).stem, (seed_dir / m["file"]).read_bytes()))
    replies = {r["for_invoice"]: (seed_dir / r["file"]).read_bytes() for r in labels["replies"]}
    return items, replies, labels


# ------------------------------------------------------------ commands

def cmd_init(a):
    pol = _policy()
    r = control.init_sandbox(config.sandbox_dir(), pol, force=a.force)
    print(f"sandbox ready: master {r['master']}")
    print("keys written to sandbox/ (mode 0600). The approver key stays with the human.")
    return 0


def cmd_demo(a):
    pol = _policy()
    os.environ.setdefault("GG_TODAY", DEFAULT_TODAY)
    sandbox = config.sandbox_dir()
    r = control.init_sandbox(sandbox, pol, force=True)
    items, replies, _ = load_seed(a.all)
    c = control.Control(sandbox, pol)
    token = secrets.token_hex(8)
    try:
        c.start_bank()
        c.start_board(token)
        mode = config.env("GG_MODEL_MODE", "tape").upper()
        print(f"griftgate demo | mode {mode} | business date {config.today()} | {len(items)} messages (fake data only)")
        print(f"  bank   http://127.0.0.1:{c.bank_port}   (SANDBOX)")
        print(f"  board  http://127.0.0.1:{c.board_port}")
        print(f"  approver key (shown once, also in sandbox/approver.key): {r['keys']['approver']}")
        print(f"  freeze token (the board button uses it): {token}")
        c.start_feeder(items, replies, gap=a.gap)
        c.start_agent(pace=a.pace, chaos=a.chaos, seed=a.seed, once=False, poll=0.4, idle_exit=max(60, a.pace * 80))
        try:
            rc = c.wait_agent()
        except KeyboardInterrupt:
            c.freeze("ctrl-c")
            rc = 3
        if c.state in ("FROZEN", "FREEZING") or rc == 3:
            _after_freeze(c, a)
        _summary(sandbox)
        if a.keep and c.state != "FROZEN":
            print("board stays up; Ctrl-C to stop")
            try:
                while True:
                    time.sleep(1)
            except KeyboardInterrupt:
                pass
        return 0 if c.state in ("DONE", "THAWED") else 3
    finally:
        c.stop()


def _after_freeze(c: control.Control, a):
    print("\nFrozen. Money is stopped at the bank. In another terminal run:  python3 -m griftgate thaw")
    print("(paste the approver key). Waiting for the thaw; Ctrl-C leaves the bank locked.")
    try:
        while True:
            try:
                if not c.freeze_client.health().get("locked"):
                    break
            except bankclient.BankUnknown:
                pass
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("left locked. The bank stays locked until `griftgate thaw`.")
        return
    c.freeze_report = None
    print("thawed: resuming the run for whatever the freeze left half done")
    c.start_agent(pace=0, idle_exit=6)
    c.wait_agent()
    c.state = "THAWED"


def _summary(sandbox: Path):
    p = config.paths(sandbox)
    b = Books(p.books_db, readonly=True)
    counts: dict = {}
    for cs in b.cases():
        counts[cs["state"]] = counts.get(cs["state"], 0) + 1
    b.close()
    print("\nResult:", ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    books = sorted(p.casebook_dir.glob("casebook-*.html")) if p.casebook_dir.exists() else []
    if books:
        print("Casebook:", config.repo_path(books[-1]))
    out = list(mailroom.list_outbox(p.mail_out))
    print(f"Outbox: {len(out)} message(s) in {config.repo_path(p.mail_out)} (files only; nothing is ever sent)")
    v = _verify(sandbox)
    print(v.line() if hasattr(v, "line") else v)


def _seals(sandbox: Path) -> list | None:
    try:
        return _client("freeze").seals()
    except Exception:
        pass
    import sqlite3
    try:
        conn = sqlite3.connect(f"file:{config.paths(sandbox).bank_db}?mode=ro", uri=True)
        rows = [{"run_id": r[0], "seq": r[1], "head": r[2], "ts": r[3]} for r in conn.execute("SELECT run_id,seq,head,ts FROM seals ORDER BY id")]
        conn.close()
        return rows
    except Exception:
        return None


def _verify(sandbox: Path):
    return audit.verify_db(config.paths(sandbox).books_db, _seals(sandbox))


def cmd_agent(a):
    from . import agent
    return agent.main(a.rest)


def cmd_run(a):
    from . import agent
    return agent.main(["--once"] + a.rest)


def cmd_watch(a):
    from . import agent
    return agent.main(["--poll", "10"] + a.rest)


def cmd_freeze(a):
    c = control.Control(config.sandbox_dir(), _policy(), quiet=False)
    c.freeze("cli")
    return 0


def cmd_thaw(a):
    sandbox = config.sandbox_dir()
    try:
        r = control.thaw(sandbox, _approver_key(a), say=print)
    except (PermissionError, bankclient.BankUnknown) as e:
        print(f"thaw refused: {e}", file=sys.stderr)
        return 1
    print(f"thawed. reconciled: {r['reconciled_done']} already done, {r['reconciled_redo']} safe to redo.")
    if a.reopen:
        key = _approver_key(a) if not config.env("GG_APPROVER_KEY") else config.env("GG_APPROVER_KEY")
        cl = bankclient.BankClient(control.bank_url(), key)
        for b in cl.state()["batches"]:
            if b["status"] == "FROZEN":
                code, o = cl.act(b["id"], "reopen", bankclient.idem_key(f"batch{b['id']}", "reopen", {}))
                print(f"batch {b['id']}: {o.get('status') or o.get('error')}")
    else:
        print("A frozen batch stays FROZEN until `griftgate batch review` (reopen or void it).")
    return 0


def cmd_bank(a):
    from . import bank
    sandbox = config.sandbox_dir()
    if a.action == "init":
        keys = bank.init(sandbox, config.paths(sandbox).master_db, _policy(), force=a.force)
        print("bank initialised. Approver key (shown once):", keys["approver"])
        return 0
    bank.serve(sandbox, a.port or int(config.env("GG_BANK_PORT", "8640")))
    return 0


def cmd_batch(a):
    key = _approver_key(a)
    cl = bankclient.BankClient(control.bank_url(), key)
    if a.action == "review":
        for b in cl.state()["batches"]:
            print(f"batch {b['id']} {b['day']} {b['status']} total {b['total']} lines {b['lines']}")
        return 0
    if not a.id:
        print("give the batch id", file=sys.stderr)
        return 2
    code, o = cl.act(a.id, a.action, bankclient.idem_key(f"batch{a.id}", a.action, {}))
    print(o.get("note") or o.get("status") or o.get("error"))
    return 0 if code == 200 else 1


def cmd_master(a):
    from . import master
    p = config.paths()
    if a.action == "show":
        m = master.Master(p.master_db)
        for v in m.vendors():
            print(f"{v['id']} {v['name']} {v['domain']} bank {v['bank_account']} changed {v['bank_changed_at']}")
        return 0
    key = _approver_key(a)
    cl = bankclient.BankClient(control.bank_url(), key)
    code, o = cl.write(f"/payees/{a.vendor}", {"account": a.account}, bankclient.idem_key(a.vendor, "set_bank", {"a": a.account}))
    if code != 200:
        print(f"bank refused: {o.get('error')}", file=sys.stderr)
        return 1
    master.set_bank(p.master_db, a.vendor, a.account, config.today().isoformat())
    print("master and bank updated together; the C-03 cooling-off starts now.")
    return 0


def cmd_audit(a):
    sandbox = config.sandbox_dir()
    p = config.paths(sandbox)
    if a.action == "verify":
        v = audit.verify_export(Path(a.path)) if a.path else _verify(sandbox)
        print(v.line())
        return 0 if v.ok else 1
    run = a.path or (Books(p.books_db, readonly=True).last_run() or {"run_id": ""})["run_id"]
    out = config.REPO_ROOT / "evidence" / f"{run}.jsonl"
    n = audit.export(p.books_db, run, out, _seals(sandbox))
    print(f"wrote {n} rows to {config.repo_path(out)}")
    return 0


def cmd_traps(a):
    from . import traps
    return traps.main(a)


def cmd_eval(a):
    from . import evaluate
    return evaluate.main(a)


def cmd_status(a):
    sandbox = config.sandbox_dir()
    _summary(sandbox)
    try:
        s = _client("freeze").state()
        print("bank:", "LOCKED" if s["locked"] else "open", "| batches", [(b["id"], b["status"], b["total"]) for b in s["batches"]])
    except Exception:
        print("bank: not running")
    return 0


# ------------------------------------------------------------ parser

def build() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="griftgate", description="An accounts-payable agent that holds the scams. Sandbox only.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("demo", help="fresh sandbox, bank, board and one unattended run")
    d.add_argument("--pace", type=float, default=0.3, help="seconds between steps (use 2 to FREEZE by hand)")
    d.add_argument("--gap", type=float, default=0.15, help="seconds between arriving messages")
    d.add_argument("--chaos", type=float, default=0.0)
    d.add_argument("--seed", type=int, default=0)
    d.add_argument("--all", action="store_true", help="all labelled messages, not just the demo set")
    d.add_argument("--keep", action="store_true", help="keep the board up after the run")
    d.set_defaults(fn=cmd_demo)
    i = sub.add_parser("init", help="build a fresh sandbox")
    i.add_argument("--force", action="store_true")
    i.set_defaults(fn=cmd_init)
    for name, fn in (("agent", cmd_agent), ("run", cmd_run), ("watch", cmd_watch)):
        s = sub.add_parser(name)
        s.add_argument("rest", nargs=argparse.REMAINDER)
        s.set_defaults(fn=fn)
    sub.add_parser("freeze").set_defaults(fn=cmd_freeze)
    t = sub.add_parser("thaw")
    t.add_argument("--key-file")
    t.add_argument("--reopen", action="store_true", help="also reopen frozen batches")
    t.set_defaults(fn=cmd_thaw)
    b = sub.add_parser("bank")
    b.add_argument("action", choices=("init", "serve"))
    b.add_argument("--port", type=int)
    b.add_argument("--force", action="store_true")
    b.set_defaults(fn=cmd_bank)
    bt = sub.add_parser("batch")
    bt.add_argument("action", choices=("review", "reopen", "void", "release"))
    bt.add_argument("id", nargs="?", type=int)
    bt.add_argument("--key-file")
    bt.set_defaults(fn=cmd_batch)
    m = sub.add_parser("master")
    m.add_argument("action", choices=("show", "set-bank"))
    m.add_argument("vendor", nargs="?")
    m.add_argument("account", nargs="?")
    m.add_argument("--key-file")
    m.set_defaults(fn=cmd_master)
    au = sub.add_parser("audit")
    au.add_argument("action", choices=("verify", "export"))
    au.add_argument("path", nargs="?", help="verify: an exported .jsonl; export: a run id")
    au.set_defaults(fn=cmd_audit)
    tr = sub.add_parser("traps")
    tr.add_argument("action", choices=("run",))
    tr.add_argument("pack", help="folder with manifest.json (or the seed folder)")
    tr.add_argument("--out", default="trap-results")
    tr.set_defaults(fn=cmd_traps)
    ev = sub.add_parser("eval")
    ev.add_argument("--runs", type=int, default=1)
    ev.add_argument("--out", default="eval")
    ev.set_defaults(fn=cmd_eval)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    return ap


def main(argv: list[str] | None = None) -> int:
    config.load_env()
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in ("agent", "run", "watch"):          # agent flags pass straight through
        from . import agent
        return agent.main({"agent": [], "run": ["--once"], "watch": ["--poll", "10"]}[argv[0]] + argv[1:])
    a = build().parse_args(argv)
    try:
        return a.fn(a)
    except KeyboardInterrupt:
        return 130
    except (config.PolicyError, FileExistsError) as e:
        print(f"griftgate: {e}", file=sys.stderr)
        return 2
