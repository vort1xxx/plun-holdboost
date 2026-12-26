import asyncio
import json
import secrets
from hashlib import sha256
from html import escape
from io import BytesIO
from logging import getLogger
from urllib.parse import urlparse

from aiogram import F, Router, types
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup

from core.autobump_groups.logic import parse_period, parse_window, period_label
from settings import Settings as MainSettings
from tgbot import callback_datas as calls
from tgbot.helpful import do_auth
from plbot.playerokbot import get_playerok_bot

from ..meta import NAME
from ..module_logging import get_log_bytes
from ..settings import Settings, boost_months
from .states import HoldBoostSetup

router = Router()
logger = getLogger(NAME)


# Порядок и названия сообщений, доступных для правки через бота.
MESSAGE_KEYS = {
    "process": "Ссылка получена, начинаю выдачу",
    "ask_invite": "Запрос ссылки (запасной путь)",
    "bad_invite": "Не похоже на Discord-ссылку",
    "done": "Бусты выданы",
    "customer_refund_stock": "Покупателю про возврат при нехватке",
    "customer_error": "Покупателю про ошибку",
    "telegram_error": "Уведомление продавцу об ошибке",
}


def _config():
    return Settings.get("config")


def _save(config):
    Settings.set("config", config)
    logger.info(
        "Конфигурация HoldBoost сохранена: mappings=%s api_key_present=%s",
        len(config.get("boost_mappings", [])),
        bool(config.get("holdboost", {}).get("api_key")),
    )


def _authorized(user_id):
    users = MainSettings.get("config").get("telegram", {}).get("bot", {}).get("signed_users", [])
    return any(str(user_id) == str(value) for value in users)


def _keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Привязать товар", callback_data="holdboost:add")],
        [InlineKeyboardButton(text="📋 Мои привязки", callback_data="holdboost:list")],
        [InlineKeyboardButton(text="⚙️ Настройки", callback_data="holdboost:settings")],
        [InlineKeyboardButton(text="🏠 Главное меню", callback_data=calls.MenuNavigation(to="default").pack())],
    ])


def _settings_keyboard(config):
    auto_done = bool(config.get("playerok", {}).get("auto_complete_deal"))
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💬 Сообщения", callback_data="holdboost:msgs")],
        [InlineKeyboardButton(
            text=f"✅ Авто-выполнение сделки: {'вкл' if auto_done else 'выкл'}",
            callback_data="holdboost:autodone",
        )],
        [InlineKeyboardButton(
            text=f"↩️ Автовозврат при нехватке: {'вкл' if config.get('playerok', {}).get('auto_refund_low_stock') is True else 'выкл'}",
            callback_data="holdboost:autorefund",
        )],
        [InlineKeyboardButton(text="🔑 API-ключ", callback_data="holdboost:api_key")],
        [InlineKeyboardButton(text="⬆️ Лоты для автоподнятия", callback_data="holdboost:guardpage:0")],
        [InlineKeyboardButton(text="🗄 Архив", callback_data="holdboost:service")],
        [InlineKeyboardButton(text="⬅️ В HoldBoost", callback_data="holdboost:menu")],
    ])


def _service_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💾 Сохранить конфиг", callback_data="holdboost:save")],
        [InlineKeyboardButton(text="📤 Выгрузить конфиг", callback_data="holdboost:export")],
        [InlineKeyboardButton(text="📥 Загрузить конфиг", callback_data="holdboost:import")],
        [InlineKeyboardButton(text="🧾 Скачать журнал", callback_data="holdboost:logs")],
        [InlineKeyboardButton(text="⬅️ В настройки", callback_data="holdboost:settings")],
    ])


def _back_keyboard(text="⬅️ В настройки", action="settings"):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=text, callback_data=f"holdboost:{action}")],
    ])


def _ensure_numbers(mappings):
    """Присваивает каждому товару постоянный номер один раз; при удалении номера остальных не сдвигаются."""
    next_num = max((int(row.get("num", 0) or 0) for row in mappings), default=0)
    changed = False
    for row in mappings:
        try:
            current = int(row.get("num", 0) or 0)
        except (TypeError, ValueError):
            current = 0
        if current < 1:
            next_num += 1
            row["num"] = next_num
            changed = True
    return changed


def _menu_text(note=""):
    text = "🚀 <b>HoldBoost</b>"
    if note:
        text += "\n\n" + escape(note)
    return text


async def _show(message, note=""):
    await message.answer(_menu_text(note), reply_markup=_keyboard(), parse_mode="HTML")


async def _show_settings(message, note=""):
    config = _config()
    key_is_set = bool(config.get("holdboost", {}).get("api_key"))
    text = ("⚙️ <b>Настройки HoldBoost</b>\n\n"
            f"API-ключ: <b>{'задан' if key_is_set else 'не задан'}</b>.")
    if note:
        text += "\n\n" + escape(note)
    await message.answer(text, reply_markup=_settings_keyboard(config), parse_mode="HTML")


async def _find_item(value: str):
    raw = value.strip()
    slug = urlparse(raw).path.rstrip("/").split("/")[-1] if "://" in raw else ""
    account = get_playerok_bot().account
    try:
        item = await asyncio.to_thread(account.get_item, id=raw)
    except Exception:
        item = None
    if item is None and slug:
        try:
            item = await asyncio.to_thread(account.get_item, slug=slug)
        except Exception:
            item = None
    logger.info("Поиск товара Playerok для привязки: found=%s", bool(item))
    return item


@router.message(Command(NAME))
async def menu(message: types.Message, state: FSMContext):
    await state.clear()
    if not _authorized(message.from_user.id):
        return await do_auth(message, state)
    await _show(message)


@router.callback_query(F.data == "holdboost:menu")
async def menu_back(callback: types.CallbackQuery, state: FSMContext):
    if not _authorized(callback.from_user.id):
        return await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    await callback.answer()
    await state.clear()
    await _show(callback.message)


@router.callback_query(F.data == "holdboost:settings")
async def settings_menu(callback: types.CallbackQuery, state: FSMContext):
    if not _authorized(callback.from_user.id):
        return await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    await callback.answer()
    await state.clear()
    await _show_settings(callback.message)


GUARD_PAGE_SIZE = 8
BUMP_DEFAULTS = dict(enabled=False, window_start="19:00", window_end="22:00", check_interval_seconds=600, position=20)


