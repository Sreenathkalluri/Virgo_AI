import unittest

from fastapi.testclient import TestClient

from main import app


class CloudbedsTests(unittest.TestCase):
    def test_route_requires_login(self):
        with TestClient(app) as client:
            response = client.get("/integrations/cloudbeds/connection")
        self.assertEqual(response.status_code, 401)
