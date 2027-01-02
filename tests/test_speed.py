"""The report about what is calculated in C."""

from __future__ import annotations

import textwrap

import pytest

from pytopyx.cli import main
from pytopyx.speed import WHY, as_text, speed_report


def report(tmp_path, code, **options):
    source = tmp_path / "sample.py"
    source.write_text(textwrap.dedent(code).strip() + "\n", encoding="utf-8")
    result = speed_report(source, **options)
    return {f["name"]: f for f in result["functions"]}, result


def test_types_of_the_arguments(tmp_path):
    functions, result = report(tmp_path, """
        def crc(data):
            c = 0xFFFFFFFF
            for b in data:
                c ^= b
                for _ in range(8):
                    c = c >> 1 ^ 0xEDB88320 if c & 1 else c >> 1
            return c

        def dot(a, b):
            total = 0.0
            for i in range(len(a)):
                total += a[i] * b[i]
            return total

        def letters(text):
            n = 0
            for ch in text:
                if ch.isalpha() and ch != "x":
                    n += 1
            return n

        def steps():
            total = 0.0
            for i in range(1000):
                total += i * 0.5
            return total

        def nothing():
            return None
        """)
    assert {f["state"] for f in functions.values()} == {"c"}
    assert functions["crc"]["when"] == [{"name": "data", "kinds": ["bytes"]}]
    assert functions["dot"]["when"] == [
        {"name": n, "kinds": ["array", "floats"]} for n in "ab"]
    assert functions["letters"]["when"] == [{"name": "text", "kinds": ["str"]}]
    assert functions["steps"]["when"] == []
    assert result["others"] == 1


def test_lines_left_to_python(tmp_path):
    functions, _ = report(tmp_path, """
        SIZE = [3]

        def primes(limit):
            count = 0
            for n in range(2, limit):
                d = 2
                while d * d <= n:
                    if n % d == 0:
                        break
                    d += 1
                else:
                    count += 1
            return count

        def other(items, f):
            out = []
            for x in items:
                out.append(f(x) + items[0])
                out.append(items.size)
                out.append(SIZE + SIZE)
            return [x + 1 for x in out]
        """)
    primes = functions["primes"]
    assert primes["state"] == "python"
    assert [(s["line"], s["text"], s["why"]) for s in primes["slow"]] == [
        (7, "while d * d <= n:", "int"), (8, "if n % d == 0:", "int"), (10, "d += 1", "int")]
    assert primes["slow"][0]["name"] == "d"
    assert 16 not in {s["line"] for s in functions["other"]["slow"]}  # runs once
    other = {s["line"]: s["why"] for s in functions["other"]["slow"]}
    assert other[17] == "loop" and other[21] == "comprehension"
    assert all(other[n] == "call" for n in (18, 19, 20))


def test_loop_outside_of_functions(tmp_path):
    functions, result = report(tmp_path, """
        total = 0
        for i in range(10):
            total += i
        """)
    assert functions[""]["note"] == "module" and functions[""]["state"] == "python"
    assert "move the loop into a function" in as_text(result)


def test_annotations_count_unless_exact(tmp_path):
    code = """
        def power(x: float, n: int):
            y = 1.0
            for _ in range(n):
                y = y * x + x
            return y

        class Point:
            def __init__(self):
                self.x: float = 0.0

            def move(self, n):
                for i in range(n):
                    self.x += self.x * 0.5
        """
    functions, _ = report(tmp_path, code)
    assert functions["power"]["state"] == functions["Point.move"]["state"] == "c"
    functions, _ = report(tmp_path, code, exact=True)
    assert functions["power"]["when"][0] == {"name": "x", "kinds": ["float"]}
    move = functions["Point.move"]
    assert move["state"] == "python"
    assert move["slow"][0]["why"] == "attribute" and move["slow"][0]["name"] == "self.x"


@pytest.mark.parametrize("command", [["{0}", "--no-write"], ["build", "{0}", "-o", "{1}"]])
def test_command_line(tmp_path, capsys, monkeypatch, command):
    source = tmp_path / "sample.py"
    source.write_text(
        "def f(items):\n    n = 1\n    for x in items:\n        n = n * x\n    return n\n")
    monkeypatch.setattr("pytopyx.cli._pick_compiler", lambda *args: object())
    monkeypatch.setattr("pytopyx.cli.build_pyd", lambda *args, **options: tmp_path / "x.pyd")
    args = [a.format(source, tmp_path) for a in command]
    assert main([*args]) == 0
    assert "Speed:" not in capsys.readouterr().out
    assert main([*args, "--speed"]) == 0
    out = capsys.readouterr().out
    assert "f  in Python" in out and "line 4: n = n * x" in out


def test_window_has_every_reason():
    from pathlib import Path

    table = Path(__file__).resolve().parents[1] / "gui/native/frontend/src/texts.js"
    text = table.read_text(encoding="utf-8")
    for why in WHY:
        assert f"  why_{why}: [" in text