def _bump_schedule(config):
    raw = config.get("bump_schedule", {})
    if not isinstance(raw, dict):
        raise ValueError("Расписание HoldBoost должно быть объектом.")
    schedule = {key: raw.get(key, value) for key, value in BUMP_DEFAULTS.items()}
    enabled, interval, position = (schedule[key] for key in ("enabled", "check_interval_seconds", "position"))
    if type(enabled) is not bool:
        raise ValueError("Состояние расписания должно быть true или false.")
    if type(interval) is not int or not 1 <= interval <= 2592000:
        raise ValueError("Период проверки должен быть от 1 секунды до 30 дней.")
    if type(position) is not int or not 1 <= position <= 100000:
        raise ValueError("Порог позиции должен быть целым числом от 1 до 100000.")
    parse_window(f"{schedule['window_start']} - {schedule['window_end']}")
    return schedule


def _bump_plan(config):
    schedule = _bump_schedule(config)
    selected = sorted(str(row["item_id"]) for row in config.get("boost_mappings", [])
                      if row.get("item_id") and _mapping_enabled(row) and _guard_status(row))
    token = sha256(json.dumps([schedule, selected], sort_keys=True).encode()).hexdigest()[:20]
    return schedule, selected, token


def _bump_plan_text(schedule, selected):
    return (
        f"{'✅ Включено' if schedule['enabled'] else '⏸ Выключено'} · выбрано лотов: {len(selected)}\n"
        f"Окно: <b>{schedule['window_start']}–{schedule['window_end']}</b> (UTC+2)\n"
        f"Проверка: каждые {period_label(schedule['check_interval_seconds'])}\n"
        f"Поднимать, когда позиция хуже <b>{schedule['position']}</b>."
    )


async def _show_bump_schedule(message):
    schedule, selected, _ = _bump_plan(_config())
    state_button = (("⏸ Выключить расписание", "holdboost:bumpoff") if schedule["enabled"] else
                    ("▶️ Проверить и включить", "holdboost:bumpconfirm"))
    rows = [
        [InlineKeyboardButton(text="🕒 Окно", callback_data="holdboost:bumpedit:window"),
         InlineKeyboardButton(text="⏱ Период", callback_data="holdboost:bumpedit:period")],
        [InlineKeyboardButton(text="📍 Порог позиции", callback_data="holdboost:bumpedit:position")],
        [InlineKeyboardButton(text=state_button[0], callback_data=state_button[1])],
        [InlineKeyboardButton(text="⬅️ К лотам", callback_data="holdboost:guardpage:0")],
    ]
    await message.answer(
        "🗓 <b>Расписание HoldBoost</b>\n\n" + _bump_plan_text(schedule, selected)
        + ("\nПри выключении возобновляются правила других групп." if schedule["enabled"] else "")
        + "\nАвтоподнятие может выполняться платно.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML",
    )


@router.callback_query(F.data == "holdboost:bumpschedule")
async def bump_schedule_menu(callback: types.CallbackQuery, state: FSMContext):
    if not _authorized(callback.from_user.id):
        return await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    await state.clear()
    await callback.answer()
    await _show_bump_schedule(callback.message)


@router.callback_query(F.data == "holdboost:bumpconfirm")
async def bump_schedule_confirm(callback: types.CallbackQuery, state: FSMContext):
    if not _authorized(callback.from_user.id):
        return await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    schedule, selected, token = _bump_plan(_config())
    if not selected or schedule["enabled"]:
        return await callback.answer("Сначала выберите лоты; расписание должно быть выключено.", show_alert=True)
    await state.clear()
    nonce = secrets.token_hex(8)
    await state.update_data(holdboost_enable=(token, nonce))
    await callback.answer()
    await callback.message.answer(
        "Включить платное автоподнятие?\n\n" + _bump_plan_text(schedule, selected),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ Включить расписание", callback_data=f"holdboost:bumpon:{nonce}")],
            [InlineKeyboardButton(text="⬅️ Отмена", callback_data="holdboost:bumpschedule")],
        ]), parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("holdboost:bumpon:"))
async def bump_schedule_on(callback: types.CallbackQuery, state: FSMContext):
    if not _authorized(callback.from_user.id):
        return await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    confirmation = (await state.get_data()).get("holdboost_enable")
    config = _config()
    schedule, selected, token = _bump_plan(config)
    nonce = callback.data.rsplit(":", 1)[-1]
    if not selected or schedule["enabled"] or confirmation != (token, nonce):
        return await callback.answer("Расписание изменилось. Откройте подтверждение заново.", show_alert=True)
    config["bump_schedule"] = dict(schedule, enabled=True)
    _save(config)
    await state.clear()
    await callback.answer("Расписание включено.")
    await _show_bump_schedule(callback.message)


@router.callback_query(F.data == "holdboost:bumpoff")
async def bump_schedule_off(callback: types.CallbackQuery, state: FSMContext):
    if not _authorized(callback.from_user.id):
        return await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    config = _config()
    config["bump_schedule"] = dict(_bump_schedule(config), enabled=False)
    _save(config)
    await state.clear()
    await callback.answer("Расписание выключено.")
    await _show_bump_schedule(callback.message)


BUMP_FIELDS = {
    "window": "Введите окно в часовом поясе UTC+2, например 19:00–22:00.",
    "period": "Введите период проверки, например 10 мин.",
    "position": "Введите порог позиции, например 20.",
}


@router.callback_query(F.data.startswith("holdboost:bumpedit:"))
async def bump_schedule_prompt(callback: types.CallbackQuery, state: FSMContext):
    if not _authorized(callback.from_user.id):
        return await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    field = callback.data.rsplit(":", 1)[-1]
    if field not in BUMP_FIELDS or _bump_schedule(_config())["enabled"]:
        return await callback.answer("Для редактирования сначала выключите расписание.", show_alert=True)
    await state.clear()
    await state.set_state(HoldBoostSetup.bump_schedule)
    await state.update_data(holdboost_schedule_field=field)
    await callback.answer()
    await callback.message.answer(BUMP_FIELDS[field], reply_markup=_back_keyboard("⬅️ Отмена", "bumpschedule"))


@router.message(HoldBoostSetup.bump_schedule, F.text)
async def bump_schedule_input(message: types.Message, state: FSMContext):
    if not _authorized(message.from_user.id):
        await state.clear()
        return await message.answer("Сначала авторизуйтесь в боте.")
    field = (await state.get_data()).get("holdboost_schedule_field")
    config = _config()
    schedule = _bump_schedule(config)
    if schedule["enabled"] or field not in BUMP_FIELDS:
        await state.clear()
        return await _show_bump_schedule(message)
    try:
        if field == "window":
            schedule["window_start"], schedule["window_end"] = parse_window(message.text)
        elif field == "period":
            schedule["check_interval_seconds"] = parse_period(message.text)
        else:
            schedule["position"] = int(message.text)
        config["bump_schedule"] = schedule
        _bump_schedule(config)
    except ValueError as exc:
        return await message.answer(str(exc), reply_markup=_back_keyboard("⬅️ Отмена", "bumpschedule"))
    _save(config)
    await state.clear()
    await _show_bump_schedule(message)



