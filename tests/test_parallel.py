"""Which loops ``--parallel`` shares among threads, and which it leaves alone."""

from __future__ import annotations

from pathlib import Path

import pytest

from pytopyx.compilers.discovery import Compiler, CompilerError
from pytopyx.compilers.embed import build, cache, cc
from pytopyx.translator import Translator


def translate(tmp_path, body, args="p, q, n", **options):
    path = tmp_path / "mod.py"
    path.write_text(f"import math\nimport numpy as np\ndef f({args}):\n" + "".join(
        f"    {line}\n" for line in body.splitlines()), encoding="utf-8")
    options.setdefault("parallel", True)
    translator = Translator(cross_module=False, **options)
    translator.translate(path)
    return translator.result_source


SHARED = {
    "rows": "for i in range(len(p)):\n    x = p[i, 0] * 2.0\n    p[i, 1] = x + p[i, 0]",
    "other array": "for i in range(1, len(p) - 1):\n    for j in range(3):\n"
                   "        q[i, j] = p[i - 1, j] + p[i + 1, j] * 0.5",
    "sum inside": "for i in range(len(p)):\n    s = 0.0\n    for j in range(len(p)):\n"
                  "        s += p[j, 0] * p[i, 1]\n    q[i, 0] = s",
    "counter": "hits = 0\nfor i in range(len(p)):\n    if p[i, 0] * 2.0 > p[i, 1]:\n"
               "        hits += 1\nreturn hits",
    "math": "for i in range(len(p)):\n    q[i, 0] = math.sqrt(p[i, 0]) / p[i, 1]",
    "steps": "for t in range(n):\n    for i in range(len(p)):\n        p[i, 0] += p[i, 1] * 0.1",
}
ALONE = {
    "float sum": "s = 0.0\nfor i in range(len(p)):\n    s += p[i, 0] * p[i, 1]\nreturn s",
    "minimum": "s = 1e9\nfor i in range(len(p)):\n    if p[i, 0] * 2.0 < s:\n"
               "        s = p[i, 0] * 2.0\nreturn s",
    "neighbour": "for i in range(1, len(p)):\n    p[i, 0] = p[i - 1, 0] * 0.5 + p[i, 1]",
    "one element": "for i in range(len(p)):\n    p[0, 0] = p[i, 1] * 0.5 + p[i, 0]",
    "value kept": "x = p[0, 0] * 2.0\nfor i in range(len(p)):\n    if p[i, 0] * 2.0 > 1.0:\n"
                  "        x = p[i, 0] * 3.0\n    q[i, 0] = x * 0.5",
    "value used later": "x = 0.0\nfor i in range(len(p)):\n    x = p[i, 1] * 2.0\n"
                        "    q[i, 0] = x * 0.5\nreturn x",
    "break": "for i in range(len(p)):\n    if p[i, 0] * 2.0 > 1.0:\n        break\n"
             "    q[i, 0] = p[i, 1] * 0.5",
    "return": "for i in range(len(p)):\n    if p[i, 0] * 2.0 > 1.0:\n        return 1\n"
              "    q[i, 0] = p[i, 1] * 0.5",
    "python call": "for i in range(len(p)):\n    q[i, 0] = p[i, 1] * 0.5\n    print(i)",
    "counter read": "hits = 0\nfor i in range(len(p)):\n    if p[i, 0] * 2.0 > 1.0:\n"
                    "        hits += 1\n    q[i, 0] = hits * 0.5\nreturn hits",
    "few": "for i in range(3):\n    q[i, 0] = p[i, 1] * 0.5 + p[i, 0] * p[i, 0]",
}


@pytest.mark.parametrize("body", SHARED.values(), ids=SHARED)
def test_shared(tmp_path, body):
    assert "in _ptp_prange(" in translate(tmp_path, body)


@pytest.mark.parametrize("body", ALONE.values(), ids=ALONE)
def test_left_alone(tmp_path, body):
    src = translate(tmp_path, body)
    assert "_ptp_is_dense(p)" in src  # there is a body the loop could be shared in
    assert "prange" not in src


def test_only_on_request(tmp_path):
    src = translate(tmp_path, SHARED["rows"], parallel=False)
    assert "prange" not in src and "nogil" not in src and "openmp" not in src


def test_arrays_must_be_apart(tmp_path):
    src = translate(tmp_path, SHARED["other array"])
    assert "_ptp_apart(p, q)" in src
    assert "_ptp_apart(p, p)" not in translate(tmp_path, SHARED["rows"])


def test_only_what_may_raise_is_saved(tmp_path):
    assert "_old0" not in translate(tmp_path, SHARED["rows"])
    src = translate(tmp_path, SHARED["math"])
    assert "_ptp_par_1_old0 = q.copy()" in src
    assert "q[...] = _ptp_par_1_old0" in src


def test_translation_cache_knows_the_option(tmp_path):
    src = tmp_path / "a.py"
    src.write_text("x = 1\n", encoding="utf-8")
    keys = {cache._translate_key(src, "a", "", False, "impl", p) for p in (False, True)}
    assert len(keys) == 2


def test_programs_with_threads_are_not_built_with_msvc(tmp_path):
    c_file = tmp_path / "a.c"
    c_file.write_text("int _ptp_openmp(double);\n", encoding="utf-8")

    class Python:
        include_dir = tmp_path

    with pytest.raises(CompilerError, match="MinGW"):
        cc._compile_c_to_obj(Compiler("cl", "MSVC", Path("cl.exe")), c_file, tmp_path / "a.obj", Python)


@pytest.mark.parametrize("parallel", [False, True])
def test_embed_translates_with_the_option(tmp_path, monkeypatch, parallel):
    """As far as the C code, so no Windows and no compiler is needed."""
    source = tmp_path / "app.py"
    source.write_text("import numpy as np\ndef f(p):\n    for i in range(len(p)):\n"
                      "        p[i, 0] = p[i, 1] * 2.0\n", encoding="utf-8")

    class Stop(Exception):
        pass

    def stop(src, name, vroot, is_main, result, pxds, option=False):
        assert option is parallel
        assert ("_ptp_prange(" in result) is parallel
        raise Stop

    monkeypatch.setattr(build, "translate_cached", lambda *args: None)
    monkeypatch.setattr(build, "translate_store", stop)
    monkeypatch.setattr(build, "_cython_version", lambda: (3, 1, 0))
    with pytest.raises(Stop):
        build.build_embed([source], tmp_path / "out", Compiler("gcc", "gcc", Path("gcc")),
                          auto=False, standalone=False, parallel=parallel)
