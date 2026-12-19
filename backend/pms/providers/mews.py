"""Mews connection settings and shared provider retry timing."""
import os
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from config.runtime_config import mews_access_token, mews_client_token

class MewsError(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def retry_delay(header, fallback):
    if not header:
        return fallback
    if header.isascii() and header.isdecimal():
        return int(header)
    try:
        deadline = parsedate_to_datetime(header)
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=timezone.utc)
        return max(0, (deadline - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return fallback


class MewsClient:
    def __init__(self, base_url=None, client_token=None, access_token=None):
        self.base = (base_url or os.getenv('MEWS_BASE_URL','https://api.mews-demo.com')).rstrip('/')
        if self.base not in ('https://api.mews-demo.com','https://api.mews.com'):
            raise MewsError('invalid_mews_host')
        self.client_token = client_token or mews_client_token()
        self.access_token = access_token or mews_access_token()
        self.client_name = os.getenv('MEWS_CLIENT_NAME') or os.getenv('MEWS_CLIENT', 'Virgo 0.1')
        if not self.client_token or not self.access_token:
            raise MewsError('missing_mews_credentials')