def _guard_token(row):
    # Stable across reordering and edits; never use a row or display index to select a listing.
    return sha256(str(row["item_id"]).encode()).hexdigest()[:32]


def _mapping_enabled(row):
    return row.get("enabled", True) is True


def _guard_status(row):
    return row.get("guard_bump") is True


def _guard_lot_note(item_id):
    from core.autobump_groups.worker import holdboost_bump_status

    status = holdboost_bump_status(item_id)
    return escape(" ".join(status.split())[:180]) if isinstance(status, str) else ""


async def _show_guard_lots(message, state, page=0):
    config = _config()
    mappings = config.get("boost_mappings", [])
    if _ensure_numbers(mappings):
        _save(config)
    lots = [row for row in mappings if row.get("item_id") and _mapping_enabled(row)]
    pages = max(1, (len(lots) + GUARD_PAGE_SIZE - 1) // GUARD_PAGE_SIZE)
    page = min(max(page, 0), pages - 1)
    start = page * GUARD_PAGE_SIZE
    nonce = secrets.token_hex(4)
    await state.update_data(view_nonce=nonce, guard_page=page, item_id=None, card_revision=None)
    await state.set_state(HoldBoostSetup.guard_list)
    text = "⬆️ <b>Лоты для автоподнятия</b>"
    buttons = []
    for row in lots[start:start + GUARD_PAGE_SIZE]:
        checked = _guard_status(row)
        name = _binding_name(row)[:10]
        buttons.append([InlineKeyboardButton(
            text=f"{'✅' if checked else '▫️'} {row['num']}. {name}",
            callback_data=f"holdboost:guardopen:{_guard_token(row)}:{nonce}",
        )])
    if not lots:
        text += "\nНет активных привязок."
    pagination = []
    if page > 0:
        pagination.append(InlineKeyboardButton(text=f"⬅️ {page}/{pages}", callback_data=f"holdboost:guardnav:{nonce}:{page - 1}"))
    if page + 1 < pages:
        pagination.append(InlineKeyboardButton(text=f"{page + 2}/{pages} ➡️", callback_data=f"holdboost:guardnav:{nonce}:{page + 1}"))
    if pagination:
        buttons.append(pagination)
    buttons.extend([
        [InlineKeyboardButton(text="🗓 Расписание HoldBoost", callback_data="holdboost:bumpschedule")],
        [InlineKeyboardButton(text="➕ Привязать товар для автовыдачи", callback_data="holdboost:add")],
        [InlineKeyboardButton(text="⬅️ В настройки", callback_data="holdboost:settings")],
    ])
    await _wizard_render(message, state, text, InlineKeyboardMarkup(inline_keyboard=buttons))


async def _show_guard_card(message, state, row, page):
    nonce = secrets.token_hex(4)
    await state.update_data(view_nonce=nonce, item_id=str(row["item_id"]), card_revision=_binding_revision(row),
                            guard_page=page)
    await state.set_state(HoldBoostSetup.guard_detail)
    checked = _guard_status(row)
    text = (f"<b>{escape(_binding_name(row))}</b>\n"
            f"Бустов: {int(row.get('amount', 0))}\n"
            f"Срок: {boost_months(row)} мес.\n"
            f"Проверка HoldBoost: {'✅ Включена' if checked else '▫️ Выключена'}")
    if checked and (note := _guard_lot_note(row["item_id"])):
        text += "\nПоследняя проверка: " + note
    await _wizard_render(message, state, text, InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Снять проверку" if checked else "Включить проверку",
                              callback_data=f"holdboost:guardact:{nonce}:{'off' if checked else 'on'}")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data=f"holdboost:guardact:{nonce}:back")],
    ]))


@router.callback_query(F.data.startswith("holdboost:guardpage:"))
async def guard_lots_page(callback: types.CallbackQuery, state: FSMContext):
    if not _authorized(callback.from_user.id):
        return await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    raw_page = callback.data.rsplit(":", 1)[-1]
    message = callback.message
    if (not raw_page.isascii() or not raw_page.isdecimal() or len(raw_page) > 6
            or not isinstance(message, types.Message) or not message.from_user or message.from_user.id != callback.bot.id):
        return await callback.answer("Эта страница недоступна.", show_alert=True)
    await state.clear()
    await state.set_data(dict(wizard_chat=message.chat.id, wizard_message=message.message_id,
                              wizard_user=callback.from_user.id, wizard_token=secrets.token_hex(8)))
    await callback.answer()
    await _show_guard_lots(message, state, int(raw_page))


@router.callback_query(F.data.startswith("holdboost:guardnav:"))
async def guard_lots_navigate(callback: types.CallbackQuery, state: FSMContext):
    if not _authorized(callback.from_user.id):
        return await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    nonce, _, page = callback.data.removeprefix("holdboost:guardnav:").partition(":")
    data = await state.get_data()
    if (await state.get_state() != HoldBoostSetup.guard_list.state or nonce != data.get("view_nonce")
            or not page.isascii() or not page.isdecimal() or len(page) > 6
            or not _wizard_belongs(data, callback.message, callback.from_user.id, callback=True)):
        return await callback.answer("Эта страница устарела. Откройте настройки заново.", show_alert=True)
    await callback.answer()
    await _show_guard_lots(callback.message, state, int(page))


@router.callback_query(F.data.startswith("holdboost:guardopen:"))
async def guard_lot_open(callback: types.CallbackQuery, state: FSMContext):
    if not _authorized(callback.from_user.id):
        return await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    token, _, nonce = callback.data.removeprefix("holdboost:guardopen:").partition(":")
    data = await state.get_data()
    if (await state.get_state() != HoldBoostSetup.guard_list.state or nonce != data.get("view_nonce")
            or not _wizard_belongs(data, callback.message, callback.from_user.id, callback=True)):
        return await callback.answer("Этот выбор устарел. Откройте настройки заново.", show_alert=True)
    matches = [row for row in _config().get("boost_mappings", [])
               if row.get("item_id") and _mapping_enabled(row) and _guard_token(row) == token]
    if len(matches) != 1:
        return await callback.answer("Привязка больше недоступна.", show_alert=True)
    await callback.answer()
    await _show_guard_card(callback.message, state, matches[0], data["guard_page"])


