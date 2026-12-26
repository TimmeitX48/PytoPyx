"""End-to-end translator tests using the sample files.

These exercise the full pipeline (parse -> infer -> generate) and assert on
the presence of generated annotations, applying all the required patterns:
simple assignment, numeric-arg function, range loop, nested functions, and
un-inferable code left untouched.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from pytopyx.translator import Translator

SAMPLES = Path(__file__).parent / "samples"


def run_sample(path: Path):
    t = Translator()
    annotations = t.translate(path)
    return t.result_source, annotations


def test_simple_assignment(samples_dir):
    src, ann = run_sample(samples_dir / "simple_assignment.py")
    # Module variables are shared with other modules, so they stay Python.
    assert "x = 42" in src
    assert "cdef" not in src
    assert ann == []


def test_numeric_arg_function(samples_dir):
    src, _ = run_sample(samples_dir / "numeric_args.py")
    assert "cpdef double add(double a, double b):" in src
    # Without annotations nothing is known about the arguments.
    assert "def loose_add(a, b):" in src
    assert "def identity(x):" in src


def test_range_loop(samples_dir):
    src, ann = run_sample(samples_dir / "range_loop.py")
    # Added to an object every time: typing the counter would slow this down.
    assert "cdef" not in src
    # A Python int never overflows, a C int does.
    assert "total" not in {a.name for a in ann}


def test_numpy_memoryview(samples_dir):
    src, _ = run_sample(samples_dir / "numpy_array.py")
    # Both arrays are returned, so they must stay real ndarrays; ``scale``
    # calculates through views next to them.
    assert "cdef double[:] result__a" in src
    assert "result = np.zeros(data.shape[0])" in src
    assert "return result\n" in src
    assert "double[:" not in src[src.index("def make_2d"):]
    assert "cdef Py_ssize_t i" in src


def test_nested_function(samples_dir):
    src, _ = run_sample(samples_dir / "nested_functions.py")
    assert "def outer" in src
    assert "def inner" in src


def test_unknown_type_untouched(samples_dir):
    src, _ = run_sample(samples_dir / "unknown_type.py")
    assert "def unknown_type" in src
    assert "math.sqrt(x)" in src


def test_writes_pyx(tmp_path):
    src_file = SAMPLES / "simple_assignment.py"
    dest = tmp_path / "out.pyx"
    Translator().translate(src_file, dest)
    assert dest.exists()
    assert "x = 42" in dest.read_text(encoding="utf-8")


def test_report_contains_reasons(samples_dir):
    _, ann = run_sample(samples_dir / "numeric_args.py")
    assert any("annotation" in a.reason for a in ann)


# ----------------------------------------------------------------------
# Error paths
# ----------------------------------------------------------------------


def test_missing_source_raises_file_not_found(tmp_path):
    with pytest.raises(FileNotFoundError):
        Translator().translate(tmp_path / "missing.py")


def test_invalid_syntax_raises_wrapped_syntax_error(tmp_path):
    src = tmp_path / "bad.py"
    src.write_text("def f(:\n    pass\n", encoding="utf-8")
    with pytest.raises(SyntaxError) as excinfo:
        Translator().translate(src)
    assert "cannot parse" in str(excinfo.value)


def test_result_source_before_translation_raises():
    with pytest.raises(RuntimeError):
        Translator().result_source


def test_result_annotations_before_translation_empty():
    assert Translator().result_annotations == []


def test_pxd_files_before_translation_empty():
    assert Translator().pxd_files == {}


def test_write_creates_nested_dest(tmp_path):
    dest = tmp_path / "a" / "b" / "c" / "out.pyx"
    Translator.write('x = 1\n', dest)
    assert dest.exists()
    assert "x = 1" in dest.read_text(encoding="utf-8")


def test_translate_file_convenience(tmp_path):
    src = tmp_path / "s.py"
    src.write_text("a = 1\n", encoding="utf-8")
    dest = tmp_path / "o.pyx"
    from pytopyx.translator import translate_file
    ann = translate_file(str(src), str(dest))
    assert dest.exists()
    assert isinstance(ann, list)


def test_dirname_file_rewrite_vroot(tmp_path):
    src = tmp_path / "assets_mod.py"
    src.write_text(
        "import os\n"
        "path = os.path.join(os.path.dirname(__file__), 'assets')\n",
        encoding="utf-8",
    )
    t = Translator(dirname_file_value="/_pytopyx/animation")
    t.translate(src, dest=None)
    out = t.result_source
    assert "os.path.dirname(__file__)" not in out
    assert '"/_pytopyx/animation"' in out or "'/_pytopyx/animation'" in out


def test_dirname_file_rewrite_opt_out(tmp_path):
    src = tmp_path / "assets_mod.py"
    src.write_text(
        "import os\n"
        "path = os.path.join(os.path.dirname(__file__), 'assets')\n",
        encoding="utf-8",
    )
    t = Translator()
    t.translate(src, dest=None)
    assert "os.path.dirname(__file__)" in t.result_source


def test_dirname_file_rewrite_respects_namespace(tmp_path):
    src = tmp_path / "audio.py"
    src.write_text(
        "import os\n"
        "bgm = os.path.join(os.path.dirname(__file__), 'bgm')\n",
        encoding="utf-8",
    )
    t = Translator(dirname_file_value="/_pytopyx/audio")
    t.translate(src, dest=None)
    out = t.result_source
    assert "os.path.dirname(__file__)" not in out
    assert '"/_pytopyx/audio"' in out or "'/_pytopyx/audio'" in out


def _guard_line(op: str) -> str:
    if op == "reversed":
        return "if '__main__' == __name__:"
    return f"if __name__ {op} '__main__':"


@pytest.mark.parametrize("op", ["==", "is", "reversed"])
def test_uncondition_main_guard_runs_entry_body(tmp_path, op):
    src = tmp_path / "app.py"
    src.write_text(
        "def run():\n"
        "    return 42\n"
        "\n"
        + _guard_line(op)
        + "\n"
        "    run()\n",
        encoding="utf-8",
    )
    t = Translator(uncondition_main_guard=True)
    t.translate(src, dest=None)
    out = t.result_source
    assert "__main__" not in out
    assert "run()" in out


def test_uncondition_main_guard_off_preserves_guard(tmp_path):
    src = tmp_path / "app.py"
    src.write_text(
        "def run():\n"
        "    return 42\n"
        "\n"
        "if __name__ == '__main__':\n"
        "    run()\n",
        encoding="utf-8",
    )
    t = Translator()
    t.translate(src, dest=None)
    out = t.result_source
    assert "if __name__ == '__main__':" in out
    assert "run()" in out


def test_uncondition_main_guard_ignores_nested_guard(tmp_path):
    src = tmp_path / "app.py"
    src.write_text(
        "def work():\n"
        "    if __name__ == '__main__':\n"
        "        return 1\n"
        "    return 2\n"
        "\n"
        "if __name__ == '__main__':\n"
        "    work()\n",
        encoding="utf-8",
    )
    t = Translator(uncondition_main_guard=True)
    t.translate(src, dest=None)
    out = t.result_source
    assert "if __name__ == '__main__':" in out
    assert out.count("if __name__") == 1
    assert out.strip().endswith("work()")
