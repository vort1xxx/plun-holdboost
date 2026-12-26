import sys
import unittest
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

SOURCE = Path(__file__).resolve().parents[1] / "plbot" / "handlers.py"


def load_handlers():
    config = {"playerok": {"log_states": False, "auto_complete_deal": True, "auto_refund_low_stock": True},
              "holdboost": {"poll_attempts": 1, "poll_seconds": 0},
              "boost_mappings": [{"item_id": "item", "amount": 2}]}
    status = NS(PAID=0, PENDING=1, ROLLED_BACK=5, SENT=2)
    stored = {}
    def save(key, val):
        stored.clear()
        stored.update({k: dict(v) for k, v in val.items()})
    dependencies = {
        "requests": Mock(), "colorama": Mock(),
        "playerokapi.enums": NS(ItemDealStatuses=status, ItemDealDirections=NS(OUT=1, IN=0)),
        "playerokapi.listener.events": Mock(),
        "settings": Mock(), "tgbot.telegrambot": Mock(),
        "hb.data": NS(Data=NS(get=lambda key: {k: dict(v) for k, v in stored.items()}, set=Mock(side_effect=save))),
        "hb.meta": NS(NAME="test_holdboost", PREFIX="HB"),
        "hb.settings": NS(Settings=NS(get=lambda key: config), DATA=[], boost_months=lambda row: 1),
    }
    spec = spec_from_file_location("hb.plbot.handlers", SOURCE)
    handlers = module_from_spec(spec)
    with patch.dict(sys.modules, dependencies):
        spec.loader.exec_module(handlers)
    return handlers


class RefundTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.h = load_handlers()
        self.bot = Mock()
        self.bot.account.get_deal.return_value = NS(id="a", status=self.h.ItemDealStatuses.PAID, direction=1, has_problem=False)
        self.bot.account.update_deal.return_value = NS(id="a", status=self.h.ItemDealStatuses.ROLLED_BACK)
        self.h.available_boosts = Mock(return_value=100)
        self.h.notify_telegram = Mock()
        self.event = NS(chat=NS(id=1), deal=NS(id="a", item=NS(id="item", name="BOOST"), user=None),
                        message=NS(user=NS(id=2), text="discord.gg/example"))
        self.h.deals["a"] = dict(chat_id=1, status="WAIT_INVITE", amount=2, invite="discord.gg/example")
        self.h.create_holdboost_order = Mock(return_value={"success": True, "data": {"id": "order"}})

    async def test_disabled_paid_event_is_persisted_and_never_replayed_after_enable(self):
        self.h.deals.clear()
        settings = self.h.sett.get("config")
        settings["boost_mappings"][0].update(enabled=False, item_name="BOOST")
        await self.h.on_new_deal(self.bot, self.event)
        self.assertEqual(self.h.deals["a"]["status"], "SKIPPED_DISABLED")
        self.h.notify_telegram.assert_called_once()
        self.assertIn("привязка выключена", self.h.notify_telegram.call_args.args[0])
        self.bot.account.get_deal.assert_not_called()
        self.bot.account.update_deal.assert_not_called()
        self.bot.send_message.assert_not_called()
        self.h.create_holdboost_order.assert_not_called()
        # Emulate restart from persisted states and duplicate paid event.
        self.h.deals = self.h.data.get("deals")
        settings["boost_mappings"][0]["enabled"] = True
        await self.h.on_new_deal(self.bot, self.event)
        await self.h.on_new_message(self.bot, self.event)
        self.h.notify_telegram.assert_called_once()
        self.bot.account.update_deal.assert_not_called()
        self.h.create_holdboost_order.assert_not_called()

    async def test_disabled_during_deal_read_is_not_accepted(self):
        self.h.deals.clear()
        settings = self.h.sett.get("config")
        def fetch(*args):
            settings["boost_mappings"][0]["enabled"] = False
            return NS(status=self.h.ItemDealStatuses.PAID)
        with patch.object(self.h, "fetch_full_deal", side_effect=fetch), patch.object(self.h, "Thread") as thread:
            await self.h.on_new_deal(self.bot, self.event)
            thread.assert_not_called()
        self.assertEqual(self.h.deals["a"]["status"], "SKIPPED_DISABLED")
        self.bot.send_message.assert_not_called()

    def test_strict_enabled_and_name_fallback_cannot_bypass_disabled(self):
        settings = self.h.sett.get("config")
        row = settings["boost_mappings"][0]
        row["item_name"] = "2 BOOST"
        self.assertEqual(self.h.get_boost_plan("item", "2 BOOST", settings), (2, 1))
        for value in (False, "false", 0, 1, None):
            with self.subTest(value=value):
                row["enabled"] = value
                self.assertIsNone(self.h.get_boost_plan("item", "2 BOOST", settings))
                self.assertIsNone(self.h.get_boost_plan("new-id", " 2 boost ", settings))
        row["enabled"] = True
        self.assertEqual(self.h.get_boost_plan("new-id", " 2 boost ", settings), (2, 1))
        row["enabled"] = False
        settings["boost_mappings"].append(dict(item_id="other", item_name="2 BOOST", amount=2))
        self.assertIsNone(self.h.get_boost_plan("unknown", "2 BOOST", settings))
        self.assertEqual(self.h.get_boost_plan("other", "2 BOOST", settings), (2, 1))

    async def test_existing_waiting_deal_can_finish_after_disable(self):
        self.h.sett.get("config")["boost_mappings"][0]["enabled"] = False
        with patch.object(self.h, "Thread") as thread:
            await self.h.on_new_message(self.bot, self.event)
            thread.return_value.start.assert_called_once()
        self.assertEqual(self.h.deals["a"]["status"], "PROCESSING")
        self.h.get_holdboost_order = Mock(return_value={
            "success": True, "data": {"status": "COMPLETED", "boosts_done": 2}})
        self.h.process_confirmed_deal(self.bot, "a")
        self.assertEqual(self.h.deals["a"]["status"], "DONE")
        self.h.create_holdboost_order.assert_called_once()

    async def test_refund_is_terminal_even_after_duplicate_payment(self):
        await self.h.on_deal_rolled_back(self.bot, self.event)
        self.assertFalse(self.h.set_deal_state("a", status="PROCESSING"))
        await self.h.on_new_deal(self.bot, self.event)
        await self.h.on_new_message(self.bot, self.event)
        self.bot.send_message.assert_not_called()
        self.bot.account.get_deal.assert_not_called()
        self.assertEqual(self.h.deals["a"]["status"], "ROLLED_BACK")
        self.h.data.set.assert_called_once()

    async def test_missed_refund_does_not_consume_new_order(self):
        self.h.deals["b"] = self.h.deals["a"].copy()
        self.bot.account.get_deal.side_effect = [NS(status=5), NS(status=0)]
        with patch.object(self.h, "Thread") as thread:
            await self.h.on_new_message(self.bot, self.event)
            thread.return_value.start.assert_called_once()
            self.assertEqual(thread.call_args.kwargs["args"][1], "b")
        self.assertEqual(self.h.deals["a"]["status"], "ROLLED_BACK")

    async def test_refund_before_prompt(self):
        self.h.deals.clear()
        async def refund(delay):
            await self.h.on_deal_rolled_back(self.bot, self.event)
        with patch.object(self.h.asyncio, "sleep", refund):
            await self.h.on_new_deal(self.bot, self.event)
        self.bot.send_message.assert_not_called()

    async def test_refund_before_post(self):
        self.h.deals["a"]["status"] = "PROCESSING"
        self.bot.send_message.side_effect = lambda *args: self.h.set_deal_state("a", status="ROLLED_BACK")
        self.h.process_confirmed_deal(self.bot, "a")
        self.h.create_holdboost_order.assert_not_called()

    async def test_refund_during_poll(self):
        self.h.deals["a"]["status"] = "PROCESSING"
        def poll(order):
            self.h.set_deal_state("a", status="ROLLED_BACK")
            return {"success": True, "data": {"status": "COMPLETED", "boosts_done": 2}}
        self.h.get_holdboost_order = poll
        self.h.process_confirmed_deal(self.bot, "a")
        self.bot.account.update_deal.assert_not_called()
        self.assertEqual(self.bot.send_message.call_count, 1)
        self.assertEqual(self.h.deals["a"]["status"], "ROLLED_BACK")

    async def test_paid_order_completes(self):
        self.h.deals["a"]["status"] = "PROCESSING"
        self.h.get_holdboost_order = Mock(return_value={
            "success": True, "data": {"status": "COMPLETED", "boosts_done": 2}})
        self.h.process_confirmed_deal(self.bot, "a")
        self.bot.account.update_deal.assert_called_once()
        self.assertEqual(self.h.deals["a"]["status"], "DONE")


    def processing(self):
        self.h.deals["a"]["status"] = "PROCESSING"

    def test_confirmed_stock_shortage_refunds_once_without_order(self):
        self.processing()
        self.h.available_boosts.return_value = 1
        self.h.process_confirmed_deal(self.bot, "a")
        self.h.create_holdboost_order.assert_not_called()
        self.bot.account.update_deal.assert_called_once_with("a", self.h.ItemDealStatuses.ROLLED_BACK)
        self.assertEqual(self.h.deals["a"]["status"], "ROLLED_BACK")
        self.assertEqual(self.h.deals["a"]["refund_reason"], "LOW_STOCK")
        self.h.process_confirmed_deal(self.bot, "a")
        self.bot.account.update_deal.assert_called_once()

    def test_race_after_stock_check_rejection(self):
        self.processing()
        self.h.available_boosts.side_effect = [10, 0]
        self.h.create_holdboost_order.side_effect = self.h.HoldBoostHTTPError(
            409, {"success": False, "error": {"code": "INSUFFICIENT_STOCK"}})
        self.h.process_confirmed_deal(self.bot, "a")
        self.bot.account.update_deal.assert_called_once_with("a", self.h.ItemDealStatuses.ROLLED_BACK)

    def test_explicit_success_false_rejection(self):
        self.processing()
        self.h.available_boosts.side_effect = [10, 0]
        self.h.create_holdboost_order.return_value = {"success": False, "message": "Not enough boosts"}
        self.h.process_confirmed_deal(self.bot, "a")
        self.bot.account.update_deal.assert_called_once_with("a", self.h.ItemDealStatuses.ROLLED_BACK)

    def test_unknown_stock_and_connection_error_no_refund(self):
        self.processing()
        self.h.available_boosts.return_value = None
        self.h.create_holdboost_order.side_effect = RuntimeError("timeout")
        self.h.process_confirmed_deal(self.bot, "a")
        self.bot.account.update_deal.assert_not_called()
        self.assertEqual(self.h.deals["a"]["status"], "ERROR")

    def test_insufficient_balance_is_not_shortage(self):
        self.processing()
        self.h.create_holdboost_order.side_effect = self.h.HoldBoostHTTPError(
            400, {"success": False, "error": "Insufficient balance"})
        self.h.process_confirmed_deal(self.bot, "a")
        self.bot.account.update_deal.assert_not_called()

    def test_order_created_and_partial_no_refund(self):
        self.processing()
        self.h.wait_holdboost_result = Mock(return_value={"status": "FAILED", "boosts_done": 1,
                                                          "error": "Not enough boosts"})
        self.h.process_confirmed_deal(self.bot, "a")
        self.bot.account.update_deal.assert_not_called()
        self.assertEqual(self.h.deals["a"]["status"], "ERROR")

    def test_rejection_with_order_id_no_refund(self):
        self.processing()
        self.h.create_holdboost_order.return_value = {"success": False, "error": "Not enough boosts",
                                                     "data": {"id": "possibly-created"}}
        self.h.process_confirmed_deal(self.bot, "a")
        self.bot.account.update_deal.assert_not_called()

    def test_5xx_no_refund(self):
        self.processing()
        self.h.create_holdboost_order.side_effect = self.h.HoldBoostHTTPError(
            503, {"success": False, "error": "Not enough boosts"})
        self.h.process_confirmed_deal(self.bot, "a")
        self.bot.account.update_deal.assert_not_called()

    def test_refund_unconfirmed_no_retry(self):
        self.processing()
        self.h.available_boosts.return_value = 0
        self.bot.account.update_deal.side_effect = RuntimeError("response lost")
        self.h.process_confirmed_deal(self.bot, "a")
        self.assertEqual(self.h.deals["a"]["status"], "REFUND_UNCERTAIN")
        self.h.process_confirmed_deal(self.bot, "a")
        self.bot.account.update_deal.assert_called_once()

    def test_already_refunded_no_duplicate(self):
        self.processing()
        self.h.available_boosts.return_value = 0
        self.bot.account.get_deal.side_effect = [
            NS(status=0), NS(id="a", status=5)]
        self.h.process_confirmed_deal(self.bot, "a")
        self.bot.account.update_deal.assert_not_called()
        self.assertEqual(self.h.deals["a"]["status"], "ROLLED_BACK")

    def test_not_sale_or_disputed_or_wrong_id_no_refund(self):
        for changed in ({"direction": 0}, {"has_problem": True}, {"id": "different"}, {"status": 2}):
            with self.subTest(changed=changed):
                self.processing()
                self.h.available_boosts.return_value = 0
                actual = dict(id="a", status=0, direction=1, has_problem=False)
                actual.update(changed)
                self.bot.account.get_deal.side_effect = [NS(status=0), NS(**actual), NS(**actual)]
                self.h.process_confirmed_deal(self.bot, "a")
                self.bot.account.update_deal.assert_not_called()

    def test_refund_disabled(self):
        self.processing()
        self.h.config["playerok"]["auto_refund_low_stock"] = False
        self.h.available_boosts.return_value = 0
        self.h.wait_holdboost_result = Mock(return_value={"status": "COMPLETED", "boosts_done": 2})
        self.h.process_confirmed_deal(self.bot, "a")
        self.h.available_boosts.assert_not_called()
        self.bot.account.update_deal.assert_called_once_with("a", self.h.ItemDealStatuses.SENT)

    def test_invalid_stock_values_and_term(self):
        h = load_handlers()
        for value in (True, -1, 0.1, "NaN", "Infinity", None):
            with self.subTest(value=value), patch.object(h, "holdboost_request", return_value={"month1": value}):
                self.assertIsNone(h.available_boosts(1))
        with patch.object(h, "holdboost_request", return_value={"success": True, "data": {"month1": 100, "month3": 2}}):
            self.assertEqual(h.available_boosts(3), 2)
        with patch.object(h, "holdboost_request", return_value={"success": False, "month1": 0}):
            self.assertIsNone(h.available_boosts(1))

    def test_persistence_failure_prevents_refund(self):
        self.processing()
        self.h.available_boosts.return_value = 0
        self.h.data.set.side_effect = None
        self.h.process_confirmed_deal(self.bot, "a")
        self.bot.account.update_deal.assert_not_called()

    def test_lost_refund_reply_but_status_confirmed(self):
        self.processing()
        self.h.available_boosts.return_value = 0
        self.bot.account.update_deal.side_effect = RuntimeError("response lost")
        paid = NS(id="a", status=0, direction=1, has_problem=False)
        self.bot.account.get_deal.side_effect = [paid, paid, NS(id="a", status=5)]
        self.h.process_confirmed_deal(self.bot, "a")
        self.assertEqual(self.h.deals["a"]["status"], "ROLLED_BACK")
        self.bot.account.update_deal.assert_called_once()

    def test_explicit_rejection_without_confirmed_stock_no_refund(self):
        self.processing()
        self.h.available_boosts.side_effect = [100, None]
        self.h.create_holdboost_order.side_effect = self.h.HoldBoostHTTPError(
            409, {"success": False, "error": "Insufficient stock"})
        self.h.process_confirmed_deal(self.bot, "a")
        self.bot.account.update_deal.assert_not_called()