@router.callback_query(F.data.startswith("holdboost:guardact:"))
async def guard_lot_action(callback: types.CallbackQuery, state: FSMContext):
    if not _authorized(callback.from_user.id):
        return await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    nonce, _, action = callback.data.removeprefix("holdboost:guardact:").partition(":")
    data = await state.get_data()
    if (await state.get_state() != HoldBoostSetup.guard_detail.state or nonce != data.get("view_nonce")
            or action not in {"on", "off", "back"}
            or not _wizard_belongs(data, callback.message, callback.from_user.id, callback=True)):
        return await callback.answer("Этот выбор устарел. Откройте настройки заново.", show_alert=True)
    if action == "back":
        await callback.answer()
        return await _show_guard_lots(callback.message, state, data["guard_page"])
    config = _config()
    row = _binding_row(config, data.get("item_id"))
    if row is None or not _mapping_enabled(row) or _binding_revision(row) != data.get("card_revision"):
        await callback.answer("Привязка изменилась. Откройте её заново.", show_alert=True)
        return await _show_guard_lots(callback.message, state, data["guard_page"])
    enabled = action == "on"
    if _guard_status(row) != enabled:
        if enabled and _bump_schedule(config)["enabled"]:
            return await callback.answer("Чтобы добавить лот в расписание, сначала выключите его.", show_alert=True)
        row["guard_bump"] = enabled
        _save(config)
        persisted = _binding_row(_config(), row["item_id"])
        if persisted is None or persisted.get("guard_bump") is not enabled:
            return await callback.answer("Не удалось сохранить состояние проверки.", show_alert=True)
    await callback.answer("Проверка включена" if enabled else "Явная проверка снята")
    await _show_guard_card(callback.message, state, row, data["guard_page"])


@router.callback_query(F.data.startswith("holdboost:guardset:"))
async def old_guard_lot_set(callback: types.CallbackQuery):
    await callback.answer("Откройте настройки автоподнятия заново.", show_alert=True)


async def _show_service(message, note=""):
    text = "🗄 <b>Архив</b>"
    if note:
        text += "\n\n" + escape(note)
    await message.answer(text, reply_markup=_service_keyboard(), parse_mode="HTML")


@router.callback_query(F.data == "holdboost:service")
async def service_tab(callback: types.CallbackQuery, state: FSMContext):
    if not _authorized(callback.from_user.id):
        return await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    await callback.answer()
    await state.clear()
    await _show_service(callback.message)


@router.callback_query(F.data == "holdboost:save")
async def save_config(callback: types.CallbackQuery):
    if not _authorized(callback.from_user.id):
        return await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    _save(_config())
    await callback.answer("Конфигурация сохранена")
    await _show_service(callback.message, "✅ Конфигурация сохранена.")


@router.callback_query(F.data == "holdboost:autodone")
async def toggle_autodone(callback: types.CallbackQuery):
    if not _authorized(callback.from_user.id):
        return await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    config = _config()
    playerok = config.setdefault("playerok", {})
    playerok["auto_complete_deal"] = not bool(playerok.get("auto_complete_deal"))
    _save(config)
    new_value = playerok["auto_complete_deal"]
    logger.info("Авто-выполнение сделки HoldBoost переключено: %s", new_value)
    await callback.answer(f"Авто-выполнение сделки: {'вкл' if new_value else 'выкл'}", show_alert=True)
    await _show_settings(callback.message)


@router.callback_query(F.data == "holdboost:autorefund")
async def toggle_autorefund(callback: types.CallbackQuery):
    if not _authorized(callback.from_user.id):
        return await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    config = _config()
    playerok = config.setdefault("playerok", {})
    playerok["auto_refund_low_stock"] = playerok.get("auto_refund_low_stock") is not True
    _save(config)
    await callback.answer("Автовозврат при нехватке: " + ("вкл" if playerok["auto_refund_low_stock"] else "выкл"), show_alert=True)
    await _show_settings(callback.message)


@router.callback_query(F.data == "holdboost:msgs")
async def messages_editor(callback: types.CallbackQuery, state: FSMContext):
    if not _authorized(callback.from_user.id):
        return await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    await callback.answer()
    await state.clear()
    await _show_messages(callback.message)


async def _show_messages(message, note=""):
    messages = Settings.get("messages")
    text = ["💬 <b>Сообщения бота</b>"]
    buttons = []
    for key, title in MESSAGE_KEYS.items():
        entry = messages.get(key, {}) if isinstance(messages, dict) else {}
        state = "вкл" if entry.get("enabled") else "выкл"
        buttons.append([InlineKeyboardButton(
            text=f"✉️ {title} ({state})",
            callback_data=f"holdboost:msg:{key}",
        )])
    buttons.append([InlineKeyboardButton(text="⬅️ В настройки", callback_data="holdboost:settings")])
    if note:
        text.append(escape(note))
    await message.answer("\n".join(text), parse_mode="HTML",
                         reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@router.callback_query(F.data.startswith("holdboost:msg:"))
async def view_message(callback: types.CallbackQuery):
    if not _authorized(callback.from_user.id):
        return await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    key = callback.data.split(":", 2)[-1]
    if key not in MESSAGE_KEYS:
        return await callback.answer("Неизвестное сообщение.", show_alert=True)
    await callback.answer()
    entry = Settings.get("messages").get(key, {})
    enabled = bool(entry.get("enabled"))
    body = "\n".join(str(line) for line in (entry.get("text") or []))
    text = (
        f"✉️ <b>{MESSAGE_KEYS[key]}</b>\n"
        f"Статус: <b>{'вкл' if enabled else 'выкл'}</b>\n\n"
        f"<pre>{escape(body) or '(пусто)'}</pre>"
    )
    await callback.message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=f"{'🔇 Выключить' if enabled else '🔊 Включить'}",
            callback_data=f"holdboost:msgtoggle:{key}",
        )],
        [InlineKeyboardButton(text="✏️ Изменить текст", callback_data=f"holdboost:msgt:{key}")],
        [InlineKeyboardButton(text="⬅️ К списку сообщений", callback_data="holdboost:msgs")],
    ]), parse_mode="HTML")


