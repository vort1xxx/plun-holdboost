import asyncio
import json
import secrets
from hashlib import sha256
from html import escape
from io import BytesIO
from logging import getLogger
from urllib.parse import urlparse

from aiogram import F, Router, types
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
        [InlineKeyboardButton(text="🗄 Архив (сохранение/выгрузка/журнал)", callback_data="holdboost:service")],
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


async def _show(message, note=""):
    mappings = _config().get("boost_mappings", [])
    text = ("🚀 <b>HoldBoost</b>\n\n"
            f"Настроено товаров: <b>{len(mappings)}</b>.\n"
            "Выдача начинается сразу после оплаты: ссылка берётся из полей оформления.")
    if not mappings:
        text += "\nПока привязок нет."
    if note:
        text += "\n\n" + escape(note)
    await message.answer(text, reply_markup=_keyboard(), parse_mode="HTML")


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
                      if row.get("item_id") and _guard_status(row))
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
        + "\n\nДля выбранных лотов отдельная группа не нужна. Расписание может платно поднимать лоты на Playerok. "
          "Для изменения расписания сначала его выключите. При выключении действующие правила других групп возвращаются.",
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
        "Проверьте параметры. После включения бот сможет платно поднимать выбранные лоты на Playerok. "
        "Существующие группы не удаляются.\n\n" + _bump_plan_text(schedule, selected),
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


def _guard_status(row):
    return row.get("guard_bump") is True


def _guard_lot_note(item_id):
    from core.autobump_groups.worker import holdboost_bump_status

    status = holdboost_bump_status(item_id)
    return escape(" ".join(status.split())[:180]) if isinstance(status, str) else ""


async def _show_guard_lots(message, page=0):
    lots = [row for row in _config().get("boost_mappings", []) if row.get("item_id")]
    pages = max(1, (len(lots) + GUARD_PAGE_SIZE - 1) // GUARD_PAGE_SIZE)
    page = min(max(page, 0), pages - 1)
    start = page * GUARD_PAGE_SIZE
    text = [
        "⬆️ <b>Лоты для автоподнятия</b>",
        "Отметьте привязки, для которых нужна явная проверка HoldBoost перед автоподнятием. "
        "Выбор сам по себе не запускает расписание и не меняет автовыдачу. "
        "Для неотмеченных лотов сохраняется прежняя проверка в группе <code>boost</code>.",
        f"Страница {page + 1}/{pages} · лотов: {len(lots)}",
    ]
    buttons = []
    for index, row in enumerate(lots[start:start + GUARD_PAGE_SIZE], start + 1):
        checked = _guard_status(row)
        name = escape(" ".join(str(row.get("item_name") or row["item_id"]).split())[:100])
        quantity = escape(str(row.get("amount", "—"))[:15])
        line = f"{'✅' if checked else '▫️'} {index}. <b>{name}</b> · {quantity} бустов на {boost_months(row)} мес."
        if checked and (note := _guard_lot_note(row["item_id"])):
            line += "\nПоследняя проверка: " + note
        text.append(line)
        label = "Снять проверку" if checked else "Включить проверку"
        buttons.append([InlineKeyboardButton(
            text=f"{index}. {label}", callback_data=f"holdboost:guardset:{_guard_token(row)}:{int(not checked)}",
        )])
    if not lots:
        text.append("Чтобы выбрать лот, сначала создайте обычную привязку HoldBoost.")
    pagination = []
    if page > 0:
        pagination.append(InlineKeyboardButton(text="⬅️", callback_data=f"holdboost:guardpage:{page - 1}"))
    if page + 1 < pages:
        pagination.append(InlineKeyboardButton(text="➡️", callback_data=f"holdboost:guardpage:{page + 1}"))
    if pagination:
        buttons.append(pagination)
    buttons.extend([
        [InlineKeyboardButton(text="🗓 Расписание HoldBoost", callback_data="holdboost:bumpschedule")],
        [InlineKeyboardButton(text="➕ Привязать товар для автовыдачи", callback_data="holdboost:add")],
        [InlineKeyboardButton(text="⬅️ В настройки", callback_data="holdboost:settings")],
    ])
    await message.answer("\n\n".join(text), reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons), parse_mode="HTML")


