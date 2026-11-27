"""Practical, non-certifying guidance for routine construction coordination."""
import re
from fieldops.providers import normalize

def site_hazard_detected(text):
    t = normalize(text)
    return bool(re.search(r"\b(collapse|scaffold (?:is )?unstable|gas leak|fire on site|electrical wire down|crane failure|serious injury|accident on site)\b", t))

def material_records_question(text):
    t = normalize(text)
    return bool(re.search(r"\b(materials?|inventory|stock|deliveries|supplies)\b", t) and re.search(r"\b(what|which|list|show|have|recorded|available|cuanto|cuantos|que|lista|muestra|hay)\b", t))

def operations_topic(text):
    t = normalize(text)
    if site_hazard_detected(text):
        return "site_safety"
    return None

def operations_guidance(topic, language="en"):
    if language == "es":
        return ("Si hay peligro inmediato en la obra, det?n el trabajo en la zona, avisa al supervisor responsable y sigue el plan de seguridad del sitio. "
                "Para inspecciones y entregas, registra el estado observado, la ubicaci?n, la hora y la persona responsable. FieldOps organiza informaci?n y no certifica condiciones ni reemplaza los procedimientos del proyecto.")
    return ("For an immediate worksite hazard, stop work in the affected area, notify the responsible site supervisor, and follow the project's safety plan. "
            "For inspections and deliveries, record the observed status, location, time, and responsible person. FieldOps organizes information; it does not certify conditions or replace project procedures.")
