"""Tests for ``nativeio`` -- native DLL dependency tracing / copying.

The real ``pefile`` package may be absent, so the PE-parsing functions are
mocked; the search/copy/fallback logic is exercised against temp files.
"""

from __future__ import annotations

import time
import sys
from pathlib import Path

import pytest

import pytopyx.nativeio as nativeio


def test_is_system_dll_filters_os_provided():
    assert nativeio.is_system_dll("kernel32.dll")
    assert nativeio.is_system_dll("api-ms-win-crt-runtime-l1-1-0.dll")
    assert nativeio.is_system_dll("ucrtbase.dll")
    assert nativeio.is_system_dll("msvcrt.dll")
    assert not nativeio.is_system_dll("myapp.dll")
    assert not nativeio.is_system_dll("libzmq.dll")


def test_is_system_dll_filters_interpreter():
    for name in nativeio._interpreter_dll_names():
        assert nativeio.is_system_dll(name)
    assert nativeio.is_system_dll("python3.dll")
    assert not nativeio.is_system_dll("python3_11.dll")


def test_interpreter_dll_names_match_running_python():
    names = nativeio._interpreter_dll_names()
    expected = f"python{sys.version_info.major}{sys.version_info.minor}.dll"
    assert expected in names


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_resolves_to_windows_system(tmp_path, monkeypatch):
    windir = tmp_path / "Windows"
    system32 = windir / "System32"
    syswow64 = windir / "SysWOW64"
    system32.mkdir(parents=True)
    syswow64.mkdir()
    monkeypatch.setenv("SystemRoot", str(windir))
    dll = system32 / "setupapi.dll"
    dll.write_bytes(b"")
    wow = syswow64 / "win32u.dll"
    wow.write_bytes(b"")
    assert nativeio._resolves_to_windows_system(dll)
    assert nativeio._resolves_to_windows_system(wow)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_windows_system_dll_skipped_in_native_deps(tmp_path, monkeypatch):
    windir = tmp_path / "Windows"
    system32 = windir / "System32"
    system32.mkdir(parents=True)
    system_dll = system32 / "SETUPAPI.dll"
    system_dll.write_bytes(b"")
    pyd = tmp_path / "_core.pyd"
    helper = tmp_path / "helper.dll"
    helper.write_bytes(b"")

    def fake_imports(binary):
        if binary == pyd:
            return ["helper.dll", "SETUPAPI.dll"]
        if binary == helper:
            return []
        return []

    monkeypatch.setattr(nativeio, "_imports_pefile", fake_imports)
    monkeypatch.setattr(nativeio, "pefile_available", lambda: True)
    monkeypatch.setenv("SystemRoot", str(windir))

    deps = nativeio._native_dependencies(pyd, [tmp_path, system32], True, lambda m: None)
    assert helper in deps
    assert system_dll not in deps
    assert len(deps) == 1


def test_resolve_dll(tmp_path):
    dll = tmp_path / "helper.dll"
    dll.write_bytes(b"")
    search = [tmp_path]
    assert nativeio.resolve_dll("helper.dll", search) == dll
    assert nativeio.resolve_dll("missing.dll", search) is None


def test_package_native_dirs_orders_libs_and_same_dir(tmp_path):
    pyd = tmp_path / "pkg" / "_core.pyd"
    (tmp_path / "pkg" / ".libs").mkdir(parents=True)
    (tmp_path / "pkg" / "bin").mkdir()
    dirs = nativeio._package_native_dirs(pyd)
    names = [d.name for d in dirs]
    assert ".libs" in names and "bin" in names
    assert dirs[-1] == pyd.parent


def test_imports_system_dll_skipped_and_deps_resolved(tmp_path, monkeypatch):
    pyd = tmp_path / "_core.pyd"
    helper = tmp_path / "helper.dll"
    helper.write_bytes(b"")

    def fake_imports(binary):
        if binary == pyd:
            return ["helper.dll", "KERNEL32.dll"]
        if binary == helper:
            return []
        return []

    monkeypatch.setattr(nativeio, "_imports_pefile", fake_imports)
    monkeypatch.setattr(nativeio, "pefile_available", lambda: True)

    deps = nativeio._native_dependencies(pyd, [tmp_path], True, lambda m: None)
    assert helper in deps
    assert len(deps) == 1  # kernel32 filtered out