@router.callback_query(F.data.startswith("holdboost:msgtoggle:"))
async def toggle_message(callback: types.CallbackQuery):
    if not _authorized(callback.from_user.id):
        return await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    key = callback.data.split(":", 2)[-1]
    if key not in MESSAGE_KEYS:
        return await callback.answer("Неизвестное сообщение.", show_alert=True)
    messages = Settings.get("messages")
    entry = messages.setdefault(key, {})
    entry["enabled"] = not bool(entry.get("enabled"))
    Settings.set("messages", messages)
    logger.info("Сообщение HoldBoost %s переключено: %s", key, entry["enabled"])
    await callback.answer(f"Сообщение {'включено' if entry['enabled'] else 'выключено'}")
    await view_message(callback)


@router.callback_query(F.data.startswith("holdboost:msgt:"))
async def edit_message_prompt(callback: types.CallbackQuery, state: FSMContext):
    if not _authorized(callback.from_user.id):
        return await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    key = callback.data.split(":", 2)[-1]
    if key not in MESSAGE_KEYS:
        return await callback.answer("Неизвестное сообщение.", show_alert=True)
    await callback.answer()
    await state.set_state(HoldBoostSetup.msg_text)
    await state.update_data(msg_key=key)
    await callback.message.answer(
        f"✏️ Пришлите новый текст: <b>{MESSAGE_KEYS[key]}</b>.\n"
        "Переменные: <code>{done}</code>, <code>{amount}</code>, <code>{months}</code>, "
        "<code>{server}</code>, <code>{deal_id}</code>, <code>{item_name}</code>, <code>{error}</code>.",
        parse_mode="HTML",
        reply_markup=_back_keyboard("⬅️ К списку сообщений", "msgs"),
    )


@router.message(HoldBoostSetup.msg_text, F.text)
async def edit_message_entered(message: types.Message, state: FSMContext):
    if not _authorized(message.from_user.id):
        await state.clear()
        return await message.answer("Сначала авторизуйтесь в боте.")
    data = await state.get_data()
    key = data.get("msg_key")
    if key not in MESSAGE_KEYS:
        await state.clear()
        return await message.answer("Неизвестное сообщение. Начните заново через /holdboost → Настройки → Сообщения.")
    text = message.text.strip()
    if not text:
        return await message.answer("Текст пустой. Пришлите текст ещё раз или /holdboost для выхода.")
    messages = Settings.get("messages")
    entry = messages.setdefault(key, {})
    entry["enabled"] = bool(entry.get("enabled", True))
    entry["text"] = text.splitlines()
    Settings.set("messages", messages)
    await state.clear()
    logger.info("Сообщение HoldBoost %s обновлено через Telegram", key)
    await _show_messages(message, f"✅ Текст сообщения «{MESSAGE_KEYS[key]}» сохранён.")


@router.callback_query(F.data == "holdboost:api_key")
async def api_key_prompt(callback: types.CallbackQuery, state: FSMContext):
    if not _authorized(callback.from_user.id):
        return await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    await callback.answer()
    await state.set_state(HoldBoostSetup.api_key)
    await callback.message.answer(
        "Отправьте API-ключ HoldBoost. Значение скрыто.",
        reply_markup=_back_keyboard(),
    )


@router.message(HoldBoostSetup.api_key, F.text)
async def api_key_entered(message: types.Message, state: FSMContext):
    if not _authorized(message.from_user.id):
        await state.clear()
        return await message.answer("Сначала авторизуйтесь в боте.")
    api_key = message.text.strip()
    if not api_key:
        return await message.answer("API-ключ пустой. Отправьте ключ ещё раз.")
    config = _config()
    config.setdefault("holdboost", {})["api_key"] = api_key
    _save(config)
    logger.info("API-ключ HoldBoost обновлён через Telegram")
    await state.clear()
    try:
        await message.delete()
    except Exception:
        pass
    await _show_settings(message, "✅ API-ключ обновлён. Значение скрыто.")


@router.callback_query(F.data == "holdboost:export")
async def export_config(callback: types.CallbackQuery):
    if not _authorized(callback.from_user.id):
        return await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    await callback.answer()
    payload = {
        "format": "holdboost-playerok-config",
        "version": 1,
        "config": _config(),
    }
    file = BufferedInputFile(
        json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"),
        filename="holdboost_config.json",
    )
    await callback.message.answer_document(
        file,
        caption="Конфигурация HoldBoost. Внутри содержится API-ключ — не пересылайте файл посторонним.",
    )
    logger.info("Конфигурация HoldBoost выгружена через Telegram")


@router.callback_query(F.data == "holdboost:logs")
async def download_logs(callback: types.CallbackQuery):
    if not _authorized(callback.from_user.id):
        return await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    await callback.answer("Готовлю журнал")
    log_bytes = get_log_bytes()
    if not log_bytes:
        return await callback.message.answer("Журнал пока пуст или недоступен. Перезапустите модуль и попробуйте ещё раз.")
    logger.info("Пользователь Telegram %s скачал журнал HoldBoost", callback.from_user.id)
    await callback.message.answer_document(
        BufferedInputFile(log_bytes, filename="holdboost.log"),
        caption="Журнал HoldBoost. API-ключи, пароли и Steam Guard коды скрыты.",
    )


@router.callback_query(F.data == "holdboost:import")
async def import_config_prompt(callback: types.CallbackQuery, state: FSMContext):
    if not _authorized(callback.from_user.id):
        return await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    await callback.answer()
    await state.set_state(HoldBoostSetup.import_config)
    await callback.message.answer(
        "Отправьте JSON-конфиг HoldBoost. Настройки будут заменены.",
        reply_markup=_back_keyboard("⬅️ В архив", "service"),
    )


