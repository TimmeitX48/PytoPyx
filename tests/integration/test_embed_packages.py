"""Programs with well-known packages must start on their own and stay small."""

import os
import subprocess
import sys

import pytest

from pytopyx.compilers import find_compiler
from pytopyx.compilers.embed import build_embed
from pytopyx.depgraph import DependencyGraph
from pytopyx.packages import PackageIndex

pytestmark = pytest.mark.skipif(
    sys.platform != "win32" or sys.version_info[:2] != (3, 12)
    or find_compiler() is None,
    reason="needs Windows, a C compiler and Python 3.12, whose sizes these are",
)

# name: (packages, code, largest folder in MB)
PROGRAMS = {
    "requests": (["requests"], "import requests; print('ok', requests.Session())", 30),
    "metadata": (
        ["requests"],
        "import requests\nfrom importlib.metadata import version\n"
        "print('ok', version('requests'))", 30),
    "cryptography": (
        ["cryptography"],
        "from cryptography.fernet import Fernet\n"
        "f = Fernet(Fernet.generate_key()); print(f.decrypt(f.encrypt(b'ok')))", 36),
    "by_name": (
        ["pyperclip"],
        "import importlib\nprint('ok', importlib.import_module('pyperclip'))", 25),
    "pydantic": (
        ["pydantic"],
        "import pydantic\nclass M(pydantic.BaseModel):\n    x: int\n"
        "print('ok', M(x='1'))", 40),
    "aiohttp": (["aiohttp"], "import aiohttp; print('ok', aiohttp.ClientTimeout())", 40),
    "bs4": (
        ["beautifulsoup4"],
        "from bs4 import BeautifulSoup\n"
        "print('ok', BeautifulSoup('<p>1</p>', 'html.parser').p)", 28),
}


@pytest.mark.parametrize("name", PROGRAMS)
def test_program_with_packages(name, tmp_path):
    packages, code, limit = PROGRAMS[name]
    index = PackageIndex(DependencyGraph()._default_sys_dirs())
    missing = [p for p in packages if index.find(p) is None]
    if missing:
        pytest.skip(f"not installed: {', '.join(missing)}")
    source = tmp_path / "app.py"
    source.write_text(code, encoding="utf-8")
    exe = build_embed([source], out_dir=tmp_path / "dist")
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    env["PATH"] = os.path.join(os.environ["SystemRoot"], "System32")
    done = subprocess.run([str(exe)], capture_output=True, text=True, env=env,
                          cwd=tmp_path, timeout=60)
    assert done.returncode == 0 and "ok" in done.stdout, done.stderr
    size = sum(f.stat().st_size for f in exe.parent.rglob("*") if f.is_file())
    assert size < limit * 1_000_000


def test_autodownload_into_an_existing_folder(tmp_path, monkeypatch):
    """What is fetched can itself miss a package; both must be found."""
    from pytopyx import libsdl

    libs = tmp_path / "libs"
    libs.mkdir()
    (libs / "older.py").write_text("", encoding="utf-8")
    monkeypatch.setenv("PYTOPYX_LIBS_DIR", str(libs))
    monkeypatch.setattr(libsdl, "installed_dir", lambda: libs)
    available = {"ptp_first": "import ptp_second\n", "ptp_second": "x = 'ok'\n"}
    asked = []

    def fetch(names, **kw):
        asked.append(names)
        for name in names:
            (libs / f"{name}.py").write_text(available[name], encoding="utf-8")
        return names

    monkeypatch.setattr(libsdl, "fetch", fetch)
    source = tmp_path / "app.py"
    source.write_text("import ptp_first\nprint(ptp_first.ptp_second.x)", encoding="utf-8")
    exe = build_embed([source], out_dir=tmp_path / "dist", autodownload=True)
    assert asked == [["ptp_first"], ["ptp_second"]]
    assert subprocess.run([str(exe)], capture_output=True, text=True).stdout == "ok\n"
