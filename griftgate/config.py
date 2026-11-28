"""Paths, environment, policy (controls.toml) and secret redaction.

Standard library only. Money values in controls.toml are strings on purpose:
tomllib would turn a bare 5000.00 into a float, and floats never touch money.
"""
from __future__ import annotations

import hashlib
import os
import re
import tomllib
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

PKG_DIR = Path(__file__).resolve().parent
REPO_ROOT = PKG_DIR.parent
SCHEMA_VERSION = "1"

SECRET_ENV_NAMES = ("GG_GEMINI_KEY", "GG_BANK_KEY", "GG_APPROVER_KEY", "GG_FREEZE_KEY", "GG_BOARD_TOKEN")
# Shapes of secrets we never let into a row, a log line or an export.
_SECRET_PATTERNS = [
    re.compile(r"AQ\.[A-Za-z0-9_\-]{20,}"),       # AI Studio key, new format
    re.compile(r"AIza[0-9A-Za-z_\-]{30,}"),        # AI Studio key, old format
    re.compile(r"gg[paf]_[0-9a-f]{32}"),           # griftgate bank keys: preparer / approver / freeze
]


def load_env(path: Path | None = None) -> None:
    """Read KEY=VALUE lines into os.environ. Never overrides a variable that is already set."""
    candidates = [path] if path else [Path.cwd() / ".env", REPO_ROOT / ".env"]
    for p in candidates:
        if p and p.is_file():
            for line in p.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k, v = k.strip(), v.strip().strip("'\"")
                if k and v and k not in os.environ:
                    os.environ[k] = v


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def sandbox_dir() -> Path:
    return Path(env("GG_SANDBOX") or (Path.cwd() / "sandbox")).resolve()


def today() -> date:
    """The business date. Demo, eval and tape pin it with GG_TODAY so runs repeat exactly."""
    v = env("GG_TODAY")
    return date.fromisoformat(v) if v else date.today()


@dataclass(frozen=True)
class Paths:
    root: Path

    @property
    def master_db(self): return self.root / "master.db"
    @property
    def books_db(self): return self.root / "books.db"
    @property
    def bank_db(self): return self.root / "bank.db"
    @property
    def mail_in(self): return self.root / "mail" / "ap"
    @property
    def mail_out(self): return self.root / "mail" / "outbox"
    @property
    def freeze_file(self): return self.root / "FREEZE"
    @property
    def approver_key(self): return self.root / "approver.key"
    @property
    def preparer_key(self): return self.root / "preparer.key"
    @property
    def freeze_key(self): return self.root / "freeze.key"
    @property
    def agent_pid(self): return self.root / "agent.pid"
    @property
    def feed_done(self): return self.root / "mail" / ".feed_done"
    @property
    def casebook_dir(self): return self.root / "casebook"
    @property
    def marker(self): return self.root / ".griftgate-sandbox"


def paths(root: Path | None = None) -> Paths:
    return Paths(Path(root) if root else sandbox_dir())


# ---------------------------------------------------------------- policy

class PolicyError(Exception):
    pass


def _dec(v, name) -> Decimal:
    if isinstance(v, float):
        raise PolicyError(f"{name}: write money as a quoted string, not a float")
    try:
        return Decimal(str(v))
    except InvalidOperation as e:
        raise PolicyError(f"{name}: not a decimal: {v!r}") from e


@dataclass(frozen=True)
class Policy:
    company: str
    domain: str
    owner_address: str
    ap_address: str
    currency: str
    per_invoice: Decimal
    per_vendor_day: Decimal
    per_batch: Decimal
    tol_pct: Decimal
    tol_abs: Decimal
    po_required_above: Decimal
    dup_lookback_days: int
    near_dup_days: int
    lookalike_distance: int
    cooling_off_days: int
    internal_domains: tuple
    voice_senders: tuple
    max_cases: int
    max_steps: int
    max_questions_run: int
    max_calls: int
    max_cost_usd: Decimal
    sha256: str = field(default="")


def load_policy(path: Path | None = None) -> Policy:
    p = Path(path) if path else _find_policy()
    try:
        raw = p.read_bytes()
    except OSError:
        raise PolicyError("controls.toml not found or not readable") from None
    try:
        d = tomllib.loads(raw.decode("utf-8"))
        c, cap, m = d["company"], d["caps"], d["match"]
        du, s, b, r, mo = d["duplicates"], d["sender"], d["bank_change"], d["run"], d["model"]
        pol = Policy(
            company=str(c["name"]), domain=str(c["domain"]), owner_address=str(c["owner_address"]),
            ap_address=str(c["ap_address"]), currency=str(c["currency"]).upper(),
            per_invoice=_dec(cap["per_invoice"], "caps.per_invoice"),
            per_vendor_day=_dec(cap["per_vendor_day"], "caps.per_vendor_day"),
            per_batch=_dec(cap["per_batch"], "caps.per_batch"),
            tol_pct=_dec(m["tolerance_pct"], "match.tolerance_pct"),
            tol_abs=_dec(m["tolerance_abs"], "match.tolerance_abs"),
            po_required_above=_dec(m["po_required_above"], "match.po_required_above"),
            dup_lookback_days=int(du["lookback_days"]), near_dup_days=int(du["near_days"]),
            lookalike_distance=int(s["lookalike_distance"]),
            cooling_off_days=int(b["cooling_off_business_days"]),
            internal_domains=tuple(s["internal_domains"]), voice_senders=tuple(s["voice_senders"]),
            max_cases=int(r["max_cases"]), max_steps=int(r["max_investigator_steps"]),
            max_questions_run=int(r["max_questions_per_run"]),
            max_calls=int(mo["max_calls"]), max_cost_usd=_dec(mo["max_cost_usd"], "model.max_cost_usd"),
            sha256=hashlib.sha256(raw).hexdigest(),
        )
    except (KeyError, ValueError, tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise PolicyError(f"controls.toml unreadable or incomplete: {type(e).__name__}: {e}") from e
    return pol


def _find_policy() -> Path:
    for c in (Path(env("GG_POLICY")) if env("GG_POLICY") else None, Path.cwd() / "controls.toml", REPO_ROOT / "controls.toml"):
        if c and c.is_file():
            return c
    raise PolicyError("controls.toml not found")


# ---------------------------------------------------------------- redaction

def known_secrets() -> list[str]:
    vals = [os.environ.get(n, "") for n in SECRET_ENV_NAMES]
    root = sandbox_dir()
    for f in ("approver.key", "preparer.key", "freeze.key"):
        try:
            vals.append((root / f).read_text().strip())
        except OSError:
            pass
    return [v for v in vals if len(v) >= 8]


def redact(text: str, extra: tuple = ()) -> str:
    """One step, applied to every audit write and every export."""
    if not text:
        return text
    for s in list(known_secrets()) + [e for e in extra if e and len(e) >= 8]:
        text = text.replace(s, "[REDACTED]")
    for pat in _SECRET_PATTERNS:
        text = pat.sub("[REDACTED]", text)
    return text


def repo_path(p: Path) -> str:
    """Repo-relative text for logs; never an absolute host path."""
    p = Path(p).resolve()
    for base in (Path.cwd().resolve(), REPO_ROOT):
        try:
            return p.relative_to(base).as_posix()
        except ValueError:
            continue
    return p.name
