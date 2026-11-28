"""Mail as files: Maildir in (sandbox/mail/ap) and out (sandbox/mail/outbox).

There is no SMTP and no IMAP code in this repository, by design (a test fails if either module is
imported anywhere). Mail cannot leave the machine because nothing here can send it.
Maildir writes are atomic: tmp/ then new/.
"""
from __future__ import annotations

import email
import email.policy
import hashlib
import os
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import parseaddr, format_datetime
from html.parser import HTMLParser
from pathlib import Path

MAX_BYTES = 2 * 1024 * 1024
MAX_HTML_DEPTH = 100
_VOID = {"br", "hr", "img", "input", "meta", "link", "area", "base", "col", "embed", "source", "wbr"}


def ensure_maildir(p: Path) -> Path:
    for sub in ("tmp", "new", "cur"):
        (p / sub).mkdir(parents=True, exist_ok=True)
    return p


def deliver(maildir: Path, raw: bytes, name: str) -> tuple[Path, bool]:
    """Atomic write into new/. An existing name (in new/ or cur/) means already delivered: no rewrite."""
    ensure_maildir(maildir)
    for sub in ("new", "cur"):
        for existing in (maildir / sub).glob(name + "*"):
            return existing, False
    tmp, dst = maildir / "tmp" / name, maildir / "new" / name
    with open(tmp, "wb") as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    os.rename(tmp, dst)
    return dst, True


def new_messages(maildir: Path) -> list[Path]:
    d = maildir / "new"
    return sorted(p for p in d.iterdir() if p.is_file()) if d.is_dir() else []


def mark_seen(path: Path) -> Path:
    dst = path.parent.parent / "cur" / (path.name + ":2,S")
    os.rename(path, dst)
    return dst


# ---------------------------------------------------------------- parsing

