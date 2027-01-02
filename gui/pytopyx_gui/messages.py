"""Texts the Python side shows in the window, in Russian and English."""

from __future__ import annotations

import sys

# key: (Russian, English)
_MESSAGES = {
    "graph": ("Анализ зависимостей", "Resolving dependencies"),
    "translate": ("Трансляция в Cython", "Translating to Cython"),
    "obfuscate": ("Обфускация Python", "Obfuscating Python"),
    "pytest": ("Проверка pytest", "Running pytest"),
    "cythonize": ("Трансляция в C", "Translating to C"),
    "compile": ("Компиляция", "Compiling"),
    "link": ("Компоновка", "Linking"),
    "runtime": ("Подготовка интерпретатора Python", "Preparing the Python interpreter"),
    "ship": ("Копирование зависимостей", "Copying dependencies"),
    "data": ("Копирование ресурсов", "Copying resources"),
    "done": ("Завершение", "Finishing"),
    "checking": ("Проверка изменений", "Checking for changes"),
    "find_compiler": ("Поиск компилятора", "Looking for a compiler"),
    "compiler": ("Компилятор: {name}, {path}", "Compiler: {name}, {path}"),
    "bad_compiler": ("Компилятор не найден: {path}", "Compiler not found: {path}"),
    "unchanged": ("Сборка актуальна: {path}", "Build is up to date: {path}"),
    "built": ("Сборка завершена: {path}", "Build completed: {path}"),
    "stopped": ("Сборка остановлена", "Build stopped"),
    "already_running": ("Сборка уже выполняется", "A build is already running"),
    "not_running": ("Сборка не выполняется", "No build is running"),
    "no_main": ("Точка входа не указана", "No entry point selected"),
    "new_key": ("Создан ключ шифрования: {key}…", "New encryption key: {key}…"),
    "not_a_number": ("{field}: требуется число, получено {value!r}",
                     "{field}: expected a number, got {value!r}"),
    "no_modules": ("В каталоге нет файлов .py: {path}", "No .py files in {path}"),
    "no_speed": ("Не удалось составить отчёт о скорости: {error}",
                 "Could not make the speed report: {error}"),
    "no_program": ("Программа не найдена: {path}", "Program not found: {path}"),
    "not_started": ("Не удалось запустить программу: {error}",
                    "Could not start the program: {error}"),
    "no_output": ("Каталог не существует: {path}", "The folder does not exist: {path}"),
    "not_saved": ("Не удалось сохранить параметры: {error}",
                  "Could not save the settings: {error}"),
    "no_window": ("Окно недоступно: не найден appkit.pyd для этой версии Python",
                  "No window: appkit.pyd for this Python version was not found"),
    "commands": ("Команды: build, open, version, quit",
                 "Commands: build, open, version, quit"),
}

_language = "ru"


def system_language() -> str:
    """``ru`` on a Russian Windows, otherwise ``en``."""
    if sys.platform != "win32":
        return "en"
    import ctypes

    primary = ctypes.windll.kernel32.GetUserDefaultUILanguage() & 0x3FF
    return "ru" if primary == 0x19 else "en"


def set_language(language: str) -> None:
    global _language
    _language = "en" if language == "en" else "ru"


def tr(key: str, /, **values: object) -> str:
    return _MESSAGES[key][_language == "en"].format(**values)
