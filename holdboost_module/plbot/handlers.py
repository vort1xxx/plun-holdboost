import asyncio
import json
import re
import time
import traceback
from decimal import Decimal, InvalidOperation
from logging import getLogger
from threading import Event as ThreadingEvent, RLock, Thread
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import requests
from colorama import Fore

from playerokapi.enums import ItemDealDirections, ItemDealStatuses
from playerokapi.listener.events import DealRolledBackEvent, NewDealEvent, NewMessageEvent
from settings import Settings as global_sett
from tgbot.telegrambot import get_telegram_bot, get_telegram_bot_loop

from ..data import Data as data
from ..meta import NAME, PREFIX
from ..settings import DATA, Settings as sett, boost_months

if TYPE_CHECKING:
    from plbot.playerokbot import PlayerokBot


logger = getLogger(f"{NAME}.playerok")

config = sett.get("config")
deals = data.get("deals")
stop_cycles_event = ThreadingEvent()
deal_lock = RLock()
active_threads: set[str] = set()
unmapped_items_notified: set[str] = set()


def msg(message_name: str, plbot: "PlayerokBot", **kwargs) -> str | None:
    return plbot.msg(message_name, "messages", DATA, **kwargs)


def _item_binding(deal_data: dict):
    # Объект с id/name для проверки исключений товаров в msg()
    item_id = str(deal_data.get("item_id") or "")
    item_name = str(deal_data.get("item_name") or "")
    if not item_id and not item_name:
        return None
    return SimpleNamespace(id=item_id or None, slug=None, name=item_name or None)


def save_deals() -> None:
    data.set("deals", deals)


def _log_telegram_send_failure(future, user_id: int | str) -> None:
    try:
        error = future.exception()
    except Exception as exc:
        error = exc
    if error:
        logger.error(
            "%s Не удалось отправить сообщение об ошибке пользователю Telegram %s: %s",
            PREFIX,
            user_id,
            error,
        )


def set_deal_state(deal_id: str, **values: Any) -> bool:
    with deal_lock:
        current = deals.setdefault(deal_id, {})
        old_status = current.get("status")
        if old_status == "ROLLED_BACK":
            return False
        current.update(values)
        current["updated_at"] = int(time.time())
        save_deals()
    if "status" in values and values["status"] != old_status:
        logger.info(
            "%s Состояние сделки изменено: deal=%s %s -> %s",
            PREFIX,
            deal_id,
            old_status or "—",
            values["status"],
        )
    return True


def refunded(deal_id: str, actual=None) -> bool:
    if getattr(actual, "status", None) == ItemDealStatuses.ROLLED_BACK:
        set_deal_state(deal_id, status="ROLLED_BACK")
    return deals.get(deal_id, {}).get("status") == "ROLLED_BACK"


async def on_deal_rolled_back(plbot: "PlayerokBot", event: DealRolledBackEvent):
    deal_id = event.deal.id
    # Возврат может прийти до окончания загрузки оплаченной сделки.
    set_deal_state(deal_id, status="ROLLED_BACK")


def still_paid(plbot: "PlayerokBot", deal_id: str) -> bool:
    if refunded(deal_id):
        return False
    actual = fetch_full_deal(plbot, deal_id)
    if refunded(deal_id, actual):
        return False
    if getattr(actual, "status", None) not in (ItemDealStatuses.PAID, ItemDealStatuses.PENDING):
        raise RuntimeError("Playerok не подтвердил активную оплату сделки")
    return True


def extract_amount_from_item_name(item_name: str, keyword: str) -> int | None:
    keyword = re.escape(keyword)
    match = re.search(rf"(\d+)\s*{keyword}\b", item_name, flags=re.IGNORECASE)
    if not match:
        return None

    amount = int(match.group(1))
    if amount < 1:
        return None
    return amount


