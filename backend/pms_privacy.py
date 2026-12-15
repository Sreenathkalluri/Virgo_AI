"""Mask common contact data and bind user-supplied PMS IDs to local aliases."""
import re
from datetime import date

CONTACT = re.compile(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b")
DATE_OR_NUMBER = re.compile(
    r"(?<![\w-])(?:(?P<date>\d{4}-\d{2}-\d{2})(?![\w-])|"
    r"\+?(?:\d[ ()-]*){7,18}\d(?![\w-]))"
)
SENSITIVE_FIELD = re.compile(
    r"(?i)\b(?:guest name|customer name|full name|passport|identity number|card number|street address)"
    r"\s*[:=]\s*[^\n,;?]+"
)
REFERENCE = re.compile(r"(?i)\b(reservation|guest|customer)\s+(?:ID\b\s*[:#]?\s*|#\s*)([A-Za-z0-9_.-]{1,160})")


def redact_number(match):
    if match["date"]:
        try:
            return date.fromisoformat(match["date"]).isoformat()
        except ValueError:
            pass
    return "[redacted]"


def redact(text):
    masked = REFERENCE.sub(r"\1 [redacted]", text)
    return SENSITIVE_FIELD.sub("[redacted]", DATE_OR_NUMBER.sub(redact_number, CONTACT.sub("[redacted]", masked)))


def mask_question(text):
    references = {}

    def replace(match):
        alias = f"ref_{len(references) + 1}"
        kind = "guest" if match[1].lower() == "customer" else match[1].lower()
        references[alias] = (kind, match[2].rstrip("."))
        return f"{match[1]} {alias}"

    return redact(REFERENCE.sub(replace, text)), references
