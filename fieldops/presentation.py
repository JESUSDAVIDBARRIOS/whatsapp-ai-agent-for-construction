"""User-facing dates and prompts, independent of the delivery channel."""

from datetime import date

_DAYS = "lunes martes miércoles jueves viernes sábado domingo".split()
_MONTHS = "enero febrero marzo abril mayo junio julio agosto septiembre octubre noviembre diciembre".split()
_EN_DAYS = "Monday Tuesday Wednesday Thursday Friday Saturday Sunday".split()
_EN_MONTHS = "January February March April May June July August September October November December".split()


def friendly_date(value, lang):
    day = date.fromisoformat(value)
    if lang == "es":
        return f"{_DAYS[day.weekday()]} {day.day} de {_MONTHS[day.month - 1]} de {day.year}"
    return f"{_EN_DAYS[day.weekday()]}, {_EN_MONTHS[day.month - 1]} {day.day}, {day.year}"


class ChoicePrompt(str):
    """Text fallback for any channel, with an optional concise button body."""

    def __new__(cls, body, labels, fallback=None):
        prompt = super().__new__(cls, body if fallback is None else f"{body}\n{fallback}")
        prompt.body = body
        prompt.labels = labels
        return prompt


class MessageSequence(str):
    """A single stored reply that is delivered as ordered WhatsApp messages."""

    def __new__(cls, messages):
        sequence = tuple(messages)
        if not sequence or any(not message for message in sequence):
            raise ValueError("A message sequence must contain non-empty messages")
        result = super().__new__(cls, "\n\n".join(sequence))
        result.messages = sequence
        return result