def matching_bindings(item_id: str, item_name: str, settings: dict) -> list:
    mappings = settings.get("boost_mappings", [])
    # ID может измениться после продажи, поэтому при отсутствии ID ищем по названию.
    # Отключённые привязки участвуют в поиске, чтобы не обойти запрет через fallback.
    matches = [row for row in mappings if item_id and str(row.get("item_id")) == item_id]
    if matches:
        return matches
    name = " ".join(item_name.split()).casefold()
    return [row for row in mappings
            if name and " ".join(str(row.get("item_name") or "").split()).casefold() == name]


def binding_disabled(item_id: str, item_name: str, settings: dict) -> bool:
    return any(row.get("enabled", True) is not True
               for row in matching_bindings(item_id, item_name, settings))


def get_boost_plan(item_id: str, item_name: str, settings: dict) -> tuple[int, int] | None:
    mappings = settings.get("boost_mappings", [])
    if not mappings:
        amount = extract_amount_from_item_name(item_name, settings["playerok"]["item_keyword"])
        return (amount, 1) if amount else None

    matches = matching_bindings(item_id, item_name, settings)
    if any(row.get("enabled", True) is not True for row in matches):
        return None
    plans = {(int(row["amount"]), boost_months(row)) for row in matches}
    if len(plans) == 1:
        return plans.pop()
    if plans:
        logger.warning("%s Неоднозначные привязки: item_id=%s plans=%s", PREFIX, item_id, sorted(plans))
    return None


def extract_discord_invite(text: str) -> str | None:
    match = re.search(
        r"(?:https?://)?(?:www\.)?(?:discord\.gg|discord\.com/invite)/[A-Za-z0-9-]+",
        text,
        flags=re.IGNORECASE,
    )
    if not match:
        return None

    invite = match.group(0)
    if not invite.startswith(("http://", "https://")):
        invite = "https://" + invite
    return invite


def extract_invite_from_deal(item_deal) -> str | None:
    """Ищет Discord-ссылку в полях, заполненных покупателем при оформлении."""
    sources = []
    for source_fields in (
        getattr(item_deal, "obtaining_fields", None),
        getattr(item_deal, "automation_obtaining_fields", None),
    ):
        for field in (source_fields or []):
            value = getattr(field, "value", None)
            if value:
                sources.append(str(value))
    comment = getattr(item_deal, "comment_from_buyer", None)
    if comment:
        sources.append(str(comment))
    for source in sources:
        invite = extract_discord_invite(source)
        if invite:
            return invite
    return None


class HoldBoostHTTPError(RuntimeError):
    def __init__(self, status_code: int, payload: Any):
        self.status_code = status_code
        self.payload = payload
        super().__init__(f"HoldBoost HTTP {status_code}: {json.dumps(payload, ensure_ascii=False)}")


def holdboost_request(method: str, path: str, **kwargs) -> dict:
    api_key = config["holdboost"]["api_key"]
    if not api_key:
        raise RuntimeError("В config.json не заполнен holdboost.api_key")

    request_data = kwargs.get("json") or {}
    safe_data = {
        key: request_data[key]
        for key in ("amount", "boost_months", "preset_id")
        if key in request_data
    }
    logger.info("%s HoldBoost API запрос: %s %s payload=%s", PREFIX, method, path, safe_data)
    try:
        response = requests.request(
            method,
            config["holdboost"]["base_url"].rstrip("/") + path,
            headers={
                "X-API-Key": api_key,
                "Content-Type": "application/json"
            },
            timeout=30,
            **kwargs
        )
    except requests.RequestException as exc:
        logger.exception("%s HoldBoost API недоступен: %s %s (%s)", PREFIX, method, path, type(exc).__name__)
        raise RuntimeError(f"HoldBoost connection error: {type(exc).__name__}") from exc

    try:
        result = response.json()
    except ValueError:
        result = {"raw": response.text}

    logger.info(
        "%s HoldBoost API ответ: %s %s status=%s success=%s keys=%s",
        PREFIX,
        method,
        path,
        response.status_code,
        result.get("success") if isinstance(result, dict) else None,
        sorted(result.keys()) if isinstance(result, dict) else [],
    )
    if not 200 <= response.status_code < 300:
        raise HoldBoostHTTPError(response.status_code, result)
    return result