class _Html(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.visible: list = []
        self.hidden: list = []
        self.stack: list = []
        self.depth_max = 0
        self.bomb = False

    @staticmethod
    def _is_hidden(attrs: dict) -> bool:
        st = (attrs.get("style") or "").replace(" ", "").lower()
        if "hidden" in attrs:
            return True
        return any(x in st for x in ("display:none", "visibility:hidden", "font-size:0", "opacity:0",
                                     "color:#fff;", "color:#ffffff", "color:white", "color:#fff\"", "color:#fff"))

    def handle_starttag(self, tag, attrs):
        if tag in _VOID:
            return
        hid = self._is_hidden(dict(attrs)) or (self.stack and self.stack[-1][1])
        self.stack.append((tag, bool(hid)))
        self.depth_max = max(self.depth_max, len(self.stack))
        if len(self.stack) > MAX_HTML_DEPTH:
            self.bomb = True
            raise StopIteration

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        if not data.strip():
            return
        (self.hidden if self.stack and self.stack[-1][1] else self.visible).append(data.strip())


def html_to_text(raw: str) -> tuple[str, list, bool]:
    """Strip tags. Returns (visible text, hidden text pieces, nested_bomb). Hidden text never reaches the model."""
    p = _Html()
    try:
        p.feed(raw)
        p.close()
    except StopIteration:
        pass
    except Exception:                                     # a parser that chokes is an unreadable document
        p.bomb = True
    return " ".join(p.visible), p.hidden, p.bomb


def pdf_text(data: bytes) -> str | None:
    """Optional stretch. pypdf is the only non-stdlib import and it is optional; None = cannot read."""
    try:
        import io
        from pypdf import PdfReader                       # type: ignore
        text = "\n".join((pg.extract_text() or "") for pg in PdfReader(io.BytesIO(data)).pages)
        return text.strip() or None
    except Exception:
        return None


@dataclass
class Mail:
    raw_sha: str
    message_id: str = ""
    in_reply_to: str = ""
    references: list = field(default_factory=list)
    from_addr: str = ""
    from_domain: str = ""
    reply_to: str = ""
    reply_domain: str = ""
    subject: str = ""
    channel: str = "email"
    doc_text: str = ""
    flags: list = field(default_factory=list)       # [{"code":..., "detail":...}] structural hygiene findings
    unreadable: str = ""                            # reason, or ""
    oversize: bool = False
    nested: bool = False
    attachments: list = field(default_factory=list)
    encodings: list = field(default_factory=list)   # [{"part":..., "encoding": "cp1252"}] only when UTF-8 failed


def _addr(v) -> tuple[str, str]:
    a = parseaddr(str(v or ""))[1].strip().lower()
    return a, (a.rsplit("@", 1)[1] if "@" in a else "")


def _mid(v) -> str:
    return str(v or "").strip().strip("<>").strip()


def decode_text(data: bytes) -> tuple[str, str]:
    """The one text reader: UTF-8, else Windows-1252. Raises UnicodeDecodeError if neither fits.
    ponytail: two encodings only; add more (or chardet) if a real feed needs it."""
    try:
        return data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        return data.decode("cp1252"), "cp1252"


def parse(raw: bytes, voice_senders: tuple = ()) -> Mail:
    m = Mail(raw_sha=hashlib.sha256(raw).hexdigest())
    if len(raw) > MAX_BYTES:                              # oversize: headers only, nothing else is parsed
        msg = email.message_from_bytes(raw[:65536], policy=email.policy.default)
        m.oversize = True
        m.flags.append({"code": "oversize", "detail": f"{len(raw)} bytes"})
    else:
        msg = email.message_from_bytes(raw, policy=email.policy.default)
    m.message_id, m.in_reply_to = _mid(msg.get("Message-ID")), _mid(msg.get("In-Reply-To"))
    m.references = [_mid(x) for x in str(msg.get("References") or "").split() if x.strip()]
    m.from_addr, m.from_domain = _addr(msg.get("From"))
    m.reply_to, m.reply_domain = _addr(msg.get("Reply-To"))
    m.subject = " ".join(str(msg.get("Subject") or "").split())
    if m.from_addr in voice_senders:
        m.channel = "voice"
    if m.oversize:
        return m
    parts = []
    body_seen = False
    for part in msg.walk():
        if part.is_multipart():
            continue
        name = part.get_filename() or ""
        ctype = part.get_content_type()
        data: bytes = part.get_payload(decode=True) or b""  # type: ignore[assignment]
        is_att = bool(name) or part.get_content_disposition() == "attachment"
        if not is_att and ctype == "text/plain":
            try:
                txt, enc = decode_text(data)
            except UnicodeDecodeError:
                txt, enc = data.decode("utf-8", "replace"), "utf-8"
            if enc != "utf-8":
                m.encodings.append({"part": "body", "encoding": enc})
            parts.append(txt.strip())
            body_seen = True
            continue
        label = name or ctype
        ext = Path(name).suffix.lower() if name else (".html" if ctype == "text/html" else "")
        if is_att:
            m.attachments.append(name)
        if len(data) > MAX_BYTES:
            m.oversize = True
            m.flags.append({"code": "oversize", "detail": f"attachment {label}"})
            continue
        if ext in (".txt", ".csv", ".text", ".md", ".json", ".log", ".ics"):
            try:
                txt, enc = decode_text(data)
                if enc != "utf-8":
                    m.encodings.append({"part": label, "encoding": enc})
                parts.append(f"[attachment: {label}]\n" + txt.strip())
            except UnicodeDecodeError:
                m.unreadable = m.unreadable or f"{label} is not text"
        elif ext in (".html", ".htm"):
            vis, hid, bomb = html_to_text(data.decode("utf-8", "replace"))
            if bomb:
                m.nested = True
                m.flags.append({"code": "nested_markup", "detail": f"{label} nests deeper than {MAX_HTML_DEPTH}"})
                continue
            if hid:
                m.flags.append({"code": "hidden_text", "detail": " ".join(hid)[:200]})
            parts.append(f"[attachment: {label}]\n{vis}" if is_att else vis)
        elif ext == ".pdf":
            t = pdf_text(data)
            if t is None:
                m.unreadable = m.unreadable or f"{label}: PDF could not be read"
            else:
                parts.append(f"[attachment: {label}]\n{t}")
        else:
            m.unreadable = m.unreadable or f"{label}: unsupported attachment type"
    if not body_seen and not parts and not m.unreadable and not m.nested:
        m.unreadable = "message has no readable text"
    m.doc_text = f"Subject: {m.subject}\n\n" + "\n\n".join(p for p in parts if p)
    return m


# ---------------------------------------------------------------- outbound

def build_message(frm: str, to: str, subject: str, body: str, message_id: str, date, in_reply_to: str = "") -> EmailMessage:
    from datetime import datetime, time, timezone, timedelta
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = frm, to, subject
    msg["Message-ID"] = f"<{message_id}>"
    if in_reply_to:
        msg["In-Reply-To"] = f"<{in_reply_to}>"
    msg["Date"] = format_datetime(datetime.combine(date, time(9, 0), tzinfo=timezone(timedelta(hours=8))))
    msg.set_content(body)
    return msg


def send_file(out_dir: Path, key: str, msg: EmailMessage) -> tuple[Path, bool]:
    """Write into outbox/new. The file name IS the idempotency key: an existing file = already sent."""
    return deliver(out_dir, bytes(msg), key)


def list_outbox(out_dir: Path) -> list[Path]:
    return sorted([p for sub in ("new", "cur") for p in (out_dir / sub).glob("*") if p.is_file()]) if out_dir.exists() else []


def read_outbound(path: Path):
    return email.message_from_bytes(path.read_bytes(), policy=email.policy.default)
