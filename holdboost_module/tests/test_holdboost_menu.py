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
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import AnswerCallbackQuery, EditMessageText, EditMessageReplyMarkup, SendDocument, SendMessage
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
        self.fail_edit = False
        self.next_message = 100

    async def close(self):
        pass

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if isinstance(method, AnswerCallbackQuery):
            return True
        if isinstance(method, EditMessageText) and self.fail_edit:
            self.fail_edit = False
            raise TelegramBadRequest(method=method, message="message to edit not found")
        if isinstance(method, EditMessageReplyMarkup):
            return True
        if isinstance(method, SendMessage):
            self.next_message += 1
        return Message(message_id=getattr(method, "message_id", None) or self.next_message,
                       date=1, chat=Chat(id=1, type="private"),
                       from_user=User(id=bot.id, first_name="Bot", is_bot=True),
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

    async def click(self, action, user=1, message_id=100):
        message = Message(message_id=message_id, date=1, chat=Chat(id=1, type="private"),
                          from_user=User(id=self.bot.id, first_name="Bot", is_bot=True))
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
        self.assertEqual(home.text, "🚀 <b>HoldBoost</b>")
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


    async def test_guard_lots_are_paged_with_compact_buttons_and_stable_detail_ids(self):
        lots = [{"item_id": f"id-{i}", "item_name": f"<Лот {i}> Длинное название", "amount": i + 1, "boost_months": 3}
                for i in range(10)]
        self.data["config"]["boost_mappings"] = lots
        first = await self.click("holdboost:guardpage:0")
        self.assertEqual(first.text, "⬆️ <b>Лоты для автоподнятия</b>")
        self.assertNotIn("Лот", first.text.replace("Лоты", ""))
        self.assertIn("holdboost:add", self.actions(first))
        self.assertTrue(all(b[0].text.endswith(lots[i]["item_name"][:10]) for i,b in enumerate(first.reply_markup.inline_keyboard[:8])))
        second = await self.click(self.actions(first)[8])
        self.assertEqual(second.text, first.text)
        self.assertIn("⬅️ 1/2", [b.text for row in second.reply_markup.inline_keyboard for b in row])
        action = self.actions(second)[0]
        self.assertLessEqual(len(action.encode()), 64)

        denied = await self.click(action, user=2)
        self.assertTrue(denied.show_alert)
        self.assertNotIn("guard_bump", self.data["config"]["boost_mappings"][8])
        self.data["config"]["boost_mappings"].reverse()
        card = await self.click(action)
        self.assertIn("&lt;Лот 8&gt; Длинное название", card.text)
        self.assertIn("Бустов: 9", card.text)
        self.assertFalse(self.ui._bump_schedule(self.data["config"])["enabled"])
        self.assertTrue((await self.click(action)).show_alert)
        enable = self.actions(card)[0]
        self.assertTrue((await self.click(enable, message_id=999)).show_alert)
        self.assertTrue((await self.click(enable, user=2)).show_alert)
        card = await self.click(enable)
        self.assertIn("Последняя проверка: Наличие: &lt;20", card.text)
        self.read_status.assert_called_with("id-8")
        saved = self.data["config"]["boost_mappings"]
        self.assertEqual([row["item_id"] for row in saved if row.get("guard_bump")], ["id-8"])
        self.assertTrue((await self.click(enable)).show_alert)
        card = await self.click(self.actions(card)[0])
        self.assertIs(self.data["config"]["boost_mappings"][1]["guard_bump"], False)
        page = await self.click(self.actions(card)[1])
        self.assertEqual(page.text, first.text)
        self.assertTrue(all(m.message_id == 100 for m in self.session.calls if isinstance(m, EditMessageText)))
        self.assertFalse(any(isinstance(m, SendMessage) for m in self.session.calls))

    async def test_guard_card_rejects_disabled_or_deleted_binding_after_open(self):
        self.data["config"]["boost_mappings"] = [{"item_id": "id1", "amount": 1}]
        page = await self.click("holdboost:guardpage:0")
        card = await self.click(self.actions(page)[0])
        action = self.actions(card)[0]
        self.data["config"]["boost_mappings"][0]["enabled"] = False
        page = await self.click(action)
        self.assertIn("Нет активных привязок", page.text)
        self.assertNotIn("guard_bump", self.data["config"]["boost_mappings"][0])
        self.assertTrue((await self.click(action)).show_alert)
        self.assertFalse(self.ui._bump_plan(self.data["config"])[1])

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
        self.assertIn("платное", confirm.text)
        enable = self.actions(confirm)[0]
        self.assertTrue((await self.click(enable, user=2)).show_alert)
        self.assertFalse(self.data["config"]["bump_schedule"]["enabled"])
        await self.click(enable)
        self.assertTrue(self.data["config"]["bump_schedule"]["enabled"])

        lots = await self.click("holdboost:guardpage:0")
        card = await self.click(self.actions(lots)[1])
        self.assertTrue((await self.click(self.actions(card)[0])).show_alert)
        self.assertNotIn("guard_bump", self.data["config"]["boost_mappings"][1])
        await self.click("holdboost:bumpoff")
        self.assertTrue((await self.click(enable)).show_alert)
        self.assertFalse(self.data["config"]["bump_schedule"]["enabled"])


    async def test_disable_binding_keeps_mapping_guard_and_requires_explicit_schedule(self):
        config = self.data["config"]
        config["boost_mappings"] = [{"item_id": "id-1", "item_name": "A", "amount": 1, "guard_bump": True},
                                    {"item_id": "id-2", "item_name": "B", "amount": 2}]
        config["bump_schedule"] = {
            "enabled": True, "window_start": "18:00", "window_end": "23:00",
            "check_interval_seconds": 300, "position": 42,
        }
        page = await self.click("holdboost:list")
        self.assertEqual(page.text, "📋 <b>Мои привязки</b>")
        open_first = self.actions(page)[0]
        self.assertLessEqual(len(open_first.encode()), 64)
        page = await self.click(open_first)
        self.assertIn("Включена", page.text)
        disable = self.actions(page)[2]
        await self.click(disable, user=2)
        self.assertNotIn("enabled", self.data["config"]["boost_mappings"][0])
        page = await self.click(disable)
        row = self.data["config"]["boost_mappings"][0]
        self.assertIs(row["enabled"], False)
        self.assertIs(row["guard_bump"], True)
        self.assertIn("Выключена", page.text)
        self.assertEqual(self.ui._bump_plan(self.data["config"])[1], [])
        enable = self.actions(page)[2]
        self.assertTrue((await self.click(disable)).show_alert)  # invalidated card action
        self.assertTrue((await self.click(enable)).show_alert)
        self.assertFalse(self.data["config"]["boost_mappings"][0]["enabled"])
        guard = await self.click("holdboost:guardpage:0")
        self.assertNotIn("<b>A</b>", guard.text)
        stale_guard = f"holdboost:guardset:{self.ui._guard_token(row)}:0"
        self.assertTrue((await self.click(stale_guard)).show_alert)
        await self.click("holdboost:bumpoff")
        page = await self.click("holdboost:list")
        card = await self.click(self.actions(page)[0])
        await self.click(self.actions(card)[2])
        self.assertTrue(self.data["config"]["boost_mappings"][0]["enabled"])
        self.assertTrue(self.data["config"]["boost_mappings"][0]["guard_bump"])
        self.assertEqual(self.ui._bump_plan(self.data["config"])[1], ["id-1"])
        self.assertFalse(self.data["config"]["bump_schedule"]["enabled"])

    async def test_binding_card_short_labels_edit_cancel_and_confirm_delete(self):
        rows = [{"item_id": "id-1", "item_name": "ДлинноеИмяНомерПервый", "amount": 1,
                 "enabled": False, "guard_bump": True, "item_url": "https://playerok.com/item/one"},
                {"item_id": "id-2", "item_name": "ДлинноеИмяНомерВторой", "amount": 2}]
        self.data["config"]["boost_mappings"] = rows
        page = await self.click("holdboost:list")
        self.assertEqual(page.text, "📋 <b>Мои привязки</b>")
        labels = [r[0].text for r in page.reply_markup.inline_keyboard[:2]]
        self.assertTrue(all(label.endswith("ДлинноеИмя") for label in labels))
        self.assertNotEqual(*labels)
        first, second = self.actions(page)[:2]
        self.assertNotEqual(first, second)
        self.assertTrue((await self.click(first, message_id=999)).show_alert)
        card = await self.click(first)
        self.assertIn("ДлинноеИмяНомерПервый", card.text)
        self.assertIn("Выключена", card.text)
        self.assertTrue((await self.click(second)).show_alert)
        edit = self.actions(card)[0]
        denied = await self.click(edit, user=2)
        self.assertTrue(denied.show_alert)
        prompt = await self.click(edit)
        self.assertIn("Текущее количество: 1", prompt.text)
        cancelled = await self.click(self.actions(prompt)[-1])
        self.assertIn("Изменения отменены", cancelled.text)
        self.assertEqual(self.data["config"]["boost_mappings"][0]["amount"], 1)
        await self.click(self.actions(cancelled)[0])
        duration = await self.wizard_input("7")
        card = await self.click(self.actions(duration)[1])
        self.assertIn("Изменения сохранены", card.text)
        row = self.data["config"]["boost_mappings"][0]
        self.assertEqual(row["amount"], 7)
        self.assertEqual(row["boost_months"], 3)
        self.assertIs(row["enabled"], False)
        self.assertIs(row["guard_bump"], True)
        self.assertEqual(row["item_url"], "https://playerok.com/item/one")
        confirm = await self.click(self.actions(card)[1])
        self.assertIn("Удалить привязку?", confirm.text)
        self.assertEqual(len(self.data["config"]["boost_mappings"]), 2)
        card = await self.click(self.actions(confirm)[1])
        self.assertTrue((await self.click(self.actions(confirm)[0])).show_alert)
        confirm = await self.click(self.actions(card)[1])
        self.assertTrue((await self.click(self.actions(confirm)[0], user=2)).show_alert)
        page = await self.click(self.actions(confirm)[0])
        self.assertIn("Привязка удалена", page.text)
        self.assertEqual([r["item_id"] for r in self.data["config"]["boost_mappings"]], ["id-2"])
        self.assertTrue((await self.click("holdboost:delete:2")).show_alert)
        self.assertEqual(len(self.data["config"]["boost_mappings"]), 1)
        messages = [m for m in self.session.calls if not isinstance(m, AnswerCallbackQuery)]
        self.assertTrue(all(isinstance(m, EditMessageText) and m.message_id == 100 for m in messages))

    async def test_edit_cannot_recreate_deleted_or_overwrite_concurrently_changed_binding(self):
        self.data["config"]["boost_mappings"] = [{"item_id": "id1", "amount": 1}]
        page = await self.click("holdboost:list")
        card = await self.click(self.actions(page)[0])
        await self.click(self.actions(card)[0])
        duration = await self.wizard_input("5")
        self.data["config"]["boost_mappings"] = []
        await self.click(self.actions(duration)[0])
        self.assertFalse(self.data["config"]["boost_mappings"])

    async def test_rebind_does_not_enable_disabled(self):
        config = self.data["config"]
        config["boost_mappings"] = [{"item_id": "id-1", "amount": 1, "enabled": False, "guard_bump": True}]
        state = self.dp.fsm.get_context(bot=self.bot, chat_id=1, user_id=1)
        await state.set_state(self.ui.HoldBoostSetup.duration)
        await state.set_data(dict(item_id="id-1", item_name="Rebound", item_url="url", amount=3, duration_token="test", wizard_chat=1, wizard_user=1, wizard_message=100))
        await self.click("holdboost:duration:test:3")
        row = self.data["config"]["boost_mappings"][0]
        self.assertEqual(row["amount"], 3)
        self.assertEqual(row["boost_months"], 3)
        self.assertIs(row["enabled"], False)
        self.assertIs(row["guard_bump"], True)

    async def wizard_input(self, text):
        message = Message(message_id=500, date=1, chat=Chat(id=1, type="private"),
                          from_user=User(id=1, first_name="Admin", is_bot=False), text=text)
        await self.dp.feed_update(self.bot, Update(update_id=2, message=message))
        return self.session.calls[-1]

    async def test_binding_wizard_edits_single_message_with_errors_and_completion(self):
        first = await self.click("holdboost:add")
        self.assertIsInstance(first, EditMessageText)
        self.assertEqual(first.message_id, 100)
        self.assertIn("Пришлите ссылку", first.text)
        with patch.object(self.ui, "_find_item", new=AsyncMock(side_effect=[None, SimpleNamespace(id="new", name="<New>")])):
            invalid = await self.wizard_input("invalid")
            self.assertIn("Не удалось", invalid.text)
            item = await self.wizard_input("https://playerok.com/item/new")
            self.assertIn("&lt;New&gt;", item.text)
        invalid_amount = await self.wizard_input("-1")
        self.assertIn("положительное", invalid_amount.text)
        duration = await self.wizard_input("7")
        action = self.actions(duration)[1]
        denied = await self.click(action, message_id=999)
        self.assertTrue(denied.show_alert)
        denied = await self.click(action, user=2)
        self.assertTrue(denied.show_alert)
        self.assertFalse(self.data["config"]["boost_mappings"])
        done = await self.click(action)
        self.assertIn("7 бустов на 3 мес.", done.text)
        self.assertEqual(done.message_id, 100)
        self.assertTrue(self.data["config"]["boost_mappings"][0]["enabled"])
        self.assertTrue((await self.click(action)).show_alert)
        messages = [method for method in self.session.calls if not isinstance(method, AnswerCallbackQuery)]
        self.assertTrue(all(isinstance(method, EditMessageText) and method.message_id == 100 for method in messages))

    async def test_wizard_fallback_tracks_one_new_bot_message_and_cancel(self):
        await self.click("holdboost:add")
        self.session.fail_edit = True
        with patch.object(self.ui, "_find_item", new=AsyncMock(return_value=SimpleNamespace(id="new", name="New"))):
            replacement = await self.wizard_input("valid")
        self.assertIsInstance(replacement, SendMessage)
        state = self.dp.fsm.get_context(bot=self.bot, chat_id=1, user_id=1)
        message_id = (await state.get_data())["wizard_message"]
        self.assertNotEqual(message_id, 100)
        self.assertTrue(any(isinstance(method, EditMessageReplyMarkup) for method in self.session.calls))
        duration = await self.wizard_input("7")
        self.assertEqual(duration.message_id, message_id)
        cancel = self.actions(duration)[-1]
        self.assertTrue((await self.click(cancel, message_id=100)).show_alert)
        cancelled = await self.click(cancel, message_id=message_id)
        self.assertEqual(cancelled.message_id, message_id)
        self.assertIn("отменена", cancelled.text)
        self.assertIsNone(await state.get_state())
        self.assertTrue((await self.click(self.actions(duration)[0], message_id=message_id)).show_alert)
        self.assertFalse(self.data["config"]["boost_mappings"])
        self.assertEqual(sum(isinstance(method, SendMessage) for method in self.session.calls), 1)

    async def test_export_and_import_keep_guard_boolean_but_import_never_enables_schedule(self):
        config = self.data["config"]
        config["boost_mappings"] = [{"item_id": "id-1", "amount": 1, "guard_bump": True, "enabled": False},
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
        self.assertEqual([lot["enabled"] for lot in self.data["config"]["boost_mappings"]], [False, True])
        snapshot = deepcopy(self.data["config"])
        payload["config"]["boost_mappings"][0]["enabled"] = "false"
        await submit(payload)
        self.assertEqual(self.data["config"], snapshot)
        self.assertIn("enabled", self.session.calls[-1].text)
        payload["config"]["boost_mappings"][0]["enabled"] = False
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