def refund_stock_enabled() -> bool:
    # Consult persisted settings immediately, not the five-second cached snapshot.
    current = sett.get("config")
    return isinstance(current, dict) and current.get("playerok", {}).get("auto_refund_low_stock") is True


def available_boosts(months: int) -> int | None:
    """Only a successful, well-formed count for the purchased term proves shortage."""
    try:
        payload = holdboost_request("GET", "/v1/external/stock", allow_redirects=False)
        for _ in range(3):
            if (not isinstance(payload, dict) or payload.get("success") is False
                    or payload.get("ok") is False or payload.get("error") or payload.get("errors")):
                return None
            envelope = next((name for name in ("data", "result") if name in payload), None)
            if envelope is None:
                raw = payload.get(f"month{months}")
                if type(raw) not in (int, float, str):
                    return None
                count = Decimal(str(raw))
                if not count.is_finite() or count < 0 or count != count.to_integral_value():
                    return None
                return int(count)
            payload = payload[envelope]
    except (RuntimeError, ValueError, TypeError, KeyError, InvalidOperation):
        logger.warning("%s Не удалось подтвердить наличие бустов; возврат по проверке не выполняется", PREFIX)
    return None


def explicit_stock_rejection(payload: Any) -> bool:
    """Reject ambiguous API errors, balance errors, and responses referring to an order."""
    if not isinstance(payload, dict) or payload.get("success") is True:
        return False
    if any(payload.get(k) is not None for k in ("id", "order_id", "orderId", "order", "data", "result")):
        return False
    fields = [payload.get(k) for k in ("code", "error", "message")]
    if isinstance(payload.get("error"), dict):
        fields.extend(payload["error"].get(k) for k in ("code", "message"))
    codes = {"insufficient stock", "insufficient boosts", "not enough boosts", "not enough stock",
             "out of stock", "not enough boosts available", "not enough available boosts",
             "недостаточно бустов", "нехватка бустов", "недостаточно бустов в наличии"}
    return any(isinstance(v, str) and re.sub(r"[ _-]+", " ", v.strip().casefold()).rstrip(".!") in codes
               for v in fields)


def refund_for_shortage(plbot: "PlayerokBot", deal_id: str, amount: int, months: int, available: int) -> None:
    """Return only a still-paid seller deal before a supplier order exists."""
    with deal_lock:
        current = deals[deal_id]
        if refunded(deal_id):
            return
        if current.get("status") != "PROCESSING" or current.get("holdboost_order_id"):
            raise RuntimeError("Нельзя вернуть сделку: возможна выдача бустов")
        if not refund_stock_enabled():
            raise RuntimeError("Автовозврат при нехватке бустов выключен")
        actual = fetch_full_deal(plbot, deal_id)
        if refunded(deal_id, actual):
            return
        if (getattr(actual, "id", None) != deal_id
                or getattr(actual, "direction", None) != ItemDealDirections.OUT
                or getattr(actual, "status", None) not in (ItemDealStatuses.PAID, ItemDealStatuses.PENDING)
                or getattr(actual, "has_problem", None) is not False):
            raise RuntimeError("Playerok не подтвердил оплаченную продажу без спора; проверьте возврат вручную")
        # Save a terminal attempt marker before the money-moving request. Never
        # retry it from the fulfillment worker, even if the answer is lost.
        if not set_deal_state(deal_id, status="REFUNDING_LOW_STOCK", boosts_done=0,
                              refund_reason="LOW_STOCK", stock_available=available):
            return
        saved = data.get("deals")
        if not isinstance(saved, dict) or saved.get(deal_id, {}).get("status") != "REFUNDING_LOW_STOCK":
            raise RuntimeError("Не удалось сохранить состояние возврата; возврат не был отправлен")
        if not refund_stock_enabled() or refunded(deal_id):
            raise RuntimeError("Автовозврат выключен или сделка уже возвращена")
        try:
            updated = plbot.account.update_deal(deal_id, ItemDealStatuses.ROLLED_BACK)
        except Exception:
            updated = None
        if (getattr(updated, "id", None) != deal_id
                or getattr(updated, "status", None) != ItemDealStatuses.ROLLED_BACK):
            updated = fetch_full_deal(plbot, deal_id)
        if (getattr(updated, "id", None) != deal_id
                or getattr(updated, "status", None) != ItemDealStatuses.ROLLED_BACK):
            raise RuntimeError("Результат автовозврата не подтверждён Playerok; проверьте вручную, повторно не отправляем")
        set_deal_state(deal_id, status="ROLLED_BACK", boosts_done=0, refund_reason="LOW_STOCK",
                       stock_available=available)
    logger.info("%s Возврат подтверждён: deal=%s, нужно=%s, доступно=%s", PREFIX, deal_id, amount, available)
    try:
        text = msg("customer_refund_stock", plbot, item=_item_binding(current), amount=amount, months=months)
        if text:
            plbot.send_message(current["chat_id"], text)
    except Exception:
        logger.exception("%s Не удалось сообщить покупателю о возврате %s", PREFIX, deal_id)
    try:
        notify_telegram(f"↩️ Возврат подтверждён: https://playerok.com/deal/{deal_id}\n"
                        f"HoldBoost: нужно {amount} на {months} мес., в наличии {available}.")
    except Exception:
        logger.exception("%s Не удалось сообщить продавцу о возврате %s", PREFIX, deal_id)


