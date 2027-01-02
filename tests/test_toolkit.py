"""Unit tests for the low-level compiler build helpers in
``pytopyx.compilers.toolkit``.

These helpers are platform-independent and do not need a real C compiler or
Cython, so they run in the fast unit job.
"""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

from pytopyx.compilers.discovery import PythonEnv
from pytopyx.compilers.toolkit import (
    _ccache_gc,
    _ccache_get,
    _ccache_key,
    _ccache_put,
    _cythonize,
    _mingw_import_lib,
    _pxd_digest,
    _stale_work_dirs,
    _vcvarsall_for,
    _work_dir,
    _write_pxd_deps,
    cleanup_temp_dirs,
)


class TestWorkDir:
    def test_cleans_up_on_success(self):
        with _work_dir("pytopyx-test-") as work:
            assert work.is_dir()
            marker = work / "f.txt"
            marker.write_text("x", encoding="utf-8")
            assert marker.is_file()
        assert not work.exists()

    def test_cleans_up_on_exception(self):
        with pytest.raises(RuntimeError):
            with _work_dir("pytopyx-test-") as work:
                raise RuntimeError("boom")
        assert not work.exists()

    def test_prefix_respected(self):
        with _work_dir("pytopyx-prefix-") as work:
            assert work.name.startswith("pytopyx-prefix-")


class TestTempCleanup:
    def _make_temp(self, prefix="pytopyx-test-", age_days=0):
        import os
        import tempfile
        import time
        from pathlib import Path

        d = Path(tempfile.mkdtemp(prefix=prefix))
        if age_days:
            old = time.time() - age_days * 86400
            os.utime(d, (old, old))
        return d

    def test_stale_dirs_respect_age(self):
        import tempfile

        fresh = self._make_temp("pytopyx-stale-", age_days=0)
        stale = self._make_temp("pytopyx-stale-", age_days=10)
        try:
            found = _stale_work_dirs("pytopyx-stale-", older_than_days=7)
            assert fresh not in found
            assert stale in found
        finally:
            import shutil

            shutil.rmtree(fresh, ignore_errors=True)
            shutil.rmtree(stale, ignore_errors=True)

    def test_cleanup_removes_stale_only(self):
        fresh = self._make_temp("pytopyx-clean-", age_days=0)
        stale = self._make_temp("pytopyx-clean-", age_days=10)
        try:
            removed = cleanup_temp_dirs("pytopyx-clean-", older_than_days=7)
            assert removed >= 1
            assert not stale.exists()
            assert fresh.exists()
        finally:
            import shutil

            shutil.rmtree(fresh, ignore_errors=True)
            shutil.rmtree(stale, ignore_errors=True)

    def test_cleanup_force_removes_all(self):
        fresh = self._make_temp("pytopyx-force-", age_days=0)
        try:
            removed = cleanup_temp_dirs("pytopyx-force-", force=True)
            assert removed >= 1
            assert not fresh.exists()
        finally:
            import shutil

            shutil.rmtree(fresh, ignore_errors=True)


class TestWritePxdDeps:
    def test_writes_nested_package_pxd(self, tmp_path):
        _write_pxd_deps(tmp_path, {"pkg.mod": "cdef int x"})
        assert (tmp_path / "pkg" / "mod.pxd").exists()
        assert (tmp_path / "pkg" / "mod.pxd").read_text(encoding="utf-8") == "cdef int x"
        # a marker __init__.pxd is created so Cython descends into pkg/
        assert (tmp_path / "pkg" / "__init__.pxd").exists()

    def test_writes_flat_module_pxd(self, tmp_path):
        _write_pxd_deps(tmp_path, {"helpers": "cdef double f(double a)"})
        assert (tmp_path / "helpers.pxd").exists()

    def test_empty_does_nothing(self, tmp_path):
        _write_pxd_deps(tmp_path, {})
        assert list(tmp_path.iterdir()) == []


