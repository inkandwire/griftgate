"""HTTP client for the sandbox bank. Retry rules live here (SPEC 3.3).

Reads: 3 s timeout, 3 tries. Writes: 5 s timeout, repeat with the SAME Idempotency-Key, never a new
one. An answer that is not a 2xx/4xx we expect (or no answer after the retries) raises BankUnknown:
on a money path an unknown state is a stop, and the agent turns it into an auto-FREEZE.
"""
from __future__ import annotations

import hashlib
import json
import random
import time
import urllib.error
import urllib.request

EXPECTED = {200, 201, 400, 401, 403, 404, 409, 422, 423}


class BankUnknown(Exception):
    pass


class Locked(Exception):
    pass


def idem_key(case_id: str, kind: str, args: dict) -> str:
    """sha256(case id + effect kind + canonical args): the same effect always gets the same key."""
    body = json.dumps({"case": case_id, "kind": kind, "args": args}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode()).hexdigest()[:48]


class BankClient:
    def __init__(self, base: str, key: str = "", chaos: float = 0.0, seed: int = 0, sleep=time.sleep):
        self.base, self.key = base.rstrip("/"), key
        self.chaos, self._rng, self.sleep = chaos, random.Random(seed), sleep
        self.retries_seen = 0

    def _once(self, method, path, body, idem, timeout):
        if self.chaos and self._rng.random() < self.chaos:
            raise ConnectionError("chaos: bank call failed on purpose")
        data = json.dumps(body).encode() if body is not None else None
        h = {"Content-Type": "application/json"}
        if self.key:
            h["Authorization"] = "Bearer " + self.key
        if idem:
            h["Idempotency-Key"] = idem
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read() or b"{}")
            except ValueError:
                return e.code, {}

    def _call(self, method, path, body=None, idem=None, timeout=3.0, tries=3):
        last = None
        for i in range(tries):
            try:
                st, obj = self._once(method, path, body, idem, timeout)
            except (urllib.error.URLError, OSError, TimeoutError) as e:
                last = e
                self.retries_seen += 1
                self.sleep(0.2 * (i + 1) + self._rng.uniform(0, 0.1))
                continue
            if st not in EXPECTED:
                raise BankUnknown(f"unexpected bank answer {st} for {method} {path}")
            return st, obj
        raise BankUnknown(f"no answer from the bank for {method} {path}: {type(last).__name__}")

    def read(self, path):
        return self._call("GET", path, timeout=3.0, tries=3)

    def write(self, path, body, idem):
        return self._call("POST", path, body, idem, timeout=5.0, tries=3)

    # ---- agent-facing (preparer key)
    def health(self): return self.read("/health")[1]
    def state(self): return self.read("/state")[1]
    def log(self, n=20): return self.read(f"/log?limit={n}")[1]["log"]
    def seals(self): return self.read("/seals")[1]["seals"]
    def payee(self, vendor_id):
        st, o = self.read(f"/payees/{vendor_id}")
        return o.get("account") if st == 200 else None
    def request(self, key):
        st, o = self.read(f"/requests/{key}")
        return o if st == 200 else None
    def batch(self, bid): return self.read(f"/batches/{bid}")
    def open_batch(self, day, key): return self.write("/batches", {"day": day}, key)
    def add_line(self, bid, vendor_id, amount: str, ref, key):
        return self.write(f"/batches/{bid}/lines", {"vendor_id": vendor_id, "amount": amount, "ref": ref}, key)
    def submit(self, bid, key): return self.write(f"/batches/{bid}/submit", {}, key)
    def seal(self, run_id, seq, head): return self.write("/seal", {"run_id": run_id, "seq": seq, "head": head}, None)

    # ---- human / control (need the freeze or approver key; the agent is never given them)
    def freeze(self, source="api"): return self.write("/freeze", {"source": source}, None)
    def thaw(self): return self.write("/thaw", {}, None)
    def act(self, bid, action, key): return self.write(f"/batches/{bid}/{action}", {}, key)
