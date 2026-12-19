"""Check or register authenticated Cloudbeds subscriptions for one property."""
import argparse
from urllib.parse import urlsplit

import httpx

from pms.providers.pms_adapter_cloudbeds import BASE_URL
from pms.providers.pms_adapters import CloudbedsAdapter
from config.operational_settings import operational_settings
from pms.pms_config import PMSError, properties
from config.runtime_config import load_environment

EVENTS = CloudbedsAdapter.webhook_subscriptions



def register(adapter, endpoint, events):
    secret = adapter.prop.secret(adapter.prop.webhook_env)
    failed = []
    for event in events:
        topic, action = event.split("/", 1)
        try:
            response = adapter.request(
                "POST", BASE_URL + "/postWebhook", headers=adapter.headers,
                params={"propertyID": adapter.prop.source_id},
                data={"endpointUrl": endpoint, "object": topic, "action": action,
                      "authHeaderName": operational_settings().PMS_WEBHOOK_HEADER, "authHeaderValue": secret},
            )
            if response.get("success") is not True:
                raise PMSError("provider_rejected_subscription")
        except PMSError as exc:
            print(f"Failed {event} ({exc})")
            failed.append(event)
        else:
            print(f"Cloudbeds accepted {event}")
    return failed


def check_subscriptions(adapter, endpoint, events):
    rows = adapter.call("getWebhooks")["data"]
    if not isinstance(rows, list):
        raise PMSError("invalid_cloudbeds_subscription_list")
    counts = dict.fromkeys(events, 0)
    for row in rows:
        if not isinstance(row, dict):
            raise PMSError("invalid_cloudbeds_subscription")
        key, event = row.get("key"), row.get("event")
        subscription = row.get("subscriptionData")
        if not all(isinstance(part, dict) for part in (key, event, subscription)):
            raise PMSError("invalid_cloudbeds_subscription")
        if key.get("type") != "property" or str(key.get("id")) != adapter.prop.source_id:
            continue
        if endpoint is not None and subscription.get("url") != endpoint:
            continue
        name = f"{event.get('entity')}/{event.get('action')}"
        if name in counts:
            counts[name] += 1
    for name, count in counts.items():
        print(f"{name}: {count} subscription{'s' if count != 1 else ''}")
    return all(counts.values())


def main():
    load_environment()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("property_id")
    parser.add_argument("endpoint", nargs="?")
    parser.add_argument("--check", action="store_true", help="List matching subscription counts without registering.")
    parser.add_argument("--event", action="append", metavar="OBJECT/ACTION")
    args = parser.parse_args()
    if args.endpoint:
        endpoint = urlsplit(args.endpoint)
        if (endpoint.scheme != "https" or not endpoint.hostname or endpoint.username is not None
                or endpoint.query or endpoint.fragment or endpoint.path != "/webhooks/cloudbeds"):
            parser.error("Use an HTTPS /webhooks/cloudbeds URL without credentials or query parameters.")
    elif not args.check:
        parser.error("Provide the public HTTPS receiver URL to register subscriptions.")
    events = tuple(dict.fromkeys(args.event or EVENTS))
    if any(event.count("/") != 1 or not all(part.isidentifier() for part in event.split("/"))
           for event in events):
        parser.error("Events must use OBJECT/ACTION.")
    prop = properties().get(args.property_id)
    if not prop or prop.provider != "cloudbeds" or (not args.check and not prop.webhook_env):
        parser.error("Select a Cloudbeds property with webhook_env configured.")
    try:
        with httpx.Client(timeout=20, trust_env=False) as http:
            adapter = CloudbedsAdapter(prop, http)
            failed = [] if args.check else register(adapter, args.endpoint, events)
            if not check_subscriptions(adapter, args.endpoint, events) or failed:
                parser.exit(1, "One or more Cloudbeds subscriptions are missing or failed.\n")
    except PMSError as exc:
        parser.exit(1, f"Cloudbeds subscription check or registration failed ({exc}).\n")


if __name__ == "__main__":
    main()