@router.message(HoldBoostSetup.import_config, F.document)
async def import_config_file(message: types.Message, state: FSMContext):
    if not _authorized(message.from_user.id):
        await state.clear()
        return await message.answer("Сначала авторизуйтесь в боте.")
    document = message.document
    if document.file_size and document.file_size > 1_000_000:
        return await message.answer("Файл слишком большой, максимум 1 МБ.")
    try:
        telegram_file = await message.bot.get_file(document.file_id)
        buffer = BytesIO()
        await message.bot.download_file(telegram_file.file_path, destination=buffer)
        payload = json.loads(buffer.getvalue().decode("utf-8-sig"))
        if not isinstance(payload, dict):
            raise ValueError("Корень JSON должен быть объектом")
        if payload.get("format") not in (None, "holdboost-playerok-config"):
            raise ValueError("Это конфиг другого формата")
        imported = payload.get("config", payload)
        if not isinstance(imported, dict):
            raise ValueError("В конфиге нет объекта config")

        holdboost = imported.get("holdboost")
        playerok = imported.get("playerok")
        mappings_raw = imported.get("boost_mappings", [])
        if not isinstance(holdboost, dict) or not isinstance(playerok, dict):
            raise ValueError("В конфиге должны быть разделы holdboost и playerok")
        if not isinstance(mappings_raw, list):
            raise ValueError("boost_mappings должен быть списком")

        mappings = []
        seen = set()
        for entry in mappings_raw:
            if not isinstance(entry, dict):
                raise ValueError("Каждая привязка должна быть объектом")
            item_id = str(entry.get("item_id", "")).strip()
            amount = int(entry.get("amount", 0))
            if not item_id or amount < 1:
                raise ValueError("Для каждой привязки нужны item_id и положительное количество бустов")
            if item_id in seen:
                raise ValueError("В конфиге повторяется товар")
            seen.add(item_id)
            if "guard_bump" in entry and type(entry["guard_bump"]) is not bool:
                raise ValueError("guard_bump должен быть true или false")
            if "enabled" in entry and type(entry["enabled"]) is not bool:
                raise ValueError("enabled должен быть true или false")
            mappings.append({
                "item_id": item_id,
                "item_name": str(entry.get("item_name", item_id)),
                "item_url": str(entry.get("item_url", "")),
                "amount": amount,
                "boost_months": boost_months(entry),
                "enabled": entry.get("enabled", True),
                **({"guard_bump": entry["guard_bump"]} if "guard_bump" in entry else {}),
            })

        current = _config()
        merged = dict(current)
        merged["holdboost"] = {**current.get("holdboost", {}), **holdboost}
        merged["playerok"] = {**current.get("playerok", {}), **playerok}
        merged["playerok"]["auto_refund_low_stock"] = current.get("playerok", {}).get("auto_refund_low_stock") is True
        merged["boost_mappings"] = mappings
        imported_schedule = _bump_schedule(imported)
        merged["bump_schedule"] = dict(imported_schedule, enabled=False)
        merged["holdboost"]["api_key"] = str(merged["holdboost"].get("api_key", "")).strip()
        merged["holdboost"]["base_url"] = str(merged["holdboost"].get("base_url", "https://api.holdboost.store")).strip()
        if not merged["holdboost"]["base_url"].startswith(("https://", "http://")):
            raise ValueError("Некорректный holdboost.base_url")
        merged["holdboost"]["preset_id"] = str(merged["holdboost"].get("preset_id", "") or "").strip()
        _ensure_numbers(mappings)
        _save(merged)
        logger.info("Конфигурация HoldBoost импортирована: mappings=%s", len(mappings))
        await state.clear()
        return await _show_service(message, f"✅ Конфиг загружен. Расписание выключено. Привязок товаров: {len(mappings)}. API-ключ {'задан' if merged['holdboost']['api_key'] else 'не задан'}.")
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
        return await message.answer(f"Не удалось загрузить конфиг: {escape(str(exc)[:300])}")


def _wizard_belongs(data, message, user_id, *, callback=False):
    return (
        isinstance(message, types.Message)
        and data.get("wizard_chat") == message.chat.id
        and data.get("wizard_user") == user_id
        and type(data.get("wizard_message")) is int
        and data["wizard_message"] > 0
        and (not callback or data["wizard_message"] == message.message_id)
    )


def _wizard_keyboard(data, rows=()):
    return InlineKeyboardMarkup(inline_keyboard=[
        *rows,
        [InlineKeyboardButton(text="Отмена", callback_data=f"holdboost:cancelbind:{data['wizard_token']}")],
    ])


async def _wizard_render(message, state, text, markup):
    data = await state.get_data()
    chat_id, message_id = data["wizard_chat"], data["wizard_message"]
    try:
        # Намеренно меняем только сообщение бота из текущей FSM, а не ввод пользователя.
        await message.bot.edit_message_text(
            text=text, chat_id=chat_id, message_id=message_id,
            reply_markup=markup, parse_mode="HTML",
        )
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc).casefold():
            return
        if not any(reason in str(exc).casefold() for reason in (
            "message to edit not found", "message can't be edited", "message cannot be edited",
            "message_id_invalid",
        )):
            raise
        # Старые кнопки, если сообщение ещё существует, больше не должны работать.
        try:
            await message.bot.edit_message_reply_markup(chat_id=chat_id, message_id=message_id, reply_markup=None)
        except TelegramBadRequest:
            pass
        current = await state.get_data()
        if (current.get("wizard_token"), current.get("wizard_message")) != (data.get("wizard_token"), message_id):
            return
        replacement = await message.bot.send_message(chat_id, text, reply_markup=markup, parse_mode="HTML")
        if (await state.get_data()).get("wizard_token") == data.get("wizard_token"):
            await state.update_data(wizard_message=replacement.message_id)


@router.callback_query(F.data == "holdboost:add")
async def add_prompt(callback: types.CallbackQuery, state: FSMContext):
    if not _authorized(callback.from_user.id):
        return await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    message = callback.message
    if not isinstance(message, types.Message) or not message.from_user or message.from_user.id != callback.bot.id:
        return await callback.answer("Откройте /holdboost заново.", show_alert=True)
    await callback.answer()
    await state.clear()
    await state.set_data(dict(wizard_chat=message.chat.id, wizard_message=message.message_id,
                              wizard_user=callback.from_user.id, wizard_token=secrets.token_hex(8)))
    await state.set_state(HoldBoostSetup.item_url)
    await _wizard_render(message, state, "Пришлите ссылку на товар Playerok.",
                         _wizard_keyboard(await state.get_data()))


@router.callback_query(F.data.startswith("holdboost:cancelbind:"))
async def cancel_binding(callback: types.CallbackQuery, state: FSMContext):
    if not _authorized(callback.from_user.id):
        return await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    data = await state.get_data()
    token = callback.data.rsplit(":", 1)[-1]
    if (await state.get_state() not in {HoldBoostSetup.item_url.state, HoldBoostSetup.boost_amount.state,
                                       HoldBoostSetup.duration.state}
            or token != data.get("wizard_token")
            or not _wizard_belongs(data, callback.message, callback.from_user.id, callback=True)):
        return await callback.answer("Этот выбор устарел. Откройте /holdboost.", show_alert=True)
    if data.get("editing"):
        await callback.answer("Изменения отменены")
        return await _show_binding_card(callback.message, state, data["item_id"], note="Изменения отменены.")
    await state.set_state(None)
    await callback.answer("Привязка отменена")
    try:
        await _wizard_render(callback.message, state, _menu_text("Привязка отменена."), _keyboard())
    finally:
        if (await state.get_data()).get("wizard_token") == data["wizard_token"]:
            await state.clear()