def create_holdboost_order(invite: str, amount: int, months: int) -> dict:
    payload = {
        "guild_invite": invite,
        "amount": amount,
        "boost_months": months
    }
    preset_id = str(config.get("holdboost", {}).get("preset_id", "") or "").strip()
    # preset_id из POST /v1/external/orders: пресет персональной рекламы,
    # применяется без наценки и игнорируется при partner_ad.
    if preset_id:
        payload["preset_id"] = preset_id
    return holdboost_request("POST", "/v1/external/orders", json=payload)


def get_holdboost_order(id: str) -> dict:
    return holdboost_request("GET", f"/v1/external/orders/{id}")


def wait_holdboost_result(id: str, deal_id: str) -> dict | None:
    poll_attempts = int(config["holdboost"]["poll_attempts"])
    poll_seconds = int(config["holdboost"]["poll_seconds"])

    for attempt in range(1, poll_attempts + 1):
        if refunded(deal_id):
            return None
        response = get_holdboost_order(id)

        if not response.get("success"):
            raise RuntimeError(json.dumps(response, ensure_ascii=False))

        order = response["data"]
        logger.info(
            "%s Проверка заказа HoldBoost: order=%s attempt=%s/%s status=%s boosts_done=%s",
            PREFIX,
            id,
            attempt,
            poll_attempts,
            order.get("status"),
            order.get("boosts_done"),
        )

        if order["status"] in {"COMPLETED", "FAILED"}:
            return order

        time.sleep(poll_seconds)

    raise TimeoutError(f"HoldBoost заказ {id} не завершился за отведенное время")


def notify_telegram(text: str) -> None:
    telegram_bot = get_telegram_bot()
    telegram_loop = get_telegram_bot_loop()
    if not telegram_bot or not telegram_loop:
        logger.error(text)
        return

    signed_users = telegram_bot.token and global_sett.get("config").get("telegram", {}).get("bot", {}).get("signed_users", [])
    if not signed_users:
        logger.warning("%s Ошибку нельзя отправить в Telegram: нет авторизованных пользователей", PREFIX)
        logger.error(text)
        return
    for user_id in signed_users:
        future = asyncio.run_coroutine_threadsafe(
            telegram_bot.bot.send_message(chat_id=user_id, text=text),
            telegram_loop
        )
        future.add_done_callback(lambda result, recipient=user_id: _log_telegram_send_failure(result, recipient))