@router.callback_query(F.data.startswith("holdboost:guardpage:"))
async def guard_lots_page(callback: types.CallbackQuery, state: FSMContext):
    if not _authorized(callback.from_user.id):
        return await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    raw_page = callback.data.rsplit(":", 1)[-1]
    if not raw_page.isascii() or not raw_page.isdecimal():
        return await callback.answer("Эта страница недоступна.", show_alert=True)
    await state.clear()
    await callback.answer()
    await _show_guard_lots(callback.message, int(raw_page))


@router.callback_query(F.data.startswith("holdboost:guardset:"))
async def guard_lot_set(callback: types.CallbackQuery, state: FSMContext):
    if not _authorized(callback.from_user.id):
        return await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    token, _, choice = callback.data.removeprefix("holdboost:guardset:").partition(":")
    if len(token) != 32 or choice not in {"0", "1"}:
        return await callback.answer("Откройте настройки заново.", show_alert=True)
    config = _config()
    lots = [row for row in config.get("boost_mappings", []) if row.get("item_id")]
    matches = [(index, row) for index, row in enumerate(lots) if _guard_token(row) == token]
    if len(matches) != 1:
        return await callback.answer("Привязка больше недоступна.", show_alert=True)
    index, row = matches[0]
    enabled = choice == "1"
    if _guard_status(row) != enabled:
        if enabled and _bump_schedule(config)["enabled"]:
            return await callback.answer("Чтобы добавить лот в расписание, сначала выключите его.", show_alert=True)
        row["guard_bump"] = enabled
        _save(config)
    await state.clear()
    await callback.answer("Проверка включена" if enabled else "Явная проверка снята")
    await _show_guard_lots(callback.message, index // GUARD_PAGE_SIZE)


async def _show_service(message, note=""):
    text = ("🗄 <b>Архив и обслуживание</b>\n\n"
            "💾 Сохранить — конфиг запишется в настройки модуля.\n"
            "📤 Выгрузить — пришлю файлом. Внутри API-ключ.\n"
            "📥 Загрузить — приму JSON, заменю настройки.\n"
            "🧾 Скачать журнал — файл holdboost.log.")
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
    text = ["💬 <b>Сообщения бота</b>\n\nВыберите сообщение для просмотра и правки:"]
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
        f"✉️ <b>{MESSAGE_KEYS[key]}</b> <code>{key}</code>\n"
        f"Статус: <b>{'вкл' if enabled else 'выкл'}</b>\n\n"
        f"Текущий текст:\n<pre>{escape(body) or '(пусто)'}</pre>\n\n"
        "Переменные: <code>{done}</code>, <code>{amount}</code>, <code>{months}</code>, "
        "<code>{server}</code>, <code>{deal_id}</code>, <code>{item_name}</code>, <code>{error}</code> "
        "— для этого сообщения актуальны не все."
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
        f"✏️ Пришлите новый текст сообщения <b>{MESSAGE_KEYS[key]}</b> (<code>{key}</code>).\n"
        "Каждая строка отдельным сообщением — оправляйте текст целиком, переносы сохраню.\n"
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
        "Отправьте новый API-ключ HoldBoost. Он будет сохранён, но не появится в ответном сообщении.",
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
        "Отправьте JSON-файл, ранее выгруженный из HoldBoost. Текущие настройки будут заменены.",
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
            mappings.append({
                "item_id": item_id,
                "item_name": str(entry.get("item_name", item_id)),
                "item_url": str(entry.get("item_url", "")),
                "amount": amount,
                "boost_months": boost_months(entry),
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


@router.callback_query(F.data == "holdboost:add")
async def add_prompt(callback: types.CallbackQuery, state: FSMContext):
    if not _authorized(callback.from_user.id):
        return await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    await callback.answer()
    await state.set_state(HoldBoostSetup.item_url)
    await callback.message.answer("Пришлите ссылку на опубликованный товар Playerok.")


@router.message(HoldBoostSetup.item_url, F.text)
async def item_url_entered(message: types.Message, state: FSMContext):
    if not _authorized(message.from_user.id):
        await state.clear()
        return await message.answer("Сначала авторизуйтесь в боте.")
    item = await _find_item(message.text)
    if item is None:
        return await message.answer("Не удалось найти товар по ссылке. Проверьте, что объявление опубликовано, и пришлите ссылку ещё раз.")
    await state.update_data(item_id=str(item.id), item_name=str(getattr(item, "name", None) or item.id), item_url=message.text.strip())
    await state.set_state(HoldBoostSetup.boost_amount)
    await message.answer(
        f"Товар найден: <b>{escape(str(getattr(item, 'name', None) or item.id))}</b>\n"
        "Сколько бустов заказывать при его покупке? Введите любое положительное целое число.",
        parse_mode="HTML",
    )


@router.message(HoldBoostSetup.boost_amount, F.text)
async def boost_amount_entered(message: types.Message, state: FSMContext):
    if not _authorized(message.from_user.id):
        await state.clear()
        return await message.answer("Сначала авторизуйтесь в боте.")
    try:
        amount = int(message.text.strip())
        if amount < 1:
            raise ValueError
    except ValueError:
        return await message.answer("Введите положительное целое число бустов, например 1, 5 или 100.")
    token = secrets.token_hex(6)
    await state.update_data(amount=amount, duration_token=token)
    await state.set_state(HoldBoostSetup.duration)
    await message.answer(
        "На какой срок выдавать бусты?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="1 месяц", callback_data=f"holdboost:duration:{token}:1"),
             InlineKeyboardButton(text="3 месяца", callback_data=f"holdboost:duration:{token}:3")],
            [InlineKeyboardButton(text="Отмена", callback_data="holdboost:menu")],
        ]),
    )


