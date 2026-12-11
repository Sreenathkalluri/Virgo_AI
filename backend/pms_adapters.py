"""Trusted PMS adapter registration and capability lookup."""
import re
from types import MappingProxyType

from pms_adapter_base import PMSAdapter, identifier, provider_requests
from pms_adapter_cloudbeds import CloudbedsAdapter
from pms_adapter_mews import MewsAdapter
from pms_capabilities import IntegrationCapabilities
from pms_config import ENTITIES, PMSError


_registry: dict[str, type[PMSAdapter]] = {}
ADAPTERS = MappingProxyType(_registry)


def register_adapter(name: str, adapter: type[PMSAdapter]) -> None:
    """Register explicitly imported adapters during application composition."""
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", name) or name in _registry:
        raise ValueError("Invalid or duplicate PMS adapter name")
    if not isinstance(adapter, type) or not issubclass(adapter, PMSAdapter) or adapter.__abstractmethods__:
        raise TypeError("A concrete PMSAdapter is required")
    spec = adapter.capabilities
    if (not isinstance(spec, IntegrationCapabilities) or not spec.display_name or not spec.token_env
            or not spec.resources or len(set(spec.resources)) != len(spec.resources)
            or set(spec.resources) - set(ENTITIES)
            or adapter.incremental_resources - set(spec.resources)
            or spec.atomic_incremental_resources - adapter.incremental_resources
            or any(delay < 0 or set(entities) - set(spec.resources) for delay, entities in spec.reconcile_groups)
            or (spec.webhooks and (adapter.webhook_source is PMSAdapter.webhook_source
                                  or adapter.webhook_changes is PMSAdapter.webhook_changes))
            or (spec.stream_env and adapter.stream_packets is PMSAdapter.stream_packets)
            or (spec.provider_availability and not all(
                callable(getattr(adapter, name, None)) for name in ("room_availability", "room_availability_days")
            ))
            or (spec.daily_provider_report and not callable(getattr(adapter, "daily_dashboard", None)))
            or (spec.operational_occupancy and not callable(getattr(adapter, "operational_occupancy", None)))):
        raise ValueError("Invalid PMS adapter capabilities")
    _registry[name] = adapter


def adapter_type(provider: str) -> type[PMSAdapter]:
    try:
        return ADAPTERS[provider]
    except KeyError:
        raise PMSError("unsupported_provider") from None


def capabilities(provider: str) -> IntegrationCapabilities:
    return adapter_type(provider).capabilities


register_adapter("cloudbeds", CloudbedsAdapter)
register_adapter("mews", MewsAdapter)
