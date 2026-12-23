"""API для JavaScript-клиента.

Публичные методы классов, переданных в pywebview через js_api, становятся
доступными в JS через window.pywebview.api.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)


class Api:
    """Методы, вызываемые из frontend-приложения."""

    def __init__(self) -> None:
        self._last_path: Path | None = None

    def open_file(self) -> dict:
        """Открывает нативный диалог выбора файла и возвращает его содержание.

        Returns:
            dict: {"ok": True, "name": str, "path": str, "content": str}
                  или {"ok": False, "error": str} при отмене/ошибке.
        """
        try:
            import webview

            windows = getattr(webview, "windows", None)
            if not windows:
                raise RuntimeError("Окно webview не инициализировано")

            window = windows[0]
            result = window.create_file_dialog(
                webview.OPEN_DIALOG,
                file_types=("JSON files (*.json)", "All files (*.*)"),
                allow_multiple=False,
            )
            if not result:
                logger.info("Открытие файла отменено пользователем")
                return {"ok": False, "canceled": True}

            selected = result[0] if isinstance(result, (list, tuple)) else result
            path = Path(selected)
            content = path.read_text(encoding="utf-8")
            self._last_path = path
            logger.info("Файл успешно открыт: %s", path)
            return {"ok": True, "name": path.name, "path": str(path), "content": content}
        except Exception as exc:  # noqa: BLE001
            logger.exception("Не удалось открыть файл")
            return {"ok": False, "error": str(exc)}

    def validate_json(self, text: str) -> dict:
        """Проверяет, является ли переданная строка корректным JSON.

        Args:
            text: Строка с предполагаемым JSON.

        Returns:
            dict: {"valid": bool, ...}
                При валидности: {"valid": True}
                При ошибке: {"valid": False, "message": str, "line": int,
                             "column": int}
        """
        try:
            json.loads(text)
            return {"valid": True}
        except json.JSONDecodeError as exc:
            logger.warning("Невалидный JSON: %s", exc)
            line, column = self._line_column(text, exc.pos)
            return {
                "valid": False,
                "message": exc.msg,
                "line": line,
                "column": column,
                "pos": exc.pos,
            }

    @staticmethod
    def _line_column(text: str, pos: int) -> tuple[int, int]:
        """Переводит абсолютный индекс ошибки в (строка, колонка) в 1-ичной нумерации."""
        start = text.rfind("\n", 0, pos)
        line = text.count("\n", 0, pos) + 1
        column = pos - start  # rfind вернёт -1, если переносов нет: pos - (-1)
        return line, column