@router.callback_query(F.data.startswith("holdboost:duration:"))
async def duration_selected(callback: types.CallbackQuery, state: FSMContext):
    if not _authorized(callback.from_user.id):
        return await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    data = await state.get_data()
    token, _, value = callback.data.removeprefix("holdboost:duration:").partition(":")
    if (await state.get_state() != HoldBoostSetup.duration.state
            or token != data.get("duration_token") or value not in ("1", "3")):
        return await callback.answer("Этот выбор устарел. Откройте /holdboost.", show_alert=True)
    months = int(value)
    config = _config()
    mappings = config.setdefault("boost_mappings", [])
    row = next((row for row in mappings if str(row.get("item_id")) == data["item_id"]), None)
    if row is None:
        row = {"item_id": data["item_id"]}
        mappings.append(row)
    row.update(item_name=data["item_name"], item_url=data["item_url"],
               amount=data["amount"], boost_months=months)
    _ensure_numbers(mappings)
    _save(config)
    await state.clear()
    await callback.answer("Привязка сохранена")
    await callback.message.edit_text(
        f"✅ <b>{escape(data['item_name'])}</b> — {data['amount']} бустов на {months} мес.",
        reply_markup=_keyboard(), parse_mode="HTML",
    )


@router.callback_query(F.data == "holdboost:list")
async def list_mappings(callback: types.CallbackQuery):
    if not _authorized(callback.from_user.id):
        return await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    await callback.answer()
    config = _config()
    mappings = config.get("boost_mappings", [])
    if not mappings:
        return await callback.message.answer("Список пуст. Нажмите «Привязать товар» в меню /holdboost.")
    if _ensure_numbers(mappings):
        _save(config)
    lines = ["📋 <b>Привязки товаров</b>"]
    buttons = []
    for mapping in mappings:
        number = int(mapping.get("num", 0))
        lines.append(f"\n{number}. <b>{escape(str(mapping.get('item_name', mapping.get('item_id'))))}</b> — {int(mapping.get('amount', 0))} бустов на {boost_months(mapping)} мес.")
        buttons.append([InlineKeyboardButton(text=f"🗑 Удалить {number}", callback_data=f"holdboost:delete:{number}")])
    buttons.append([InlineKeyboardButton(text="⬅️ В HoldBoost", callback_data="holdboost:menu")])
    await callback.message.answer("".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons), parse_mode="HTML")


@router.callback_query(F.data.startswith("holdboost:delete:"))
async def delete_mapping(callback: types.CallbackQuery):
    if not _authorized(callback.from_user.id):
        return await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    try:
        number = int(callback.data.rsplit(":", 1)[-1])
        config = _config()
        mappings = config.get("boost_mappings", [])
        index = next(
            (i for i, row in enumerate(mappings) if int(row.get("num", 0) or 0) == number),
            None,
        )
        if index is None:
            return await callback.answer("Эта привязка уже удалена.", show_alert=True)
        removed = mappings.pop(index)
        config["boost_mappings"] = mappings
        _save(config)
        logger.info("Удалена привязка HoldBoost: num=%s item=%s", number, removed.get("item_id"))
        await callback.answer(f"Удалена привязка №{number}")
    except (ValueError, IndexError):
        await callback.answer("Эта привязка уже удалена.", show_alert=True)
