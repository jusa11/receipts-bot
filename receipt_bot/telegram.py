from __future__ import annotations

import asyncio
import calendar
import logging
import json
import re
import threading
import time
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .config import Settings, load_allowed_telegram_user_ids
from .categories import CategorySourceError, load_static_categories
from .business_validation import apply_receipt_validation, strip_validation_metadata
from .http import HttpRequestError, request
from .ocr import OcrError, YandexVisionOcr, extract_full_text, image_mime_type
from .parser import ParserError, YandexReceiptParser
from .google_sheets import GoogleSheetsClient, GoogleSheetsError
from .storage import ExpenseStorage, ReceiptStorage

logger = logging.getLogger(__name__)
TELEGRAM_API = "https://api.telegram.org"
TELEGRAM_FILE_API = "https://api.telegram.org/file"
TELEGRAM_TEXT_LIMIT = 3900
MAIN_MENU_BUTTONS = [
    ["💸 Добавить трату"],
    ["🔎 Проверить чек", "🔄 Переразобрать чек"],
]
BOT_COMMANDS = [
    {"command": "start", "description": "Открыть главное меню"},
    {"command": "menu", "description": "Показать кнопки действий в чате"},
    {"command": "id", "description": "Показать мой Telegram ID"},
    {"command": "sheetscheck", "description": "Проверить подключение к таблице"},
    {"command": "expense", "description": "Добавить трату на лист Кредит"},
    {"command": "review", "description": "Показать разбор чека по ID"},
    {"command": "reparse", "description": "Повторно разобрать чек по ID"},
    {"command": "retrywrite", "description": "Повторить запись чека по ID"},
    {"command": "retryexpense", "description": "Повторить запись траты по ID"},
    {"command": "cancel", "description": "Отменить текущий сценарий"},
]