class TestMingwImportLib:
    def test_uses_existing_classic_lib(self, tmp_path, monkeypatch):
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        cc = bin_dir / "gcc.exe"
        cc.touch()
        py = PythonEnv(base=tmp_path, include_dir=bin_dir, libs_dir=tmp_path,
                       dll=None, pyname="python312")
        from pytopyx.compilers import toolkit

        # Simulate the classic lib present next to the Python install.
        classic = tmp_path / "libpython312.a"
        classic.write_bytes(b"classic")
        assert _mingw_import_lib(cc, py) == classic


class TestCompileCache:
    def test_put_roundtrip(self, tmp_path):
        src = tmp_path / "in.c"
        src.write_text("int x;", encoding="utf-8")
        _ccache_put("c", "abc", src)
        cached = _ccache_get("c", "abc")
        assert cached is not None
        assert cached.read_text(encoding="utf-8") == "int x;"

    def test_miss_returns_none(self, tmp_path):
        assert _ccache_get("o", "does-not-exist") is None

    def test_key_depends_on_all_parts(self):
        k1 = _ccache_key("a", "b", b"c")
        k2 = _ccache_key("a", "b", b"c")
        k3 = _ccache_key("a", "b", b"d")
        assert k1 == k2
        assert k1 != k3
        assert len(k1) == 64

    def test_get_returns_under_patched_root(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PYTOPYX_CCACHE_DIR", str(tmp_path / "cc"))
        src = tmp_path / "f.o"
        src.write_bytes(b"obj")
        _ccache_put("o", "k", src)
        assert (_ccache_get("o", "k") == tmp_path / "cc" / "o" / "k")
        assert (_ccache_get("o", "k")).read_bytes() == b"obj"


class TestCacheSweep:
    @pytest.fixture(autouse=True)
    def root(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PYTOPYX_CCACHE_DIR", str(tmp_path / "cc"))
        return tmp_path / "cc"

    @staticmethod
    def _entry(root, name, age_days, kind="o", size=10):
        path = root / kind / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * size)
        used = time.time() - age_days * 86400
        os.utime(path, (used, used))
        return path

    def test_removes_old_entries_but_not_program_lists(self, root):
        old, new = self._entry(root, "old", 40), self._entry(root, "new", 1)
        programs = self._entry(root, "list", 40, kind="programs")
        assert _ccache_gc() == 1
        assert not old.exists() and new.exists() and programs.exists()

    def test_keeps_the_size_limit(self, root):
        entries = [self._entry(root, str(age), age) for age in (3, 2, 1)]
        assert _ccache_gc(max_bytes=20) == 1
        assert [e.exists() for e in entries] == [False, True, True]

    def test_used_entry_stays(self, root):
        entry = self._entry(root, "k", 40)
        assert _ccache_get("o", "k") == entry
        assert _ccache_gc() == 0

    def test_a_single_build_sweeps_once_a_day(self, root, tmp_path):
        src = self._entry(tmp_path, "src", 40)
        old = self._entry(root, "old", 40)
        _ccache_put("o", "k", src)
        assert not old.exists() and (root / "o" / "k").exists()
        again = self._entry(root, "again", 40)
        _ccache_put("o", "k2", src)
        assert again.exists()


class TestPxdDigest:
    def test_hashes_sorted_pxds(self, tmp_path):
        (tmp_path / "a.pxd").write_text("cdef int a", encoding="utf-8")
        (tmp_path / "sub").mkdir()
        (tmp_path / "sub" / "b.pxd").write_text("cdef int b", encoding="utf-8")
        d1 = _pxd_digest([tmp_path])
        # Recreating identical pxds yields the same digest.
        (tmp_path / "a.pxd").write_text("cdef int a", encoding="utf-8")
        d2 = _pxd_digest([tmp_path])
        assert d1 == d2
        assert d1 != b""

    def test_empty_without_pxds(self, tmp_path):
        assert _pxd_digest([tmp_path]) == b""
