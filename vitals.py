"""
Blood pressure / pulse / weight: reading numbers out of what was said, and
working out averages. No AI here — the numbers are taken from the text as
spoken, so nothing is ever estimated.
"""
import datetime
import re

# Plausible ranges. Anything outside is treated as a mis-hearing, not saved.
RANGES = {
    "systolic": (60, 260),
    "diastolic": (30, 160),
    "pulse": (25, 230),
    "weight_lb": (60, 600),
}

_NUM = r"(\d{2,3}(?:\.\d+)?)"
_WEIGHT_RES = [
    re.compile(r"\bweigh(?:t|s|ed|ing)?\b\D{0,15}?" + _NUM, re.I),
    re.compile(_NUM + r"\s*(?:pounds?|lbs?\.?)\b", re.I),
]
_PULSE_RES = [
    re.compile(r"\b(?:pulse|heart\s*rate|hr|heartbeat)\b\D{0,15}?" + r"(\d{2,3})", re.I),
    re.compile(r"(\d{2,3})\s*(?:bpm|beats)\b", re.I),
]
_BP_RE = re.compile(r"(\d{2,3})\s*(?:/|\\|over|by|-)\s*(\d{2,3})", re.I)


def _in_range(key, v):
    lo, hi = RANGES[key]
    return v is not None and lo <= v <= hi


def _take(pattern, text):
    """Find every match, return the numbers and the text with them blanked out."""
    found = []
    def repl(m):
        found.append(float(m.group(1)))
        return " " * len(m.group(0))
    return found, pattern.sub(repl, text)


def parse_vitals(text):
    """'128 over 82 pulse 61, weight 176.4' -> list of readings.
    Two readings in one breath ('128/82 then 124/79') come back as two rows.
    Cuff-screen style '128 82 61' is read as systolic, diastolic, pulse."""
    t = " " + (text or "") + " "
    t = re.sub(r"(\d),(\d{3})", r"\1\2", t)

    weights = []
    for p in _WEIGHT_RES:
        w, t = _take(p, t)
        weights += w
    pulses = []
    for p in _PULSE_RES:
        pl, t = _take(p, t)
        pulses += pl

    pairs = []
    def bp_repl(m):
        pairs.append((float(m.group(1)), float(m.group(2))))
        return " " * len(m.group(0))
    t = _BP_RE.sub(bp_repl, t)

    leftovers = [float(n) for n in re.findall(r"\d{2,3}(?:\.\d+)?", t)]
    if not pairs and len(leftovers) >= 2:
        # No "over": read in groups of three (sys, dia, pulse) like a cuff screen.
        i = 0
        while i + 1 < len(leftovers):
            pairs.append((leftovers[i], leftovers[i + 1]))
            if i + 2 < len(leftovers) and len(leftovers) - i >= 3 and len(pulses) < len(pairs):
                pulses.append(leftovers[i + 2])
                i += 3
            else:
                i += 2
    elif pairs and leftovers and len(pulses) < len(pairs):
        # e.g. "128 over 82, 61": a lone number after a reading is its pulse.
        pulses += leftovers[: len(pairs) - len(pulses)]

    readings = []
    for i, (s, d) in enumerate(pairs):
        readings.append({
            "systolic": s, "diastolic": d,
            "pulse": pulses[i] if i < len(pulses) else None,
            "weight_lb": None,
        })
    if not readings and (pulses or weights):
        readings.append({"systolic": None, "diastolic": None,
                         "pulse": pulses[0] if pulses else None, "weight_lb": None})
    if weights and readings:
        readings[0]["weight_lb"] = weights[0]

    return [clean_reading(r) for r in readings]


def _n(v, decimals=0):
    try:
        f = float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    f = round(f, decimals)
    return int(f) if decimals == 0 or f.is_integer() else f


