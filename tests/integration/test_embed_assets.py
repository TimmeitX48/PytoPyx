"""Integration tests for protected assets: real GPAK v4 archives packed with
the in-process native packer (``vpk.dll``) and served through the real
``assetsrv.dll`` / ``unvpk.dll``.

These exercise the exact binaries that ship into ``_resources\\vpk\\`` and are
skipped automatically when the Rust-built tools are not present under
``tooling\\``.  The DLLs stay loaded for the lifetime of the test process, so
the test data is created under the OS temp dir and not cleaned up (pytest's
``tmp_path`` cleanup would trip on the locked binaries).
"""

from __future__ import annotations

import ctypes
import importlib.util
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import uuid

import pytest

from pytopyx.compilers.embed_build import (
    _derive_vpk_key,
    _pack_data_dir,
    _sha256_file,
    _write_assets_module,
)

ROOT = pathlib.Path(__file__).resolve().parents[2]
TOOLING = ROOT / "tooling"

_HAS_TOOLS = sys.platform == "win32" and all(
    (TOOLING / name).is_file() for name in ("vpk.dll", "assetsrv.dll", "unvpk.dll")
)

KEY = "pytopyx-test-key"


def _scratch() -> pathlib.Path:
    return pathlib.Path(tempfile.mkdtemp(prefix="pytopyx_it_%s_" % uuid.uuid4().hex[:6]))


def _write_frontend(root: pathlib.Path) -> None:
    data = root / "frontend"
    (data / "sub").mkdir(parents=True)
    (data / "main.txt").write_text("hello payload", encoding="utf-8")
    (data / "sub" / "code.json").write_text('{"ok": true}', encoding="utf-8")
    (data / "sub" / "data.bin").write_bytes(b"\x00\x01\x02" * 100)
    (data / "empty.txt").write_bytes(b"")


def _pack(root: pathlib.Path, key: str = KEY) -> pathlib.Path:
    data = root / "frontend"
    _write_frontend(root)
    resources = root / "_resources"
    resources.mkdir()
    pak = resources / "frontend" / "frontend.pak"
    _pack_data_dir(root, data, pak, TOOLING / "vpk.dll", key, 9)
    return pak


@pytest.mark.skipif(not _HAS_TOOLS, reason="need vpk.dll + unvpk.dll under tooling/")
class TestGpakPack:
    def test_archive_reads_back_with_key(self):
        root = _scratch()
        pak = _pack(root)
        sys.path.insert(0, str(ROOT / "tests"))
        from unvpk import Unvpk, version

        assert version() == 0x400
        with Unvpk(str(pak), key=KEY) as a:
            names = sorted(a.list())
            assert names == [
                "frontend/empty.txt",
                "frontend/main.txt",
                "frontend/sub/code.json",
                "frontend/sub/data.bin",
            ]
            assert a.read("frontend/main.txt") == b"hello payload"
            assert a.read("frontend/sub/data.bin") == b"\x00\x01\x02" * 100
            assert a.stat("frontend/sub/code.json") == len('{"ok": true}')

    def test_wrong_key_rejected(self):
        root = _scratch()
        pak = _pack(root)
        sys.path.insert(0, str(ROOT / "tests"))
        from unvpk import Unvpk, UnvpkError

        with pytest.raises(UnvpkError) as exc:
            with Unvpk(str(pak), key="not-the-key") as a:
                a.list()
        assert exc.value.code == -7  # ERR_KEY


@pytest.mark.skipif(not _HAS_TOOLS, reason="need vpk.dll + assetsrv.dll under tooling/")
class TestAssetsrvServer:
    def _serve(self, root: pathlib.Path):
        pak = _pack(root)
        dll = ctypes.WinDLL(str(TOOLING / "assetsrv.dll"))
        fn = dll.assetsrv_start
        fn.argtypes = [
            ctypes.c_char_p,
            ctypes.POINTER(ctypes.c_ubyte),
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint16),
        ]
        fn.restype = ctypes.c_int32
        key_buf = (ctypes.c_ubyte * len(KEY)).from_buffer_copy(KEY.encode())
        port = ctypes.c_uint16(0)
        rc = fn(str(pak.parent).encode("utf-8"), key_buf, ctypes.c_uint32(len(KEY)), 0,
                ctypes.byref(port))
        assert rc == 0, f"assetsrv_start rc={rc}"
        assert port.value > 0
        return dll, port.value

    def _stop(self, dll):
        stop = dll.assetsrv_stop
        stop.argtypes = []
        stop.restype = None
        stop()

    def test_get_head_range_404_guard(self):
        root = _scratch()
        dll, port = self._serve(root)
        base = "http://127.0.0.1:%d" % port
        try:
            with urllib.request.urlopen(base + "/frontend/main.txt", timeout=5) as resp:
                assert resp.status == 200
                assert resp.read() == b"hello payload"
            with urllib.request.urlopen(base + "/frontend/sub/code.json", timeout=5) as resp:
                assert resp.status == 200
                assert resp.read() == b'{"ok": true}'

            req = urllib.request.Request(base + "/frontend/sub/data.bin", method="HEAD")
            with urllib.request.urlopen(req, timeout=5) as resp:
                assert resp.status == 200
                assert resp.read() == b""

            req = urllib.request.Request(
                base + "/frontend/main.txt", headers={"Range": "bytes=0-4"})
            with urllib.request.urlopen(req, timeout=5) as resp:
                assert resp.status == 206
                assert resp.read() == b"hello"
                assert resp.headers.get("Content-Range", "").startswith("bytes 0-4/")

            with pytest.raises(urllib.error.HTTPError) as exc:
                urllib.request.urlopen(base + "/frontend/nope.txt", timeout=5)
            assert exc.value.code == 404

            with pytest.raises(urllib.error.HTTPError) as exc:
                urllib.request.urlopen(base + "/frontend/../main.txt", timeout=5)
            assert exc.value.code in (400, 404)
        finally:
            self._stop(dll)

    def test_active_flag_and_restart_after_stop(self):
        root = _scratch()
        dll, port = self._serve(root)
        try:
            active = dll.assetsrv_active
            active.argtypes = []
            active.restype = ctypes.c_int32
            assert active() == 1
        finally:
            self._stop(dll)
        assert dll.assetsrv_active() == 0


