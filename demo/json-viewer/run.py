"""Точка входа приложения.

Запуск: python run.py
Сборка standalone exe: python -m pytopyx embed demo/json-viewer/run.py -o dist --data demo/json-viewer/frontend --exe-name json-viewer --windowed --pack-assets --vpk-key "YOUR_SECRET_KEY"
"""

import clr  # noqa: F401  # pythonnet: pywebview's Windows backends need the
# .NET runtime; a plain top-level import also lets PytoPyx's embed
# auto-collector discover the whole pythonnet chain.

from src.main import main

main()