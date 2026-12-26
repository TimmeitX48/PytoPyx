"""Stage, check and publish a Python source tree without modifying the input."""
from __future__ import annotations

import argparse
import difflib
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import sysconfig
import tempfile
import tokenize
import xml.etree.ElementTree as ET

from .obfuscation import Module, Plan, is_test, transform
from .proc import run_tool

SKIP = {".git", ".hg", ".svn", ".venv", "venv", "env", "__pycache__", "dist",
        "node_modules", "build", "site-packages", "dist-packages", ".tox",
        ".pytest_cache", ".mypy_cache", ".ruff_cache", ".nox", "vendor", "third_party"}


def excluded(folder, names):
    ignored = []
    for name in names:
        path = Path(folder) / name
        if (name in SKIP or name.endswith((".pyc", ".pyo", ".egg-info"))
                or getattr(path.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or path.is_symlink() or (path.is_dir() and (path / "pyvenv.cfg").exists())):
            ignored.append(name)
    return ignored


def _pytest_python():
    # The packaged launchers embed Python without pytest or project dependencies.
    if Path(sys.executable).name.lower() not in {"pytopyx.exe", "pytopyx-gui.exe"}:
        return sys.executable
    for folder in os.get_exec_path():
        python = Path(folder.strip('"')) / "python.exe"
        if python.is_absolute() and python.is_file():
            return str(python)
    raise ValueError("pytest requires Python on PATH. Activate your environment or use --no-test.")


def pytest_result(tree, report):
    env = dict(os.environ, PYTHONPATH=os.pathsep.join((str(tree), str(tree / "src"))),
               PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")
    proc = run_tool(
        [_pytest_python(), "-m", "pytest", "-q", "-p", "no:cacheprovider",
         "--color=no", "--junitxml=" + str(report)],
        cwd=tree, env=env, capture_output=False, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        encoding="utf-8", errors="replace")
    cases = []
    if report.exists():
        for case in ET.parse(report).iter("testcase"):
            status = next((s for s in ("failure", "error", "skipped") if case.find(s) is not None), "passed")
            cases.append(f"{case.get('classname')}.{case.get('name')} {status}\n")
    return proc.returncode, sorted(cases), proc.stdout


def verify(original, changed, temp, progress):
    for index, tree in enumerate((original, changed)):
        progress("pytest", index + 1, 2)
        code, cases, log = pytest_result(tree, temp / f"{index}.xml")
        if index == 0:
            if code == 5 or (code == 0 and not any(c.endswith(" passed\n") for c in cases)):
                raise ValueError("No passing tests. Select the project with tests or explicitly use --no-test.")
            if code:
                raise ValueError("Original pytest run failed:\n" + log)
            baseline, first_log = cases, log
        elif code or cases != baseline:
            diff = difflib.unified_diff(baseline, cases, "original", "obfuscated")
            if cases == baseline:
                diff = difflib.unified_diff(first_log.splitlines(True), log.splitlines(True),
                                            "original", "obfuscated")
            raise ValueError("pytest mismatch, output discarded:\n" + "".join(diff) + log)
    print(f"pytest: {len(baseline)} results matched")


def obfuscate(source, output, *, level="basic", whitelist=(), strip=False,
              rename_public=False, check=True, progress=lambda *args: None):
    source, output = Path(source).resolve(strict=True), Path(output).resolve()
    directory = source.is_dir()
    if level not in ("basic", "strings", "full") or not (directory or source.suffix == ".py"):
        raise ValueError("Expected a .py file or directory and basic, strings or full")
    library = Path(sysconfig.get_path("stdlib")).resolve()
    if source.is_relative_to(library) or any(part in {"site-packages", "dist-packages"} for part in source.parts) or (
            directory and ((source / "pyvenv.cfg").exists() or source.name in SKIP)):
        raise ValueError("Select your own source tree")
    if directory and output.is_relative_to(source):
        raise ValueError("Choose an output path outside the source tree")
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise ValueError("Choose an empty output folder")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as workspace:
        temp = Path(workspace)
        stage = temp / "stage"
        if directory:
            shutil.copytree(source, stage, ignore=excluded)
        else:
            stage.mkdir()
            shutil.copyfile(source, stage / source.name)
        modules = []
        for path in sorted(stage.rglob("*.py")):
            with tokenize.open(path) as f:
                modules.append(Module(path.relative_to(stage), f.read()))
        if not any(not is_test(m.path) for m in modules):
            raise ValueError("No non-test .py files found")
        before = temp / "before" / (source.name if directory else "project")
        after = temp / "after" / before.name
        if check:
            shutil.copytree(stage, before)
            if not directory:
                for name in ("conftest.py", "test_" + source.name, source.stem + "_test.py"):
                    path = source.parent / name
                    if path.is_file() and not path.is_symlink():
                        shutil.copyfile(path, before / name)
                        with tokenize.open(path) as f:
                            modules.append(Module(Path(name), f.read()))
        plan = Plan(modules, whitelist, level == "full", rename_public)
        for i, mod in enumerate(modules, 1):
            progress("obfuscate", i, len(modules))
            if is_test(mod.path):
                continue
            result = transform(mod, plan, level != "basic", strip)
            dest = plan.files.get(mod.path, mod.path)
            path = stage / mod.path
            with tokenize.open(path) as f:
                encoding = f.encoding
            if dest != mod.path:
                path.rename(stage / dest)
            (stage / dest).write_text(result, encoding=encoding)
            compile((stage / dest).read_bytes(), str(dest), "exec", dont_inherit=True)
        if check:
            shutil.copytree(stage, after)
            if not directory:
                for path in before.glob("*.py"):
                    if path.name != source.name:
                        shutil.copyfile(path, after / path.name)
            verify(before, after, temp, progress)
        progress("done", 1, 1)
        if output.exists():
            output.rmdir()
        stage.rename(output)
    return output


def main(argv):
    parser = argparse.ArgumentParser(prog="pytopyx obfuscate")
    parser.add_argument("source")
    parser.add_argument("-o", "--output", required=True)
    parser.add_argument("--level", choices=("basic", "strings", "full"), default="basic")
    parser.add_argument("--whitelist", default="", help="comma-separated names to preserve")
    parser.add_argument("--strip", action="store_true", help="remove comments and docstrings")
    parser.add_argument("--rename-public", action="store_true", help="allow changes to external API")
    parser.add_argument("--no-test", dest="check", action="store_false", help="skip execution of pytest")
    args = vars(parser.parse_args(argv))
    args["whitelist"] = [s.strip() for s in args["whitelist"].split(",")]
    try:
        print(obfuscate(**args))
        return 0
    except (OSError, ValueError, SyntaxError, tokenize.TokenError, ET.ParseError) as exc:
        print(exc, file=sys.stderr)
        return 1
