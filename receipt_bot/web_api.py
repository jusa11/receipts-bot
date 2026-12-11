from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import math
import time
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, File, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .business_validation import apply_receipt_validation, strip_validation_metadata
from .categories import load_static_categories
from .config import Settings, load_allowed_telegram_user_ids
from .google_sheets import GoogleSheetsError
from .ocr import OcrError, extract_full_text, image_mime_type
from .parser import ParserError
from .telegram import TelegramBot

logger = logging.getLogger(__name__)
SESSION_COOKIE = "receipt_web_session"
SESSION_SECONDS = 14 * 24 * 60 * 60


class LoginRequest(BaseModel):
    password: str


class ExpenseRequest(BaseModel):
    month: str = Field(min_length=1, max_length=80)
    day: date
    week: str = Field(min_length=1, max_length=80)
    article: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=200)
    amount: Decimal = Field(gt=0, le=1_000_000_000)
    person: str = Field(min_length=1, max_length=100)
    author: str = Field(min_length=1, max_length=100)
    note: str = Field(default="", max_length=1000)


def create_app(settings: Settings, bot: TelegramBot) -> FastAPI:
    app = FastAPI(title="Grocery receipts", docs_url=None, redoc_url=None)
    def owner_id() -> int:
        try:
            allowed = sorted(load_allowed_telegram_user_ids())
        except (OSError, ValueError):
            logger.exception("Cannot read Telegram allowlist for web session")
            allowed = []
        if not allowed:
            raise HTTPException(503, "Добавьте Telegram ID в ALLOWED_TELEGRAM_USER_IDS в .env")
        return allowed[0]

    def session_signature(expiry: int) -> str:
        key = hmac.new(
            settings.telegram_bot_token.encode("utf-8"),
            f"receipt-web:{settings.web_password}".encode("utf-8"),
            hashlib.sha256,
        ).digest()
        message = f"receipt-web:{expiry}".encode("ascii")
        return hmac.new(key, message, hashlib.sha256).hexdigest()

    def require_session(request: Request) -> int:
        if not settings.web_password:
            raise HTTPException(503, "Задайте WEB_PASSWORD в .env и перезапустите приложение")
        raw = request.cookies.get(SESSION_COOKIE, "")
        try:
            expiry_text, supplied = raw.split(".", 1)
            expiry = int(expiry_text)
        except (ValueError, TypeError):
            raise HTTPException(401, "Требуется вход") from None
        if expiry < int(time.time()) or not hmac.compare_digest(supplied, session_signature(expiry)):
            raise HTTPException(401, "Сессия истекла; войдите снова")
        return owner_id()

    def get_sheets():
        try:
            return bot._sheets_client()
        except GoogleSheetsError as exc:
            raise HTTPException(503, str(exc)) from exc

    def receipt_data(receipt_id: str, user_id: int) -> dict[str, Any]:
        try:
            record = bot.storage.read(receipt_id)
        except (ValueError, OSError, json.JSONDecodeError):
            record = None
        if not record or record.get("telegram_chat_id") != user_id:
            raise HTTPException(404, "Чек не найден")
        folder = bot.storage.receipt_dir(receipt_id)
        parsed_path = folder / "llm-result.json"
        parsed = json.loads(parsed_path.read_text(encoding="utf-8")) if parsed_path.is_file() else None
        return {"record": record, "parsed": parsed}

    @app.get("/api/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/api/login")
    async def login(body: LoginRequest, response: Response) -> dict[str, bool]:
        if not settings.web_password:
            raise HTTPException(503, "Задайте WEB_PASSWORD в .env и перезапустите приложение")
        if not hmac.compare_digest(body.password.encode("utf-8"), settings.web_password.encode("utf-8")):
            raise HTTPException(401, "Неверный пароль")
        expiry = int(time.time()) + SESSION_SECONDS
        response.set_cookie(
            SESSION_COOKIE,
            f"{expiry}.{session_signature(expiry)}",
            max_age=SESSION_SECONDS,
            httponly=True,
            secure=False,
            samesite="strict",
            path="/",
        )
        return {"ok": True}

    @app.post("/api/logout")
    async def logout(response: Response) -> dict[str, bool]:
        response.delete_cookie(SESSION_COOKIE, path="/")
        return {"ok": True}

    @app.get("/api/me")
    async def me(user_id: int = Depends(require_session)) -> dict[str, int]:
        return {"telegram_user_id": user_id}

    @app.get("/api/options")
    async def options(user_id: int = Depends(require_session)) -> dict[str, Any]:
        del user_id
        try:
            expense_options = await asyncio.to_thread(get_sheets().read_expense_options)
            category_records = await asyncio.to_thread(load_static_categories, settings.categories_path)
        except Exception as exc:
            logger.exception("Could not load web form options")
            raise HTTPException(502, f"Не удалось загрузить справочники: {exc}") from exc
        return {"expenses": expense_options, "categories": [item["name"] for item in category_records]}

    @app.get("/api/receipts")
    async def list_receipts(user_id: int = Depends(require_session)) -> list[dict[str, Any]]:
        result = []
        for record in bot.storage.list_for_chat(user_id):
            item = {"record": record, "parsed": None}
            try:
                path = bot.storage.receipt_dir(record["receipt_id"]) / "llm-result.json"
                if path.is_file():
                    item["parsed"] = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError, json.JSONDecodeError):
                pass
            result.append(item)
        return result

    @app.post("/api/receipts")
    async def upload_receipt(
        file: UploadFile = File(...), user_id: int = Depends(require_session)
    ) -> dict[str, Any]:
        filename = Path(file.filename or "receipt").name
        mime = image_mime_type(filename)
        if not mime:
            raise HTTPException(415, "Поддерживаются JPEG, PNG и одностраничный PDF")
        image = await file.read(settings.max_image_bytes + 1)
        await file.close()
        if not image:
            raise HTTPException(400, "Файл пуст")
        if len(image) > settings.max_image_bytes:
            raise HTTPException(413, "Файл превышает настроенный лимит размера")

        receipt_id = bot.storage.receipt_id(user_id, time.time_ns())
        record: dict[str, Any] = {
            "receipt_id": receipt_id,
            "status": "processing",
            "received_at": datetime.now(timezone.utc).isoformat(),
            "telegram_chat_id": user_id,
            "telegram_user_id": user_id,
            "source": "web",
            "filename": filename,
            "ocr_text": None,
            "error": None,
        }
        bot.storage.write_json(receipt_id, "receipt.json", record)
        bot.storage.write_bytes(receipt_id, f"source{mime[1]}", image)
        try:
            ocr_result = await asyncio.to_thread(bot.ocr.recognize, image, mime[0])
            ocr_text = extract_full_text(ocr_result)
            if not ocr_text.strip():
                raise OcrError("OCR не нашёл текст на изображении")
            bot.storage.write_json(receipt_id, "ocr-response.json", ocr_result)
            record.update({"status": "ocr_complete", "ocr_text": ocr_text})
            bot.storage.write_json(receipt_id, "receipt.json", record)
            category_records = await asyncio.to_thread(load_static_categories, settings.categories_path)
            categories = [item["name"] for item in category_records]
            response_path = bot.storage.receipt_dir(receipt_id) / "llm-response.json"
            parsed = await asyncio.to_thread(bot.parser.parse, ocr_text, categories, response_path)
            apply_receipt_validation(parsed, {item["name"]: item["calculation_type"] for item in category_records})
            bot.storage.write_json(receipt_id, "llm-result.json", parsed)
            record.update({"status": "review_pending", "error": None})
            bot.storage.write_json(receipt_id, "receipt.json", record)
            return {"record": record, "parsed": parsed}
        except Exception as exc:
            logger.exception("Web receipt processing failed; receipt_id=%s", receipt_id)
            failed_status = "ocr_failed" if record.get("status") == "processing" else "parse_failed"
            record.update({"status": failed_status, "error": str(exc)[:1000]})
            bot.storage.write_json(receipt_id, "receipt.json", record)
            raise HTTPException(502, f"Не удалось обработать чек: {exc}") from exc

    @app.get("/api/receipts/{receipt_id}")
    async def get_receipt(receipt_id: str, user_id: int = Depends(require_session)) -> dict[str, Any]:
        return receipt_data(receipt_id, user_id)

    @app.post("/api/receipts/{receipt_id}/reparse")
    async def reparse_receipt(receipt_id: str, user_id: int = Depends(require_session)) -> dict[str, Any]:
        data = receipt_data(receipt_id, user_id)
        record = data["record"]
        if not record.get("ocr_text") or record.get("status") in {
            "confirmed", "cancelled", "write_pending", "write_failed", "written"
        }:
            raise HTTPException(409, "Для этого чека повторный разбор недоступен")
        categories = await asyncio.to_thread(load_static_categories, settings.categories_path)
        try:
            response_path = bot.storage.receipt_dir(receipt_id) / "llm-response.json"
            parsed = await asyncio.to_thread(
                bot.parser.parse,
                record["ocr_text"],
                [item["name"] for item in categories],
                response_path,
            )
        except Exception as exc:
            logger.exception("Web receipt reparse failed; receipt_id=%s", receipt_id)
            record.update({"status": "parse_failed", "error": str(exc)[:1000]})
            bot.storage.write_json(receipt_id, "receipt.json", record)
            raise HTTPException(502, f"Повторный разбор не удался: {exc}") from exc
        apply_receipt_validation(parsed, {item["name"]: item["calculation_type"] for item in categories})
        bot.storage.write_json(receipt_id, "llm-result.json", parsed)
        record.update({"status": "review_pending", "error": None})
        bot.storage.write_json(receipt_id, "receipt.json", record)
        return {"record": record, "parsed": parsed}

    @app.post("/api/receipts/{receipt_id}/cancel")
    async def cancel_receipt(receipt_id: str, user_id: int = Depends(require_session)) -> dict[str, Any]:
        data = receipt_data(receipt_id, user_id)
        record = data["record"]
        if record.get("status") in {"written", "write_pending", "confirmed"}:
            raise HTTPException(409, "Чек уже подтверждён для записи и не может быть отменён")
        record.update({"status": "cancelled", "cancelled_at": datetime.now(timezone.utc).isoformat()})
        bot.storage.write_json(receipt_id, "receipt.json", record)
        return {"record": record, "parsed": data["parsed"]}

    @app.patch("/api/receipts/{receipt_id}/items/{item_index}")
    async def edit_receipt_item(
        receipt_id: str,
        item_index: int,
        changes: dict[str, Any],
        user_id: int = Depends(require_session),
    ) -> dict[str, Any]:
        data = receipt_data(receipt_id, user_id)
        parsed = data["parsed"]
        if not isinstance(parsed, dict) or data["record"].get("status") != "review_pending":
            raise HTTPException(409, "Этот чек сейчас нельзя редактировать")
        items = parsed.get("items", [])
        if not 0 <= item_index < len(items):
            raise HTTPException(404, "Позиция не найдена")
        editable = {"product", "brand", "category", "quantity", "quantity_unit", "unit_price", "unit_price_unit", "total", "discount", "skipped"}
        if not changes or set(changes) - editable:
            raise HTTPException(400, "Переданы неизвестные поля")
        category_records = await asyncio.to_thread(load_static_categories, settings.categories_path)
        valid_categories = {item["name"] for item in category_records}
        item = items[item_index]
        for key, value in changes.items():
            if key == "category":
                if value in (None, ""):
                    item[key] = None
                elif value not in valid_categories:
                    raise HTTPException(422, "Категории нет в справочнике")
                else:
                    item[key] = value
            elif key in {"quantity", "unit_price", "total"}:
                if value in (None, ""):
                    item[key] = None
                elif isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                    raise HTTPException(422, f"Поле {key} должно быть неотрицательным числом")
                else:
                    item[key] = value
            elif key == "discount":
                if value is not True and value is not False and value is not None:
                    raise HTTPException(422, "Скидка должна быть да, нет или не определена")
                item[key] = value
            elif key == "skipped":
                if not isinstance(value, bool):
                    raise HTTPException(422, "Пропуск позиции должен быть логическим значением")
                item[key] = value
            elif key in {"product", "brand"}:
                if value is not None and not isinstance(value, str):
                    raise HTTPException(422, f"Поле {key} должно быть текстом")
                if key == "product" and (not isinstance(value, str) or not value.strip()):
                    raise HTTPException(422, "Название товара не может быть пустым")
                item[key] = value.strip() if isinstance(value, str) else None
            elif key in {"quantity_unit", "unit_price_unit"}:
                allowed_units = {"кг", "г", "шт", "упак", "л", "мл", None, ""}
                if value is not None and not isinstance(value, str):
                    raise HTTPException(422, "Неизвестная единица измерения")
                if value not in allowed_units:
                    raise HTTPException(422, "Неизвестная единица измерения")
                item[key] = value or None
        TelegramBot._mark_item_review(item)
        apply_receipt_validation(parsed, {item["name"]: item["calculation_type"] for item in category_records})
        bot.storage.write_json(receipt_id, "llm-result.json", parsed)
        return {"record": data["record"], "parsed": parsed}

    @app.post("/api/receipts/{receipt_id}/confirm")
    async def confirm_receipt(receipt_id: str, user_id: int = Depends(require_session)) -> dict[str, Any]:
        data = receipt_data(receipt_id, user_id)
        record, parsed = data["record"], data["parsed"]
        if record.get("status") == "written":
            return data
        if record.get("status") not in {"review_pending", "write_failed", "write_pending"} or not isinstance(parsed, dict):
            raise HTTPException(409, "Чек не готов к подтверждению")
        approved = strip_validation_metadata(parsed)
        if not approved["items"]:
            raise HTTPException(422, "Нельзя записать чек без товарных позиций")
        bot.storage.write_json(receipt_id, "approved-result.json", approved)
        record.update({"status": "write_pending", "error": None})
        bot.storage.write_json(receipt_id, "receipt.json", record)
        return await _write_receipt(bot, settings, receipt_id, record, approved)

    @app.post("/api/receipts/{receipt_id}/retry")
    async def retry_receipt(receipt_id: str, user_id: int = Depends(require_session)) -> dict[str, Any]:
        data = receipt_data(receipt_id, user_id)
        record = data["record"]
        if record.get("status") == "written":
            return data
        if record.get("status") not in {"write_failed", "write_pending"}:
            raise HTTPException(409, "Для этого чека нет ожидающей записи")
        path = bot.storage.receipt_dir(receipt_id) / "approved-result.json"
        if not path.is_file():
            raise HTTPException(409, "Нет подтверждённых данных чека")
        approved = json.loads(path.read_text(encoding="utf-8"))
        return await _write_receipt(bot, settings, receipt_id, record, approved)

    @app.get("/api/expenses")
    async def list_expenses(user_id: int = Depends(require_session)) -> list[dict[str, Any]]:
        records = []
        for path in bot.expense_storage.root.glob("*.json"):
            if path.name.startswith("active_"):
                continue
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(record, dict) and record.get("chat_id") == user_id:
                records.append(record)
        records.sort(key=lambda item: str(item.get("expense_id", "")), reverse=True)
        return records[:100]

    @app.post("/api/expenses/preview")
    async def preview_expense(body: ExpenseRequest, user_id: int = Depends(require_session)) -> dict[str, Any]:
        try:
            allowed = await asyncio.to_thread(get_sheets().read_expense_options)
        except Exception as exc:
            logger.exception("Could not load expense options for preview")
            raise HTTPException(502, f"Не удалось проверить справочник: {exc}") from exc
        values = body.model_dump()
        for field in ("month", "week", "article", "person", "author"):
            if values[field] not in allowed[field]:
                raise HTTPException(422, f"Значение поля {field} отсутствует в справочнике")
        expense_id = bot.storage.receipt_id(user_id, time.time_ns())
        record = {
            **values,
            "day_serial": TelegramBot._date_serial(body.day),
            "day": body.day.isoformat(),
            "amount": float(body.amount),
            "expense_id": expense_id,
            "chat_id": user_id,
            "source": "web",
            "status": "draft",
        }
        return record

    @app.post("/api/expenses/{expense_id}/confirm")
    async def confirm_expense(
        expense_id: str,
        body: ExpenseRequest,
        user_id: int = Depends(require_session),
    ) -> dict[str, Any]:
        if not expense_id.startswith(f"{user_id}_"):
            raise HTTPException(404, "Черновик траты не найден")
        try:
            record = bot.expense_storage.read_record(expense_id)
        except (OSError, ValueError, json.JSONDecodeError):
            record = None
        if record and record.get("chat_id") != user_id:
            raise HTTPException(404, "Черновик траты не найден")
        if record and record.get("status") == "written":
            return record
        if record and record.get("status") not in {"write_failed", "write_pending", "draft"}:
            raise HTTPException(409, "Черновик уже обрабатывается; используйте повтор записи при ошибке")
        try:
            allowed = await asyncio.to_thread(get_sheets().read_expense_options)
        except Exception as exc:
            raise HTTPException(502, f"Не удалось проверить справочник: {exc}") from exc
        values = body.model_dump()
        for field in ("month", "week", "article", "person", "author"):
            if values[field] not in allowed[field]:
                raise HTTPException(422, f"Значение поля {field} отсутствует в справочнике")
        if record is None:
            record = {
                **values,
                "day_serial": TelegramBot._date_serial(body.day),
                "day": body.day.isoformat(),
                "amount": float(body.amount),
                "expense_id": expense_id,
                "chat_id": user_id,
                "source": "web",
                "status": "draft",
            }
        record["status"] = "write_pending"
        bot.expense_storage.write_record(expense_id, record)
        try:
            result = await asyncio.to_thread(get_sheets().write_expense, expense_id, record)
        except Exception as exc:
            logger.exception("Web expense write failed; expense_id=%s", expense_id)
            record.update({"status": "write_failed", "error": str(exc)[:1000]})
            bot.expense_storage.write_record(expense_id, record)
            raise HTTPException(502, f"Трата не записана, её можно безопасно повторить: {exc}") from exc
        record.update({"status": "written", "written_at": datetime.now(timezone.utc).isoformat(), "sheet_rows": list(result.rows), "error": None})
        bot.expense_storage.write_record(expense_id, record)
        return record

    @app.delete("/api/expenses/{expense_id}")
    async def cancel_expense(expense_id: str, user_id: int = Depends(require_session)) -> dict[str, bool]:
        try:
            record = bot.expense_storage.read_record(expense_id)
        except (OSError, ValueError, json.JSONDecodeError):
            record = None
        if not record or record.get("chat_id") != user_id:
            raise HTTPException(404, "Черновик траты не найден")
        if record.get("status") != "draft":
            raise HTTPException(409, "Можно отменить только неподтверждённый черновик")
        bot.expense_storage.delete_record(expense_id)
        return {"ok": True}

    @app.post("/api/expenses/{expense_id}/retry")
    async def retry_expense(expense_id: str, user_id: int = Depends(require_session)) -> dict[str, Any]:
        try:
            record = bot.expense_storage.read_record(expense_id)
        except (OSError, ValueError, json.JSONDecodeError):
            record = None
        if not record or record.get("chat_id") != user_id or record.get("status") not in {"write_failed", "write_pending"}:
            raise HTTPException(404, "Ожидающая запись траты не найдена")
        try:
            result = await asyncio.to_thread(get_sheets().write_expense, expense_id, record)
        except Exception as exc:
            logger.exception("Web expense retry failed; expense_id=%s", expense_id)
            record.update({"status": "write_failed", "error": str(exc)[:1000]})
            bot.expense_storage.write_record(expense_id, record)
            raise HTTPException(502, f"Не удалось повторить запись: {exc}") from exc
        record.update({"status": "written", "written_at": datetime.now(timezone.utc).isoformat(), "sheet_rows": list(result.rows), "error": None})
        bot.expense_storage.write_record(expense_id, record)
        return record

    dist = Path(__file__).resolve().parent.parent / "web" / "dist"
    assets = dist / "assets"
    if assets.is_dir():
        app.mount("/assets", StaticFiles(directory=assets), name="web-assets")

    @app.get("/{path:path}", include_in_schema=False)
    async def web_app(path: str) -> Response:
        del path
        index = dist / "index.html"
        if not index.is_file():
            raise HTTPException(404, "Веб-интерфейс не собран")
        return FileResponse(index)

    return app


async def _write_receipt(
    bot: TelegramBot,
    settings: Settings,
    receipt_id: str,
    record: dict[str, Any],
    approved: dict[str, Any],
) -> dict[str, Any]:
    try:
        categories = await asyncio.to_thread(load_static_categories, settings.categories_path)
        category_types = {item["name"]: item["calculation_type"] for item in categories}
        result = await asyncio.to_thread(bot._sheets_client().write_receipt, receipt_id, approved, category_types)
    except Exception as exc:
        logger.exception("Web Google Sheets receipt write failed; receipt_id=%s", receipt_id)
        record.update({"status": "write_failed", "error": str(exc)[:1000]})
        bot.storage.write_json(receipt_id, "receipt.json", record)
        raise HTTPException(502, f"Чек не записан, его можно безопасно повторить: {exc}") from exc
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
    bot.storage.write_json(receipt_id, "receipt.json", record)
    return {"record": record, "parsed": approved}
