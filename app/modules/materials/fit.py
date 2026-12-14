"""Which SAP material codes fit an equipment line: SPE's marine codes carry size ranges in their text ("SWLP Sub,
SDSS,>3001m3/hr@6-10bar", "C EDG 0.1-1.0 MW"), compared with the line's capacity, pressure, power and material."""

import re
from dataclasses import dataclass
from typing import Any

# "<500m3/hr", "501-1000m3/hr", ">3001m3/hr", "@6-10bar", "@<5bar", "0.1-1.0 MW", "26-50 m3/day", "3000 liter", "50 POB"
RANGE = re.compile(
    r"(?P<op>[<>])?\s*(?P<lo>\d+(?:\.\d+)?)(?:\s*-\s*(?P<hi>\d+(?:\.\d+)?))?\s*"
    r"(?P<unit>m3/hr|m3/h|m3/day|mw|kw|bar|pob|liters?|litres?)\b",
    re.IGNORECASE,
)
# Material words worth comparing between a line and a code (as they appear in SPE's short texts).
MATERIALS = {"sdss", "dss", "duplex", "cs", "ltcs", "ss316", "316", "316l", "304", "br", "bronze", "nab", "cuni",
             "monel", "hast", "titanium", "ti", "grp", "gre", "galv", "inconel", "super"}  # fmt: skip


@dataclass
class Fit:
    score: int
    reasons: list[str]


def _number(value: Any) -> float | None:
    """A line attribute as one number: a single value, or the top of a [low, high] range."""
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, list) and value and all(isinstance(v, (int, float)) for v in value):
        return float(max(value))
    return None


def _within(value: float, op: str | None, lo: float, hi: float | None) -> bool:
    if op == "<":  # SPE's bands run "<500", "501-1000", ">3001": their ends belong to them
        return value <= lo
    if op == ">":
        return value >= lo
    if hi is not None:
        return lo <= value <= hi
    return abs(value - lo) <= 0.1 * lo  # a single size ("3000 liter"): within 10%


def _fmt(n: float) -> str:
    return f"{n:,.0f}" if n >= 10 else f"{round(n, 1):g}"


def fit(text: str, attributes: dict[str, Any], line_words: str) -> Fit:
    """How well a code's text fits the line: +3 capacity or power in its range, +2 pressure, +1 a shared material."""
    capacity = _number(attributes.get("capacity"))  # m3/h
    pressure = _number(attributes.get("design_pressure"))  # barg
    power = _number(attributes.get("power"))  # kW
    volume = _number(attributes.get("volume"))  # m3
    # kind -> (points, reason): a range repeated in the long text counts once
    found: dict[str, tuple[int, str]] = {}
    for m in RANGE.finditer(text):
        op, lo, hi, unit = m["op"], float(m["lo"]), float(m["hi"]) if m["hi"] else None, m["unit"].lower()
        span = re.sub(r"\s+", "", m.group(0))
        if unit in ("m3/hr", "m3/h") and capacity is not None and _within(capacity, op, lo, hi):
            found.setdefault("capacity", (3, f"capacity {_fmt(capacity)} m3/h is {span}"))
        elif unit == "m3/day" and capacity is not None and _within(capacity * 24, op, lo, hi):
            found.setdefault("capacity", (3, f"capacity {_fmt(capacity * 24)} m3/day is {span}"))
        elif unit == "bar" and pressure is not None and _within(pressure, op, lo, hi):
            found.setdefault("pressure", (2, f"design pressure {_fmt(pressure)} bar is {span}"))
        elif unit == "mw" and power is not None and _within(power / 1000, op, lo, hi):
            found.setdefault("power", (3, f"power {_fmt(power)} kW is {span}"))
        elif unit == "kw" and power is not None and _within(power, op, lo, hi):
            found.setdefault("power", (3, f"power {_fmt(power)} kW is {span}"))
        elif (
            unit.startswith(("liter", "litre")) and volume is not None and _within(volume * 1000, op, lo, hi)
        ):
            found.setdefault("volume", (2, f"volume {_fmt(volume * 1000)} litres is about {span}"))
    score = sum(p for p, _ in found.values())
    reasons = [r for _, r in found.values()]
    words = {w for w in re.findall(r"[a-z0-9]+", text.lower()) if w in MATERIALS}
    shared = sorted(words & set(re.findall(r"[a-z0-9]+", line_words.lower())))
    if shared:
        score, reasons = score + 1, [*reasons, f"material {', '.join(w.upper() for w in shared)}"]
    return Fit(score, reasons)
