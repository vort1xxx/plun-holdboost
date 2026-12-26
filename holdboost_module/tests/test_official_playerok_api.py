"""Offline regression: real plun v2 Account transport + HoldBoost refund handler."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

from test_refund import load_handlers

try:
    from playerokapi.account import Account
    from playerokapi.enums import ItemDealDirections, ItemDealStatuses
    from playerokapi.official import API_GRAPHQL_URL
except ImportError:
    Account = None


@unittest.skipIf(Account is None, "Install the module in plun v1.22.27+ to test the official API")
class OfficialPlayerokTests(unittest.TestCase):
    def setUp(self):
        self.key = "plk_offline_holdboost_fixture"
        self.calls = []
        self.remote_status = "PAID"
        self.uncertain = False
        self.confirm_rollback = True

        # The real Account implementation is used, but every HTTP call is
        # intercepted before I/O. No seller credentials or live orders.
        request = patch.object(requests.Session, "request", side_effect=self.fake_http)
        request.start()
        self.addCleanup(request.stop)
        singleton = patch.object(Account, "instance", object.__new__(Account), create=True)
        singleton.start()
        self.addCleanup(singleton.stop)
        self.account = Account(api_key=self.key, cookies="token=legacy_offline_fixture")
        self.addCleanup(self.account._official.close)

        self.handler = load_handlers()
        self.handler.ItemDealStatuses = ItemDealStatuses
        self.handler.ItemDealDirections = ItemDealDirections
        self.handler.notify_telegram = Mock()
        self.handler.deals["deal-fixture"] = {
            "status": "PROCESSING", "chat_id": "chat-fixture", "item_id": "item-fixture"
        }
        self.bot = SimpleNamespace(account=self.account, msg=Mock(return_value="Сообщение для теста"),
                                   send_message=self.account.send_message)

    def fake_http(self, method, url, **kwargs):
        self.assertEqual((method, url), ("POST", API_GRAPHQL_URL))
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer " + self.key)
        self.assertNotIn("cookie", {key.lower() for key in kwargs["headers"]})
        self.assertFalse(kwargs["allow_redirects"])
        payload = kwargs["json"]
        operation = payload["operationName"]
        self.assertTrue(payload["query"].startswith(("query " + operation, "mutation " + operation)))
        self.assertNotIn("extensions", payload)
        self.calls.append(operation)
        variables = payload["variables"]

        if operation == "deal":
            self.assertEqual(variables["id"], "deal-fixture")
        elif operation == "updateDeal":
            self.assertEqual(variables["input"], {"id": "deal-fixture", "status": "ROLLED_BACK"})
            if self.confirm_rollback:
                self.remote_status = "ROLLED_BACK"
            if self.uncertain:
                raise requests.Timeout("simulated lost response")
        elif operation == "createChatMessage":
            self.assertEqual(variables["input"]["chatId"], "chat-fixture")
        else:
            self.fail(f"unexpected operation: {operation}")

        obj = {"id": "deal-fixture", "status": self.remote_status, "direction": "OUT",
               "hasProblem": False, "chat": {"id": "chat-fixture"}}
        if operation == "createChatMessage":
            obj = {"id": "message-fixture", "text": "Сообщение для теста"}
        response = requests.Response()
        response.status_code = 200
        response.url = url
        response._content = json.dumps({"data": {operation: obj}}).encode()
        return response

    def refund(self):
        self.handler.refund_for_shortage(self.bot, "deal-fixture", 7, 1, 0)

    def test_confirmed_refund_via_shared_official_transport(self):
        self.refund()
        self.assertEqual(self.calls, ["deal", "updateDeal", "createChatMessage"])
        self.assertEqual(self.handler.deals["deal-fixture"]["status"], "ROLLED_BACK")
        self.refund()  # A duplicate event must not produce another request.
        self.assertEqual(self.calls.count("updateDeal"), 1)

    def test_lost_mutation_response_checked_without_duplicate_refund(self):
        self.uncertain = True
        self.refund()
        self.assertEqual(self.calls, ["deal", "updateDeal", "deal", "createChatMessage"])
        self.assertEqual(self.handler.deals["deal-fixture"]["status"], "ROLLED_BACK")

    def test_unconfirmed_mutation_remains_paused_without_retry(self):
        self.uncertain = True
        self.confirm_rollback = False
        with self.assertRaises(RuntimeError):
            self.refund()
        self.assertEqual(self.calls, ["deal", "updateDeal", "deal"])
        self.assertEqual(self.handler.deals["deal-fixture"]["status"], "REFUNDING_LOW_STOCK")
        with self.assertRaises(RuntimeError):
            self.refund()
        self.assertEqual(self.calls.count("updateDeal"), 1)


if __name__ == "__main__":
    unittest.main()