def fetch_full_deal(plbot: "PlayerokBot", deal_id: str, fallback=None):
    """Свежая сделка: поля оформления buyer'а есть только в данных API, а не в событии."""
    for _ in range(3):
        try:
            return plbot.account.get_deal(deal_id)
        except Exception:
            time.sleep(2)
    return fallback


def process_confirmed_deal(plbot: "PlayerokBot", deal_id: str) -> None:
    with deal_lock:
        if deal_id in active_threads or deals[deal_id]["status"] != "PROCESSING":
            return
        active_threads.add(deal_id)
    try:
        deal_data = deals[deal_id]
        months = boost_months(deal_data)
        if not still_paid(plbot, deal_id):
            return
        logger.info(
            "%s Создаю заказ HoldBoost: deal=%s amount=%s months=%s preset_id=%s",
            PREFIX,
            deal_id,
            deal_data["amount"],
            months,
            str(config.get("holdboost", {}).get("preset_id", "") or "") or "—",
        )
        try:
            plbot.send_message(
                deal_data["chat_id"],
                msg(
                    "process",
                    plbot,
                    server=deal_data.get("invite"),
                    amount=deal_data["amount"],
                    months=months,
                    item=_item_binding(deal_data),
                )
            )
        except Exception:
            logger.error("%s Не удалось отправить сообщение о начале выдачи: deal=%s", PREFIX, deal_id)

        if refunded(deal_id):
            return
        amount = int(deal_data["amount"])
        if refund_stock_enabled():
            available = available_boosts(months)
            if available is not None and available < amount:
                refund_for_shortage(plbot, deal_id, amount, months, available)
                return
        # A buyer refund may have arrived while the stock request was pending.
        if refunded(deal_id):
            return
        try:
            response = create_holdboost_order(deal_data["invite"], amount, months)
        except HoldBoostHTTPError as exc:
            if (exc.status_code in (400, 409, 422) and refund_stock_enabled()
                    and explicit_stock_rejection(exc.payload)):
                available = available_boosts(months)
                if available is not None and available < amount:
                    refund_for_shortage(plbot, deal_id, amount, months, available)
                    return
            raise

        if not response.get("success"):
            if (response.get("success") is False and refund_stock_enabled()
                    and explicit_stock_rejection(response)):
                available = available_boosts(months)
                if available is not None and available < amount:
                    refund_for_shortage(plbot, deal_id, amount, months, available)
                    return
            raise RuntimeError(json.dumps(response, ensure_ascii=False))
        order = response["data"]
        order_id = order["id"]
        logger.info("%s Заказ HoldBoost создан: deal=%s order=%s", PREFIX, deal_id, order_id)

        if not set_deal_state(deal_id, status="HOLDBOOST_CREATED", holdboost_order_id=order_id):
            return
        result = wait_holdboost_result(order_id, deal_id)
        if result is None or not still_paid(plbot, deal_id):
            return

        done = int(result.get("boosts_done") or 0)
        amount = int(deal_data["amount"])

        if result.get("status") != "COMPLETED" or done < amount:
            raise RuntimeError(f"HoldBoost заказ не выполнен полностью: {json.dumps(result, ensure_ascii=False)}")

        plbot.send_message(deal_data["chat_id"], msg("done", plbot, done=done, amount=amount, months=months, item=_item_binding(deal_data)))
        logger.info("%s Покупателю отправлено подтверждение выдачи: deal=%s", PREFIX, deal_id)
        if config["playerok"]["auto_complete_deal"] and not refunded(deal_id):
            plbot.account.update_deal(deal_id, ItemDealStatuses.SENT)
            logger.info("%s Сделка Playerok автоматически отмечена выполненной: deal=%s", PREFIX, deal_id)

        set_deal_state(deal_id, status="DONE", boosts_done=done)
        if config["playerok"]["log_states"]:
            logger.info(f"{PREFIX} {Fore.LIGHTWHITE_EX}{deal_id}{Fore.WHITE}: бусты выданы {done}/{amount}")

    except Exception as exc:
        if refunded(deal_id) or refunded(deal_id, fetch_full_deal(plbot, deal_id)):
            return
        error = str(exc)
        logger.exception("%s Ошибка обработки сделки %s в HoldBoost", PREFIX, deal_id)
        status = "REFUND_UNCERTAIN" if deals.get(deal_id, {}).get("status") == "REFUNDING_LOW_STOCK" else "ERROR"
        if not set_deal_state(deal_id, status=status, error=error):
            return
        try:
            plbot.send_message(deals[deal_id]["chat_id"], msg("customer_error", plbot, item=_item_binding(deals.get(deal_id, {}))))
        except Exception:
            logger.error(f"{PREFIX} Не удалось отправить сообщение покупателю: {traceback.format_exc()}")

        notify_telegram(msg(
            "telegram_error",
            plbot,
            deal_id=deal_id,
            chat_id=deals.get(deal_id, {}).get("chat_id"),
            item_name=deals.get(deal_id, {}).get("item_name"),
            amount=deals.get(deal_id, {}).get("amount"),
            invite=deals.get(deal_id, {}).get("invite"),
            error=error
        ) or error)
    finally:
        with deal_lock:
            active_threads.discard(deal_id)


