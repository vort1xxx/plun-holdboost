"""Offline Telegram routing checks for the HoldBoost menus."""
from copy import deepcopy
import json
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

try:
    from aiogram import Bot, Dispatcher
    from aiogram.client.session.base import BaseSession
    from aiogram.methods import AnswerCallbackQuery, SendDocument
    from aiogram.types import CallbackQuery, Chat, Document, Message, Update, User
except ImportError:
    BaseSession = object


ROOT = Path(__file__).resolve().parents[3]
MODULE = ROOT / "modules" / "holdboost_module"


def module(name, **values):
    result = ModuleType(name)
    result.__dict__.update(values)
    return result


def load(name, file):
    spec = spec_from_file_location(name, file)
    result = module_from_spec(spec)
    sys.modules[name] = result
    spec.loader.exec_module(result)
    return result


class Session(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []

    async def close(self):
        pass

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if isinstance(method, AnswerCallbackQuery):
            return True
        return Message(message_id=100, date=1, chat=Chat(id=1, type="private"),
                       text=getattr(method, "text", None), reply_markup=method.reply_markup)

    async def stream_content(self, *args, **kwargs):
        yield b""


@unittest.skipIf(BaseSession is object, "aiogram is not installed")
class HoldBoostMenuTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.data = {
            "config": {"holdboost": {"api_key": "test-key-not-real", "preset_id": "legacy"},
                       "playerok": {"auto_complete_deal": True}, "boost_mappings": []},
            "messages": {},
        }
        registry = SimpleNamespace(get=lambda key: deepcopy(self.data[key]), set=self.set_config)
        calls = load("hb_offline_calls", ROOT / "tgbot" / "callback_datas" / "__init__.py")
        fake_tgbot = module("tgbot", callback_datas=calls)
        fake_root = module("hb_menus", __path__=[str(MODULE)])
        overrides = {
            "hb_menus": fake_root,
            "hb_menus.tgbot": module("hb_menus.tgbot", __path__=[str(MODULE / "tgbot")]),
            "hb_menus.meta": module("hb_menus.meta", NAME="holdboost"),
            "hb_menus.settings": module("hb_menus.settings", Settings=registry, boost_months=lambda row: row.get("boost_months", 1)),
            "hb_menus.module_logging": module("hb_menus.module_logging", get_log_bytes=lambda: b""),
            "settings": module("settings", Settings=SimpleNamespace(
                get=lambda key: {"telegram": {"bot": {"signed_users": [1]}}})),
            "tgbot": fake_tgbot,
            "tgbot.helpful": module("tgbot.helpful", do_auth=AsyncMock()),
            "plbot.playerokbot": module("plbot.playerokbot", get_playerok_bot=lambda: None),
        }
        with patch.dict(sys.modules, overrides):
            self.ui = load("hb_menus.tgbot.handlers", MODULE / "tgbot" / "handlers.py")
            self.main = load("tgbot.templates.hb_test_template", ROOT / "tgbot" / "templates" / "menu.py")

        self.session = Session()
        self.bot = Bot(token="123456:fake", session=self.session)
        self.dp = Dispatcher()
        self.dp.include_router(self.ui.router)
        status = patch.object(self.ui, "_guard_lot_note", return_value="Наличие: &lt;20")
        self.read_status = status.start()
        self.addCleanup(status.stop)

    def set_config(self, key, value):
        self.data[key] = deepcopy(value)

    async def click(self, action, user=1):
        message = Message(message_id=100, date=1, chat=Chat(id=1, type="private"))
        query = CallbackQuery(id=action, from_user=User(id=user, first_name="Admin", is_bot=False),
                              chat_instance="1", data=action, message=message)
        await self.dp.feed_update(self.bot, Update(update_id=1, callback_query=query))
        return self.session.calls[-1]

    def actions(self, response):
        return [b.callback_data for row in response.reply_markup.inline_keyboard for b in row]

    async def test_dashboard_has_no_inline_shortcuts_and_holdboost_routes_to_settings(self):
        menu = self.main.menu_kb().inline_keyboard
        actions = {b.callback_data for row in menu for b in row}
        self.assertFalse({"holdboost:menu", "bg:menu"} & actions)
        home = await self.click("holdboost:menu")
        self.assertEqual(self.actions(home), [
            "holdboost:add", "holdboost:list", "holdboost:settings", "mennav:default",
        ])
        settings = await self.click("holdboost:settings")
        self.assertEqual(self.actions(settings), [
            "holdboost:msgs", "holdboost:autodone", "holdboost:autorefund", "holdboost:api_key",
            "holdboost:guardpage:0", "holdboost:service", "holdboost:menu",
        ])
        self.assertNotIn("preset", home.text.lower() + settings.text.lower())
        for action in ("holdboost:msgs", "holdboost:api_key", "holdboost:service"):
            response = await self.click(action)
            self.assertIn("holdboost:settings", self.actions(response))
        self.assertEqual(self.data["config"]["holdboost"]["preset_id"], "legacy")

    async def test_auto_complete_returns_to_settings_and_is_admin_only(self):
        denied = await self.click("holdboost:autodone", user=2)
        self.assertIsInstance(denied, AnswerCallbackQuery)
        self.assertTrue(self.data["config"]["playerok"]["auto_complete_deal"])
        settings = await self.click("holdboost:autodone")
        self.assertFalse(self.data["config"]["playerok"]["auto_complete_deal"])
        self.assertIn("выкл", settings.reply_markup.inline_keyboard[1][0].text)
        self.assertIn("holdboost:settings", self.actions(await self.click("holdboost:service")))


    async def test_guard_lots_are_paged_and_stale_buttons_still_target_the_same_id(self):
        lots = [{"item_id": f"id-{i}", "item_name": f"<Лот {i}>", "amount": i + 1, "boost_months": 3}
                for i in range(10)]
        self.data["config"]["boost_mappings"] = lots
        first = await self.click("holdboost:guardpage:0")
        self.assertIn("&lt;Лот 0&gt;", first.text)
        self.assertIn("не запускает расписание", first.text)
        self.assertIn("8 бустов на 3 мес.", first.text)
        self.assertNotIn("&lt;Лот 8&gt;", first.text)
        self.assertIn("holdboost:add", self.actions(first))
        second = await self.click("holdboost:guardpage:1")
        self.assertIn("&lt;Лот 8&gt;", second.text)
        action = self.actions(second)[0]
        self.assertLessEqual(len(action.encode()), 64)

        denied = await self.click(action, user=2)
        self.assertTrue(denied.show_alert)
        self.assertNotIn("guard_bump", lots[8])
        lots.reverse()
        await self.click(action)
        await self.click(action)   # Retrying the same button never inverts its intended value.
        saved = self.data["config"]["boost_mappings"]
        self.assertEqual(saved, [dict(row, **({"guard_bump": True} if row["item_id"] == "id-8" else {}))
                                 for row in lots])
        updated = await self.click("holdboost:guardpage:0")
        self.assertIn("Последняя проверка: Наличие: &lt;20", updated.text)
        self.read_status.assert_called_with("id-8")
        disable = self.actions(updated)[1]
        await self.click(disable)
        self.assertIs(self.data["config"]["boost_mappings"][1]["guard_bump"], False)

        self.data["config"]["boost_mappings"].pop(1)
        deleted = await self.click(action)
        self.assertTrue(deleted.show_alert)


    async def test_schedule_requires_a_selected_lot_and_a_fresh_authorized_confirmation(self):
        menu = await self.click("holdboost:bumpschedule")
        self.assertIn("19:00–22:00", menu.text)
        self.assertIn("10 мин.", menu.text)
        self.assertIn("платно", menu.text)
        denied = await self.click("holdboost:bumpconfirm")
        self.assertTrue(denied.show_alert)
        self.assertNotIn("bump_schedule", self.data["config"])

        self.data["config"]["boost_mappings"] = [
            {"item_id": "id-1", "item_name": "Yes", "amount": 1, "guard_bump": True},
            {"item_id": "id-2", "item_name": "No", "amount": 2},
        ]
        await self.click("holdboost:bumpedit:period")
        message = Message(message_id=101, date=1, chat=Chat(id=1, type="private"), text="15 мин",
                          from_user=User(id=1, first_name="Admin", is_bot=False))
        await self.dp.feed_update(self.bot, Update(update_id=2, message=message))
        self.assertEqual(self.data["config"]["bump_schedule"]["check_interval_seconds"], 900)
        self.assertFalse(self.data["config"]["bump_schedule"]["enabled"])

        confirm = await self.click("holdboost:bumpconfirm")
        self.assertIn("15 мин.", confirm.text)
        enable = self.actions(confirm)[0]
        self.assertTrue((await self.click(enable, user=2)).show_alert)
        self.assertFalse(self.data["config"]["bump_schedule"]["enabled"])
        await self.click(enable)
        self.assertTrue(self.data["config"]["bump_schedule"]["enabled"])

        lots = await self.click("holdboost:guardpage:0")
        self.assertTrue((await self.click(self.actions(lots)[1])).show_alert)
        self.assertNotIn("guard_bump", self.data["config"]["boost_mappings"][1])
        await self.click("holdboost:bumpoff")
        self.assertTrue((await self.click(enable)).show_alert)
        self.assertFalse(self.data["config"]["bump_schedule"]["enabled"])


    async def test_export_and_import_keep_guard_boolean_but_import_never_enables_schedule(self):
        config = self.data["config"]
        config["boost_mappings"] = [{"item_id": "id-1", "amount": 1, "guard_bump": True},
                                    {"item_id": "id-2", "amount": 2, "guard_bump": False}]
        config["bump_schedule"] = {
            "enabled": True, "window_start": "18:00", "window_end": "23:00",
            "check_interval_seconds": 300, "position": 42,
        }
        exported = await self.click("holdboost:export")
        self.assertIsInstance(exported, SendDocument)
        payload = json.loads(exported.document.data)
        self.assertTrue(payload["config"]["bump_schedule"]["enabled"])
        self.assertEqual([lot["guard_bump"] for lot in payload["config"]["boost_mappings"]], [True, False])

        async def submit(payload):
            await self.click("holdboost:import")
            message = Message(
                message_id=101, date=1, chat=Chat(id=1, type="private"),
                document=Document(file_id="file-id", file_unique_id="unique", file_size=200),
                from_user=User(id=1, first_name="Admin", is_bot=False),
            )

            async def download(path, destination):
                destination.write(json.dumps(payload).encode())
                return destination

            with patch.object(self.bot, "get_file", new=AsyncMock(return_value=SimpleNamespace(file_path="fake"))), \
                    patch.object(self.bot, "download_file", new=download):
                await self.dp.feed_update(self.bot, Update(update_id=2, message=message))

        await submit(payload)
        schedule = self.data["config"]["bump_schedule"]
        self.assertEqual(schedule, dict(config["bump_schedule"], enabled=False))
        self.assertEqual([lot["guard_bump"] for lot in self.data["config"]["boost_mappings"]], [True, False])
        snapshot = deepcopy(self.data["config"])
        payload["config"]["boost_mappings"][0]["guard_bump"] = "false"
        await submit(payload)
        self.assertEqual(self.data["config"], snapshot)
        self.assertIn("guard_bump", self.session.calls[-1].text)

    async def test_auto_refund_toggle_is_admin_only(self):
        self.data["config"]["playerok"]["auto_refund_low_stock"] = True
        await self.click("holdboost:autorefund", user=2)
        self.assertIs(self.data["config"]["playerok"]["auto_refund_low_stock"], True)
        await self.click("holdboost:autorefund")
        self.assertIs(self.data["config"]["playerok"]["auto_refund_low_stock"], False)
        await self.click("holdboost:autorefund")
        self.assertIs(self.data["config"]["playerok"]["auto_refund_low_stock"], True)
