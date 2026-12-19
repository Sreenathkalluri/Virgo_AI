"""Safe request context and audit events for application logs."""
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import logging


request_id = ContextVar("request_id", default=None)
audit_logger = logging.getLogger("uvicorn.error.virgo.audit")


class ApplicationFormatter(logging.Formatter):
    fields = ("property_id", "provider", "resource_type", "event_id", "processing_status",
              "received_count", "queued_count", "duplicate_count", "ignored_count",
              "completed_count", "error_code", "api_endpoint", "duration_ms", "api_succeeded")

    def format(self, record):
        event = {"timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
                 "level": record.levelname, "logger": record.name, "message": record.getMessage()}
        if correlation := request_id.get():
            event["request_id"] = correlation
        for field in self.fields:
            if hasattr(record, field):
                event[field] = getattr(record, field)
        return json.dumps(event, default=str)


def configure_pms_logging():
    """Capture PMS structured fields on stdout in API and worker deployments."""
    logger = logging.getLogger("pms")
    if any(isinstance(handler.formatter, ApplicationFormatter) for handler in logger.handlers):
        return
    handler = logging.StreamHandler()
    handler.setFormatter(ApplicationFormatter())
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


def audit_event(action, user, *, property_id=None):
    """Record an authorized sensitive operation without guest or credential data."""
    audit_logger.info("Audit action=%s account_id=%s property_id=%s request_id=%s",
                      action, user.get("id"), property_id, request_id.get())
