"""Durable webhook publishing and legacy Azure Service Bus ingestion."""
import json
import logging
import os
from functools import lru_cache

from storage.postgres_store import StorageError

from pms.providers.pms_adapters import capabilities, identifier
from pms.pms_config import PMSError

logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def client():
    from azure.identity import ManagedIdentityCredential
    from azure.servicebus import ServiceBusClient

    return ServiceBusClient(
        fully_qualified_namespace=os.environ["PMS_SERVICE_BUS_NAMESPACE"],
        credential=ManagedIdentityCredential(client_id=os.getenv("AZURE_CLIENT_ID")),
        retry_total=1,
    )


def queue_name():
    return os.getenv("PMS_SERVICE_BUS_QUEUE", "pms-events")


def publish(service, prop, changes, ignored=()):
    if changes or ignored:
        service.enqueue_events(prop, changes, ignored)


def receive(service, configured):
    from azure.core.exceptions import AzureError

    try:
        with client().get_queue_receiver(queue_name(), max_wait_time=5) as receiver:
            for message in receiver.receive_messages(max_message_count=10):
                try:
                    property_id, scope, entity, record_id, delivery_id = json.loads(b"".join(message.body))
                    prop = configured.get(property_id)
                    if not prop or entity not in capabilities(prop.provider).resources or service.key(prop, entity) != scope:
                        raise ValueError()
                    identifier(record_id)
                    identifier(delivery_id)
                except (ValueError, TypeError, PMSError):
                    receiver.complete_message(message)
                    continue
                try:
                    service.enqueue_event(prop, entity, record_id, delivery_id)
                except (PMSError, StorageError):
                    receiver.abandon_message(message)
                    return
                receiver.complete_message(message)
    except AzureError:
        logger.warning("PMS event bus unavailable")
