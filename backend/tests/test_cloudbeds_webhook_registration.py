"""Verify webhook registration and readback without changing live subscriptions."""
from contextlib import redirect_stdout
from io import StringIO
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock

from pms.pms_config import PMSError
from register_cloudbeds_webhooks import check_subscriptions, register


class WebhookRegistrationTests(TestCase):
    endpoint = "https://api.example.test/webhooks/cloudbeds"
    events = ("reservation/created", "reservation/status_changed")

    def setUp(self):
        self.adapter = Mock()
        self.adapter.prop = SimpleNamespace(source_id="123", webhook_env="WEBHOOK_SECRET",
                                            secret=lambda _: "test-header-secret")

    def test_registration_scopes_the_request_and_continues_after_an_event_failure(self):
        self.adapter.request.side_effect = [PMSError("provider_http_403"), {"success": True}]
        output = StringIO()
        with redirect_stdout(output):
            failed = register(self.adapter, self.endpoint, self.events)
        self.assertEqual(failed, ["reservation/created"])
        self.assertEqual(self.adapter.request.call_count, 2)
        call = self.adapter.request.call_args
        self.assertEqual(call.kwargs["params"], {"propertyID": "123"})
        self.assertEqual(call.kwargs["data"]["endpointUrl"], self.endpoint)
        self.assertEqual(call.kwargs["data"]["authHeaderName"], "X-PMS-Webhook-Secret")
        self.assertNotIn("test-header-secret", output.getvalue())

    def test_readback_requires_the_same_property_endpoint_and_event(self):
        def subscription(property_id, endpoint, action):
            return {"key": {"type": "property", "id": property_id},
                    "subscriptionData": {"url": endpoint},
                    "event": {"entity": "reservation", "action": action}}

        self.adapter.call.return_value = {"data": [
            subscription(123, self.endpoint, "created"),
            subscription(456, self.endpoint, "status_changed"),
            subscription(123, "https://old.example.test/webhooks/cloudbeds", "status_changed"),
        ]}
        with redirect_stdout(StringIO()) as output:
            self.assertFalse(check_subscriptions(self.adapter, self.endpoint, self.events))
        self.adapter.call.assert_called_once_with("getWebhooks")
        self.adapter.request.assert_not_called()
        self.assertIn("reservation/created: 1 subscription", output.getvalue())
        self.assertIn("reservation/status_changed: 0 subscriptions", output.getvalue())
