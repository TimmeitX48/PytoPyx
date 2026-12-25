"""Unit tests for the pure helper functions in
``pytopyx.compilers.embed_build`` that do not require a C compiler or Cython.

These cover the ship-target resolution, the bootstrap entry, and the installer
script writer without triggering an actual compile.
"""

from __future__ import annotations

import ctypes
import os
import py_compile
import shutil
import sys
from pathlib import Path

import pytest

from pytopyx.compilers.embed_build import (
    _ancestor_named,
    _expected_vpk_sha256,
    _lib_ship_plan,
    _load_vpk,
    _pe_subsystem,
    _resolve_native_tool,
    _set_hidden_attributes,
    _sha256_file,
    _vpk_pack,
    _write_assets_module,
    _write_bootstrap_pyx,
    _write_installer_script,
)

ROOT = Path(__file__).resolve().parents[1]
_VPK_DLL = ROOT / "tooling" / "vpk.dll"
has_vpk_dll = sys.platform == "win32" and _VPK_DLL.is_file()


def _exec_assets_module(path: Path):
    """Load a generated ``_pytopyx_assets`` module fresh (never registered in
    ``sys.modules``, so repeat executions do not clash)."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("pytopyx_assets_test_exec", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Node:
    def __init__(self, name, path):
        self.name = name
        self.path = path


class _Graph:
    def __init__(self, pure_libs):
        self.pure_libs = pure_libs


class TestLibShipPlan:
    def test_init_plan_and_data_root(self, tmp_path):
        pkg = tmp_path / "json"
        pkg.mkdir()
        (pkg / "__init__.py").touch()
        graph = _Graph([_Node("json", pkg / "__init__.py")])
        plan, data = _lib_ship_plan(graph)
        assert (Path("json/__init__.py"), pkg / "__init__.py") in plan
        assert data == [pkg]

    def test_submodule_maps_to_parent_package(self, tmp_path):
        pkg = tmp_path / "flask"
        (pkg / "sub").mkdir(parents=True)
        (pkg / "sub" / "app.py").touch()
        graph = _Graph([_Node("flask.sub.app", pkg / "sub" / "app.py")])
        plan, data = _lib_ship_plan(graph)
        assert (Path("flask/sub/app.py"), pkg / "sub" / "app.py") in plan
        assert data == [pkg]

    def test_subpackage_marker_init_shipped(self, tmp_path):
        pkg = tmp_path / "pkg"
        (pkg / "dom").mkdir(parents=True)
        (pkg / "__init__.py").touch()
        (pkg / "dom" / "__init__.py").touch()
        (pkg / "dom" / "element.py").touch()
        graph = _Graph([_Node("pkg.dom.element", pkg / "dom" / "element.py")])
        plan, data = _lib_ship_plan(graph)
        assert (Path("pkg/dom/__init__.py"), pkg / "dom" / "__init__.py") in plan
        assert (Path("pkg/__init__.py"), pkg / "__init__.py") in plan
        assert (Path("pkg/dom/element.py"), pkg / "dom" / "element.py") in plan

    def test_flat_module_has_no_data_dir(self, tmp_path):
        m = tmp_path / "singleton.py"
        m.touch()
        graph = _Graph([_Node("singleton", m)])
        plan, data = _lib_ship_plan(graph)
        assert (Path("singleton.py"), m) in plan
        assert data == []

    def test_none_path_skipped(self, tmp_path):
        graph = _Graph([_Node("missing", None)])
        assert _lib_ship_plan(graph) == ([], [])

    def test_deduplicates_same_module(self, tmp_path):
        pkg = tmp_path / "pkg"
        pkg.mkdir()
        (pkg / "__init__.py").touch()
        (pkg / "a.py").touch()
        graph = _Graph([_Node("pkg.a", pkg / "a.py")])
        plan, _ = _lib_ship_plan(graph)
        inits = [rel for rel, src in plan if rel.name == "__init__.py"]
        assert len(inits) == 1

    def test_native_backed_package_ships_whole_tree(self, tmp_path):
        pkg = tmp_path / "numpy"
        (pkg / "_core").mkdir(parents=True)
        (pkg / "__init__.py").touch()
        (pkg / "helper.py").touch()
        (pkg / "_core" / "_multiarray_umath.pyd").touch()
        (pkg / "_core" / "_exceptions.py").touch()
        (pkg / "data.txt").touch()
        graph = _Graph([_Node("numpy._core._multiarray_umath", pkg / "_core" / "_multiarray_umath.pyd")])
        plan, data = _lib_ship_plan(graph)
        entries = dict(plan)
        assert Path("numpy/__init__.py") in entries
        assert Path("numpy/helper.py") in entries
        assert Path("numpy/_core/_exceptions.py") in entries
        assert pkg in data

    def test_native_backed_ships_companion_libs_dir(self, tmp_path):
        pkg = tmp_path / "numpy"
        (pkg / "_core").mkdir(parents=True)
        (pkg / "__init__.py").touch()
        (pkg / "_core" / "_multiarray_umath.pyd").touch()
        libs = tmp_path / "numpy.libs"
        libs.mkdir()
        (libs / "libopenblas.dll").touch()
        graph = _Graph([_Node("numpy._core._multiarray_umath", pkg / "_core" / "_multiarray_umath.pyd")])
        plan, data = _lib_ship_plan(graph)
        assert libs in data
        assert any(rel == Path("numpy/__init__.py") for rel, _ in plan)

    def test_plain_package_data_dirs_unchanged(self, tmp_path):
        pkg = tmp_path / "flask"
        pkg.mkdir()
        (pkg / "__init__.py").touch()
        (pkg / "a.py").touch()
        graph = _Graph([_Node("flask.a", pkg / "a.py")])
        _, data = _lib_ship_plan(graph)
        assert data == [pkg]


class TestLibShipPlanFastPaths:
    """The directory-listing and native-scan caches must stay correct across
    same-process calls, keyed by path+mtime signature."""

    def test_dir_case_map_remembers_spelling(self, tmp_path):
        from pytopyx.compilers.embed.libs import _dir_case_map

        (tmp_path / "Window.py").write_bytes(b"x")
        (tmp_path / "window.pyc").write_bytes(b"x")
        mapping = _dir_case_map(tmp_path)
        assert mapping[str("window.py").lower()] == "Window.py"
        assert mapping["window.pyc"] == "window.pyc"
        # cached retrieval is stable
        assert id(_dir_case_map(tmp_path)) == id(mapping)

    def test_is_native_backed_cached_per_signature(self, tmp_path):
        from pytopyx.compilers.embed.libs import _is_native_backed

        pkg = tmp_path / "pkg"
        pkg.mkdir()
        assert _is_native_backed(pkg) is False
        (pkg / "_core.pyd").touch()
        # bump the dir mtime so the cached (empty) signature does not match
        prev = pkg.stat().st_mtime
        os.utime(pkg, (prev + 2, prev + 2))
        assert _is_native_backed(pkg) is True

    def test_whole_package_plan_cache_detects_new_file(self, tmp_path):
        from pytopyx.compilers.embed.libs import _whole_package_items

        pkg = tmp_path / "pkg"
        (pkg / "sub").mkdir(parents=True)
        (pkg / "a.py").touch()
        first = dict(_whole_package_items(pkg, tmp_path))
        assert Path("pkg/a.py") in first
        # stale entry from before the new file is planned -> recomputed
        (pkg / "sub" / "b.py").touch()
        prev = (pkg / "sub").stat().st_mtime
        os.utime(pkg / "sub", (prev + 2, prev + 2))
        second = dict(_whole_package_items(pkg, tmp_path))
        assert Path("pkg/sub/b.py") in second
        assert Path("pkg/a.py") in second

    def test_whole_package_plan_reuses_same_paths(self, tmp_path):
        from pytopyx.compilers.embed.libs import _whole_package_items

        pkg = tmp_path / "pkg"
        (pkg / "sub").mkdir(parents=True)
        (pkg / "a.py").touch()
        (pkg / "sub" / "b.py").touch()
        items = dict(_whole_package_items(pkg, tmp_path))
        assert set(items) == {Path("pkg/a.py"), Path("pkg/sub/b.py")}


class TestAncestorNamed:
    def test_finds_matching_ancestor(self, tmp_path):
        start = tmp_path / "a" / "b" / "c"
        start.mkdir(parents=True)
        assert _ancestor_named(start, "a") == tmp_path / "a"

    def test_returns_none_when_not_found(self, tmp_path):
        start = tmp_path / "x" / "y"
        start.mkdir(parents=True)
        assert _ancestor_named(start, "zzz") is None


class TestWriteBootstrapPyx:
    def test_imports_main_module(self, tmp_path):
        path = _write_bootstrap_pyx(tmp_path, "app", packages=[])
        text = path.read_text(encoding="utf-8")
        assert "importlib.import_module('app')" in text
        assert "_pytopyx_bootstrap" in path.name

    def test_setup_libs_path(self, tmp_path):
        path = _write_bootstrap_pyx(tmp_path, "main", packages=[])
        text = path.read_text(encoding="utf-8")
        assert "sys.path.insert(0, libs)" in text

    def test_writes_embedded_packages(self, tmp_path):
        path = _write_bootstrap_pyx(tmp_path, "app", packages=["pkg.sub"])
        text = path.read_text(encoding="utf-8")
        assert "_EMBEDDED_PACKAGES" in text
        assert "_ensure_embedded_packages()" in text

    def test_assets_shim_installs_before_main(self, tmp_path):
        text = _write_bootstrap_pyx(
            tmp_path, "main", packages=[], assets_shim=True
        ).read_text(encoding="utf-8")
        assert "import _pytopyx_assets as _pytopyx_assets" in text
        assert "_pytopyx_assets.patch_pygame()" in text
        assert text.index("patch_pygame()") < text.index(
            "importlib.import_module('main')"
        )

    def test_assets_shim_off_by_default(self, tmp_path):
        text = _write_bootstrap_pyx(
            tmp_path, "main", packages=[]
        ).read_text(encoding="utf-8")
        assert "_pytopyx_assets" not in text


class TestWriteInstallerScript:
    def test_emits_inno_setup(self, tmp_path):
        _write_installer_script(tmp_path, "app.exe")
        iss = tmp_path / "setup.iss"
        assert iss.is_file()
        text = iss.read_text(encoding="utf-8")
        assert "Inno Setup" in text
        assert 'Source: "app.exe"' in text
        assert "app.exe" in text or "app" in text

    def test_resources_section_only_when_present(self, tmp_path):
        _write_installer_script(tmp_path, "app.exe")
        text = (tmp_path / "setup.iss").read_text(encoding="utf-8")
        assert 'Source: "_resources\\*"' not in text
        assert "[Dirs]" not in text

        (tmp_path / "_resources" / "vpk").mkdir(parents=True)
        _write_installer_script(tmp_path, "app.exe")
        text = (tmp_path / "setup.iss").read_text(encoding="utf-8")
        assert 'Source: "_resources\\*"' in text
        assert 'Name: "{app}\\_resources\\vpk"; Attributes: hidden system' in text


class TestWriteAssetsModule:
    def test_embeds_key_mode_and_stems(self, tmp_path):
        path = _write_assets_module(tmp_path, ["frontend", "sounds"], "s3cr3t", "serve")
        assert path.name == "_pytopyx_assets.py"
        text = path.read_text(encoding="utf-8")
        assert "_KEY_SHARES = (" in text
        assert "b's3cr3t'" not in text  # seed is XOR-folded, never verbatim
        assert "_MODE = 'serve'" in text
        assert "['frontend', 'sounds']" in text
        for fn in ("def start()", "def stop()", "def active()", "def url(path)"):
            assert fn in text

    def test_scan_stub_lists_every_import(self, tmp_path):
        import ast

        from pytopyx.compilers.embed.assets_module import _ASSETS_IMPORTS

        for mode in ("serve", "extract"):
            tree = ast.parse(_write_assets_module(
                tmp_path, ["a"], "k", mode).read_text(encoding="utf-8"))
            used = {a.name for n in ast.walk(tree)
                    if isinstance(n, ast.Import) for a in n.names}
            assert used - {"pygame"} <= set(_ASSETS_IMPORTS)

    def test_bakes_dll_hashes_and_verifiers(self, tmp_path):
        hashes = {"unvpk.dll": "ab" * 32, "assetsrv.dll": "cd" * 32}
        text = _write_assets_module(
            tmp_path, ["frontend"], "k", "serve", dll_hashes=hashes
        ).read_text(encoding="utf-8")
        assert "_DLL_HASHES = {'unvpk.dll': 'ab" in text
        assert "def _load_verified_dll(name):" in text
        assert "def _harden_dll_search():" in text
        assert "SetDefaultDllDirectories" in text
        assert "AddDllDirectory" in text
        assert "SHA-256 mismatch" in text
        # Every load site routes through the verified loader, never WinDLL with
        # a hand-built path.
        assert "_load_verified_dll('assetsrv.dll')" in text
        assert "_load_verified_dll('unvpk.dll')" in text
        assert "WinDLL(_os.path.join(_resources_dir()" not in text

    def test_key_buffer_derives_sha256_of_seed(self, tmp_path, monkeypatch):
        import hashlib

        from unittest.mock import patch

        unvpk = ROOT / "tooling" / "unvpk.dll"
        if sys.platform != "win32" or not unvpk.is_file():
            pytest.skip("need tooling/unvpk.dll")
        vpk_dir = tmp_path / "vpk"
        vpk_dir.mkdir(parents=True)
        staged = vpk_dir / "unvpk.dll"
        shutil.copy2(unvpk, staged)
        monkeypatch.setenv("PYTOPYX_ASSETS_DIR", str(tmp_path))
        # _key_buffer keeps a process-wide DLL cache; force a fresh module.
        with patch.dict("sys.modules", {}):
            path = _write_assets_module(
                tmp_path, ["frontend"], "s3cr3t", "serve",
                dll_hashes={"unvpk.dll": _sha256_file(staged)},
            )
            mod = _exec_assets_module(path)
        buf, blen = mod._key_buffer()
        got = bytes(buf)[: blen.value]
        assert got == hashlib.sha256(b"s3cr3t").hexdigest().encode()

    def test_tampered_dll_refused_before_load(self, tmp_path, monkeypatch):
        vpk_dir = tmp_path / "vpk"
        vpk_dir.mkdir(parents=True)
        fake = vpk_dir / "assetsrv.dll"
        fake.write_bytes(b"MZ fake-not-a-pe")
        monkeypatch.setenv("PYTOPYX_ASSETS_DIR", str(tmp_path))
        path = _write_assets_module(
            tmp_path, ["frontend"], "k", "serve",
            dll_hashes={"assetsrv.dll": _sha256_file(fake)},
        )
        fake.write_bytes(b"MZ fake-not-a-pe XXX")
        mod = _exec_assets_module(path)
        with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
            mod.start()

    def test_missing_baked_hash_refuses(self, tmp_path, monkeypatch):
        vpk_dir = tmp_path / "vpk"
        vpk_dir.mkdir(parents=True)
        (vpk_dir / "assetsrv.dll").write_bytes(b"MZ fake")
        monkeypatch.setenv("PYTOPYX_ASSETS_DIR", str(tmp_path))
        path = _write_assets_module(tmp_path, ["frontend"], "k", "serve")
        mod = _exec_assets_module(path)
        with pytest.raises(RuntimeError, match="no baked SHA-256"):
            mod.start()

    def test_serve_wires_assetsrv_dll(self, tmp_path):
        text = _write_assets_module(tmp_path, ["frontend"], "k", "serve").read_text(
            encoding="utf-8")
        assert "assetsrv_start" in text
        assert "_MODE = 'serve'" in text
        assert "assetsrv.dll" in text

    def test_extract_wires_unvpk_reader(self, tmp_path):
        text = _write_assets_module(tmp_path, ["frontend"], "k", "extract").read_text(
            encoding="utf-8")
        assert "_MODE = 'extract'" in text
        assert "unvpk.dll" in text
        assert "pytopyx_assets_%d" in text
        assert "as_uri()" in text

    def test_generated_module_compiles(self, tmp_path):
        py_compile.compile(str(_write_assets_module(tmp_path, ["frontend"], "k3y", "serve")),
                           doraise=True)
        nested = tmp_path / "x"
        nested.mkdir()
        py_compile.compile(str(_write_assets_module(nested, [], "k3y", "extract")),
                           doraise=True)

    def test_generated_module_ships_in_process_shim(self, tmp_path):
        text = _write_assets_module(tmp_path, ["animation", "audio"], "k", "serve").read_text(
            encoding="utf-8")
        assert "_VROOT = '/_pytopyx'" in text
        for fn in (
            "def _normalise(path):",
            "def _match_stem(rel):",
            "def resolve(path):",
            "def patch_pygame():",
            "def _patch_image(pygame):",
            "def _patch_font(pygame):",
            "def _patch_mixer(pygame):",
        ):
            assert fn in text
        assert "pygame.image.load" in text
        assert "pygame.font.Font" in text
        assert "pygame.mixer.Sound" in text
        assert "pygame.mixer.music.load" in text

    def test_generated_shim_functions_behave(self, tmp_path):
        import importlib.util

        path = _write_assets_module(tmp_path, ["animation", "audio"], "k", "extract")
        spec = importlib.util.spec_from_file_location("pytopyx_assets_test", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        assert mod._normalise("/_pytopyx/animation/assets/Logo.png") == (
            "animation/assets/Logo.png"
        )
        assert mod._normalise(r"/_pytopyx\animation\assets\Logo.png") == (
            "animation/assets/Logo.png"
        )
        assert mod._normalise("animation/assets/Acme-Regular.ttf") == (
            "animation/assets/Acme-Regular.ttf"
        )
        assert mod._match_stem("animation/assets/Logo.png") == "animation"
        assert mod._match_stem("audio/bgm/Lobby_Music.mp3") == "audio"
        assert mod._match_stem("Acme-Regular.ttf") is None
        # No unvpk.dll next to the exe in the test env -> resolve falls back
        # to None (callers then keep the original path), never raises.
        assert mod.resolve("/_pytopyx/animation/assets/Logo.png") is None
        assert mod.resolve("animation/assets/Acme-Regular.ttf") is None
        assert mod.resolve("unrelated/thing.png") is None


class TestResolveNativeTool:
    def test_env_takes_effect(self, tmp_path, monkeypatch):
        fake = tmp_path / "vpk.exe"
        fake.write_bytes(b"x")
        monkeypatch.setenv("PYTOPYX_VPK", str(fake))
        assert _resolve_native_tool(None, "PYTOPYX_VPK", "vpk.exe") == fake.resolve()

    def test_explicit_wins_over_env(self, tmp_path, monkeypatch):
        fake1 = tmp_path / "one.exe"
        fake2 = tmp_path / "two.exe"
        fake1.write_bytes(b"1")
        fake2.write_bytes(b"2")
        monkeypatch.setenv("PYTOPYX_VPK", str(fake1))
        assert _resolve_native_tool(fake2, "PYTOPYX_VPK", "vpk.exe") == fake2.resolve()

    def test_bad_explicit_falls_back_to_env(self, tmp_path, monkeypatch):
        fake = tmp_path / "a.exe"
        fake.write_bytes(b"x")
        monkeypatch.setenv("PYTOPYX_VPK", str(fake))
        assert (
            _resolve_native_tool(tmp_path / "missing.exe", "PYTOPYX_VPK", "vpk.exe")
            == fake.resolve()
        )

    def test_unknown_returns_none(self, tmp_path, monkeypatch):
        monkeypatch.delenv("PYTOPYX_VPK_DLL", raising=False)
        assert _resolve_native_tool(None, "PYTOPYX_VPK_DLL", "nonexistent_abc.dll") is None


@pytest.mark.skipif(not has_vpk_dll, reason="need tooling/vpk.dll")
class TestVpkDllPacker:
    def test_loads_and_reports_version(self):
        dll = _load_vpk(_VPK_DLL)
        assert dll.vpk_version() == 0x400

    def test_load_caches_by_path(self):
        assert _load_vpk(_VPK_DLL) is _load_vpk(_VPK_DLL)

    def test_pack_roundtrip_reads_back(self, tmp_path):
        src = tmp_path / "assets"
        (src / "sub").mkdir(parents=True)
        (src / "a.txt").write_text("hello")
        (src / "sub" / "b.bin").write_bytes(b"\x00\x01")
        pak = tmp_path / "out.pak"
        assert _vpk_pack(_VPK_DLL, src, pak, "test-key", 9) is None
        assert pak.is_file()
        assert pak.stat().st_size > 0

    def test_missing_dir_raises(self, tmp_path):
        from pytopyx.compilers.discovery import CompilerError

        with pytest.raises(CompilerError, match="ERR_DIR"):
            _vpk_pack(_VPK_DLL, tmp_path / "nope", tmp_path / "x.pak", "k", 9)

    def test_missing_dll_raises(self, tmp_path):
        from pytopyx.compilers.discovery import CompilerError

        with pytest.raises(CompilerError, match="could not load"):
            _load_vpk(tmp_path / "does-not-exist.dll")

    def test_env_hash_mismatch_refuses(self, tmp_path, monkeypatch):
        from pytopyx.compilers.discovery import CompilerError

        monkeypatch.setitem(sys.modules, "_pytopyx_dll_hashes", None)
        copy = tmp_path / "vpk.dll"
        shutil.copy2(_VPK_DLL, copy)
        monkeypatch.setenv("PYTOPYX_VPK_SHA256", "0" * 64)
        with pytest.raises(CompilerError, match="SHA-256"):
            _load_vpk(copy)

    def test_env_hash_match_loads(self, tmp_path, monkeypatch):
        monkeypatch.setitem(sys.modules, "_pytopyx_dll_hashes", None)
        copy = tmp_path / "vpk.dll"
        shutil.copy2(_VPK_DLL, copy)
        monkeypatch.setenv("PYTOPYX_VPK_SHA256", _sha256_file(_VPK_DLL))
        assert _load_vpk(copy).vpk_version() == 0x400

    def test_expected_hash_prefers_baked_module(self, monkeypatch):
        import types

        fake = types.ModuleType("_pytopyx_dll_hashes")
        fake._VPK_DLL_SHA256 = "ab" * 32
        monkeypatch.setitem(sys.modules, "_pytopyx_dll_hashes", fake)
        monkeypatch.setenv("PYTOPYX_VPK_SHA256", "cd" * 32)
        assert _expected_vpk_sha256() == "ab" * 32

    def test_expected_hash_falls_back_to_env(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "_pytopyx_dll_hashes", None)
        monkeypatch.setenv("PYTOPYX_VPK_SHA256", "ff" * 32)
        assert _expected_vpk_sha256() == "ff" * 32


class TestSetHiddenAttributes:
    @pytest.mark.skipif(sys.platform != "win32", reason="Windows file attributes")
    def test_sets_hidden_and_system(self, tmp_path):
        d = tmp_path / "vpk"
        d.mkdir()
        assert _get_file_attrs(d) & 0x6 == 0
        _set_hidden_attributes(d)
        assert _get_file_attrs(d) & 0x6 == 0x6


def _get_file_attrs(path: Path) -> int:
    k32 = ctypes.windll.kernel32
    k32.GetFileAttributesW.argtypes = [ctypes.c_wchar_p]
    k32.GetFileAttributesW.restype = ctypes.c_uint32
    return k32.GetFileAttributesW(str(path))


def _fake_pe(subsystem: int, magic: int = 0x20B) -> bytes:
    """Build a minimal PE32+ (or PE32) image with just the Subsystem set."""
    e_lfanew = 0x80
    stub = bytearray(0x80)
    stub[0:2] = b"MZ"
    stub[0x3C:0x40] = e_lfanew.to_bytes(4, "little")
    opt = bytearray(0x48)
    opt[0:2] = magic.to_bytes(2, "little")
    opt[0x44:0x46] = subsystem.to_bytes(2, "little")
    return bytes(stub) + b"PE\0\0" + b"\x00" * 20 + bytes(opt)


class TestPeSubsystem:
    def test_reads_console_subsystem(self, tmp_path):
        f = tmp_path / "app.exe"
        f.write_bytes(_fake_pe(subsystem=3))
        assert _pe_subsystem(f) == 3

    def test_reads_gui_subsystem(self, tmp_path):
        f = tmp_path / "app.exe"
        f.write_bytes(_fake_pe(subsystem=2))
        assert _pe_subsystem(f) == 2

    def test_reads_pe32_too(self, tmp_path):
        f = tmp_path / "app.exe"
        f.write_bytes(_fake_pe(subsystem=2, magic=0x10B))
        assert _pe_subsystem(f) == 2

    def test_rejects_non_pe(self, tmp_path):
        f = tmp_path / "junk.exe"
        f.write_bytes(b"This is not a PE file at all. Padding padding padding.")
        with pytest.raises(ValueError):
            _pe_subsystem(f)


# ------------------------------------------------------------------
# Data-bundle helpers: drop raw Python sources, auto key
# ------------------------------------------------------------------

class TestDataBundleHelpers:
    def test_ignores_python_sources_and_cache(self):
        from pytopyx.compilers.embed_build import _is_ignorable_python

        assert _is_ignorable_python("main.py")
        assert _is_ignorable_python("main.pyc")
        assert _is_ignorable_python("main.pyo")
        assert _is_ignorable_python("__pycache__")
        assert not _is_ignorable_python("index.html")
        assert not _is_ignorable_python("data.json")
        assert not _is_ignorable_python("main.py.txt")

    def test_copy_data_dir_drops_python(self, tmp_path):
        from pytopyx.compilers.embed_build import _copy_data_dir

        src = tmp_path / "assets"
        src.mkdir()
        (src / "index.html").write_text("<html></html>", encoding="utf-8")
        (src / "script.py").write_text("x = 1\n", encoding="utf-8")
        (src / "skip.pyc").write_bytes(b"\x00")
        (src / "__pycache__").mkdir()
        dest = tmp_path / "out"
        _copy_data_dir(src, dest)
        assert (dest / "index.html").is_file()
        assert not (dest / "script.py").exists()
        assert not (dest / "skip.pyc").exists()
        assert not (dest / "__pycache__").exists()

    def test_copy_data_dir_nested_python_dropped(self, tmp_path):
        from pytopyx.compilers.embed_build import _copy_data_dir

        src = tmp_path / "front"
        (src / "js").mkdir(parents=True)
        (src / "js" / "app.js").write_text("//x", encoding="utf-8")
        (src / "js" / "config.py").write_text("x = 1\n", encoding="utf-8")
        _copy_data_dir(src, tmp_path / "out")
        assert (tmp_path / "out" / "js" / "app.js").is_file()
        assert not (tmp_path / "out" / "js" / "config.py").exists()

    def test_auto_generate_key_hex_32_bytes(self):
        from pytopyx.compilers.embed_build import _auto_generate_key

        key = _auto_generate_key()
        assert isinstance(key, str)
        assert len(key) == 64  # 32 bytes -> 64 hex chars
        int(key, 16)  # must parse as hex

    def test_copy_package_data_strips_dev_dirs(self, tmp_path):
        from pytopyx.compilers.embed.libs import _copy_package_data

        pkg = tmp_path / "pygame"
        pkg.mkdir()
        (pkg / "__init__.py").touch()
        (pkg / "docs").mkdir()
        (pkg / "docs" / "index.html").write_text("<html></html>", encoding="utf-8")
        (pkg / "docs" / "_static").mkdir()
        (pkg / "docs" / "_static" / "logo.png").write_bytes(b"\x00")
        (pkg / "tests").mkdir()
        (pkg / "tests" / "test_x.py").write_text("x = 1\n", encoding="utf-8")
        (pkg / "examples").mkdir()
        (pkg / "examples" / "logo.png").write_bytes(b"\x00")
        (pkg / "templates").mkdir()
        (pkg / "templates" / "base.html").write_text("<body></body>", encoding="utf-8")
        (pkg / "data.txt").write_text("payload", encoding="utf-8")
        libs = tmp_path / "out"
        _copy_package_data(libs, pkg)
        assert (libs / "pygame" / "templates" / "base.html").is_file()
        assert (libs / "pygame" / "data.txt").is_file()
        assert not (libs / "pygame" / "docs").exists()
        assert not (libs / "pygame" / "tests").exists()
        assert not (libs / "pygame" / "examples").exists()

    def test_copy_package_data_keeps_docs_only_root_level_stripped(self, tmp_path):
        from pytopyx.compilers.embed.libs import _is_strippable_data_path

        pkg = tmp_path / "pkg"
        assert _is_strippable_data_path(pkg / "docs" / "deep" / "x.html", pkg)
        assert _is_strippable_data_path(pkg / "Examples" / "x.html", pkg)  # case-folded
        assert not _is_strippable_data_path(pkg / "templates" / "x.html", pkg)
        assert not _is_strippable_data_path(pkg / "data.txt", pkg)

    def test_write_imports_manifest_dumps_json(self, tmp_path):
        import json as _json

        from pytopyx.compilers.embed_build import _write_imports_manifest

        class _FakeNode:
            def __init__(self, name):
                self.name = name
                self.kind = "local"
                self.pure_python = True
                self.path = tmp_path / f"{name}.py"
                self.strict_imports = {"json"}
                self.tolerant_imports = set()

        class _FakeErr:
            name = "ghost"
            reason = "import not found"
            importer = "app"

        class _FakeGraph:
            nodes = {"app": _FakeNode("app")}
            errors = [_FakeErr()]
            skips = []
            created_inits = []

            def to_manifest(self):
                modules = [
                    {
                        "name": n.name,
                        "kind": n.kind,
                        "pure_python": n.pure_python,
                        "path": str(n.path),
                        "strict_imports": sorted(n.strict_imports),
                        "tolerant_imports": sorted(n.tolerant_imports),
                    }
                    for n in self.nodes.values()
                ]
                return {
                    "modules": modules,
                    "errors": [
                        {"name": e.name, "reason": e.reason, "importer": e.importer}
                        for e in self.errors
                    ],
                    "skips": [list(s) for s in self.skips],
                    "created_inits": [str(p) for p in self.created_inits],
                }

        target = tmp_path / "nested" / "imports.json"
        _write_imports_manifest(target, _FakeGraph())
        data = _json.loads(target.read_text(encoding="utf-8"))
        assert data["modules"][0]["name"] == "app"
        assert data["modules"][0]["strict_imports"] == ["json"]
        assert data["errors"][0]["name"] == "ghost"


def test_ship_tcl_uses_the_folder_of_the_python_dll(tmp_path):
    from pytopyx.compilers.discovery import PythonEnv
    from pytopyx.compilers.embed.runtime import ship_tcl

    app, out = tmp_path / "app", tmp_path / "out"
    for name, script in (("tcl8.6", "init.tcl"), ("tk8.6", "tk.tcl")):
        (app / "tcl" / name).mkdir(parents=True)
        (app / "tcl" / name / script).write_text("", encoding="utf-8")
    wrong = tmp_path / "wrong"
    py = PythonEnv(wrong, wrong, wrong, app / "python312.dll", "python312")

    assert ship_tcl(out, py)
    assert (out / "tcl" / "tcl8.6" / "init.tcl").is_file()
    assert (out / "tcl" / "tk8.6" / "tk.tcl").is_file()
