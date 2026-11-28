"""Money maths with decimal.Decimal only. No float ever touches an amount.

Amounts enter as text exactly as printed on a bill, leave as Decimal (2 places)
or integer cents. A float argument is a bug and raises TypeError.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

CENT = Decimal("0.01")
_NUM = re.compile(r"^\(?-?\d[\d.,\s]*\)?$")


def _no_float(x):
    if isinstance(x, float):
        raise TypeError("float is not allowed near money")
    return x


def q2(d: Decimal) -> Decimal:
    return _no_float(d).quantize(CENT, rounding=ROUND_HALF_UP)


def to_cents(d: Decimal) -> int:
    return int(q2(d) * 100)


def from_cents(c: int) -> Decimal:
    return (Decimal(int(c)) / 100).quantize(CENT)


def fmt(d: Decimal) -> str:
    return f"{q2(d):,.2f}"


def parse_amount(s) -> Decimal | None:
    """Parse printed money ('USD 1,234.50', '$1.234,50', '(12.00)'). None if it is not clean money."""
    _no_float(s)
    if s is None:
        return None
    t = str(s).strip()
    t = re.sub(r"^[A-Za-z]{2,3}\b\.?\s*|\s*\b[A-Za-z]{3}$", "", t)      # leading/trailing currency code
    t = t.replace("$", "").replace("€", "").replace("£", "").replace("RM", "").strip()
    if not t or not _NUM.match(t):
        return None
    neg = t.startswith("(") and t.endswith(")") or t.startswith("-")
    t = t.strip("()-").replace(" ", "")
    if re.fullmatch(r"\d{1,3}(\.\d{3})+,\d{1,2}", t):                    # 1.234,50
        t = t.replace(".", "").replace(",", ".")
    else:
        t = t.replace(",", "")
    try:
        d = Decimal(t)
    except InvalidOperation:
        return None
    return q2(-d if neg else d)


def tolerance(base: Decimal, pct: Decimal, absolute: Decimal) -> Decimal:
    """Match tolerance: pct of base or the absolute figure, whichever is smaller."""
    return min(q2(_no_float(base) * pct / 100), q2(absolute))


@dataclass
class Recompute:
    ok: bool
    lines: list = field(default_factory=list)       # [(description, Decimal line total)]
    subtotal: Decimal | None = None
    tax: Decimal = Decimal("0.00")
    expected_total: Decimal | None = None
    printed_total: Decimal | None = None
    findings: list = field(default_factory=list)    # plain strings; a finding is never rounded away

    def as_dict(self) -> dict:
        s = lambda x: None if x is None else str(x)
        return {"ok": self.ok, "subtotal": s(self.subtotal), "tax": s(self.tax),
                "expected_total": s(self.expected_total), "printed_total": s(self.printed_total),
                "findings": list(self.findings)}


def recompute(lines: list, tax_text: str, total_text: str) -> Recompute:
    """Recompute line totals, tax and grand total. A total that does not add up is a finding.

    `lines` is a list of dicts with string values: description, quantity, unit_price, amount.
    """
    r = Recompute(ok=True)
    sub = Decimal("0.00")
    for i, ln in enumerate(lines, 1):
        amt = parse_amount(ln.get("amount", ""))
        qty_t, unit_t = (ln.get("quantity") or "").strip(), (ln.get("unit_price") or "").strip()
        qty = None
        if qty_t:
            try:
                qty = Decimal(qty_t.replace(",", ""))
            except InvalidOperation:
                r.findings.append(f"line {i}: quantity not a number")
        unit = parse_amount(unit_t) if unit_t else None
        if qty is not None and unit is not None:
            calc = q2(qty * unit)
            if amt is None:
                amt = calc
            elif amt != calc:
                r.findings.append(f"line {i}: {qty} x {unit} = {calc}, printed {amt}")
        if amt is None:
            r.findings.append(f"line {i}: no readable amount")
            continue
        r.lines.append((ln.get("description", ""), amt))
        sub += amt
    r.subtotal = q2(sub)
    if (tax_text or "").strip():
        t = parse_amount(re.sub(r"\s*\(\s*[\d.,]+\s*%\s*\)\s*$", "", tax_text))      # "34.80 (6%)" is 34.80
        if t is None:
            r.findings.append("tax not readable")
        else:
            r.tax = t
    r.expected_total = q2(r.subtotal + r.tax)
    r.printed_total = parse_amount(total_text) if (total_text or "").strip() else None
    if r.printed_total is None:
        r.findings.append("total missing or not readable")
    elif r.printed_total != r.expected_total:
        r.findings.append(f"printed total {r.printed_total} but lines + tax = {r.expected_total}")
    if not lines:
        r.findings.append("no line items")
    r.ok = not r.findings
    return r