class TelegramBot:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.storage = ReceiptStorage(settings.data_dir)
        self.expense_storage = ExpenseStorage(settings.data_dir)
        self.ocr = YandexVisionOcr(settings)
        self.parser = YandexReceiptParser(settings)
        self.sheets: GoogleSheetsClient | None = None
        self._sheets_init_lock = threading.Lock()
        self.base_url = f"{TELEGRAM_API}/bot{settings.telegram_bot_token}"
        self.unauthorized_notified: set[int] = set()

    def _notify_unauthorized(self, user_id: int, chat_id: int | None = None, query_id: str | None = None) -> None:
        """Tell an unauthorized user once, then silently ignore all further updates."""
        if user_id in self.unauthorized_notified:
            if query_id:
                try:
                    self._api("answerCallbackQuery", {"callback_query_id": query_id})
                except Exception:
                    logger.debug("Could not acknowledge unauthorized callback", exc_info=True)
            return
        self.unauthorized_notified.add(user_id)
        logger.warning("Rejected unauthorized Telegram user id=%s", user_id)
        if isinstance(chat_id, int):
            try:
                self._send(
                    chat_id,
                    f"Доступ запрещён. Ваш Telegram ID: {user_id}. Попросите владельца добавить его в ALLOWED_TELEGRAM_USER_IDS.",
                    {"remove_keyboard": True},
                )
            except Exception:
                logger.warning("Could not notify unauthorized Telegram user id=%s", user_id, exc_info=True)
        if query_id:
            try:
                self._api("answerCallbackQuery", {"callback_query_id": query_id, "text": "Доступ запрещён"})
            except Exception:
                logger.debug("Could not answer unauthorized callback", exc_info=True)

    @staticmethod
    def _is_authorized(user_id: int) -> bool:
        try:
            return user_id in load_allowed_telegram_user_ids()
        except (OSError, ValueError):
            logger.exception("Could not load Telegram allowlist; denying access")
            return False

    @staticmethod
    def _main_menu_markup() -> dict[str, Any]:
        return {"keyboard": [[{"text": label} for label in row] for row in MAIN_MENU_BUTTONS], "resize_keyboard": True}

    @staticmethod
    def _inline_menu_markup() -> dict[str, Any]:
        actions = [
            ("💸 Добавить трату", "expense"),
            ("🔎 Проверить чек", "review"),
            ("🔄 Переразобрать чек", "reparse"),
        ]
        buttons = [{"text": label, "callback_data": f"m|{action}"} for label, action in actions]
        return {"inline_keyboard": [buttons[index : index + 2] for index in range(0, len(buttons), 2)]}

    def _send_main_menu(self, chat_id: int, text: str) -> None:
        self._send(chat_id, text, self._main_menu_markup())

    def _set_bot_commands(self) -> None:
        # Telegram commands are otherwise visible to every user. Remove the global list
        # and register commands only in chats belonging to explicitly allowed IDs.
        self._api("deleteMyCommands", {})
        for user_id in self.settings.allowed_telegram_user_ids:
            self._api(
                "setMyCommands",
                {"commands": BOT_COMMANDS, "scope": {"type": "chat", "chat_id": user_id}},
            )

    def _sheets_client(self) -> GoogleSheetsClient:
        if not self.settings.google_sheets_spreadsheet_id or not self.settings.google_service_account_file:
            raise GoogleSheetsError("Google Sheets не настроен в .env")
        if self.sheets is None:
            with self._sheets_init_lock:
                if self.sheets is None:
                    self.sheets = GoogleSheetsClient(
                        self.settings.google_sheets_spreadsheet_id,
                        self.settings.google_service_account_file,
                        timeout=self.settings.http_timeout_seconds,
                    )
        return self.sheets

    async def _write_approved_receipt(
        self,
        chat_id: int,
        receipt_id: str,
        record: dict[str, Any],
        approved: dict[str, Any],
    ) -> None:
        record.update({"status": "write_pending", "error": None})
        self.storage.write_json(receipt_id, "receipt.json", record)
        try:
            category_records = await asyncio.to_thread(load_static_categories, self.settings.categories_path)
            category_types = {item["name"]: item["calculation_type"] for item in category_records}
            result = await asyncio.to_thread(
                self._sheets_client().write_receipt,
                receipt_id,
                approved,
                category_types,
            )
        except Exception as exc:
            logger.exception("Google Sheets write failed; receipt_id=%s", receipt_id)
            record.update({"status": "write_failed", "error": str(exc)[:1000]})
            self.storage.write_json(receipt_id, "receipt.json", record)
            self._send(
                chat_id,
                f"Не удалось записать чек {receipt_id} в настроенную таблицу. Данные сохранены локально; "
                f"после исправления доступа или настроек повторите: /retrywrite {receipt_id}\nПричина: {exc}",
            )
            return
        record.update(
            {
                "status": "written",
                "written_at": datetime.now(timezone.utc).isoformat(),
                "sheet_rows": list(result.rows),
                "write_was_retry": result.already_written,
                "write_warnings": list(result.warnings),
                "error": None,
            }
        )
        self.storage.write_json(receipt_id, "receipt.json", record)
        row_text = ", ".join(str(row) for row in result.rows)
        note = " (повторная попытка; дубль не создавался)" if result.already_written else ""
        warning_text = "\n\nПроверьте пустые поля в таблице:\n" + "\n".join(f"• {warning}" for warning in result.warnings) if result.warnings else ""
        self._send(chat_id, f"Чек {receipt_id} записан в настроенную таблицу, лист «Продукты», строки {row_text}.{note}{warning_text}")

    def _api(self, method: str, payload: dict[str, Any]) -> Any:
        import json

        response = request(
            f"{self.base_url}/{method}",
            method="POST",
            headers={"Content-Type": "application/json"},
            body=json.dumps(payload).encode("utf-8"),
            timeout=max(self.settings.http_timeout_seconds, 40),
        )
        data = response.json()
        if not isinstance(data, dict) or not data.get("ok"):
            raise HttpRequestError(f"Telegram {method}: {data}")
        return data.get("result")

    def _send(self, chat_id: int, text: str, reply_markup: dict[str, Any] | None = None) -> None:
        chunks = [text[i : i + TELEGRAM_TEXT_LIMIT] for i in range(0, len(text), TELEGRAM_TEXT_LIMIT)] or [" "]
        for index, chunk in enumerate(chunks):
            payload: dict[str, Any] = {"chat_id": chat_id, "text": chunk}
            if index == len(chunks) - 1 and reply_markup is not None:
                payload["reply_markup"] = reply_markup
            self._api("sendMessage", payload)

    @staticmethod
    def _callback_markup(receipt_id: str, items: list[dict[str, Any]]) -> dict[str, Any]:
        rows: list[list[dict[str, str]]] = []
        for index, item in enumerate(items, start=1):
            skipped = item.get("skipped", False)
            product = str(item.get("product") or "Без названия")
            category = str(item.get("category") or "категория не выбрана")
            category_label = f"🏷 {product[:30]} → {category[:24]}"
            skip_label = f"{'↩ Вернуть' if skipped else '⏭ Пропустить'}: {product[:45]}"
            rows.append(
                [
                    {"text": category_label, "callback_data": f"r|{receipt_id}|category|{index}|0"},
                    {
                        "text": skip_label,
                        "callback_data": f"r|{receipt_id}|{'include' if skipped else 'skip'}|{index}",
                    },
                ]
            )
        rows.extend(
            [
                [{"text": "✅ Подтвердить чек", "callback_data": f"r|{receipt_id}|confirm"}],
                [{"text": "❌ Отменить чек", "callback_data": f"r|{receipt_id}|cancel"}],
            ]
        )
        return {"inline_keyboard": rows}

    @staticmethod
    def _category_markup(receipt_id: str, item_index: int, categories: list[str], page: int) -> dict[str, Any]:
        page_size = 8
        start = page * page_size
        page_categories = categories[start : start + page_size]
        rows = [
            [{"text": name[:60], "callback_data": f"r|{receipt_id}|setcat|{item_index}|{start + offset}"}]
            for offset, name in enumerate(page_categories)
        ]
        navigation = []
        if page > 0:
            navigation.append({"text": "⬅️", "callback_data": f"r|{receipt_id}|category|{item_index}|{page - 1}"})
        if start + page_size < len(categories):
            navigation.append({"text": "➡️", "callback_data": f"r|{receipt_id}|category|{item_index}|{page + 1}"})
        if navigation:
            rows.append(navigation)
        rows.append([{"text": "↩️ К чеку", "callback_data": f"r|{receipt_id}|show"}])
        return {"inline_keyboard": rows}

    def _show_review(self, chat_id: int, receipt_id: str, parsed: dict[str, Any]) -> None:
        self._send(chat_id, self._format_preview(parsed), self._callback_markup(receipt_id, parsed["items"]))

    def _edit_markup(self, chat_id: int, message_id: int) -> None:
        self._api("editMessageReplyMarkup", {"chat_id": chat_id, "message_id": message_id, "reply_markup": {"inline_keyboard": []}})

    @staticmethod
    def _expense_options_markup(expense_id: str, field: str, options: list[str]) -> dict[str, Any]:
        rows = []
        for start in range(0, len(options), 2):
            row = [
                {"text": value[:60], "callback_data": f"e|{expense_id}|select|{field}|{index}"}
                for index, value in enumerate(options[start : start + 2], start=start)
            ]
            rows.append(row)
        rows.append([{"text": "⬅️ Назад", "callback_data": f"e|{expense_id}|back"}])
        rows.append([{"text": "❌ Отменить трату", "callback_data": f"e|{expense_id}|cancel"}])
        return {"inline_keyboard": rows}

    @staticmethod
    def _expense_navigation_markup(expense_id: str) -> dict[str, Any]:
        return {
            "inline_keyboard": [
                [{"text": "⬅️ Назад", "callback_data": f"e|{expense_id}|back"}],
                [{"text": "❌ Отменить трату", "callback_data": f"e|{expense_id}|cancel"}],
            ]
        }

    @staticmethod
    def _expense_note_markup(expense_id: str) -> dict[str, Any]:
        return {
            "inline_keyboard": [
                [{"text": "Без примечания", "callback_data": f"e|{expense_id}|skipnote"}],
                [{"text": "⬅️ Назад", "callback_data": f"e|{expense_id}|back"}],
                [{"text": "❌ Отменить трату", "callback_data": f"e|{expense_id}|cancel"}],
            ]
        }

    @staticmethod
    def _expense_review_markup(expense_id: str, *, retry: bool = False) -> dict[str, Any]:
        rows = []
        if retry:
            rows.append([{"text": "🔁 Повторить запись", "callback_data": f"e|{expense_id}|retry"}])
        else:
            rows.append([{"text": "✅ Подтвердить и записать", "callback_data": f"e|{expense_id}|confirm"}])
            rows.append([{"text": "⬅️ Назад", "callback_data": f"e|{expense_id}|back"}])
        rows.append([{"text": "🗑 Удалить черновик", "callback_data": f"e|{expense_id}|cancel"}])
        return {"inline_keyboard": rows}

    @staticmethod
    def _expense_calendar_markup(expense_id: str, year: int, month: int) -> dict[str, Any]:
        month_names = ["январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь"]
        rows: list[list[dict[str, str]]] = [
            [{"text": f"{month_names[month - 1].capitalize()} {year}", "callback_data": f"e|{expense_id}|noop"}],
            [
                {"text": label, "callback_data": f"e|{expense_id}|noop"}
                for label in ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
            ],
        ]
        for week in calendar.monthcalendar(year, month):
            rows.append(
                [
                    {"text": str(day) if day else "·", "callback_data": f"e|{expense_id}|date|{year:04d}-{month:02d}-{day:02d}" if day else f"e|{expense_id}|noop"}
                    for day in week
                ]
            )
        navigation = []
        if (year, month) > (1, 1):
            previous = date(year - 1, 12, 1) if month == 1 else date(year, month - 1, 1)
            navigation.append({"text": "⬅️", "callback_data": f"e|{expense_id}|month|{previous.year:04d}-{previous.month:02d}"})
        today = datetime.now().astimezone()
        navigation.append({"text": "Сегодня", "callback_data": f"e|{expense_id}|month|{today.year:04d}-{today.month:02d}"})
        if (year, month) < (9999, 12):
            following = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
            navigation.append({"text": "➡️", "callback_data": f"e|{expense_id}|month|{following.year:04d}-{following.month:02d}"})
        rows.append(navigation)
        rows.append([{"text": "⬅️ Назад", "callback_data": f"e|{expense_id}|back"}])
        rows.append([{"text": "❌ Отменить трату", "callback_data": f"e|{expense_id}|cancel"}])
        return {"inline_keyboard": rows}

    @staticmethod
    def _receipt_choice_markup(action: str, receipts: list[dict[str, Any]], page: int) -> dict[str, Any]:
        page_size = 8
        start = page * page_size
        rows = []
        for record in receipts[start : start + page_size]:
            receipt_id = str(record["receipt_id"])
            label = str(record.get("_menu_label") or f"Чек {receipt_id}")
            rows.append([{"text": label[:64], "callback_data": f"q|select|{action}|{receipt_id}"}])
        navigation = []
        if page > 0:
            navigation.append({"text": "⬅️", "callback_data": f"q|page|{action}|{page - 1}"})
        if start + page_size < len(receipts):
            navigation.append({"text": "➡️", "callback_data": f"q|page|{action}|{page + 1}"})
        if navigation:
            rows.append(navigation)
        rows.append([{"text": "❌ Закрыть список", "callback_data": "q|cancel"}])
        return {"inline_keyboard": rows}

    def _receipt_menu_label(self, record: dict[str, Any]) -> str:
        receipt_id = str(record["receipt_id"])
        received = str(record.get("received_at", ""))
        try:
            stamp = datetime.fromisoformat(received.replace("Z", "+00:00")).astimezone().strftime("%d.%m %H:%M")
        except ValueError:
            stamp = "дата неизвестна"
        store = "магазин не распознан"
        item_count = None
        try:
            result_path = self.storage.receipt_dir(receipt_id) / "llm-result.json"
            parsed = json.loads(result_path.read_text(encoding="utf-8")) if result_path.is_file() else {}
            if isinstance(parsed, dict):
                store = str(parsed.get("store") or store)
                items = parsed.get("items")
                item_count = len(items) if isinstance(items, list) else None
        except (OSError, ValueError, json.JSONDecodeError):
            pass
        suffix = f" · {item_count} поз." if item_count is not None else ""
        short_id = receipt_id.rsplit("_", 1)[-1]
        return f"{stamp} · {store[:20]}{suffix} · #{short_id}"

    async def _show_receipt_choices(self, chat_id: int, action: str, page: int = 0) -> None:
        if action not in {"review", "reparse", "retrywrite"}:
            self._send(chat_id, "Неизвестное действие с чеком.")
            return
        records = await asyncio.to_thread(self.storage.list_for_chat, chat_id)
        eligible = []
        for record in records:
            if self._receipt_action_allowed(record, action):
                record["_menu_label"] = self._receipt_menu_label(record)
                eligible.append(record)
        if not eligible:
            descriptions = {"review": "чеков, ожидающих проверки", "reparse": "чеков с сохранённым OCR для повторного разбора", "retrywrite": "подтверждённых чеков для повторной записи"}
            self._send(chat_id, f"Не нашёл {descriptions[action]}.")
            return
        titles = {"review": "проверки", "reparse": "повторного разбора", "retrywrite": "повторной записи"}
        page = max(0, min(page, (len(eligible) - 1) // 8))
        self._send(chat_id, f"Выберите чек для {titles[action]} ({len(eligible)}):", self._receipt_choice_markup(action, eligible, page))

    def _receipt_action_allowed(self, record: dict[str, Any], action: str) -> bool:
        receipt_id = record.get("receipt_id")
        if not isinstance(receipt_id, str):
            return False
        folder = self.storage.receipt_dir(receipt_id)
        status = record.get("status")
        if action == "review":
            return status in {"parse_complete", "review_pending"} and (folder / "llm-result.json").is_file()
        if action == "reparse":
            return bool(record.get("ocr_text")) and status not in {"confirmed", "cancelled", "write_pending", "write_failed", "written"}
        if action == "retrywrite":
            return status in {"confirmed", "review_pending", "write_failed", "write_pending"} and (folder / "approved-result.json").is_file()
        return False

    async def _process_receipt_choice_callback(self, query: dict[str, Any]) -> None:
        query_id = query.get("id")
        sender = query.get("from", {})
        message = query.get("message", {})
        chat_id = message.get("chat", {}).get("id")
        user_id = sender.get("id")
        parts = str(query.get("data", "")).split("|")
        if not isinstance(user_id, int) or not self._is_authorized(user_id) or not isinstance(chat_id, int):
            if isinstance(user_id, int):
                self._notify_unauthorized(user_id, chat_id if isinstance(chat_id, int) else None, query_id)
            return
        if len(parts) < 2:
            if query_id:
                self._api("answerCallbackQuery", {"callback_query_id": query_id, "text": "Некорректное действие"})
            return
        if parts[1] == "cancel":
            self._edit_markup(chat_id, message["message_id"])
            if query_id:
                self._api("answerCallbackQuery", {"callback_query_id": query_id})
            return
        if parts[1] == "page" and len(parts) == 4:
            action, page_text = parts[2], parts[3]
            if action not in {"review", "reparse", "retrywrite"} or not page_text.isdigit():
                if query_id:
                    self._api("answerCallbackQuery", {"callback_query_id": query_id, "text": "Некорректная страница"})
                return
            records = await asyncio.to_thread(self.storage.list_for_chat, chat_id)
            eligible = [record for record in records if self._receipt_action_allowed(record, action)]
            for record in eligible:
                record["_menu_label"] = self._receipt_menu_label(record)
            markup = self._receipt_choice_markup(action, eligible, int(page_text)) if eligible else {"inline_keyboard": []}
            self._api("editMessageReplyMarkup", {"chat_id": chat_id, "message_id": message["message_id"], "reply_markup": markup})
            if query_id:
                self._api("answerCallbackQuery", {"callback_query_id": query_id})
            return
        if parts[1] == "select" and len(parts) == 4:
            action, receipt_id = parts[2], parts[3]
            if action not in {"review", "reparse", "retrywrite"} or not re.fullmatch(r"-?\d+_\d+", receipt_id):
                if query_id:
                    self._api("answerCallbackQuery", {"callback_query_id": query_id, "text": "Некорректный чек"})
                return
            try:
                record = self.storage.read(receipt_id)
            except (OSError, ValueError, json.JSONDecodeError):
                record = None
            if not record or record.get("telegram_chat_id") != chat_id or not self._receipt_action_allowed(record, action):
                if query_id:
                    self._api("answerCallbackQuery", {"callback_query_id": query_id, "text": "Чек больше не доступен для этого действия"})
                return
            self._edit_markup(chat_id, message["message_id"])
            if query_id:
                self._api("answerCallbackQuery", {"callback_query_id": query_id})
            await self._process_message({"text": f"/{action} {receipt_id}", "chat": {"id": chat_id}, "from": {"id": user_id}})
            return
        if query_id:
            self._api("answerCallbackQuery", {"callback_query_id": query_id, "text": "Неизвестное действие"})

    @staticmethod
    def _date_serial(value: date) -> int:
        return (value - date(1899, 12, 30)).days

    @staticmethod
    def _format_expense_preview(expense: dict[str, Any]) -> str:
        fields = expense.get("fields")
        if isinstance(fields, dict):
            expense = {**fields, **{key: expense[key] for key in ("day_serial", "expense_id") if key in expense}}
        day_serial = expense.get("day_serial")
        day = (
            date.fromordinal(date(1899, 12, 30).toordinal() + day_serial).strftime("%d.%m.%Y")
            if isinstance(day_serial, int) and not isinstance(day_serial, bool)
            else "не указана"
        )
        amount_value = expense.get("amount")
        try:
            amount = Decimal(str(amount_value)) if amount_value is not None else None
        except InvalidOperation:
            amount = None
        amount_text = f"{amount:.2f}" if amount is not None and amount.is_finite() else "не указана"
        lines = [
            "Проверьте трату перед записью:",
            f"Месяц: {expense.get('month') or 'не выбран'}",
            f"День: {day}",
            f"Неделя: {expense.get('week') or 'не выбрана'}",
            f"Статья: {expense.get('article') or 'не выбрана'}",
            f"Наименование: {expense.get('name') or 'не указано'}",
            f"Сумма факт: {amount_text}",
            f"Персона: {expense.get('person') or 'не выбрана'}",
            "Способ внесения: ТГ",
            f"Автор: {expense.get('author') or 'не выбран'}",
            f"Примечание: {expense.get('note') or '—'}",
            "",
            "В Google Sheets пока ничего не записано.",
        ]
        return "\n".join(lines)

    async def _prompt_expense_stage(self, chat_id: int, draft: dict[str, Any], *, message_id: int | None = None) -> None:
        stage = draft.get("stage")
        expense_id = draft["expense_id"]
        prompts = {
            "month": ("Выберите месяц из справочника:", "month"),
            "week": ("Выберите неделю из справочника:", "week"),
            "article": ("Выберите статью из справочника:", "article"),
            "person": ("Выберите персону из справочника:", "person"),
            "author": ("Кто вносит трату? Выберите автора:", "author"),
        }
        if stage in prompts:
            prompt, field = prompts[stage]
            try:
                options = (await asyncio.to_thread(self._sheets_client().read_expense_options))[field]
            except Exception as exc:
                logger.exception("Could not load expense choices; expense_id=%s", expense_id)
                self._send(chat_id, f"Не удалось загрузить варианты из Google Sheets: {exc}\nПопробуйте позже или отмените ввод.", self._expense_navigation_markup(expense_id))
                return
            self._send(chat_id, prompt, self._expense_options_markup(expense_id, field, options))
            return
        if stage == "day":
            today = datetime.now().astimezone()
            self._send(
                chat_id,
                "Выберите дату траты в календаре. Месяц и неделю таблицы выбраны отдельно выше.",
                self._expense_calendar_markup(expense_id, today.year, today.month),
            )
        elif stage == "name":
            self._send(chat_id, "Введите наименование траты (например, магазин, покупка или назначение платежа).", self._expense_navigation_markup(expense_id))
        elif stage == "amount":
            self._send(chat_id, "Введите фактическую сумму числом, например 1250 или 1250,50.", self._expense_navigation_markup(expense_id))
        elif stage == "note":
            self._send(chat_id, "Введите примечание или нажмите «Без примечания».", self._expense_note_markup(expense_id))
        elif stage == "confirm":
            self._send(chat_id, self._format_expense_preview(draft), self._expense_review_markup(expense_id))

    async def _back_expense_step(self, chat_id: int, draft: dict[str, Any], message_id: int) -> None:
        if draft.get("status") != "draft":
            self._send(chat_id, "Подтверждённую трату нельзя редактировать назад. Её можно безопасно повторить или удалить после проверки.")
            return
        stages = ["month", "week", "day", "article", "name", "amount", "person", "author", "note", "confirm"]
        current = draft.get("stage")
        if current not in stages:
            self._send(chat_id, "Не удалось определить шаг траты.")
            return
        index = stages.index(current)
        if index == 0:
            self._edit_markup(chat_id, message_id)
            await self._cancel_expense(chat_id, draft)
            return
        previous_stage = stages[index - 1]
        field_by_stage = {
            "month": "month",
            "week": "week",
            "day": "day_serial",
            "article": "article",
            "name": "name",
            "amount": "amount",
            "person": "person",
            "author": "author",
            "note": "note",
        }
        fields = draft.setdefault("fields", {})
        for later_stage in stages[index:]:
            field = field_by_stage.get(later_stage)
            if field == "day_serial":
                draft.pop(field, None)
            elif field:
                fields.pop(field, None)
        draft["stage"] = previous_stage
        self.expense_storage.write_active(chat_id, draft)
        self._edit_markup(chat_id, message_id)
        await self._prompt_expense_stage(chat_id, draft)

    async def _start_expense(self, message: dict[str, Any], chat_id: int) -> None:
        if not self.settings.google_sheets_spreadsheet_id:
            self._send(chat_id, "Google Sheets не настроен. Запись трат недоступна.")
            return
        try:
            active = self.expense_storage.read_active(chat_id)
        except (OSError, ValueError, json.JSONDecodeError):
            active = None
        if active and active.get("stage") not in {"written", "cancelled"}:
            if active.get("status") in {"write_pending", "write_failed"}:
                try:
                    saved_record = self.expense_storage.read_record(active["expense_id"])
                except (OSError, ValueError, json.JSONDecodeError):
                    saved_record = None
                if saved_record:
                    self._send(
                        chat_id,
                        self._format_expense_preview(saved_record) + "\n\nТрата уже подтверждена; можно безопасно повторить запись.",
                        self._expense_review_markup(active["expense_id"], retry=True),
                    )
                    return
            fields = active.get("fields")
            if active.get("status") == "draft" and isinstance(fields, dict) and not fields.get("author") and active.get("stage") == "confirm":
                active["stage"] = "author"
                self.expense_storage.write_active(chat_id, active)
            self._send(chat_id, f"У вас уже есть незавершённая трата {active.get('expense_id')}. Продолжу с сохранённого шага; для отказа нажмите «Отмена».")
            await self._prompt_expense_stage(chat_id, active)
            return
        message_id = message.get("message_id")
        if not isinstance(message_id, int):
            self._send(chat_id, "Не удалось начать ввод траты: Telegram не передал ID сообщения.")
            return
        expense_id = self.storage.receipt_id(chat_id, message_id)
        draft = {"expense_id": expense_id, "chat_id": chat_id, "stage": "month", "status": "draft", "fields": {}}
        self.expense_storage.write_active(chat_id, draft)
        await self._prompt_expense_stage(chat_id, draft)

    async def _write_expense_record(self, chat_id: int, record: dict[str, Any], *, draft: dict[str, Any] | None = None) -> None:
        expense_id = record["expense_id"]
        record.update({"status": "write_pending", "error": None})
        self.expense_storage.write_record(expense_id, record)
        if draft is not None:
            draft.update({"status": "write_pending", "stage": "confirm"})
            self.expense_storage.write_active(chat_id, draft)
        try:
            result = await asyncio.to_thread(self._sheets_client().write_expense, expense_id, record)
        except Exception as exc:
            logger.exception("Google Sheets expense write failed; expense_id=%s", expense_id)
            record.update({"status": "write_failed", "error": str(exc)[:1000]})
            self.expense_storage.write_record(expense_id, record)
            if draft is not None:
                draft.update({"status": "write_failed", "stage": "confirm", "error": str(exc)[:1000]})
                self.expense_storage.write_active(chat_id, draft)
            self._send(
                chat_id,
                f"Трата {expense_id} не записана. Данные сохранены; можно безопасно повторить запись.\nПричина: {exc}",
                self._expense_review_markup(expense_id, retry=True),
            )
            return
        record.update({"status": "written", "written_at": datetime.now(timezone.utc).isoformat(), "sheet_rows": list(result.rows), "error": None})
        self.expense_storage.write_record(expense_id, record)
        active = self.expense_storage.read_active(chat_id)
        if draft is not None or (active and active.get("expense_id") == expense_id):
            self.expense_storage.clear_active(chat_id)
        note = " Повтор не создал дубль." if result.already_written else ""
        self._send_main_menu(chat_id, f"Трата записана на лист «Кредит», строка {result.rows[0]}.{note}")

    async def _cancel_expense(self, chat_id: int, draft: dict[str, Any]) -> None:
        expense_id = draft.get("expense_id")
        if not isinstance(expense_id, str):
            self._send(chat_id, "Не удалось определить черновик траты; он оставлен без изменений.")
            return
        if draft.get("status") in {"write_pending", "write_failed"}:
            record = self.expense_storage.read_record(expense_id)
            saved_error = str((record or {}).get("error") or draft.get("error") or "")
            known_prewrite_failure = draft.get("status") == "write_failed" and "Заголовки листа «Кредит» отличаются" in saved_error
            if not known_prewrite_failure:
                try:
                    rows = await asyncio.to_thread(self._sheets_client().expense_rows, expense_id)
                except Exception as exc:
                    logger.exception("Could not verify expense before cancellation; expense_id=%s", expense_id)
                    self._send(chat_id, f"Не удалось проверить, записалась ли трата. Черновик оставлен, чтобы не потерять данные.\nПричина: {exc}")
                    return
                if rows:
                    if record:
                        record.update({"status": "written", "sheet_rows": list(rows), "error": None})
                        self.expense_storage.write_record(expense_id, record)
                    active = self.expense_storage.read_active(chat_id)
                    if active and active.get("expense_id") == expense_id:
                        self.expense_storage.clear_active(chat_id)
                    self._send_main_menu(chat_id, f"Трата уже есть в таблице (строка {', '.join(map(str, rows))}); отмена не выполнена.")
                    return
        self.expense_storage.clear_active(chat_id)
        self.expense_storage.delete_record(expense_id)
        self._send_main_menu(chat_id, "Черновик траты удалён. Можно начать новую запись.")

    async def _process_expense_callback(self, query: dict[str, Any]) -> None:
        query_id = query.get("id")
        sender = query.get("from", {})
        message = query.get("message", {})
        chat_id = message.get("chat", {}).get("id")
        user_id = sender.get("id")
        parts = str(query.get("data", "")).split("|")
        if not isinstance(user_id, int) or not self._is_authorized(user_id) or not isinstance(chat_id, int):
            if isinstance(user_id, int):
                self._notify_unauthorized(user_id, chat_id if isinstance(chat_id, int) else None, query_id)
            return
        if len(parts) < 3 or not re.fullmatch(r"-?\d+_\d+", parts[1]):
            if query_id:
                self._api("answerCallbackQuery", {"callback_query_id": query_id, "text": "Некорректное действие"})
            return
        expense_id, action = parts[1], parts[2]
        try:
            draft = self.expense_storage.read_active(chat_id)
        except (OSError, ValueError, json.JSONDecodeError):
            draft = None
        if (not draft or draft.get("expense_id") != expense_id) and action != "retry":
            if query_id:
                self._api("answerCallbackQuery", {"callback_query_id": query_id, "text": "Эта трата больше не активна"})
            return
        if action == "retry" and draft and draft.get("expense_id") != expense_id:
            draft = None
        if action == "cancel":
            self._edit_markup(chat_id, message["message_id"])
            if query_id:
                self._api("answerCallbackQuery", {"callback_query_id": query_id})
                query_id = None
            await self._cancel_expense(chat_id, draft)
        elif action == "back":
            await self._back_expense_step(chat_id, draft, message["message_id"])
        elif action == "skipnote":
            if draft.get("status") != "draft" or draft.get("stage") != "note":
                raise ValueError("Сейчас нельзя пропустить примечание")
            draft.setdefault("fields", {})["note"] = ""
            draft["stage"] = "confirm"
            self.expense_storage.write_active(chat_id, draft)
            self._edit_markup(chat_id, message["message_id"])
            await self._prompt_expense_stage(chat_id, draft)
        elif action == "noop":
            pass
        elif action == "month" and len(parts) == 4:
            if draft.get("stage") != "day" or not re.fullmatch(r"\d{4}-\d{2}", parts[3]):
                raise ValueError("Календарь больше не ожидает выбора месяца")
            year, month = (int(value) for value in parts[3].split("-"))
            if not 1 <= year <= 9999 or not 1 <= month <= 12:
                raise ValueError("Некорректный месяц календаря")
            self._api(
                "editMessageReplyMarkup",
                {"chat_id": chat_id, "message_id": message["message_id"], "reply_markup": self._expense_calendar_markup(expense_id, year, month)},
            )
        elif action == "date" and len(parts) == 4:
            if draft.get("stage") != "day":
                raise ValueError("Трата больше не ожидает выбора даты")
            try:
                selected_day = date.fromisoformat(parts[3])
            except ValueError as exc:
                raise ValueError("Некорректная дата календаря") from exc
            draft["day_serial"] = self._date_serial(selected_day)
            draft["stage"] = "article"
            self.expense_storage.write_active(chat_id, draft)
            self._edit_markup(chat_id, message["message_id"])
            await self._prompt_expense_stage(chat_id, draft)
        elif action == "page" and len(parts) == 5:
            field, page = parts[3], int(parts[4])
            if field not in {"month", "week", "article", "person", "author"} or page < 0:
                raise ValueError("Некорректная страница вариантов")
            options = (await asyncio.to_thread(self._sheets_client().read_expense_options))[field]
            self._api("editMessageReplyMarkup", {"chat_id": chat_id, "message_id": message["message_id"], "reply_markup": self._expense_options_markup(expense_id, field, options)})
        elif action == "select" and len(parts) == 5:
            field, index = parts[3], int(parts[4])
            expected_stage = {"month": "month", "week": "week", "article": "article", "person": "person", "author": "author"}.get(field)
            if expected_stage is None or draft.get("stage") != expected_stage:
                raise ValueError("Выбор уже не соответствует текущему шагу")
            options = (await asyncio.to_thread(self._sheets_client().read_expense_options))[field]
            if not 0 <= index < len(options):
                raise ValueError("Вариант отсутствует в актуальном справочнике")
            fields = draft.setdefault("fields", {})
            fields[field] = options[index]
            draft["stage"] = {"month": "week", "week": "day", "article": "name", "person": "author", "author": "note"}[field]
            self.expense_storage.write_active(chat_id, draft)
            self._edit_markup(chat_id, message["message_id"])
            await self._prompt_expense_stage(chat_id, draft)
        elif action == "confirm":
            if draft.get("stage") != "confirm":
                raise ValueError("Трата ещё не готова к подтверждению")
            fields = draft.get("fields", {})
            record = {**fields, "expense_id": expense_id, "chat_id": chat_id, "day_serial": draft["day_serial"], "source": "telegram", "status": "draft"}
            self.expense_storage.write_record(expense_id, record)
            await self._write_expense_record(chat_id, record, draft=draft)
        elif action == "retry":
            record = self.expense_storage.read_record(expense_id)
            if not record or record.get("chat_id") != chat_id or record.get("status") not in {"write_failed", "write_pending"}:
                raise ValueError("Для этой траты нет ожидающей записи")
            await self._write_expense_record(chat_id, record, draft=draft)
        else:
            raise ValueError("Неизвестное действие с тратой")
        if query_id:
            self._api("answerCallbackQuery", {"callback_query_id": query_id})

    async def _process_menu_callback(self, query: dict[str, Any]) -> None:
        query_id = query.get("id")
        sender = query.get("from", {})
        message = query.get("message", {})
        chat_id = message.get("chat", {}).get("id")
        user_id = sender.get("id")
        action = str(query.get("data", "")).split("|", 1)[-1]
        if not isinstance(user_id, int) or not self._is_authorized(user_id) or not isinstance(chat_id, int):
            if isinstance(user_id, int):
                self._notify_unauthorized(user_id, chat_id if isinstance(chat_id, int) else None, query_id)
            return
        if query_id:
            self._api("answerCallbackQuery", {"callback_query_id": query_id})
        if action == "menu":
            self._send_main_menu(chat_id, "Главное меню — выберите действие:")
        elif action == "receipt":
            self._send(chat_id, "Пришлите фотографию чека или JPEG/PNG/PDF как файл.")
        elif action == "expense":
            await self._start_expense({"message_id": time.time_ns()}, chat_id)
        elif action in {"review", "reparse", "retrywrite"}:
            await self._show_receipt_choices(chat_id, action)
        elif action == "cancel":
            await self._process_message({"text": "/cancel", "chat": {"id": chat_id}, "from": {"id": user_id}})
        elif action in {"id", "sheetscheck"}:
            await self._process_message({"text": f"/{action}", "chat": {"id": chat_id}, "from": {"id": user_id}})
        else:
            self._send(chat_id, "Неизвестный пункт меню. Откройте /menu и повторите.")

    async def _process_callback(self, query: dict[str, Any]) -> None:
        if str(query.get("data", "")).startswith("m|"):
            await self._process_menu_callback(query)
            return
        if str(query.get("data", "")).startswith("q|"):
            await self._process_receipt_choice_callback(query)
            return
        if str(query.get("data", "")).startswith("e|"):
            await self._process_expense_callback(query)
            return
        query_id = query.get("id")
        sender = query.get("from", {})
        message = query.get("message", {})
        chat = message.get("chat", {})
        user_id, chat_id = sender.get("id"), chat.get("id")
        data = query.get("data", "")
        if not isinstance(user_id, int) or not self._is_authorized(user_id):
            if isinstance(user_id, int):
                self._notify_unauthorized(user_id, chat_id if isinstance(chat_id, int) else None, query_id)
            return
        parts = data.split("|")
        if len(parts) < 3 or parts[0] != "r" or not isinstance(chat_id, int):
            if query_id:
                self._api("answerCallbackQuery", {"callback_query_id": query_id, "text": "Некорректное действие"})
            return
        receipt_id, action = parts[1], parts[2]
        try:
            record = self.storage.read(receipt_id)
        except (ValueError, OSError, json.JSONDecodeError):
            record = None
        if not record or record.get("telegram_chat_id") != chat_id:
            if query_id:
                self._api("answerCallbackQuery", {"callback_query_id": query_id, "text": "Чек не найден"})
            return
        if record.get("status") in {"confirmed", "cancelled", "written"}:
            if query_id:
                self._api("answerCallbackQuery", {"callback_query_id": query_id, "text": "Этот чек уже закрыт"})
            return
        if record.get("status") != "review_pending":
            if query_id:
                self._api("answerCallbackQuery", {"callback_query_id": query_id, "text": "Этот чек сейчас не ожидает проверки"})
            return
        result_path = self.storage.receipt_dir(receipt_id) / "llm-result.json"
        if not result_path.exists():
            if query_id:
                self._api("answerCallbackQuery", {"callback_query_id": query_id, "text": "Нет результата разбора"})
            return
        parsed = json.loads(result_path.read_text(encoding="utf-8"))
        if action == "confirm":
            approved = strip_validation_metadata(parsed)
            accepted = approved["items"]
            if not accepted:
                if query_id:
                    self._api("answerCallbackQuery", {"callback_query_id": query_id, "text": "Нельзя подтвердить чек без позиций"})
                return
            self.storage.write_json(receipt_id, "approved-result.json", approved)
            record["confirmed_at"] = datetime.now(timezone.utc).isoformat()
            if self.settings.google_sheets_spreadsheet_id:
                record.update({"status": "write_pending", "error": None})
            else:
                record.update({"status": "confirmed", "error": None})
            self.storage.write_json(receipt_id, "receipt.json", record)
            if query_id:
                try:
                    self._api("answerCallbackQuery", {"callback_query_id": query_id})
                except Exception:
                    logger.warning("Could not acknowledge confirmation callback; receipt_id=%s", receipt_id, exc_info=True)
                query_id = None
            try:
                self._edit_markup(chat_id, message["message_id"])
            except Exception:
                logger.warning("Could not clear review buttons; continuing confirmation; receipt_id=%s", receipt_id, exc_info=True)
            if self.settings.google_sheets_spreadsheet_id:
                await self._write_approved_receipt(chat_id, receipt_id, record, approved)
            else:
                self._send(chat_id, f"Чек {receipt_id} подтверждён. Принято позиций: {len(accepted)}. Данные сохранены локально; Google Sheets не настроен.")
        elif action == "cancel":
            record.update({"status": "cancelled", "cancelled_at": datetime.now(timezone.utc).isoformat()})
            self.storage.write_json(receipt_id, "receipt.json", record)
            self._edit_markup(chat_id, message["message_id"])
            self._send(chat_id, f"Обработка чека {receipt_id} отменена. В Google Sheets ничего не записано.")
        elif action in {"skip", "include"} and len(parts) == 4:
            index = int(parts[3]) - 1
            if not 0 <= index < len(parsed["items"]):
                raise ValueError("Неверный номер позиции")
            parsed["items"][index]["skipped"] = action == "skip"
            category_records = await asyncio.to_thread(load_static_categories, self.settings.categories_path)
            apply_receipt_validation(parsed, {item["name"]: item["calculation_type"] for item in category_records})
            self.storage.write_json(receipt_id, "llm-result.json", parsed)
            self._show_review(chat_id, receipt_id, parsed)
        elif action == "category" and len(parts) == 5:
            index, page = int(parts[3]), int(parts[4])
            categories = [item["name"] for item in await asyncio.to_thread(load_static_categories, self.settings.categories_path)]
            if not 1 <= index <= len(parsed["items"]):
                raise ValueError("Неверная позиция")
            item = parsed["items"][index - 1]
            self._send(
                chat_id,
                f"Выберите категорию для «{item['product']}» (сейчас: {item['category'] or 'не выбрана'}):",
                self._category_markup(receipt_id, index, categories, page),
            )
        elif action == "setcat" and len(parts) == 5:
            index, category_index = int(parts[3]) - 1, int(parts[4])
            categories = [item["name"] for item in await asyncio.to_thread(load_static_categories, self.settings.categories_path)]
            if not 0 <= index < len(parsed["items"]) or not 0 <= category_index < len(categories):
                raise ValueError("Неверная позиция или категория")
            parsed["items"][index]["category"] = categories[category_index]
            self._mark_item_review(parsed["items"][index])
            apply_receipt_validation(parsed, {item["name"]: item["calculation_type"] for item in await asyncio.to_thread(load_static_categories, self.settings.categories_path)})
            self.storage.write_json(receipt_id, "llm-result.json", parsed)
            self._show_review(chat_id, receipt_id, parsed)
        elif action == "show":
            self._show_review(chat_id, receipt_id, parsed)
        else:
            if query_id:
                self._api("answerCallbackQuery", {"callback_query_id": query_id, "text": "Неизвестное действие"})
            return
        if query_id:
            self._api("answerCallbackQuery", {"callback_query_id": query_id})

    @staticmethod
    def _mark_item_review(item: dict[str, Any]) -> None:
        missing = any(item.get(key) is None for key in ("category", "quantity", "quantity_unit", "unit_price", "unit_price_unit", "total", "discount"))
        if missing:
            item["needs_review"] = True
            item["review_reason"] = item.get("review_reason") or "Не определены обязательные данные позиции"

    def _download_file(self, file_id: str) -> tuple[bytes, str]:
        info = self._api("getFile", {"file_id": file_id})
        file_path = info.get("file_path") if isinstance(info, dict) else None
        if not file_path:
            raise HttpRequestError("Telegram не вернул путь к файлу")
        url = f"{TELEGRAM_FILE_API}/bot{self.settings.telegram_bot_token}/{quote(file_path, safe='/')}"
        response = request(url, timeout=self.settings.http_timeout_seconds)
        return response.body, Path(file_path).name

    async def _process_expense_text(self, chat_id: int, draft: dict[str, Any], text: str) -> None:
        stage = draft.get("stage")
        fields = draft.setdefault("fields", {})
        if stage in {"month", "week", "article", "person", "author"}:
            self._send(chat_id, "Выберите вариант кнопкой из справочника ниже.")
            await self._prompt_expense_stage(chat_id, draft)
            return
        if stage == "day":
            self._send(chat_id, "Дату нужно выбрать кнопкой в календаре.")
            await self._prompt_expense_stage(chat_id, draft)
            return
        elif stage == "name":
            if not text or len(text) > 200:
                self._send(chat_id, "Наименование должно содержать от 1 до 200 символов. Введите его ещё раз.", self._expense_navigation_markup(draft["expense_id"]))
                return
            fields["name"] = text
            draft["stage"] = "amount"
        elif stage == "amount":
            try:
                amount = Decimal(text.replace(" ", "").replace("\u00a0", "").replace(",", "."))
            except InvalidOperation:
                amount = Decimal("NaN")
            if not amount.is_finite() or amount <= 0 or amount > Decimal("1000000000"):
                self._send(chat_id, "Введите положительную сумму числом, например 1250 или 1250,50.", self._expense_navigation_markup(draft["expense_id"]))
                return
            fields["amount"] = float(amount)
            draft["stage"] = "person"
        elif stage == "note":
            if len(text) > 1000:
                self._send(chat_id, "Примечание слишком длинное (максимум 1000 символов). Введите короче.", self._expense_note_markup(draft["expense_id"]))
                return
            fields["note"] = "" if text == "-" else text
            draft["stage"] = "confirm" if fields.get("author") else "author"
        else:
            self._send(
                chat_id,
                "Используйте кнопки действия для этой траты.",
                self._expense_review_markup(draft["expense_id"], retry=draft.get("status") in {"write_pending", "write_failed"}),
            )
            return
        self.expense_storage.write_active(chat_id, draft)
        await self._prompt_expense_stage(chat_id, draft)

    @staticmethod
    def _get_image(message: dict[str, Any]) -> tuple[str, str] | None:
        photos = message.get("photo") or []
        if photos:
            largest = max(photos, key=lambda photo: photo.get("file_size", 0))
            return largest["file_id"], "receipt.jpg"
        document = message.get("document")
        if document:
            filename = document.get("file_name", "")
            if image_mime_type(filename):
                return document["file_id"], filename
        return None

    async def _process_message(self, message: dict[str, Any]) -> None:
        chat = message.get("chat", {})
        from_user = message.get("from", {})
        chat_id = chat.get("id")
        user_id = from_user.get("id")
        if not isinstance(chat_id, int) or not isinstance(user_id, int):
            return
        if not self._is_authorized(user_id):
            self._notify_unauthorized(user_id, chat_id)
            return

        text = (message.get("text") or "").strip()
        if text in {"❌ Отмена", "/cancel"}:
            try:
                active = self.expense_storage.read_active(chat_id)
            except (OSError, ValueError, json.JSONDecodeError):
                active = None
            if active:
                await self._cancel_expense(chat_id, active)
            else:
                self._send_main_menu(chat_id, "Текущий ввод отменён.")
            return

        menu_actions = {
            "💸 Добавить трату": "expense",
            "🔎 Проверить чек": "review",
            "🔄 Переразобрать чек": "reparse",
            "📋 Главное меню": "menu",
        }
        if text in menu_actions:
            action = menu_actions[text]
            if action == "receipt_help":
                self._send(chat_id, "Пришлите фотографию чека или JPEG/PNG/PDF как файл.")
                return
            if action == "menu":
                self._send_main_menu(chat_id, "Главное меню — выберите действие:")
                return
            if action == "expense":
                await self._start_expense(message, chat_id)
                return
            if action in {"review", "reparse", "retrywrite"}:
                await self._show_receipt_choices(chat_id, action)
                return
            text = f"/{action}"

        if text.startswith("/start"):
            self._send_main_menu(chat_id, f"Бот запущен. Ваш Telegram ID: {user_id}. Выберите действие:")
            return
        if text == "/menu":
            self._send_main_menu(chat_id, "Главное меню — выберите действие:")
            return
        if text == "/expense":
            await self._start_expense(message, chat_id)
            return
        if text.startswith("/id"):
            self._send(chat_id, f"Ваш Telegram ID: {user_id}")
            return
        if text.startswith("/sheetscheck"):
            if not self.settings.google_sheets_spreadsheet_id:
                self._send(chat_id, "Google Sheets пока не настроен: заполните GOOGLE_SHEETS_SPREADSHEET_ID и GOOGLE_SERVICE_ACCOUNT_FILE в .env.")
                return
            try:
                row_count = await asyncio.to_thread(self._sheets_client().check_connection)
                credit_rows = await asyncio.to_thread(self._sheets_client().check_expense_connection)
            except Exception as exc:
                logger.exception("Google Sheets connection check failed")
                self._send(chat_id, f"Не удалось проверить доступ к Google Sheets: {exc}")
                return
            self._send(chat_id, f"Доступ к таблице подтверждён. Листы «Продукты» и «Кредит», заголовки и справочники найдены. Строк на листах: «Продукты» — {row_count}, «Кредит» — {credit_rows}. Ничего не изменено.")
            return
        if text.startswith("/retryexpense"):
            parts = text.split(maxsplit=1)
            if len(parts) != 2 or not parts[1].strip().startswith(f"{chat_id}_"):
                self._send(chat_id, "Использование: /retryexpense <ID вашей траты>")
                return
            expense_id = parts[1].strip()
            try:
                record = self.expense_storage.read_record(expense_id)
            except (ValueError, OSError, json.JSONDecodeError):
                record = None
            if not record or record.get("chat_id") != chat_id or record.get("status") not in {"write_failed", "write_pending"}:
                self._send(chat_id, "Не нашёл траты, ожидающей безопасного повтора записи.")
                return
            await self._write_expense_record(chat_id, record)
            return
        if text.startswith("/review"):
            parts = text.split(maxsplit=1)
            if len(parts) == 1:
                await self._show_receipt_choices(chat_id, "review")
                return
            if not parts[1].strip().startswith(f"{chat_id}_"):
                self._send(chat_id, "Использование: /review <ID вашего чека>, например /review 12345_67")
                return
            receipt_id = parts[1].strip()
            try:
                saved_record = self.storage.read(receipt_id)
                result_path = self.storage.receipt_dir(receipt_id) / "llm-result.json"
                parsed = json.loads(result_path.read_text(encoding="utf-8")) if result_path.is_file() else None
            except (ValueError, OSError, json.JSONDecodeError):
                saved_record, parsed = None, None
            if (
                not saved_record
                or saved_record.get("telegram_chat_id") != chat_id
                or saved_record.get("status") not in {"parse_complete", "review_pending"}
                or not isinstance(parsed, dict)
            ):
                self._send(chat_id, "Не нашёл открытый сохранённый разбор для этого чека.")
                return
            categories = await asyncio.to_thread(load_static_categories, self.settings.categories_path)
            apply_receipt_validation(parsed, {item["name"]: item["calculation_type"] for item in categories})
            saved_record["status"] = "review_pending"
            self.storage.write_json(receipt_id, "receipt.json", saved_record)
            self.storage.write_json(receipt_id, "llm-result.json", parsed)
            self._show_review(chat_id, receipt_id, parsed)
            return
        if text.startswith("/retrywrite"):
            parts = text.split(maxsplit=1)
            if len(parts) == 1:
                await self._show_receipt_choices(chat_id, "retrywrite")
                return
            if not parts[1].strip().startswith(f"{chat_id}_"):
                self._send(chat_id, "Использование: /retrywrite <ID вашего чека>")
                return
            receipt_id = parts[1].strip()
            try:
                record = self.storage.read(receipt_id)
                approved_path = self.storage.receipt_dir(receipt_id) / "approved-result.json"
                approved = json.loads(approved_path.read_text(encoding="utf-8")) if approved_path.is_file() else None
            except (ValueError, OSError, json.JSONDecodeError):
                record, approved = None, None
            if (
                not record
                or record.get("telegram_chat_id") != chat_id
                or record.get("status") not in {"confirmed", "review_pending", "write_failed", "write_pending"}
                or not isinstance(approved, dict)
            ):
                self._send(chat_id, "Не нашёл подтверждённый чек для первой записи или безопасного повтора.")
                return
            await self._write_approved_receipt(chat_id, receipt_id, record, approved)
            return
        if text.startswith("/reparse"):
            parts = text.split(maxsplit=1)
            if len(parts) == 1:
                await self._show_receipt_choices(chat_id, "reparse")
                return
            if not parts[1].strip().startswith(f"{chat_id}_"):
                self._send(chat_id, "Использование: /reparse <ID вашего чека>, например /reparse 12345_67")
                return
            receipt_id = parts[1].strip()
            try:
                saved_record = self.storage.read(receipt_id)
            except ValueError:
                saved_record = None
            if not saved_record or saved_record.get("telegram_chat_id") != chat_id or not saved_record.get("ocr_text"):
                self._send(chat_id, "Не нашёл сохранённый OCR-текст для этого чека.")
                return
            if saved_record.get("status") in {"confirmed", "cancelled", "write_pending", "write_failed", "written"}:
                self._send(chat_id, "Этот чек уже подтверждён, отменён или передан на запись; повторный разбор для него закрыт.")
                return
            await self._parse_saved_receipt(chat_id, receipt_id, saved_record)
            return

        if text and not text.startswith("/"):
            try:
                active_draft = self.expense_storage.read_active(chat_id)
            except (OSError, ValueError, json.JSONDecodeError):
                active_draft = None
            if active_draft and active_draft.get("status") not in {"written", "cancelled"}:
                await self._process_expense_text(chat_id, active_draft, text)
                return

        if text.startswith("/"):
            self._send(chat_id, "Неизвестная команда. Выберите действие в меню или откройте список команд Telegram.", self._main_menu_markup())
            return

        image = self._get_image(message)
        if not image:
            if text:
                self._send(chat_id, "Отправьте фотографию чека или JPEG/PNG/PDF как файл.")
            return

        file_id, filename = image
        mime = image_mime_type(filename)
        if not mime:
            self._send(chat_id, "Поддерживаются JPEG, PNG и одностраничный PDF.")
            return
        receipt_id = self.storage.receipt_id(chat_id, int(message["message_id"]))
        existing = self.storage.read(receipt_id)
        if existing and existing.get("status") in {"ocr_complete", "parse_complete", "review_pending", "confirmed", "cancelled", "write_pending", "write_failed", "written", "parse_failed"}:
            self._send(chat_id, f"Этот чек уже распознан (ID {receipt_id}). Повторный вызов OCR не выполнялся.")
            return

        self._send(chat_id, "Фото чека получено. Выполняю OCR…")
        record: dict[str, Any] = {
            "receipt_id": receipt_id,
            "status": "processing",
            "received_at": datetime.now(timezone.utc).isoformat(),
            "telegram_chat_id": chat_id,
            "telegram_message_id": int(message["message_id"]),
            "telegram_user_id": user_id,
            "filename": filename,
            "ocr_text": None,
            "error": None,
        }
        self.storage.write_json(receipt_id, "receipt.json", record)
        try:
            image_bytes, telegram_filename = await asyncio.to_thread(self._download_file, file_id)
            if not image_bytes:
                raise OcrError("Получен пустой файл")
            if len(image_bytes) > self.settings.max_image_bytes:
                raise OcrError(f"Файл превышает лимит {self.settings.max_image_bytes // (1024 * 1024)} МБ")
            suffix = mime[1]
            record["filename"] = telegram_filename or filename
            self.storage.write_bytes(receipt_id, f"source{suffix}", image_bytes)
            result = await asyncio.to_thread(self.ocr.recognize, image_bytes, mime[0])
            ocr_text = extract_full_text(result)
            if not ocr_text.strip():
                raise OcrError("OCR не нашёл текст на изображении")
            self.storage.write_json(receipt_id, "ocr-response.json", result)
            record.update({"status": "ocr_complete", "ocr_text": ocr_text, "error": None})
            self.storage.write_json(receipt_id, "receipt.json", record)
            self._send(chat_id, f"OCR завершён. Чек {receipt_id}. Распознанный текст:\n\n{ocr_text}")
            await self._parse_saved_receipt(chat_id, receipt_id, record)
        except (HttpRequestError, OcrError, OSError) as exc:
            logger.exception("Receipt OCR failed; receipt_id=%s", receipt_id)
            record.update({"status": "ocr_failed", "error": str(exc)[:1000]})
            self.storage.write_json(receipt_id, "receipt.json", record)
            self._send(chat_id, f"Не удалось распознать чек {receipt_id}: {exc}\nПерешлите фото новым сообщением для повтора.")

    async def _parse_saved_receipt(self, chat_id: int, receipt_id: str, record: dict[str, Any]) -> None:
        self._send(chat_id, f"Разбираю сохранённый OCR-текст чека {receipt_id}…")
        try:
            category_records = await asyncio.to_thread(load_static_categories, self.settings.categories_path)
            categories = [item["name"] for item in category_records]
            response_path = self.storage.receipt_dir(receipt_id) / "llm-response.json"
            parsed = await asyncio.to_thread(self.parser.parse, record["ocr_text"], categories, response_path)
            apply_receipt_validation(parsed, {item["name"]: item["calculation_type"] for item in category_records})
            self.storage.write_json(receipt_id, "llm-result.json", parsed)
            record.update({"status": "review_pending", "error": None})
            self.storage.write_json(receipt_id, "receipt.json", record)
            self._show_review(chat_id, receipt_id, parsed)
        except (CategorySourceError, ParserError, OSError) as exc:
            logger.exception("Receipt parse failed; receipt_id=%s", receipt_id)
            record.update({"status": "parse_failed", "error": str(exc)[:1000]})
            self.storage.write_json(receipt_id, "receipt.json", record)
            self._send(
                chat_id,
                f"OCR есть, но разбор моделью не завершился: {exc}\n"
                f"Если ответ модели получен, он сохранён локально: data/receipts/{receipt_id}/llm-response.json",
            )

    @staticmethod
    def _format_preview(receipt: dict[str, Any]) -> str:
        lines = ["Черновой разбор. Проверьте позиции вручную.", f"Магазин: {receipt['store'] or 'не определён'}"]
        if receipt["receipt_total"] is not None:
            lines.append(f"Итого по чеку: {receipt['receipt_total']}")
        for index, item in enumerate(receipt["items"], start=1):
            quantity = item["quantity"]
            quantity_text = "не определено" if quantity is None else f"{quantity:g} {item['quantity_unit'] or ''}".strip()
            total = "не определена" if item["total"] is None else str(item["total"])
            lines.extend(
                [
                    "",
                    f"{index}. {'⏭ ПРОПУСКАЕТСЯ — ' if item.get('skipped') else ''}{item['product']}",
                    f"   Бренд: {item['brand'] or 'не определён'}; категория: {item['category'] or 'не определена'}",
                    f"   Количество: {quantity_text}; цена: {item['unit_price']} {item['unit_price_unit'] or ''}; итого: {total}",
                    f"   Скидка: {'да' if item['discount'] is True else 'нет' if item['discount'] is False else 'не определена'}",
                ]
            )
            if item["needs_review"]:
                lines.append(f"   ⚠ Проверить: {item['review_reason'] or 'неоднозначные данные'}")
        if receipt["needs_review"]:
            lines.extend(["", f"Требуется проверка: {receipt['review_reason'] or 'есть неоднозначные данные'}"])
        if receipt.get("validation_issues"):
            lines.extend(["", "⚠ Проверка по формулам таблицы:"])
            lines.extend(f"• {issue['message']}" for issue in receipt["validation_issues"])
        lines.extend(["", "Этот результат пока не записывается в Google Sheets."])
        return "\n".join(lines)

    async def run(self) -> None:
        import json

        logger.info("Starting local Telegram long-polling bot; data_dir=%s", self.settings.data_dir)
        try:
            await asyncio.to_thread(self._set_bot_commands)
        except Exception:
            logger.exception("Could not register Telegram command menu; reply keyboard remains available")
        offset: int | None = None
        while True:
            payload: dict[str, Any] = {"timeout": 30, "allowed_updates": ["message", "callback_query"]}
            if offset is not None:
                payload["offset"] = offset
            try:
                updates = await asyncio.to_thread(self._api, "getUpdates", payload)
                for update in updates or []:
                    update_id = update.get("update_id")
                    callback = update.get("callback_query")
                    try:
                        message = update.get("message")
                        if isinstance(message, dict):
                            await self._process_message(message)
                        if isinstance(callback, dict):
                            await self._process_callback(callback)
                    except Exception:
                        logger.exception("Failed to process Telegram update_id=%s", update_id)
                        if isinstance(callback, dict) and callback.get("id"):
                            try:
                                self._api(
                                    "answerCallbackQuery",
                                    {"callback_query_id": callback["id"], "text": "Не удалось выполнить действие. Проверьте бота и повторите."},
                                )
                            except Exception:
                                logger.exception("Failed to acknowledge Telegram callback update_id=%s", update_id)
                    finally:
                        if isinstance(update_id, int):
                            offset = max(offset or 0, update_id + 1)
            except (HttpRequestError, OSError):
                logger.exception("Telegram polling failed; retrying in 3 seconds")
                await asyncio.sleep(3)
