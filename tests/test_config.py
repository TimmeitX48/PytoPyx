"""Tests for the JSON config (cdef extern / cimport prelude)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from pytopyx.config import Config, ConfigError
from pytopyx.translator import Translator


def test_render_extern_headers():
    cfg = Config(
        extern_blocks=[("math.h", ["double sin(double x)", "double cos(double x)"])]
    )
    out = cfg.render_prelude()
    assert 'cdef extern from "math.h":' in out
    assert "    double sin(double x)" in out


def test_render_cimport_lines():
    cfg = Config(cimport_lines=["libc.math cimport sin", "some.pxd"])
    out = cfg.render_prelude()
    assert "libc.math cimport sin" in out


def test_empty_config_renders_nothing():
    assert Config.empty().render_prelude() == ""


def test_from_file(tmp_path):
    p = tmp_path / "ext.json"
    p.write_text(
        json.dumps(
            {
                "cimport": ["libc.math cimport sin"],
                "extern_headers": [
                    {"header": "math.h", "declarations": ["double sin(double x)"]}
                ],
            }
        ),
        encoding="utf-8",
    )
    cfg = Config.from_file(p)
    assert cfg.cimport_lines == ["libc.math cimport sin"]
    assert cfg.extern_blocks == [("math.h", ["double sin(double x)"])]


def test_from_file_missing(tmp_path):
    with pytest.raises(ConfigError):
        Config.from_file(tmp_path / "nope.json")


def test_from_file_invalid_json(tmp_path):
    p = tmp_path / "bad.json"
    p.write_text("{ not json", encoding="utf-8")
    with pytest.raises(ConfigError):
        Config.from_file(p)


def test_prelude_prepended_in_output(tmp_path):
    src = tmp_path / "app.py"
    src.write_text("def f(x):\n    return x + 1\n", encoding="utf-8")
    cfg = Config(extern_blocks=[("math.h", ["double sin(double x)"])])
    t = Translator()
    t.translate(src, config=cfg)
    # Compiler directives only count on the very first lines.
    directives, first = t.result_source.splitlines()[:2]
    assert directives.startswith("# cython:")
    assert first == 'cdef extern from "math.h":'


def test_prelude_absent_without_config(tmp_path):
    src = tmp_path / "app.py"
    src.write_text("def f(x):\n    return x + 1\n", encoding="utf-8")
    t = Translator()
    t.translate(src)
    assert 'cdef extern' not in t.result_source