def test_native_dependencies_is_transitive(tmp_path, monkeypatch):
    pyd = tmp_path / "_core.pyd"
    a = tmp_path / "a.dll"
    b = tmp_path / "b.dll"
    a.write_bytes(b"")
    b.write_bytes(b"")

    def fake_imports(binary):
        return {
            pyd: ["a.dll"],
            a: ["b.dll"],
            b: [],
        }.get(binary, [])

    monkeypatch.setattr(nativeio, "_imports_pefile", fake_imports)
    monkeypatch.setattr(nativeio, "pefile_available", lambda: True)

    deps = nativeio._native_dependencies(pyd, [tmp_path], True, lambda m: None)
    assert set(deps) == {a, b}


def test_copy_with_dependencies_traces_dlls(tmp_path, monkeypatch):
    libs = tmp_path / "_libs"
    pyd = tmp_path / "src" / "pkg" / "_core.pyd"
    pyd.parent.mkdir(parents=True)
    pyd.write_bytes(b"\x00" * 8)
    dep = pyd.parent / "helper.dll"
    dep.write_bytes(b"\x00" * 8)

    monkeypatch.setattr(nativeio, "pefile_available", lambda: True)
    monkeypatch.setattr(
        nativeio,
        "_imports_pefile",
        lambda b: ["helper.dll"] if b == pyd else [],
    )

    ok = nativeio.copy_with_dependencies(libs, "pkg._core", pyd, log=lambda m: None)
    assert ok
    assert (libs / "pkg" / "_core.pyd").is_file()
    assert (libs / "pkg" / "helper.dll").is_file()


def test_copy_fallback_ships_package_native_dir(tmp_path, monkeypatch):
    libs = tmp_path / "_libs"
    pyd = tmp_path / "pkg" / "_core.pyd"
    pyd.parent.mkdir(parents=True)
    pyd.write_bytes(b"\x00" * 8)
    (pyd.parent / ".libs").mkdir()
    companion = pyd.parent / ".libs" / "libcore.dll"
    companion.write_bytes(b"\x00" * 8)

    monkeypatch.setattr(nativeio, "pefile_available", lambda: False)

    ok = nativeio.copy_with_dependencies(libs, "pkg._core", pyd, log=lambda m: None)
    assert ok
    assert (libs / "pkg" / "_core.pyd").is_file()
    assert (libs / "pkg" / "libcore.dll").is_file()


def test_fallback_skips_unrelated_siblings_and_pyd(tmp_path, monkeypatch):
    """The no-pefile fallback must not sweep the whole stdlib DLLs dir: sibling
    ``.pyd`` modules (separate extensions, not DLL deps) and unrelated DLLs are
    skipped, while a related companion DLL is still copied."""
    libs = tmp_path / "_libs"
    pyd = tmp_path / "DLLs" / "_sqlite3.pyd"
    pyd.parent.mkdir(parents=True)
    pyd.write_bytes(b"\x00" * 8)
    (pyd.parent / "_asyncio.pyd").write_bytes(b"\x00" * 8)
    (pyd.parent / "_tkinter.pyd").write_bytes(b"\x00" * 8)
    (pyd.parent / "sqlite3.dll").write_bytes(b"\x00" * 8)
    (pyd.parent / "tcl86t.dll").write_bytes(b"\x00" * 8)

    monkeypatch.setattr(nativeio, "pefile_available", lambda: False)

    ok = nativeio.copy_with_dependencies(libs, "_sqlite3", pyd, log=lambda m: None)
    assert ok
    assert (libs / "_sqlite3.pyd").is_file()
    assert (libs / "sqlite3.dll").is_file(), "related companion DLL copied"
    assert not (libs / "_asyncio.pyd").exists(), "sibling pyd must not be copied"
    assert not (libs / "_tkinter.pyd").exists(), "sibling pyd must not be copied"
    assert not (libs / "tcl86t.dll").exists(), "unrelated DLL must not be copied"