@pytest.mark.skipif(not _HAS_TOOLS, reason="need vpk.dll + DLLs under tooling/")
class TestGeneratedAssetsModule:
    def _make_resources(self) -> pathlib.Path:
        root = _scratch()
        pak = _pack(root, _derive_vpk_key(KEY))
        resources = pak.parent.parent
        vpkdir = resources / "vpk"
        vpkdir.mkdir()
        shutil.copy2(TOOLING / "assetsrv.dll", vpkdir / "assetsrv.dll")
        shutil.copy2(TOOLING / "unvpk.dll", vpkdir / "unvpk.dll")
        return resources

    def _load(self, work: pathlib.Path, mode: str):
        hashes = {}
        for name in ("assetsrv.dll", "unvpk.dll"):
            src = TOOLING / name
            if src.is_file():
                hashes[name] = _sha256_file(src)
        path = _write_assets_module(
            work, ["frontend"], KEY, mode, dll_hashes=hashes)
        spec = importlib.util.spec_from_file_location("_pytopyx_assets", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_serve_mode_end_to_end(self, monkeypatch):
        resources = self._make_resources()
        monkeypatch.setenv("PYTOPYX_ASSETS_DIR", str(resources))
        mod = self._load(_scratch(), "serve")
        base = mod.start()
        assert base.startswith("http://127.0.0.1:")
        assert mod.active()
        with urllib.request.urlopen(mod.url("/frontend/main.txt"), timeout=5) as resp:
            assert resp.status == 200
            assert resp.read() == b"hello payload"
        mod.stop()
        assert not mod.active()

    def test_extract_mode_roundtrip(self, monkeypatch):
        resources = self._make_resources()
        monkeypatch.setenv("PYTOPYX_ASSETS_DIR", str(resources))
        mod = self._load(_scratch(), "extract")
        uri = mod.start()
        assert uri.startswith("file://")
        root = pathlib.Path(uri[len("file:///"):])
        assert (root / "frontend" / "main.txt").read_text(encoding="utf-8") == "hello payload"
        assert (root / "frontend" / "sub" / "code.json").read_text(
            encoding="utf-8") == '{"ok": true}'
        assert (root / "frontend" / "sub" / "data.bin").read_bytes() == b"\x00\x01\x02" * 100
        assert (root / "frontend" / "empty.txt").read_bytes() == b""
        assert mod.start() == uri  # cached
        mod.stop()
        assert not root.exists()

    def test_extracted_files_are_deleted(self, monkeypatch, tmp_path):
        monkeypatch.setenv("PYTOPYX_ASSETS_DIR", str(self._make_resources()))
        monkeypatch.setenv("TEMP", str(tmp_path))
        monkeypatch.setenv("TMP", str(tmp_path))
        module = self._load(_scratch(), "extract").__file__
        code = (
            "import os, runpy, sys\n"
            "print(os.getpid(), runpy.run_path(sys.argv[1])['start'](), flush=True)\n"
            "if sys.argv[2] == 'kill': os._exit(0)\n"
        )

        def run(how):
            result = subprocess.run([sys.executable, "-c", code, module, how],
                                    capture_output=True, text=True, check=True)
            assert "file://" in result.stdout
            return sorted(p.name for p in tmp_path.glob("pytopyx_assets_*"))

        running = tmp_path / f"pytopyx_assets_{os.getpid()}"
        running.mkdir()
        assert run("exit") == [running.name]
        assert len(run("kill")) == 2
        assert run("exit") == [running.name]  # also what the killed one left

    def test_resolve_reads_from_the_archive(self, monkeypatch):
        monkeypatch.setenv("PYTOPYX_ASSETS_DIR", str(self._make_resources()))
        mod = self._load(_scratch(), "serve")
        assert mod.resolve("frontend/main.txt").read() == b"hello payload"
        assert mod.resolve("frontend/empty.txt").read() == b""
        assert mod.resolve("frontend/none.txt") is None

    def test_tampered_reader_refused_before_load(self, monkeypatch):
        resources = self._make_resources()
        reader = resources / "vpk" / "unvpk.dll"
        reader.write_bytes(reader.read_bytes() + b"X")
        monkeypatch.setenv("PYTOPYX_ASSETS_DIR", str(resources))
        mod = self._load(_scratch(), "extract")
        with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
            mod.start()

    def test_serve_mode_refuses_tampered_reader(self, monkeypatch):
        # Key derivation moved into unvpk.dll (ord @9, VM fold + native
        # SHA-256), so serve mode refuses to start when the reader is
        # tampered — there is no Python-side fallback anymore.
        resources = self._make_resources()
        reader = resources / "vpk" / "unvpk.dll"
        reader.write_bytes(reader.read_bytes() + b"X")
        monkeypatch.setenv("PYTOPYX_ASSETS_DIR", str(resources))
        mod = self._load(_scratch(), "serve")
        with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
            mod.start()


@pytest.mark.skipif(not _HAS_TOOLS, reason="need vpk.dll + DLLs under tooling/")
def test_exe_with_plain_assets_import(tmp_path):
    """``import _pytopyx_assets`` needs no try/except, and the finished exe
    does not contain folders of the build machine."""
    pytest.importorskip("Cython")
    from pytopyx.compilers import build_embed, find_compiler

    if sys.platform != "win32" or find_compiler() is None:
        pytest.skip("no C compiler")
    _write_frontend(tmp_path)
    main = tmp_path / "app.py"
    main.write_text(
        "import urllib.request\n"
        "import _pytopyx_assets as assets\n"
        "url = assets.url('frontend/main.txt')\n"
        "print(urllib.request.urlopen(url).read().decode())\n"
        "assets.stop()\n", encoding="utf-8")
    exe = build_embed([main], out_dir=tmp_path / "dist", main_module="app",
                      data=[tmp_path / "frontend"], pack_assets=True)
    run = subprocess.run([str(exe)], capture_output=True, text=True, timeout=60)
    assert run.stdout.strip() == "hello payload", run.stderr
    assert sys.base_prefix.encode() not in exe.read_bytes()


@pytest.mark.skipif(not _HAS_TOOLS, reason="need vpk.dll + DLLs under tooling/")
def test_exe_reads_packed_files_as_usual(tmp_path):
    pytest.importorskip("Cython")
    from pytopyx.compilers import build_embed, find_compiler

    if sys.platform != "win32" or find_compiler() is None:
        pytest.skip("no C compiler")
    _write_frontend(tmp_path)
    (tmp_path / "app.py").write_text(
        "import os, sys\n"
        "from pathlib import Path\n"
        "here = os.path.dirname(os.path.abspath(sys.executable))\n"
        "for base in (os.path.abspath(os.path.dirname(__file__)), here):\n"
        "    d = os.path.join(base, 'frontend')\n"
        "    f = os.path.join(d, 'sub', 'data.bin')\n"
        "    assert sorted(os.listdir(d)) == ['empty.txt', 'main.txt', 'sub']\n"
        "    assert os.path.isdir(d) and not os.path.isfile(d)\n"
        "    assert os.path.isfile(f) and os.path.exists(f)\n"
        "    assert os.stat(f).st_size == os.path.getsize(f) == 300\n"
        "    with open(f, 'rb') as fh:\n"
        "        fh.seek(299)\n"
        "        assert fh.read() == bytes([2])\n"
        "    p = Path(d)\n"
        "    assert (p / 'main.txt').read_text(encoding='utf-8') == 'hello payload'\n"
        "    assert (p / 'empty.txt').read_bytes() == bytes()\n"
        "    assert not (p / 'none.txt').exists()\n"
        "    save = os.path.join(base, 'save.txt')\n"
        "    with open(save, 'w') as fh:\n"
        "        fh.write('saved')\n"
        "    assert open(os.path.join(here, 'save.txt')).read() == 'saved'\n"
        "    os.remove(os.path.join(here, 'save.txt'))\n"
        "print('ok')\n", encoding="utf-8")
    exe = build_embed([tmp_path / "app.py"], out_dir=tmp_path / "dist",
                      data=[tmp_path / "frontend"], pack_assets=True)
    assert not (tmp_path / "dist" / "frontend").exists()
    run = subprocess.run([str(exe)], capture_output=True, text=True, timeout=60)
    assert run.stdout.strip() == "ok", run.stderr


def test_nothing_to_pack_ships_no_reader(tmp_path):
    pytest.importorskip("Cython")
    from pytopyx.compilers import build_embed, find_compiler

    if sys.platform != "win32" or find_compiler() is None:
        pytest.skip("need a C compiler")
    (tmp_path / "app.py").write_text("print('ok')\n", encoding="utf-8")
    exe = build_embed([tmp_path / "app.py"], tmp_path / "dist", pack_assets=True,
                      standalone=False)
    assert not (tmp_path / "dist" / "_resources").exists()
    done = subprocess.run([str(exe)], capture_output=True, text=True, timeout=60)
    assert done.stdout.strip() == "ok"
