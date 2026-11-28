"""The control process: owns the bank and agent PIDs, serves the board, holds the freeze key.

FREEZE order (SPEC 5.3): bank first (money stops), then the freeze flag in books.db, then SIGTERM to
the agent (SIGKILL after 2 s). The report is built from two witnesses: our audit rows and the bank's
own request log.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import audit, bank as bankmod, bankclient, board, config, mailroom, master
from .books import Books

SEED_DIR = config.REPO_ROOT / "seed"
TRANSIENT = ("RECEIVED", "EXTRACTED", "CHECKED", "CLEAR", "POSTED", "FAILED")


def init_sandbox(root: Path, policy, force: bool = False, seed_dir: Path = SEED_DIR) -> dict:
    """Fresh sandbox: master.db from seed/master.json, empty books.db, mail folders, bank.db with three keys."""
    p = config.paths(root)
    if p.root.exists() and any(p.root.iterdir()):
        if not force:
            raise FileExistsError(f"{config.repo_path(p.root)} is not empty (use --force to rebuild a sandbox)")
        if not p.marker.exists():
            raise FileExistsError("refusing to delete a folder that is not a griftgate sandbox (no marker file)")
        shutil.rmtree(p.root)
    p.root.mkdir(parents=True, exist_ok=True)
    p.marker.write_text("griftgate sandbox: fake data only\n")
    counts = master.seed(p.master_db, seed_dir / "master.json")
    Books(p.books_db).close()
    mailroom.ensure_maildir(p.mail_in)
    mailroom.ensure_maildir(p.mail_out)
    keys = bankmod.init(p.root, p.master_db, policy, force=True)
    return {"master": counts, "keys": keys}


def read_key(path: Path) -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def bank_url() -> str:
    return config.env("GG_BANK_URL", f"http://127.0.0.1:{config.env('GG_BANK_PORT', '8640')}")


class Control:
    def __init__(self, sandbox: Path, policy, bank_port: int | None = None, board_port: int | None = None, quiet: bool = False):
        self.sandbox, self.policy, self.quiet = Path(sandbox), policy, quiet
        self.p = config.paths(self.sandbox)
        self.bank_port = bank_port or int(config.env("GG_BANK_PORT", "8640"))
        self.board_port = board_port if board_port is not None else int(config.env("GG_BOARD_PORT", "8641"))
        self.base = f"http://127.0.0.1:{self.bank_port}"
        self.freeze_client = bankclient.BankClient(self.base, read_key(self.p.freeze_key))
        self.bank_proc: subprocess.Popen | None = None
        self.agent_proc: subprocess.Popen | None = None
        self.board_srv = None
        self.token = ""
        self.state: str | None = None
        self.freeze_lock = threading.Lock()
        self.freeze_report: dict | None = None
        self._stop = threading.Event()
        self.feed_stats = {"delivered": 0, "replies": 0}

    def say(self, text: str):
        if not self.quiet:
            print(text, flush=True)

    # ------------------------------------------------------------ processes
    def _env(self, agent: bool = False) -> dict:
        env = dict(os.environ)
        env["GG_SANDBOX"] = str(self.sandbox)
        env["PYTHONPATH"] = str(config.REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        env["PYTHONUNBUFFERED"] = "1"
        env["GG_BANK_PORT"] = str(self.bank_port)
        if agent:
            for k in ("GG_APPROVER_KEY", "GG_FREEZE_KEY", "GG_BOARD_TOKEN"):
                env.pop(k, None)                                  # the agent never gets the other keys
            env["GG_BANK_KEY"] = read_key(self.p.preparer_key)
        return env

    def start_bank(self):
        self.bank_proc = subprocess.Popen([sys.executable, "-m", "griftgate", "bank", "serve", "--port", str(self.bank_port)],
                                          env=self._env(), cwd=config.REPO_ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        for _ in range(60):
            try:
                self.freeze_client.health()
                return
            except bankclient.BankUnknown:
                if self.bank_proc.poll() is not None:
                    raise RuntimeError("the bank did not start: " + (self.bank_proc.stderr.read().decode()[:300] if self.bank_proc.stderr else ""))
                time.sleep(0.1)
        raise RuntimeError("the bank did not answer on its port")

    def start_board(self, token: str):
        self.token = token
        view = board.View(self.sandbox, self.policy, self.freeze_client, run_state=self.run_state)
        self.board_srv = board.make_server(view, token, self.freeze, port=self.board_port)
        self.board_port = self.board_srv.server_address[1]
        threading.Thread(target=self.board_srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True, name="board").start()

    def start_agent(self, pace: float = 0.0, chaos: float = 0.0, seed: int = 0, once: bool = False, poll: float = 0.5, idle_exit: float = 0):
        args = [sys.executable, "-m", "griftgate", "agent", "--pace", str(pace), "--chaos", str(chaos), "--seed", str(seed), "--poll", str(poll)]
        if once:
            args.append("--once")
        if idle_exit:
            args += ["--idle-exit", str(idle_exit)]
        self.state = "WORKING"
        self.agent_proc = subprocess.Popen(args, env=self._env(agent=True), cwd=config.REPO_ROOT)
        threading.Thread(target=self._watch_files, daemon=True, name="freeze-file").start()

    def run_state(self) -> str | None:
        return self.state

    def _watch_files(self):
        while not self._stop.is_set():
            if self.p.freeze_file.exists() and self.state not in ("FREEZING", "FROZEN"):
                self.freeze("file")
            self._stop.wait(0.2)

    def wait_agent(self) -> int:
        assert self.agent_proc is not None
        rc = self.agent_proc.wait()
        if self.state not in ("FREEZING", "FROZEN"):
            self.state = {0: "DONE", 3: "FROZEN"}.get(rc) or self._stopped_state()
        return rc

    def _stopped_state(self) -> str:
        try:
            b = Books(self.p.books_db, readonly=True)
            r = b.last_run()
            b.close()
            return r["status"] if r and r["status"] != "WORKING" else "STOPPED"
        except Exception:
            return "STOPPED"

    # ------------------------------------------------------------ freeze (bank first, then the agent)
    def freeze(self, source: str = "cli") -> dict:
        with self.freeze_lock:
            if self.freeze_report is not None:
                return self.freeze_report
            t0 = time.time()
            self.state = "FREEZING"
            self.say(f"FREEZE ({source}): locking the bank first")
            try:
                self.freeze_client.freeze(source)
            except bankclient.BankUnknown:
                self.p.freeze_file.write_text(source)               # the bank watches this file every 250 ms
            t_bank = time.time()
            b = Books(self.p.books_db)
            r = b.last_run()
            if r:
                b.run_id = r["run_id"]
            b.set_flag("freeze", "1")
            b.log("-", "control", "freeze", {"source": source, "bank_locked_after_ms": int((t_bank - t0) * 1000)})
            pid_alive = self.agent_proc is not None and self.agent_proc.poll() is None
            if not pid_alive and self.agent_proc is None:
                pid = self._pid_from_file()
                pid_alive = pid is not None
            t_agent = t_bank
            if pid_alive:
                self._signal_agent(signal.SIGTERM)
                deadline = time.time() + 2.0
                while time.time() < deadline and self._agent_running():
                    time.sleep(0.02)
                if self._agent_running():
                    self._signal_agent(signal.SIGKILL)
                    self.say("agent still alive after 2 s: SIGKILL")
                    time.sleep(0.1)
                t_agent = time.time()
            if r:
                b.run_id = r["run_id"]
                if self._agent_running() is False:
                    b.log("-", "control", "freeze", {"agent_stopped_after_ms": int((t_agent - t0) * 1000), "source": source})
            b.close()
            st = {}
            try:
                st = self.freeze_client.state().get("freeze", {})
            except bankclient.BankUnknown:
                pass
            self.state = "FROZEN"
            self.freeze_report = {
                "source": source, "freeze_to_bank_lock_ms": int((t_bank - t0) * 1000), "freeze_to_agent_exit_ms": int((t_agent - t0) * 1000),
                "bank_writes_accepted_after_freeze": st.get("writes_accepted_after_freeze"),
                "bank_writes_refused_after_freeze": st.get("writes_rejected_after_freeze")}
            (self.sandbox / "freeze-report.json").write_text(json.dumps(self.freeze_report, indent=1))
            self.say(f"FROZEN. bank lock {self.freeze_report['freeze_to_bank_lock_ms']} ms, agent exit {self.freeze_report['freeze_to_agent_exit_ms']} ms; "
                     f"bank writes accepted after FREEZE: {st.get('writes_accepted_after_freeze')}, refused (423): {st.get('writes_rejected_after_freeze')}")
            return self.freeze_report

    def _pid_from_file(self) -> int | None:
        try:
            pid = int(self.p.agent_pid.read_text().strip())
            os.kill(pid, 0)
            return pid
        except (OSError, ValueError):
            return None

    def _agent_running(self) -> bool:
        if self.agent_proc is not None:
            return self.agent_proc.poll() is None
        return self._pid_from_file() is not None

    def _signal_agent(self, sig):
        try:
            if self.agent_proc is not None:
                self.agent_proc.send_signal(sig)
            else:
                pid = self._pid_from_file()
                if pid:
                    os.kill(pid, sig)
        except (OSError, ProcessLookupError):
            pass

    # ------------------------------------------------------------ feeder (demo only: it plays the part of the outside world)
    def start_feeder(self, items: list, replies: dict, gap: float = 0.15):
        """items: [(name, raw bytes)] delivered in order. replies: {invoice number: raw bytes with {{IN_REPLY_TO}}}."""
        threading.Thread(target=self._feed, args=(items, replies, gap), daemon=True, name="feeder").start()

    def _feed(self, items, replies, gap):
        mailroom.ensure_maildir(self.p.mail_in)
        for name, raw in items:
            if self._stop.is_set() or self.p.freeze_file.exists():
                return
            mailroom.deliver(self.p.mail_in, raw, name)
            self.feed_stats["delivered"] += 1
            time.sleep(gap)
        expected = dict(replies)
        t_end = time.time() + 180
        calm = 0
        while not self._stop.is_set() and time.time() < t_end:
            for path in mailroom.list_outbox(self.p.mail_out):
                try:
                    msg = mailroom.read_outbound(path)
                except Exception:
                    continue
                subj = str(msg["Subject"] or "")
                for inv, raw in list(expected.items()):
                    if inv in subj:
                        mid = str(msg["Message-ID"]).strip("<>")
                        mailroom.deliver(self.p.mail_in, raw.replace(b"{{IN_REPLY_TO}}", mid.encode()), f"reply-{inv}")
                        self.feed_stats["replies"] += 1
                        del expected[inv]
            if self._settled(expected):
                calm += 1
                if calm >= 5:
                    break
            else:
                calm = 0
            time.sleep(0.25)
        self.p.feed_done.write_text("done")

    def _settled(self, expected: dict) -> bool:
        if mailroom.new_messages(self.p.mail_in):
            return False
        try:
            b = Books(self.p.books_db, readonly=True)
            states = [c["state"] for c in b.cases()]
            b.close()
        except Exception:
            return False
        if any(s in TRANSIENT for s in states):
            return False
        if expected and any(s == "WAITING_VENDOR" for s in states):
            return False
        return bool(states)

    # ------------------------------------------------------------ shutdown
    def stop(self, keep_bank_locked: bool = True):
        self._stop.set()
        if self.board_srv:
            self.board_srv.shutdown()
            self.board_srv.server_close()
        if self.agent_proc and self.agent_proc.poll() is None:
            self.agent_proc.terminate()
        if self.bank_proc and self.bank_proc.poll() is None:
            self.bank_proc.terminate()
            try:
                self.bank_proc.wait(3)
            except subprocess.TimeoutExpired:
                self.bank_proc.kill()


# ------------------------------------------------------------ thaw (owner, approver key)

def thaw(sandbox: Path, approver_key: str, base: str | None = None, say=print) -> dict:
    """Reconcile every UNSETTLED intent (SPEC 3.2), then unlock. Found = done; absent = safe to redo."""
    p = config.paths(sandbox)
    client = bankclient.BankClient(base or bank_url(), approver_key)
    st, who = client.read("/whoami")
    if who.get("role") != "approver":
        raise PermissionError("that is not the approver key")
    b = Books(p.books_db)
    r = b.last_run()
    if r:
        b.run_id = r["run_id"]
    done = redo = 0
    for it in b.unsettled():
        kind, key, cid = it["kind"], it["key"], it["case_id"]
        found = False
        if kind == "bank_line":
            found = client.request(key) is not None
        elif kind == "ledger_post":
            found = b.entry_for(cid) is not None
        elif kind == "outbox":
            found = any(f.name.startswith(key) for f in mailroom.list_outbox(p.mail_out))
        b.intent_set(key, "RECONCILED_DONE" if found else "RECONCILED_REDO", "reconciled", {"found": found, "kind": kind})
        done, redo = done + found, redo + (not found)
        say(f"reconciled {kind} for {cid}: {'already done' if found else 'not done, safe to redo'}")
    code, o = client.thaw()
    if code != 200:
        b.close()
        raise PermissionError(f"the bank refused to unlock ({code}): {o.get('error')}")
    p.freeze_file.unlink(missing_ok=True)
    b.set_flag("freeze", "0")
    b.log("-", "control", "thaw", {"reconciled_done": done, "reconciled_redo": redo})
    b.close()
    return {"reconciled_done": done, "reconciled_redo": redo}
