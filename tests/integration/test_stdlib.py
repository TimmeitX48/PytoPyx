"""Cython has to accept what is generated for the standard library.

It is a large body of ordinary Python code that nobody wrote with PytoPyx in
mind.  Modules in C, or missing in the running Python, are left out.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

pytest.importorskip("cython")

from pytopyx.translator import Translator  # noqa: E402

MODULES = """
argparse ast base64 bisect calendar collections colorsys configparser contextlib copy csv
dataclasses datetime decimal difflib dis enum fnmatch fractions functools getopt gettext glob
graphlib gzip hashlib heapq hmac inspect ipaddress json.decoder json.encoder json.scanner
linecache locale logging numbers opcode operator optparse pathlib pickle pickletools platform
plistlib pprint queue random reprlib sched selectors shlex shutil statistics string stringprep
tarfile tempfile textwrap threading token tokenize traceback types typing uuid warnings weakref
zipfile html.parser urllib.parse email.message http.client http.cookies xml.etree.ElementTree
_pydecimal _pydatetime _pyio
""".split()


def source(name):
    try:
        spec = importlib.util.find_spec(name)
    except ModuleNotFoundError:
        return None
    origin = spec and spec.origin
    return origin if origin and origin.endswith(".py") else None


def test_standard_library_compiles(tmp_path):
    def check(name):
        """What is wrong with the code generated for the module *name*."""
        pyx = tmp_path / (name.replace(".", "_") + ".pyx")
        translator = Translator(cross_module=False, trust_annotations=False)
        translator.translate(source(name), pyx)
        if translator.generator.unsupported or translator.generator.reserved:
            return "reported"
        result = subprocess.run(
            [sys.executable, "-m", "cython", "-3", str(pyx)], capture_output=True, text=True)
        return result.stderr[-3000:] if result.returncode else ""

    names = [n for n in MODULES if source(n)]
    assert len(names) > 60
    with ThreadPoolExecutor(os.cpu_count()) as pool:
        found = {n: e for n, e in zip(names, pool.map(check, names)) if e}
    # ``class NamedTuple[T]`` and the like have no counterpart in Cython.
    if found.get("typing") == "reported" and sys.version_info >= (3, 12):
        del found["typing"]
    assert not found, "\n\n".join(f"{n}:\n{e}" for n, e in found.items())