def skip_disabled_deal(deal_id: str, item_id: str, item_name: str, settings: dict) -> bool:
    if not settings or not binding_disabled(item_id, item_name, settings):
        return False
    # Помним пропуск после перезапуска: включение привязки не запускает старую оплату.
    with deal_lock:
        if deal_id in deals:
            return True
        set_deal_state(deal_id, status="SKIPPED_DISABLED", item_id=item_id, item_name=item_name)
    notify_telegram(
        "⏸ HoldBoost: оплаченная сделка пропущена — привязка выключена.\n"
        f"Товар: {item_name or item_id}\n"
        f"Сделка: {deal_id}\n"
        "Проверьте сделку вручную. Бусты не заказаны, автовозврат не выполнен."
    )
    return True


async def on_new_deal(plbot: "PlayerokBot", event: NewDealEvent):
    deal_id = event.deal.id
    if refunded(deal_id, event.deal):
        return
    if deal_id in deals:
        return

    item = getattr(event.deal, "item", None)
    item_name = str(getattr(item, "name", "") or "")
    item_id = str(getattr(item, "id", "") or "")
    logger.info(
        "%s Получено событие оплаченной сделки: deal=%s item_id=%s item_name=%r",
        PREFIX,
        deal_id,
        item_id or "—",
        item_name or "—",
    )
    settings = sett.get("config")
    if settings is None:
        notify_telegram(f"⚠️ HoldBoost не смог прочитать настройки для сделки {deal_id}. Проверьте конфиг.")
        return
    if skip_disabled_deal(deal_id, item_id, item_name, settings):
        return
    plan = get_boost_plan(item_id, item_name, settings)
    if plan is None:
        configured = settings.get("boost_mappings", [])
        keyword = str(settings.get("playerok", {}).get("item_keyword", "BOOST")).casefold()
        looks_like_boost = keyword and keyword in item_name.casefold()
        logger.warning(
            "%s Оплаченная сделка %s пропущена: товар не сопоставлен (item_id=%s, item_name=%r, mappings=%s)",
            PREFIX, deal_id, item_id or "—", item_name or "—", len(configured),
        )
        # Don't message for ordinary unrelated listings. Boost-looking listings
        # get one actionable notice instead of being silently ignored.
        if looks_like_boost and item_id not in unmapped_items_notified:
            unmapped_items_notified.add(item_id)
            notify_telegram(
                "⚠️ HoldBoost пропустил оплаченную сделку: не найдена привязка товара.\n"
                f"Товар: {item_name or 'название не получено'}\n"
                f"ID товара: {item_id or 'не получен'}\n"
                f"Сделка: {deal_id}\n"
                "Откройте /holdboost и проверьте привязку по ссылке на товар."
            )
        return

    amount, months = plan
    logger.info("%s Найдена оплата HoldBoost: deal=%s item_id=%s amount=%s", PREFIX, deal_id, item_id, amount)

    # Ссылка берётся из полей, заполненных покупателем при оформлении: сначала
    # получаем свежую сделку, т.к. в событии obtaining_fields может отсутствовать.
    full_deal = await asyncio.to_thread(fetch_full_deal, plbot, deal_id, event.deal)
    if refunded(deal_id, full_deal):
        return
    invite = extract_invite_from_deal(full_deal)

    # Во время чтения оплаченной сделки пользователь мог выключить привязку.
    latest_settings = sett.get("config")
    if latest_settings is None or skip_disabled_deal(deal_id, item_id, item_name, latest_settings):
        return

    with deal_lock:
        if deal_id in deals:
            return
        set_deal_state(
            deal_id,
            chat_id=event.chat.id,
            buyer_id=event.deal.user.id if event.deal.user else None,
            buyer_username=event.deal.user.username if event.deal.user else None,
            item_name=item_name,
            item_id=item_id,
            amount=amount,
            boost_months=months,
            invite=invite or "",
            status="PROCESSING" if invite else "WAIT_INVITE",
            created_at=int(time.time()),
        )

    if invite:
        logger.info("%s Discord-ссылка взята из поля оформления покупки: deal=%s invite=%s", PREFIX, deal_id, invite)
        Thread(target=process_confirmed_deal, args=(plbot, deal_id), daemon=True).start()
        return

    await asyncio.sleep(1)
    if deals[deal_id]["status"] != "WAIT_INVITE":
        return
    plbot.send_message(event.chat.id, msg("ask_invite", plbot, item=_item_binding(deals.get(deal_id, {}))))

    if config["playerok"]["log_states"]:
        logger.info(f"{PREFIX} {Fore.LIGHTWHITE_EX}{deal_id}{Fore.WHITE}: поля оформления без ссылки, ожидаю Discord-ссылку в чате")


