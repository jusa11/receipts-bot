from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any


class ReceiptStorage:
    def __init__(self, root: Path) -> None:
        self.root = root / "receipts"
        self.root.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def receipt_id(chat_id: int, message_id: int) -> str:
        return f"{chat_id}_{message_id}"

    def receipt_dir(self, receipt_id: str) -> Path:
        if not re.fullmatch(r"-?\d+_\d+", receipt_id):
            raise ValueError("Недопустимый ID чека")
        return self.root / receipt_id

    def read(self, receipt_id: str) -> dict[str, Any] | None:
        path = self.receipt_dir(receipt_id) / "receipt.json"
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def list_for_chat(self, chat_id: int) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        if not self.root.exists():
            return records
        for folder in self.root.iterdir():
            if not folder.is_dir() or not re.fullmatch(r"-?\d+_\d+", folder.name):
                continue
            path = folder / "receipt.json"
            if not path.is_file():
                continue
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(record, dict) and record.get("telegram_chat_id") == chat_id:
                record.setdefault("receipt_id", folder.name)
                records.append(record)
        records.sort(key=lambda item: str(item.get("received_at", "")), reverse=True)
        return records

    def write_json(self, receipt_id: str, filename: str, value: Any) -> None:
        folder = self.receipt_dir(receipt_id)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / filename
        fd, temporary = tempfile.mkstemp(prefix=f".{filename}.", dir=folder)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                json.dump(value, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def write_bytes(self, receipt_id: str, filename: str, value: bytes) -> None:
        folder = self.receipt_dir(receipt_id)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / filename
        fd, temporary = tempfile.mkstemp(prefix=f".{filename}.", dir=folder)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(value)
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


class ExpenseStorage:
    """Persists the single active expense wizard and confirmed expense records."""

    def __init__(self, root: Path) -> None:
        self.root = root / "expenses"
        self.root.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _validate_id(expense_id: str) -> None:
        if not re.fullmatch(r"-?\d+_\d+", expense_id):
            raise ValueError("Недопустимый ID траты")

    def active_path(self, chat_id: int) -> Path:
        if not isinstance(chat_id, int):
            raise ValueError("Недопустимый ID чата")
        return self.root / f"active_{chat_id}.json"

    def read_active(self, chat_id: int) -> dict[str, Any] | None:
        path = self.active_path(chat_id)
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def write_active(self, chat_id: int, value: Any) -> None:
        path = self.active_path(chat_id)
        self._write(path, value)

    def clear_active(self, chat_id: int) -> None:
        path = self.active_path(chat_id)
        if path.exists():
            path.unlink()

    def record_path(self, expense_id: str) -> Path:
        self._validate_id(expense_id)
        return self.root / f"{expense_id}.json"

    def read_record(self, expense_id: str) -> dict[str, Any] | None:
        path = self.record_path(expense_id)
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def write_record(self, expense_id: str, value: Any) -> None:
        self._write(self.record_path(expense_id), value)

    def delete_record(self, expense_id: str) -> None:
        path = self.record_path(expense_id)
        if path.exists():
            path.unlink()

    @staticmethod
    def _write(path: Path, value: Any) -> None:
        fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                json.dump(value, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