@router.message(HoldBoostSetup.item_url, F.text)
async def item_url_entered(message: types.Message, state: FSMContext):
    if not _authorized(message.from_user.id):
        await state.clear()
        return await message.answer("Сначала авторизуйтесь в боте.")
    data = await state.get_data()
    if not _wizard_belongs(data, message, message.from_user.id):
        await state.clear()
        return await message.answer("Откройте /holdboost заново.")
    item = await _find_item(message.text)
    current = await state.get_data()
    if (await state.get_state() != HoldBoostSetup.item_url.state
            or current.get("wizard_token") != data["wizard_token"]):
        return  # пользователь уже отменил или начал новую привязку
    if item is None:
        return await _wizard_render(message, state,
            "Не удалось найти товар. Пришлите ссылку на опубликованный товар.",
            _wizard_keyboard(current))
    await state.update_data(item_id=str(item.id), item_name=str(getattr(item, "name", None) or item.id), item_url=message.text.strip())
    await state.set_state(HoldBoostSetup.boost_amount)
    await _wizard_render(message, state,
        f"Товар найден: <b>{escape(str(getattr(item, 'name', None) or item.id))}</b>\n"
        "Введите количество бустов.",
        _wizard_keyboard(current))


@router.message(HoldBoostSetup.boost_amount, F.text)
async def boost_amount_entered(message: types.Message, state: FSMContext):
    if not _authorized(message.from_user.id):
        await state.clear()
        return await message.answer("Сначала авторизуйтесь в боте.")
    data = await state.get_data()
    if not _wizard_belongs(data, message, message.from_user.id):
        await state.clear()
        return await message.answer("Откройте /holdboost заново.")
    try:
        amount = int(message.text.strip())
        if amount < 1:
            raise ValueError
    except ValueError:
        return await _wizard_render(message, state, "Введите положительное целое число бустов, например 1, 5 или 100.",
                                    _wizard_keyboard(data))
    token = secrets.token_hex(6)
    await state.update_data(amount=amount, duration_token=token)
    await state.set_state(HoldBoostSetup.duration)
    await _wizard_render(message, state, "На какой срок выдавать бусты?",
        _wizard_keyboard(data, [[
             InlineKeyboardButton(text="1 месяц", callback_data=f"holdboost:duration:{token}:1"),
             InlineKeyboardButton(text="3 месяца", callback_data=f"holdboost:duration:{token}:3"),
        ]]))


@router.callback_query(F.data.startswith("holdboost:duration:"))
async def duration_selected(callback: types.CallbackQuery, state: FSMContext):
    if not _authorized(callback.from_user.id):
        return await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    data = await state.get_data()
    token, _, value = callback.data.removeprefix("holdboost:duration:").partition(":")
    if (await state.get_state() != HoldBoostSetup.duration.state
            or token != data.get("duration_token") or value not in ("1", "3")
            or not _wizard_belongs(data, callback.message, callback.from_user.id, callback=True)):
        return await callback.answer("Этот выбор устарел. Откройте /holdboost.", show_alert=True)
    months = int(value)
    config = _config()
    mappings = config.setdefault("boost_mappings", [])
    row = next((row for row in mappings if str(row.get("item_id")) == data["item_id"]), None)
    if data.get("editing"):
        if row is None or _binding_revision(row) != data.get("editing_revision"):
            await callback.answer("Привязка изменилась. Откройте её заново.", show_alert=True)
            return await _show_bindings(callback.message, state)
        row.update(amount=data["amount"], boost_months=months)
    else:
        if row is None:
            row = {"item_id": data["item_id"], "enabled": True}
            mappings.append(row)
        row.update(item_name=data["item_name"], item_url=data["item_url"],
                   amount=data["amount"], boost_months=months)
    _ensure_numbers(mappings)
    _save(config)
    saved_row = _binding_row(_config(), data["item_id"])
    if saved_row is None or _binding_revision(saved_row) != _binding_revision(row):
        return await callback.answer("Не удалось сохранить привязку. Попробуйте ещё раз.", show_alert=True)
    if data.get("editing"):
        await state.set_state(HoldBoostSetup.binding_detail)
        await callback.answer("Привязка изменена")
        return await _show_binding_card(callback.message, state, data["item_id"], note="Изменения сохранены.")
    await state.set_state(None)  # блокируем повторное подтверждение до Telegram-запроса
    await callback.answer("Привязка сохранена")
    try:
        await _wizard_render(callback.message, state,
            f"✅ <b>{escape(data['item_name'])}</b> — {data['amount']} бустов на {months} мес.\n"
            f"Привязка: {'включена' if _mapping_enabled(row) else 'выключена'}.", _keyboard())
    finally:
        if (await state.get_data()).get("wizard_token") == data.get("wizard_token"):
            await state.clear()