async def on_new_message(plbot: "PlayerokBot", event: NewMessageEvent):
    text = event.message.text
    if not text or text.startswith("{{") or event.message.user.id == plbot.playerok_account.id:
        return

    with deal_lock:
        waiting = [key for key, row in deals.items()
                   if row.get("chat_id") == event.chat.id and row.get("status") == "WAIT_INVITE"]
    for active_deal_id in waiting:
        full_deal = await asyncio.to_thread(fetch_full_deal, plbot, active_deal_id)
        if refunded(active_deal_id, full_deal):
            continue
        if getattr(full_deal, "status", None) not in (ItemDealStatuses.PAID, ItemDealStatuses.PENDING):
            return
        invite = extract_discord_invite(text.strip()) or extract_invite_from_deal(full_deal)
        with deal_lock:
            deal = deals[active_deal_id]
            if deal["status"] != "WAIT_INVITE":
                return
            if invite:
                set_deal_state(active_deal_id, status="PROCESSING", invite=invite)
        if not invite:
            plbot.send_message(event.chat.id, msg("bad_invite", plbot, item=_item_binding(deal)))
            return
        break
    else:
        return

    logger.info("%s Discord-ссылка получена для сделки %s", PREFIX, active_deal_id)
    Thread(target=process_confirmed_deal, args=(plbot, active_deal_id), daemon=True).start()


async def run_cycles(_):
    def run():
        while True:
            global config
            config = sett.get("config")
            if stop_cycles_event.wait(5):
                return

    stop_cycles_event.clear()
    Thread(target=run, daemon=True).start()
    logger.info("%s Запущен цикл обновления конфигурации и сделок", PREFIX)


async def stop_cycles(_):
    stop_cycles_event.set()
    logger.info("%s Остановлен цикл обновления конфигурации и сделок", PREFIX)
