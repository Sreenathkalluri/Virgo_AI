"""Server-side environment loading and integration credential lookup."""

import os
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, build_opener

from dotenv import load_dotenv


def load_environment():
    """Load local settings without replacing values injected by the deployment."""
    env_file = os.getenv("VIRGO_ENV_FILE")
    path = Path(env_file).expanduser() if env_file else Path(__file__).resolve().parents[1] / ".env"
    load_dotenv(path, override=False)


def llm_api_key():
    return os.getenv("LLM_API_KEY")


def embedding_api_key():
    return os.getenv("EMBEDDING_API_KEY") or llm_api_key()


def mews_client_token():
    return (os.getenv("MEWS_CLIENT_TOKEN") or os.getenv("Mews_ClientToken", "")).strip()


def mews_access_token():
    return (os.getenv("MEWS_ACCESS_TOKEN") or os.getenv("Mews_AccessToken", "")).strip()


def property_secret(variable):
    return os.getenv(variable, "").strip() if variable else ""


def provider_base_url(variable, default):
    value = os.getenv(variable, default).rstrip("/")
    url = urlsplit(value)
    local = url.hostname in {"localhost", "127.0.0.1", "::1"}
    production = os.getenv("APP_ENV", "development").strip().lower() == "production"
    if (not url.hostname or url.username is not None or url.query or url.fragment
            or not (url.scheme == "https" or (url.scheme == "http" and local and not production))):
        raise ValueError("Invalid provider base URL.")
    return value


class NoProviderRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def open_provider_request(request, *, timeout):
    return build_opener(NoProviderRedirects()).open(request, timeout=timeout)