def _binding_revision(row):
    return sha256(json.dumps(row, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _binding_row(config, item_id):
    rows = [row for row in config.get("boost_mappings", []) if str(row.get("item_id")) == str(item_id)]
    return rows[0] if len(rows) == 1 else None


def _binding_name(row):
    return str(row.get("item_name") or row["item_id"])


async def _show_bindings(message, state, note=""):
    config = _config()
    mappings = config.get("boost_mappings", [])
    if _ensure_numbers(mappings):
        _save(config)
    nonce = secrets.token_hex(4)
    await state.update_data(view_nonce=nonce, editing=False, editing_revision=None,
                            item_id=None, card_revision=None)
    await state.set_state(HoldBoostSetup.binding_list)
    buttons = []
    for row in mappings:
        if not row.get("item_id"):
            continue
        name = _binding_name(row)[:10]
        icon = "🟢" if _mapping_enabled(row) else "⏸"
        buttons.append([InlineKeyboardButton(
            text=f"{icon} {row['num']}. {name}",
            callback_data=f"holdboost:bindopen:{_guard_token(row)}:{nonce}",
        )])
    buttons.append([InlineKeyboardButton(text="⬅️ В HoldBoost", callback_data=f"holdboost:bindact:{nonce}:exit")])
    text = "📋 <b>Мои привязки</b>"
    if not mappings:
        text += "\nСписок пуст."
    if note:
        text += "\n" + escape(note)
    await _wizard_render(message, state, text, InlineKeyboardMarkup(inline_keyboard=buttons))


async def _show_binding_card(message, state, item_id, note="", confirm=False):
    row = _binding_row(_config(), item_id)
    if row is None:
        return await _show_bindings(message, state, "Привязка больше недоступна.")
    nonce = secrets.token_hex(4)
    await state.update_data(item_id=str(row["item_id"]), view_nonce=nonce, card_revision=_binding_revision(row),
                            editing=False, editing_revision=None)
    await state.set_state(HoldBoostSetup.binding_delete if confirm else HoldBoostSetup.binding_detail)
    def button(label, action):
        return InlineKeyboardButton(text=label, callback_data=f"holdboost:bindact:{nonce}:{action}")
    enabled = _mapping_enabled(row)
    text = (f"<b>{escape(_binding_name(row))}</b>\n"
            f"Бустов: {int(row.get('amount', 0))}\n"
            f"Срок: {boost_months(row)} мес.\n"
            f"Статус: {'🟢 Включена' if enabled else '⏸ Выключена'}")
    if note:
        text += "\n" + escape(note)
    if confirm:
        text += "\n\nУдалить привязку?"
        buttons = [[button("Да, удалить", "confirm")], [button("Отмена", "card")]]
    else:
        buttons = [[button("✏️ Изменить", "edit")], [button("🗑 Удалить", "delete")],
                   [button("⏸ Отключить" if enabled else "▶️ Включить", "off" if enabled else "on")],
                   [button("⬅️ Назад", "list")]]
    await _wizard_render(message, state, text, InlineKeyboardMarkup(inline_keyboard=buttons))


@router.callback_query(F.data == "holdboost:list")
async def list_mappings(callback: types.CallbackQuery, state: FSMContext):
    if not _authorized(callback.from_user.id):
        return await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    message = callback.message
    if not isinstance(message, types.Message) or not message.from_user or message.from_user.id != callback.bot.id:
        return await callback.answer("Откройте /holdboost заново.", show_alert=True)
    await callback.answer()
    await state.clear()
    await state.set_data(dict(wizard_chat=message.chat.id, wizard_message=message.message_id,
                              wizard_user=callback.from_user.id, wizard_token=secrets.token_hex(8)))
    await _show_bindings(message, state)


@router.callback_query(F.data.startswith("holdboost:bindopen:"))
async def open_binding(callback: types.CallbackQuery, state: FSMContext):
    if not _authorized(callback.from_user.id):
        return await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    data = await state.get_data()
    token, _, nonce = callback.data.removeprefix("holdboost:bindopen:").partition(":")
    if (await state.get_state() != HoldBoostSetup.binding_list.state
            or nonce != data.get("view_nonce")
            or not _wizard_belongs(data, callback.message, callback.from_user.id, callback=True)):
        return await callback.answer("Этот выбор устарел. Откройте список заново.", show_alert=True)
    matches = [row for row in _config().get("boost_mappings", [])
               if row.get("item_id") and _guard_token(row) == token]
    if len(matches) != 1:
        return await callback.answer("Привязка больше недоступна.", show_alert=True)
    await callback.answer()
    await _show_binding_card(callback.message, state, str(matches[0]["item_id"]))


@router.callback_query(F.data.startswith("holdboost:bindact:"))
async def binding_action(callback: types.CallbackQuery, state: FSMContext):
    if not _authorized(callback.from_user.id):
        return await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    data = await state.get_data()
    nonce, _, action = callback.data.removeprefix("holdboost:bindact:").partition(":")
    current = await state.get_state()
    permitted = {
        HoldBoostSetup.binding_list.state: {"exit"},
        HoldBoostSetup.binding_detail.state: {"edit", "delete", "off", "on", "list"},
        HoldBoostSetup.binding_delete.state: {"confirm", "card"},
    }
    if (action not in permitted.get(current, set()) or nonce != data.get("view_nonce")
            or not _wizard_belongs(data, callback.message, callback.from_user.id, callback=True)):
        return await callback.answer("Этот выбор устарел. Откройте список заново.", show_alert=True)
    message = callback.message
    if action == "exit":
        await state.set_state(None)
        await callback.answer()
        await _wizard_render(message, state, _menu_text(), _keyboard())
        return await state.clear()
    if action == "list":
        await callback.answer()
        return await _show_bindings(message, state)
    config = _config()
    row = _binding_row(config, data.get("item_id"))
    if row is None or _binding_revision(row) != data.get("card_revision"):
        await callback.answer("Привязка изменилась. Откройте её заново.", show_alert=True)
        return await _show_bindings(message, state)
    item_id = str(row["item_id"])
    if action in {"off", "on"}:
        enabled = action == "on"
        if enabled and _guard_status(row) and _bump_schedule(config)["enabled"]:
            return await callback.answer("Сначала выключите расписание автоподнятия HoldBoost.", show_alert=True)
        row["enabled"] = enabled
        _save(config)
        persisted = _binding_row(_config(), item_id)
        if persisted is None or persisted.get("enabled") is not enabled:
            return await callback.answer("Не удалось сохранить состояние привязки.", show_alert=True)
        await callback.answer("Привязка включена" if enabled else "Привязка выключена")
        return await _show_binding_card(message, state, item_id)
    if action == "delete":
        await callback.answer()
        return await _show_binding_card(message, state, item_id, confirm=True)
    if action == "card":
        await callback.answer()
        return await _show_binding_card(message, state, item_id)
    if action == "confirm":
        config["boost_mappings"].remove(row)
        _save(config)
        if _binding_row(_config(), item_id) is not None:
            return await callback.answer("Не удалось удалить привязку.", show_alert=True)
        logger.info("Удалена привязка HoldBoost: num=%s item=%s", row.get("num"), item_id)
        await callback.answer("Привязка удалена")
        return await _show_bindings(message, state, "Привязка удалена.")
    if action == "edit":
        await state.update_data(editing=True, editing_revision=_binding_revision(row),
                                item_id=item_id, item_name=_binding_name(row))
        await state.set_state(HoldBoostSetup.boost_amount)
        await callback.answer()
        return await _wizard_render(message, state,
            f"<b>{escape(_binding_name(row))}</b>\nТекущее количество: {row.get('amount')}. Введите новое количество бустов.",
            _wizard_keyboard(await state.get_data()))


@router.callback_query(F.data.startswith("holdboost:delete:") | F.data.startswith("holdboost:bindset:"))
async def old_binding_action(callback: types.CallbackQuery):
    # Старые кнопки (до обновления интерфейса) не должны менять данные без карточки.
    await callback.answer("Откройте «Мои привязки» заново.", show_alert=True)
