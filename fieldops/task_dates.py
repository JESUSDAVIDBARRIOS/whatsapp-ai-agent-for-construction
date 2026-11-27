"""Resolve unambiguous task deadlines before trusting a model's calendar math."""

import re
import unicodedata
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

WEEKDAYS = {
    "lunes": 0, "monday": 0, "martes": 1, "tuesday": 1,
    "miercoles": 2, "wednesday": 2, "jueves": 3, "thursday": 3,
    "viernes": 4, "friday": 4, "sabado": 5, "saturday": 5,
    "domingo": 6, "sunday": 6,
}


class DateClarification(ValueError):
    pass


def local_today(timezone):
    return datetime.now(ZoneInfo(timezone)).date()


def resolve_inspection_date(text, timezone):
    normalized = "".join(c for c in unicodedata.normalize("NFD", text.lower()) if unicodedata.category(c) != "Mn")
    months = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre")
    match = re.search(r"\b(\d{1,2})\s+de\s+(" + "|".join(months) + r")(?:\s+de\s+(\d{4}))?\b", normalized)
    if match:
        today = local_today(timezone)
        year = int(match[3]) if match[3] else today.year
        chosen = date(year, months.index(match[2]) + 1, int(match[1]))
        if not match[3] and chosen < today:
            chosen = date(year + 1, chosen.month, chosen.day)
        normalized = normalized[:match.start()] + chosen.isoformat() + normalized[match.end():]
    return resolve_due_date(normalized, timezone)


def resolve_due_date(text, timezone, proposed=None):
    t = "".join(c for c in unicodedata.normalize("NFD", text.lower()) if unicodedata.category(c) != "Mn")
    weekdays = {WEEKDAYS[word] for word in re.findall(r"\b\w+\b", t) if word in WEEKDAYS}
    explicit = re.findall(r"\b\d{4}-\d{2}-\d{2}\b", t)
    if len(set(explicit)) > 1 or len(weekdays) > 1:
        raise DateClarification()
    today = local_today(timezone)
    relative = None
    if re.search(r"\b(pasado manana|day after tomorrow)\b", t):
        relative = today + timedelta(days=2)
    elif re.search(r"\b(tomorrow|manana)\b", re.sub(r"\b(?:por|de|en) la manana\b", "", t)):
        relative = today + timedelta(days=1)
    elif re.search(r"\b(hoy|today)\b", t):
        relative = today
    if weekdays:
        # Do not silently reinterpret an absolute date or an ambiguous week modifier.
        if not explicit and re.search(
            r"\b(?:\d{1,2}\s*(?:de\s+)?(?:enero|febrero|marzo|abril|mayo|junio|julio|agosto|septiembre|octubre|noviembre|diciembre)|\d{1,2}/\d{1,2}|otro|otra|siguiente|pasado|pasada|anterior|other|following|last|previous)\b|(?:proxima|next)\s+(?:semana|week)|semana que viene", t,
        ):
            raise DateClarification()
        weekday = next(iter(weekdays))
        if relative and relative.weekday() != weekday:
            raise DateClarification()
        if not relative:
            distance = (weekday - today.weekday()) % 7
            if distance == 0 and re.search(r"\b(proximo|proxima|next)\b", t):
                distance = 7
            relative = today + timedelta(days=distance)
        numbered_day = re.search(r"\b(?:" + "|".join(WEEKDAYS) + r")\s+(\d{1,2})\b", t)
        if numbered_day and not explicit and int(numbered_day[1]) != relative.day:
            raise DateClarification()
    if explicit:
        chosen = date.fromisoformat(explicit[0])
        # An explicit past date with a weekday is valid if the weekday agrees.
        if weekdays and chosen.weekday() != next(iter(weekdays)):
            raise DateClarification()
        if relative and not weekdays and relative != chosen:
            raise DateClarification()
        if re.search(r"\b(?:antes del?|before)\b", t):
            chosen -= timedelta(days=1)
            if chosen < today:
                raise DateClarification()
        return chosen.isoformat()
    if relative and re.search(r"\b(?:antes del?|before)\b", t):
        relative -= timedelta(days=1)
        if relative < today:
            raise DateClarification()
    return relative.isoformat() if relative else proposed