def clean_reading(r):
    out = {
        "systolic": _n(r.get("systolic")),
        "diastolic": _n(r.get("diastolic")),
        "pulse": _n(r.get("pulse")),
        "weight_lb": _n(r.get("weight_lb"), 1),
        "notes": str(r.get("notes") or "").strip()[:300],
    }
    for k in RANGES:
        if out[k] is not None and not _in_range(k, out[k]):
            out[k] = None
    # Systolic must be the bigger number; swap if said the other way round.
    if out["systolic"] and out["diastolic"] and out["diastolic"] > out["systolic"]:
        out["systolic"], out["diastolic"] = out["diastolic"], out["systolic"]
    return out


def validate(r):
    """Return an error message, or None if the reading can be saved."""
    has_bp = r["systolic"] is not None or r["diastolic"] is not None
    if has_bp and (r["systolic"] is None or r["diastolic"] is None):
        return "Blood pressure needs both numbers (top and bottom)."
    if not has_bp and r["pulse"] is None and r["weight_lb"] is None:
        return "Enter a blood pressure, pulse or weight."
    return None


def category(sys, dia):
    """American Heart Association categories for an average or a reading."""
    if sys is None or dia is None:
        return ""
    if sys > 180 or dia > 120:
        return "Severely high"
    if sys >= 140 or dia >= 90:
        return "High (stage 2)"
    if sys >= 130 or dia >= 80:
        return "High (stage 1)"
    if sys >= 120:
        return "Elevated"
    return "Normal"


def parse_time(s):
    """'07:15', '7:15 AM', '7:15:00 PM' or a Sheets day fraction -> minutes past midnight."""
    if s is None or s == "":
        return None
    if isinstance(s, (int, float)):
        return int(round((float(s) % 1) * 1440))
    s = str(s).strip()
    for fmt in ("%H:%M", "%H:%M:%S", "%I:%M %p", "%I:%M:%S %p", "%I:%M%p"):
        try:
            t = datetime.datetime.strptime(s.upper(), fmt)
            return t.hour * 60 + t.minute
        except ValueError:
            pass
    return None


def averages(readings, today):
    """Averages over the last 7 and 30 days (counting today), with 7-day
    mornings (before noon) and evenings split out, plus all time."""
    today = datetime.date.fromisoformat(today)

    def window(days, part=None):
        start = today - datetime.timedelta(days=days - 1) if days else None
        rows = []
        for r in readings:
            if r["systolic"] is None or r["diastolic"] is None:
                continue
            try:
                d = datetime.date.fromisoformat(r["date"])
            except ValueError:
                continue
            if d > today or (start and d < start):
                continue
            mins = parse_time(r.get("time"))
            if part == "am" and (mins is None or mins >= 720):
                continue
            if part == "pm" and (mins is None or mins < 720):
                continue
            rows.append(r)
        if not rows:
            return {"count": 0}
        s = round(sum(r["systolic"] for r in rows) / len(rows))
        d_ = round(sum(r["diastolic"] for r in rows) / len(rows))
        p = [r["pulse"] for r in rows if r["pulse"] is not None]
        return {"count": len(rows), "systolic": s, "diastolic": d_,
                "pulse": round(sum(p) / len(p)) if p else None,
                "category": category(s, d_)}

    weights = sorted(((r["date"], parse_time(r.get("time")) or 0, r["weight_lb"])
                      for r in readings if r["weight_lb"] is not None))
    week_start = (today - datetime.timedelta(days=6)).isoformat()
    week_w = [w for d, _, w in weights if week_start <= d <= today.isoformat()]
    return {
        "last7": window(7),
        "last30": window(30),
        "last7_am": window(7, "am"),
        "last7_pm": window(7, "pm"),
        "all": window(None),
        "weight_latest": weights[-1][2] if weights else None,
        "weight_latest_date": weights[-1][0] if weights else None,
        "weight_avg7": round(sum(week_w) / len(week_w), 1) if week_w else None,
    }
