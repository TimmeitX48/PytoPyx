"""Leaving out what a program cannot reach, and nothing else."""

from __future__ import annotations

import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from pytopyx.compilers import build_embed, find_compiler
from pytopyx.depgraph import DependencyGraph
from pytopyx.unused_stdlib import unused_stdlib

STDLIB = Path(sys.base_prefix) / "Lib"
pytestmark = pytest.mark.skipif(
    sys.platform != "win32" or not (STDLIB / "os.py").is_file(),
    reason="needs a Windows installation of Python",
)


def analyse(tmp_path, code, **files):
    (tmp_path / "app.py").write_text(code, encoding="utf-8")
    for name, text in files.items():
        (tmp_path / f"{name}.py").write_text(text, encoding="utf-8")
    graph = DependencyGraph().collect([tmp_path / "app.py"])
    unused, tools = unused_stdlib(graph, STDLIB)
    return {n.name for n in graph.ext_libs} - unused, tools


def test_plain_program(tmp_path):
    kept, tools = analyse(tmp_path, "import json, sys, time")
    assert not kept & {"_hashlib", "_socket", "_decimal", "unicodedata", "select"}
    assert {"unittest", "pydoc", "tkinter"} <= tools


@pytest.mark.parametrize(
    "code, needed",
    [
        ("import hashlib", {"_hashlib"}),
        ("def f():\n    import hmac", {"_hashlib"}),
        ("import socket", {"_socket", "unicodedata"}),
        ("import urllib.request", {"_socket", "_ssl", "_hashlib"}),
        ("import statistics", {"_decimal"}),
        ("import shutil", {"_bz2", "_lzma"}),
        ("import re\nre.compile(r'\\N{DASH}')", {"unicodedata"}),
        ("import json\n'x'.encode('idna')", {"unicodedata"}),
        ("import helper", {"_hashlib"}),
        ("import ast, traceback", {"unicodedata"}),
    ],
)
def test_needed_extension_stays(tmp_path, code, needed):
    kept, _ = analyse(tmp_path, code, helper="import hashlib")
    assert needed <= kept


@pytest.mark.skipif(sys.version_info < (3, 14), reason="as_uri() needs no socket")
@pytest.mark.parametrize(
    "code", ["import pathlib\npathlib.Path('C:/a').as_uri()", "import dbm"]
)
def test_as_uri_keeps_socket(tmp_path, code):
    assert "_socket" in analyse(tmp_path, code)[0]


@pytest.mark.parametrize("name", ["unittest", "tkinter", "pydoc", "doctest"])
def test_imported_tool_stays(tmp_path, name):
    assert name not in analyse(tmp_path, f"def f():\n    import {name}")[1]


@pytest.mark.parametrize(
    "line",
    [
        "importlib.import_module(name)", "__import__(name)", "eval(name)",
        "exec(name)", "breakpoint()", "import timeit", "logging.config.dictConfig(name)",
    ],
)
def test_dynamic_import_keeps_everything(tmp_path, line):
    code = f"import json\ndef f(name, importlib, logging):\n    {line}"
    (tmp_path / "app.py").write_text(code, encoding="utf-8")
    graph = DependencyGraph().collect([tmp_path / "app.py"])
    assert unused_stdlib(graph, STDLIB) == (frozenset(), frozenset())


@pytest.mark.skipif(sys.platform != "win32" or find_compiler() is None, reason="no C compiler")
def test_built_program(tmp_path):
    (tmp_path / "app.py").write_text(
        "import json, logging, re, tempfile\n"
        "logging.warning(re.sub('а+', 'б', 'ааа'))\n"
        "print(json.dumps([1.5]))\n",
        encoding="utf-8",
    )
    out = tmp_path / "dist"
    archive = out / "python{}{}.zip".format(*sys.version_info)
    for full in (True, False, False):  # the last one comes from the cache
        exe = build_embed([tmp_path / "app.py"], out, full_python=full)
        assert (out / "_libs" / "_hashlib.pyd").is_file() is full
        with zipfile.ZipFile(archive) as z:
            assert ("unittest/__init__.pyc" in z.namelist()) is full
        run = subprocess.run([str(exe)], capture_output=True, text=True, timeout=60)
        assert run.stdout.strip() == "[1.5]", run.stderr
