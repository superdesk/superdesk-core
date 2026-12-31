import unittest
from decimal import Decimal
from unittest.mock import patch

import requests

from superdesk.macros.currency_usd_to_cad import USD_TO_CAD, get_rate, usd_to_cad


def rate_response(body, status=200):
    response = requests.Response()
    response.status_code = status
    response._content = body
    return response


class CurrencyTestCase(unittest.TestCase):
    def test_usd_to_cad(self):
        item = {"body_html": "$100"}
        res, diff = usd_to_cad(item, rate=Decimal(2))
        self.assertTrue("$100" in diff)
        self.assertEqual(diff["$100"], "$100 (CAD 200)")

    @patch("superdesk.macros.currency_base.requests.get")
    def test_get_rate(self, get):
        get.return_value = rate_response(b'{"base": "USD", "rates": {"CAD": 1.4433632}}')
        self.assertEqual(get_rate(), Decimal("1.4433632"))

    @patch("superdesk.macros.currency_base.requests.get")
    def test_get_rate_uses_backup_on_error(self, get):
        get.return_value = rate_response(b"{}", status=500)
        self.assertEqual(get_rate(), USD_TO_CAD)
