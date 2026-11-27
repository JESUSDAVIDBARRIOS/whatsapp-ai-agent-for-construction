"""Conservative, explicit location selection for emergency guidance."""

import re

from fieldops.providers import normalize


def supported_region(value):
    value = normalize(value).strip(" .,!?¿¡")
    if re.match(r"^(?:(?:la )?ciudad de )?bogota(?:\b|,)", value):
        return "bogota"
    if re.match(r"^(?:(?:the |los )?united states|(?:los )?estados unidos|usa|u\.s\.|u\.s|us|san francisco|(?:the )?bay area|oakland|san jose|palo alto|milpitas)(?:\b|,|$)", value):
        return "us"
    return None


def location_command(text):
    t = normalize(text).strip()
    if re.fullmatch(r"(?:forget|clear|remove) my (?:emergency |crisis )?location[.!]?|(?:olvida|elimina|borra) mi ubicacion(?: de emergencia)?[.!]?", t):
        return (True, None)
    match = re.fullmatch(
        r"(?:save|set|change) my (?:emergency |crisis )?location (?:to |as )?(.+?)\s*[.!]?"
        r"|(?:guarda|guardar|cambia|cambiar) mi ubicacion(?: de emergencia)? (?:a |como |en )?(.+?)\s*[.!]?", t
    )
    if not match:
        return (False, None)
    return (True, supported_region(match[1] or match[2]) or "unsupported")


def crisis_region(text, saved_region):
    """Return only a clear first-person location, or an explicitly saved region.

    Third-person crises and an unsupported/conflicting current statement use
    general guidance; a caller's saved location may not be the affected person's.
    """
    t = normalize(text).replace("’", "'")
    third_person = re.search(
        r"\b(?:my (?:mother|father|mom|dad|wife|husband|parent|son|daughter|friend)|"
        r"mi (?:madre|padre|mama|papa|espos[oa]|hij[oa]|amig[oa])|"
        r"she|he|her|him|ella|someone|alguien)\b", t
    )
    if third_person:
        return None
    # A caller's location is not necessarily the location of a named third
    # person. Apply it only when the crisis clearly concerns the speaker.
    if not re.search(
        r"\b(?:i (?:can't|cannot) breathe|i am not breathing|i have (?:severe |strong )?chest pain|"
        r"i (?:want|plan|intend) to (?:kill|hurt) myself|"
        r"i (?:am|'m) thinking (?:about |of )?(?:hurting|killing) myself|"
        r"i (?:am|'m) thinking (?:about |of )?ending my life|i want to end my life|"
        r"no puedo respirar|tengo dolor (?:fuerte )?en el pecho|quiero morir|"
        r"quiero quitarme la vida|quiero hacerme dano|voy a hacerme dano|suicidarme)\b", t
    ):
        return None
    if re.search(r"\b(?:not in|no estoy en|ya no estoy en|no longer in)\b", t):
        return None
    matches = re.findall(
        r"\b(?:i am|i'm|im|i live|i am located|estoy|me encuentro|vivo|resido)\s+(?:in|en)\s+([^,;!?\n]+?)(?=\s+(?:and|y)\b|[,;!?\n]|$)", t
    )
    if matches:
        regions = {supported_region(value) for value in matches}
        return next(iter(regions)) if len(regions) == 1 and None not in regions else None
    # Explicit references to some other location must not fall back to a saved region.
    if re.search(r"\b(?:location is|ubicacion es|located in|ubicad[oa] en)\b", t):
        return None
    return saved_region if saved_region in {"us", "bogota"} else None


def emergency_destination(region, language):
    if region == "bogota":
        return "En Bogotá, llama al 123." if language == "es" else "In Bogotá, call 123."
    if region == "us":
        return "En Estados Unidos, llama al 911." if language == "es" else "In the United States, call 911."
    return ""
