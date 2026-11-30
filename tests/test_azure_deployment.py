import os
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from starlette.requests import Request

from api.health import _resolve_target_url
from api.index import get_base_url


def make_request(host="example.test"):
    return Request({"type": "http", "headers": [(b"host", host.encode())]})


class AzureDeploymentUrlTests(unittest.TestCase):
    def test_base_url_uses_azure_hostname(self):
        with patch.dict(os.environ, {"WEBSITE_HOSTNAME": "quizbot.azurewebsites.net"}, clear=True):
            self.assertEqual(
                get_base_url(make_request()),
                "https://quizbot.azurewebsites.net",
            )

    def test_explicit_base_url_takes_precedence(self):
        with patch.dict(
            os.environ,
            {
                "APP_BASE_URL": "https://quizbot.example.com/",
                "WEBSITE_HOSTNAME": "quizbot.azurewebsites.net",
            },
            clear=True,
        ):
            request = make_request()

            self.assertEqual(get_base_url(request), "https://quizbot.example.com")
            self.assertEqual(
                _resolve_target_url(request),
                "https://quizbot.example.com/health",
            )

    def test_health_url_uses_azure_hostname(self):
        with patch.dict(os.environ, {"WEBSITE_HOSTNAME": "quizbot.azurewebsites.net"}, clear=True):
            self.assertEqual(
                _resolve_target_url(make_request()),
                "https://quizbot.azurewebsites.net/health",
            )

    def test_base_url_does_not_trust_request_host_without_configuration(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(HTTPException) as raised:
                get_base_url(make_request("attacker.example"))

        self.assertEqual(raised.exception.status_code, 503)

    def test_base_url_rejects_non_https_configuration(self):
        with patch.dict(os.environ, {"APP_BASE_URL": "http://quizbot.example.com"}, clear=True):
            with self.assertRaises(HTTPException) as raised:
                get_base_url(make_request())

        self.assertEqual(raised.exception.status_code, 503)

    def test_health_url_does_not_trust_request_host_without_configuration(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(_resolve_target_url(make_request("attacker.example")), "")


if __name__ == "__main__":
    unittest.main()
