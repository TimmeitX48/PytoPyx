"""Точка инициализации pywebview: создание окна и подключение API."""

from __future__ import annotations

import logging
import sys
from pathlib import Path

import webview

from .api import Api

logger = logging.getLogger(__name__)

DEFAULT_WIDTH = 1280
DEFAULT_HEIGHT = 820


def setup_logging(level: int = logging.INFO) -> None:
    """Настраивает корневой логгер в поток stderr."""
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )


def _module_dir() -> Path | None:
    """Каталог текущего модуля.

    ``None`` в собранном ``--embed`` exe, где модуль скомпилирован внутрь
    исполняемого файла и атрибута ``__file__`` не существует.
    """
    mod = sys.modules.get(__name__)
    file = getattr(mod, "__file__", None)
    return Path(file).resolve().parent if file else None


def build_frontend_url() -> str:
    """Возвращает URL главной страницы frontend.

    В собранном c ``--pack-assets`` exe frontend лежит в GPAK-архиве и отдаётся
    через ``_pytopyx_assets`` (loopback-HTTP над assetsrv.dll либо file:// из
    распакованных paks). Иначе frontend ищется рядом с исполняемым файлом как
    ``<dir exe>/frontend``, а при запуске из исходников — рядом с модулем
    (``demo/json-viewer/frontend``).
    """
    try:
        import _pytopyx_assets
    except ImportError:
        _pytopyx_assets = None
    if _pytopyx_assets is not None:
        base = _pytopyx_assets.start()
        if _pytopyx_assets.active():
            return _pytopyx_assets.url("/frontend/index.html")
        raise FileNotFoundError(f"Ассеты недоступны: {base}")
    module_dir = _module_dir()
    candidates = [
        Path(sys.executable).resolve().parent,
        module_dir.parent if module_dir else None,
    ]
    for base in candidates:
        if base is None:
            continue
        index = base / "frontend" / "index.html"
        if index.is_file():
            return str(index)
    raise FileNotFoundError("Файл интерфейса не найден: frontend/index.html")


def main() -> None:
    """Запускает десктопное окно приложения."""
    setup_logging()
    logger.info("Инициализация JSON Viewer")

    api = Api()
    window = webview.create_window(
        "JSON Viewer",
        url=build_frontend_url(),
        js_api=api,
        width=DEFAULT_WIDTH,
        height=DEFAULT_HEIGHT,
        min_size=(900, 600),
        background_color="#0f1115",
    )

    webview.start(debug=False)
    logger.info("Приложение закрыто")


if __name__ == "__main__":
    main()