def test_extension_keeps_its_file_name(tmp_path, monkeypatch):
    """The package's data has the same file; two names would ship it twice."""
    monkeypatch.setattr(nativeio, "pefile_available", lambda: False)
    pyd = tmp_path / "pkg" / "_core.cp312-win_amd64.pyd"
    pyd.parent.mkdir()
    pyd.write_bytes(b"\x00" * 8)
    libs = tmp_path / "_libs"
    nativeio.copy_with_dependencies(libs, "pkg._core", pyd)
    assert [p.name for p in (libs / "pkg").iterdir()] == [pyd.name]


def test_dll_relates_to_module():
    assert nativeio._dll_relates_to_module("sqlite3", "_sqlite3")
    assert nativeio._dll_relates_to_module("libssl-3", "_ssl")
    assert nativeio._dll_relates_to_module("libcrypto-3", "_hashlib")
    assert nativeio._dll_relates_to_module("libmpdec-3", "_decimal")
    assert not nativeio._dll_relates_to_module("tcl86t", "_sqlite3")
    assert not nativeio._dll_relates_to_module("", "_sqlite3")


def test_strip_dll_version():
    assert nativeio._strip_dll_version("libssl-3") == "libssl"
    assert nativeio._strip_dll_version("zlib1") == "zlib"
    assert nativeio._strip_dll_version("sqlite3") == "sqlite"


class TestPeImportsCache:
    """The PE import-table read is cached by (path, size, mtime), so a warm
    build does not re-parse binaries that did not change on disk."""

    def test_reuses_cache_without_reparsing(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PYTOPYX_CCACHE_DIR", str(tmp_path / "cc"))
        fixture = tmp_path / "_core.pyd"
        fixture.write_bytes(b"PE-BYTES-\x00" * 8)
        writes = []

        def fake_parse(binary):
            writes.append(binary)
            return ["helper.dll"]

        monkeypatch.setattr(nativeio, "_parse_pe_imports", fake_parse)
        assert nativeio._imports_pefile(fixture) == ["helper.dll"]
        assert nativeio._imports_pefile(fixture) == ["helper.dll"]
        assert len(writes) == 1, "second read must come from the cache"

    def test_invalidates_on_file_change(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PYTOPYX_CCACHE_DIR", str(tmp_path / "cc"))
        fixture = tmp_path / "_core.pyd"
        fixture.write_bytes(b"OLD-DATA")
        writes: "list[bytes]" = []

        def fake_parse(binary):
            writes.append(binary.read_bytes())
            return ["old.dll"]

        monkeypatch.setattr(nativeio, "_parse_pe_imports", fake_parse)
        assert nativeio._imports_pefile(fixture) == ["old.dll"]

        # Different bytes (and size/mtime) -> a different cache key.
        monkeypatch.setattr(
            nativeio, "_parse_pe_imports", lambda b: (writes.append(b.read_bytes()) or ["new.dll"])
        )
        time.sleep(0.01)
        fixture.write_bytes(b"NEW-DATA-LONGER")
        assert nativeio._imports_pefile(fixture) == ["new.dll"]
        assert writes == [b"OLD-DATA", b"NEW-DATA-LONGER"]

    def test_missing_binary_returns_none_without_parse(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PYTOPYX_CCACHE_DIR", str(tmp_path / "cc"))
        calls = []
        monkeypatch.setattr(
            nativeio, "_parse_pe_imports", lambda b: calls.append(b)
        )
        assert nativeio._imports_pefile(tmp_path / "absent.dll") is None
        assert calls == [], "no stat -> no parse, no cache write"

    def test_none_result_cached_roundtrip(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PYTOPYX_CCACHE_DIR", str(tmp_path / "cc"))
        fixture = tmp_path / "notpe.dll"
        fixture.write_bytes(b"data")
        calls = []
        monkeypatch.setattr(nativeio, "_parse_pe_imports",
                            lambda b: (calls.append(b) or None))
        assert nativeio._imports_pefile(fixture) is None
        assert nativeio._imports_pefile(fixture) is None
        assert len(calls) == 1, "None (no-imports) result is cached too"
