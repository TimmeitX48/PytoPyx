"""Offline tests for ``pytopyx.libsdl`` (PyPI JSON mini-resolver).

The resolver talks to a fake PyPI index built on disk; ``file://`` URLs and a
temporary ``PYTOPYX_LIBS_DIR`` keep every test hermetic (no network at all).

One end-to-end ``build_embed`` test proves that installed libraries are
auto-included in real embed builds; it needs a C compiler and is skipped
otherwise (same guard as ``tests/integration/test_embed.py``).
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from pytopyx import libsdl


def _wheel_bytes(dist: str, version: str, payload: dict, data_payload: "dict | None" = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{dist}-{version}.dist-info/METADATA", f"Name: {dist}\nVersion: {version}\n")
        zf.writestr(f"{dist}-{version}.dist-info/WHEEL", "Wheel-Version: 1.0\n")
        for rel, data in (payload or {}).items():
            zf.writestr(rel, data)
        for rel, data in (data_payload or {}).items():
            zf.writestr(f"{dist}-{version}.data/purelib/{rel}", data)
    return buf.getvalue()


def _sdist_bytes(name: str, version: str, payload: dict) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel, data in payload.items():
            raw = io.BytesIO(data if isinstance(data, bytes) else data.encode())
            info = tarfile.TarInfo(f"{name}-{version}/{rel}")
            info.size = len(raw.getvalue())
            tf.addfile(info, raw)
    return buf.getvalue()


def _add_pkg(
    root: Path,
    name: str,
    version: str,
    payload: "dict | None" = None,
    deps: "list[str] | None" = None,
    data_payload: "dict | None" = None,
    tags: "tuple | None" = None,
    version_redirect: "str | None" = None,
    sdist: "dict | None" = None,
) -> None:
    tags = tags or (f"cp{libsdl.sys_minor()}", f"cp{libsdl.sys_minor()}", libsdl._target()["platform"])
    files_dir = root / "files"
    files_dir.mkdir(parents=True, exist_ok=True)
    filename = f"{name}-{version}-{'-'.join(tags)}.whl"
    body = _wheel_bytes(name, version, payload or {f"{name}/__init__.py": b"VALUE = 'ok'\n"}, data_payload)
    (files_dir / filename).write_bytes(body)
    informative_ver = version_redirect or version
    pypi_dir = root / "pypi" / name
    pypi_dir.mkdir(parents=True, exist_ok=True)
    release_name = informative_ver
    entry = {
        "filename": filename,
        "packagetype": "bdist_wheel",
        "url": (files_dir / filename).as_uri(),
        "digests": {"sha256": hashlib.sha256(body).hexdigest()},
    }
    if sdist is not None:
        sf = f"{name}-{informative_ver}.tar.gz"
        sbody = _sdist_bytes(name, informative_ver, sdist)
        (files_dir / sf).write_bytes(sbody)
        entry = [
            entry,
            {
                "filename": sf,
                "packagetype": "sdist",
                "url": (files_dir / sf).as_uri(),
                "digests": {"sha256": hashlib.sha256(sbody).hexdigest()},
            },
        ]
    releases = {release_name: entry if isinstance(entry, list) else [entry]}
    info = {"name": name, "version": informative_ver, "requires_dist": deps or []}
    (pypi_dir / "json").write_text(json.dumps({"info": info, "releases": releases}), encoding="utf-8")


def _index(root: Path) -> str:
    return root.as_uri()


@pytest.fixture
def libs_dir(tmp_path, monkeypatch):
    d = tmp_path / "libs"
    monkeypatch.setenv(libsdl.LIBS_ENVVAR, str(d))
    return d


class TestAliases:
    def test_import_to_dist(self):
        assert libsdl.import_to_dist("clr") == "pythonnet"
        assert libsdl.import_to_dist("webview") == "pywebview"
        assert libsdl.import_to_dist("PIL") == "pillow"
        assert libsdl.import_to_dist("webview.gui.something") == "pywebview"
        assert libsdl.import_to_dist("requests") == "requests"

    def test_parse_requested(self):
        assert libsdl._parse_requested("webview") == ("pywebview", "")
        assert libsdl._parse_requested("pythonnet~=3.2") == ("pythonnet", "~=3.2")
        assert libsdl._parse_requested("alpha>=9,<10") == ("alpha", ">=9,<10")


class TestVersionAndMarkers:
    def test_versions_in_pep440_order(self):
        order = ["1.0.dev1", "1.0a1", "1.0b2", "1.0rc1", "1.0", "1.0.post1", "1.0.post10",
                 "1.0.1", "1.2", "1.10", "2.0rc1", "2.0", "1!0.1"]
        assert sorted(reversed(order), key=libsdl._ver_parts) == order
        assert libsdl._cmp("1.0", "1.0.0") == 0
        assert libsdl._ver_parts("not a version") < libsdl._ver_parts("0.0.dev0")

    def test_prerelease(self):
        for version in ("1.0", "1.0.post1", "1.0-1", "1.0.post2+local", "2024.1"):
            assert not libsdl._is_prerelease(version), version
        for version in ("1.0a1", "1.0.0b2", "1.0-rc.1", "1.0.dev3", "1.0.post1.dev2"):
            assert libsdl._is_prerelease(version), version

    def test_upper_bound_excludes_its_prereleases(self):
        assert not libsdl._satisfies("<2.0", "2.0rc1")
        assert libsdl._satisfies("<2.0", "1.9rc1")
        assert libsdl._satisfies("<2.0rc2", "2.0rc1")

    @staticmethod
    def _pick(*wheels):
        releases = {}
        for version, py, abi in wheels:
            releases.setdefault(version, []).append({
                "packagetype": "bdist_wheel",
                "filename": f"foo-{version}-{py}-{abi}-any.whl"})
        version, entry = libsdl._pick_version("foo", {"releases": releases}, None)
        return version, entry["filename"].split("-")[2]

    def test_newest_version_beats_the_better_wheel(self):
        own = f"cp{libsdl.sys_minor()}"
        assert self._pick(("1.0", own, own), ("2.0", own, "abi3")) == ("2.0", own)
        assert self._pick(("1.0", own, own), ("2.0", "py3", "none")) == ("2.0", "py3")
        assert self._pick(("2.0", "py3", "none"), ("2.0", own, own)) == ("2.0", own)
        assert self._pick(("1.0", own, own), ("2.0rc1", own, own))[0] == "1.0"
        assert self._pick(("1.0", own, own), ("1.0.post1", own, own))[0] == "1.0.post1"
        assert self._pick(("1.0.1", own, own), ("1.0.post1", own, own))[0] == "1.0.1"

    def test_satisfies(self):
        assert libsdl._satisfies("", "3.2.1")
        assert libsdl._satisfies(">=1,<2", "1.5")
        assert not libsdl._satisfies(">=1,<2", "2.0")
        assert libsdl._satisfies("~=3.2", "3.2.1")
        assert libsdl._satisfies("~=3.2", "3.9")
        assert not libsdl._satisfies("~=3.2", "4.0")
        assert not libsdl._satisfies("~=3.2", "3.1")
        assert libsdl._satisfies("~=3.2.1", "3.2.9")
        assert not libsdl._satisfies("~=3.2.1", "3.3")
        assert libsdl._satisfies("==1.*", "1.7")
        assert not libsdl._satisfies("==1.*", "2.0")
        assert libsdl._satisfies("!=2.0,>=2", "2.1")
        assert not libsdl._satisfies("!=2.*,>=2", "2.4")

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
    def test_env_marker(self):
        assert libsdl.env_marker("platform_system == 'Windows'") is True
        assert libsdl.env_marker(f"sys_platform == '{sys.platform}'") is True
        assert libsdl.env_marker(f"os_name == '{os.name}'") is True
        assert libsdl.env_marker("python_version >= '3.8'") is True
        assert libsdl.env_marker("python_version == '3.0'") is False
        assert libsdl.env_marker("platform_machine == 'INVALID'" ) is False
        assert libsdl.env_marker("extra == 'x'") is False
        assert libsdl.env_marker("") is True

    @pytest.mark.parametrize("marker, expected", [
        ("python_version < '3' or python_version >= '3.8'", True),
        ("python_version < '3' and os_name == 'x' or python_version > '3'", True),
        ("python_version > '3' and (os_name == 'x' or python_version < '3')", False),
        ("(python_version > '3')and(os_name != 'x')", True),
        ("'3.8' <= python_version", True),
        ("'3.8' > python_version", False),
        ("python_version == '3.*'", True),
        ("python_version ~= '3.8'", True),
        ("python_version not in '2.6, 2.7'", True),
        ("python_version in '2.6, 2.7'", False),
        ("'nope' in sys_platform", False),
        ("sys_platform == 'a and b' or os_name == \"(\"", False),
        ("python_version > '3' and extra == 'test'", False),
        ("extra == 'test' or python_version > '3'", True),
        ("no_such_name == '1'", True),  # cannot be read: rather install too much
        ("python_version >", True),
    ])
    def test_compound_markers(self, marker, expected):
        assert libsdl.env_marker(marker) is expected

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
    def test_compat_score(self):
        own = f"cp{libsdl.sys_minor()}"
        plat = libsdl._target()["platform"]
        assert libsdl._compat_score(own, own, plat) == 150
        assert libsdl._compat_score(own, "abi3", plat) == 140
        assert libsdl._compat_score(own, "none", plat) == 130
        assert libsdl._compat_score("cp38", "abi3", plat) == 125
        assert libsdl._compat_score("cp399", "abi3", plat) is None
        assert libsdl._compat_score("py3", "none", "any") == 90
        assert libsdl._compat_score("py3", "none", plat) == 105
        assert libsdl._compat_score("cp38", "cp38", plat) is None
        latin = "win_amd64" if os.name == "nt" else "linux_x86_64"
        unknown = "linux_x86_64" if os.name == "nt" else "win_amd64"
        assert libsdl._compat_score(own, own, latin) == 150
        assert libsdl._compat_score(own, own, unknown) is None
        # multi-tag wheels: cp312-rich python + exact plat beat py3 metawheels
        assert libsdl._compat_score(
            f"cp38.{own}", "none", "win32.win_amd64"
        ) == 130
        # exact platform beats a runnable-but-older one
        if plat == "win_amd64":
            assert libsdl._compat_score(own, own, "win32") < libsdl._compat_score(own, own, "win_amd64")


class TestRequiresPython:
    @pytest.fixture(autouse=True)
    def python(self, monkeypatch):
        """The specifiers are checked against Python 3.12.4."""
        monkeypatch.setattr(libsdl, "_python_version", lambda: "3.12.4")

    @pytest.mark.parametrize("spec", [
        None, "", ">=3.9", ">=3.6, <4", ">=3.6,<4.0", "~=3.7", ">=3.12", "<3.13,>=3.9",
        ">=2.7,!=3.0.*,!=3.1.*,!=3.2.*", ">=3.6.*", "<4.*", "==3.*", "==3.12.*", ">=3.6 <4"])
    def test_accepted(self, spec):
        assert libsdl._python_ok({"requires_python": spec})

    @pytest.mark.parametrize("spec", [
        ">=3.13", "<3.12", ">=3.7,<3.11", "~=3.11.0", "==3.1.*", "!=3.12.*", "==2.7.*", "<3"])
    def test_refused(self, spec):
        assert not libsdl._python_ok({"requires_python": spec})

    def test_older_version_with_its_own_dependencies(self, tmp_path, libs_dir):
        any_wheel = ("py3", "none", "any")
        _add_pkg(tmp_path, "alpha", "1.0", deps=["olddep"], tags=any_wheel)
        page = tmp_path / "pypi" / "alpha" / "json"
        old = json.loads(page.read_text(encoding="utf-8"))
        _add_pkg(tmp_path, "alpha", "2.0", deps=["newdep"], tags=any_wheel)
        new = json.loads(page.read_text(encoding="utf-8"))
        new["releases"]["2.0"][0]["requires_python"] = ">=3.13"
        new["releases"].update(old["releases"])
        page.write_text(json.dumps(new), encoding="utf-8")
        own = page.parent / "1.0" / "json"
        own.parent.mkdir()
        own.write_text(json.dumps(old), encoding="utf-8")
        for dep in ("olddep", "newdep"):
            _add_pkg(tmp_path, dep, "1.0", tags=any_wheel)
        libsdl.fetch(["alpha"], index=_index(tmp_path))
        assert {d: p["version"] for d, p in libsdl.list_installed().items()} == {
            "alpha": "1.0", "olddep": "1.0"}

    def test_sdist_for_another_python_is_refused(self, tmp_path, libs_dir):
        _add_pkg(tmp_path, "beta", "1.0", tags=("cp27", "cp27", "any"),
                 sdist={"beta/__init__.py": b""})
        page = tmp_path / "pypi" / "beta" / "json"
        data = json.loads(page.read_text(encoding="utf-8"))
        data["releases"]["1.0"][1]["requires_python"] = "<3"
        page.write_text(json.dumps(data), encoding="utf-8")
        with pytest.raises(libsdl.LibsError, match="no wheel or usable"):
            libsdl.fetch(["beta"], index=_index(tmp_path))
        assert not (libs_dir / "beta").exists()


class TestFetch:
    def test_fetch_single(self, tmp_path, libs_dir):
        _add_pkg(tmp_path, "alpha", "1.0")
        got = libsdl.fetch(["alpha"], index=_index(tmp_path))
        assert "alpha" in got
        assert (libs_dir / "alpha" / "__init__.py").is_file()
        meta = libsdl.list_installed()
        assert meta["alpha"]["version"] == "1.0"
        assert libsdl.installed_dir() == libs_dir

    def test_fetch_alias(self, tmp_path, libs_dir):
        _add_pkg(tmp_path, "pythonnet", "3.2.1")
        got = libsdl.fetch(["clr"], index=_index(tmp_path))
        assert "pythonnet" in got
        assert (libs_dir / "pythonnet" / "__init__.py").is_file()

    def test_fetch_transitive_deps_and_markers(self, tmp_path, libs_dir):
        _add_pkg(tmp_path, "alpha", "1.0", deps=[
            "btest>=1",
            "ctest; platform_system == 'Windows'",
            "dtest; extra == 'x'",
        ])
        _add_pkg(tmp_path, "btest", "2.5")
        _add_pkg(tmp_path, "ctest", "0.1")
        _add_pkg(tmp_path, "dtest", "9.9")
        got = libsdl.fetch(["alpha"], index=_index(tmp_path))
        assert "alpha" in got and "btest" in got
        meta = libsdl.list_installed()
        assert "dtest" not in meta  # extra markers never install
        assert ("ctest" in meta) == (os.name == "nt")

    def test_fetch_spec_selects_newest_compatible(self, tmp_path, libs_dir):
        _add_pkg(tmp_path, "delta", "8.0")
        _add_pkg(tmp_path, "delta", "9.2")
        libsdl.fetch(["delta>=9"], index=_index(tmp_path))
        assert libsdl.list_installed()["delta"]["version"] == "9.2"

    def test_fetch_no_compatible_wheel_raises(self, tmp_path, libs_dir):
        plat = "linux_x86_64" if os.name == "nt" else "win_amd64"
        tags = (f"cp{libsdl.sys_minor()}", f"cp{libsdl.sys_minor()}", plat)
        _add_pkg(tmp_path, "alien", "1.0", tags=tags)
        with pytest.raises(libsdl.LibsError):
            libsdl.fetch(["alien"], index=_index(tmp_path))

    def test_fetch_installs_sdist_fallback(self, tmp_path, libs_dir):
        _add_pkg(tmp_path, "alpha", "1.0", deps=["sdistpkg"])
        _add_pkg(
            tmp_path, "sdistpkg", "0.1.0",
            sdist={"sdistpkg/__init__.py": b"VALUE = 'sd'\n"},
        )
        got = libsdl.fetch(["alpha"], index=_index(tmp_path))
        assert "alpha" in got and "sdistpkg" in got
        assert (libs_dir / "sdistpkg" / "__init__.py").is_file()

    @pytest.mark.parametrize("src", ["", "src/"])
    def test_sdist_installs_only_the_library(self, tmp_path, libs_dir, src):
        _add_pkg(tmp_path, "alpha", "1.0", deps=["sdistpkg"])
        _add_pkg(
            tmp_path, "sdistpkg", "0.1.0", tags=("cp27", "cp27", "any"),
            sdist={
                "setup.py": b"", "README.md": b"", "docs/conf.py": b"",
                "tests/__init__.py": b"", "tests/test_it.py": b"",
                f"{src}sdistpkg/__init__.py": b"",
                f"{src}sdistpkg/tests/__init__.py": b"",
                f"{src}sdistpkg/data.json": b"{}",
                f"{src}_sdistpkg.py": b"",
                f"{src}sdistpkg.egg-info/top_level.txt": b"_sdistpkg\nsdistpkg\n",
            },
        )
        libsdl.fetch(["alpha"], index=_index(tmp_path))
        installed = {
            p.relative_to(libs_dir).as_posix() for p in libs_dir.rglob("*")
            if p.is_file() and p.suffix in (".py", ".md", ".txt", ".json")
        }
        assert {f for f in installed if not f.startswith("alpha") and "/" in f or f.endswith(".py")} == {
            "_sdistpkg.py", "sdistpkg/__init__.py", "sdistpkg/tests/__init__.py",
            "sdistpkg/data.json", "alpha/__init__.py",
        }

    def test_fetch_skips_unusable_dependency(self, tmp_path, libs_dir, capsys):
        _add_pkg(tmp_path, "alpha", "1.0", deps=["inert"])
        inert = tmp_path / "pypi" / "inert"
        inert.mkdir(parents=True)
        # release exists but provides no importable package at all
        tar = io.BytesIO()
        with tarfile.open(fileobj=tar, mode="w:gz") as tf:
            raw = io.BytesIO(b"just a readme")
            info = tarfile.TarInfo("inert-0.1.0/README.txt")
            info.size = len(raw.getvalue())
            tf.addfile(info, raw)
        blob = tar.getvalue()
        (tmp_path / "files").mkdir(parents=True, exist_ok=True)
        (tmp_path / "files" / "inert-0.1.0.tar.gz").write_bytes(blob)
        (inert / "json").write_text(json.dumps({
            "info": {"name": "inert", "version": "0.1.0", "requires_dist": []},
            "releases": {"0.1.0": [
                {"filename": "inert-0.1.0.tar.gz", "packagetype": "sdist",
                 "url": (tmp_path / "files" / "inert-0.1.0.tar.gz").as_uri(),
                 "digests": {"sha256": hashlib.sha256(blob).hexdigest()}}
            ]},
        }), encoding="utf-8")
        got = libsdl.fetch(["alpha"], index=_index(tmp_path))
        assert "alpha" in got
        assert "inert" not in libsdl.list_installed()
        assert "warning" in capsys.readouterr().out

    def test_fetch_upgrade_replaces_and_cleans(self, tmp_path, libs_dir):
        _add_pkg(tmp_path, "gamma", "1.0", payload={"gamma/value.txt": b"old"})
        libsdl.fetch(["gamma"], index=_index(tmp_path))
        assert (libs_dir / "gamma" / "value.txt").read_bytes() == b"old"
        _add_pkg(tmp_path, "gamma", "2.0", payload={"gamma/value.txt": b"new", "gamma/extra.txt": b"x"})
        libsdl.upgrade("gamma", index=_index(tmp_path))
        meta = libsdl.list_installed()
        assert meta["gamma"]["version"] == "2.0"
        assert (libs_dir / "gamma" / "value.txt").read_bytes() == b"new"
        assert not (libs_dir / "gamma" / "old-removed.txt").exists()

    def test_folders_listed_in_a_wheel(self, tmp_path, libs_dir):
        _add_pkg(tmp_path, "theta", "1.0", payload={
            "theta/": b"", "theta/sub/": b"", "theta/__init__.py": b"", "theta/sub/a.py": b""})
        libsdl.fetch(["theta"], index=_index(tmp_path))
        assert (libs_dir / "theta" / "sub" / "a.py").is_file()

    def test_file_listed_twice_in_a_wheel(self, tmp_path, libs_dir):
        _add_pkg(tmp_path, "kappa", "1.0", payload={"kappa/__init__.py": b"1"},
                 data_payload={"kappa/__init__.py": b"2"})
        libsdl.fetch(["kappa"], index=_index(tmp_path))
        assert (libs_dir / "kappa" / "__init__.py").read_bytes() == b"2"

    def test_unpack_flattens_data_purelib(self, tmp_path, libs_dir):
        _add_pkg(
            tmp_path, "flat", "1.0",
            data_payload={"flatroot.py": b"ROOT = 1\n"},
        )
        libsdl.fetch(["flat"], index=_index(tmp_path))
        assert (libs_dir / "flatroot.py").is_file()

    def test_remove_cleans_files_and_manifest(self, tmp_path, libs_dir):
        _add_pkg(tmp_path, "zeta", "1.0")
        _add_pkg(tmp_path, "eta", "2.0")
        libsdl.fetch(["zeta", "eta"], index=_index(tmp_path))
        removed = libsdl.remove("zeta")
        assert removed == ["zeta"]
        assert not (libs_dir / "zeta").exists()
        assert "zeta" not in libsdl.list_installed()
        assert "eta" in libsdl.list_installed()


class TestGraphDigest:
    def test_manifest_digest_changes_on_install(self, tmp_path, libs_dir):
        assert libsdl.manifest_digest() == ""
        before = libsdl.installed_dir()
        assert before is None
        _add_pkg(tmp_path, "theta", "1.0")
        libsdl.fetch(["theta"], index=_index(tmp_path))
        after = libsdl.manifest_digest()
        assert len(after) == 64 and after != ""
        assert libsdl.installed_dir() == libs_dir


class TestLocking:
    def test_lock_released_after_fetch(self, tmp_path, libs_dir):
        _add_pkg(tmp_path, "alpha", "1.0")
        libsdl.fetch(["alpha"], index=_index(tmp_path))
        assert not (libs_dir / libsdl._LOCKS_DIR / libsdl._LOCK_FILE).exists()

    def test_live_lock_blocks_concurrent_fetch(self, tmp_path, libs_dir, monkeypatch):
        lock_dir = libs_dir / libsdl._LOCKS_DIR
        lock_dir.mkdir(parents=True)
        (lock_dir / libsdl._LOCK_FILE).write_text(f"{os.getpid()}\n", encoding="utf-8")
        monkeypatch.setattr(libsdl, "_LOCK_WAIT", 0.0)
        _add_pkg(tmp_path, "alpha", "1.0")
        with pytest.raises(libsdl.LibsError, match="lock"):
            libsdl.fetch(["alpha"], index=_index(tmp_path))
        assert (lock_dir / libsdl._LOCK_FILE).exists()  # foreign lock untouched

    def test_stale_lock_is_broken(self, tmp_path, libs_dir):
        lock_dir = libs_dir / libsdl._LOCKS_DIR
        lock_dir.mkdir(parents=True)
        lock = lock_dir / libsdl._LOCK_FILE
        lock.write_text("999999\n", encoding="utf-8")
        old = time.time() - (libsdl._LOCK_STALE * 2)
        os.utime(lock, (old, old))
        _add_pkg(tmp_path, "alpha", "1.0")
        libsdl.fetch(["alpha"], index=_index(tmp_path))
        assert "alpha" in libsdl.list_installed()
        assert not lock.exists()  # released by the new owner


class TestRobustness:
    def test_corrupt_manifest_recovers_on_install(self, tmp_path, libs_dir, capsys):
        lp = libs_dir / libsdl.MANIFEST
        lp.parent.mkdir(parents=True)
        lp.write_text("{ this is not json", encoding="utf-8")
        assert libsdl.list_installed() == {}
        assert "corrupt" in capsys.readouterr().err
        _add_pkg(tmp_path, "alpha", "1.0")
        libsdl.fetch(["alpha"], index=_index(tmp_path))
        assert "alpha" in libsdl.list_installed()
        assert isinstance(json.loads(lp.read_text(encoding="utf-8")), dict)

    def test_failed_upgrade_preserves_previous_install(self, tmp_path, libs_dir):
        _add_pkg(tmp_path, "gamma", "1.0", payload={"gamma/value.txt": b"old"})
        libsdl.fetch(["gamma"], index=_index(tmp_path))
        # simulate a mirror that lists 2.0 but whose wheel URL is dead
        files_dir = tmp_path / "files"
        (tmp_path / "pypi" / "gamma").mkdir(parents=True, exist_ok=True)
        (tmp_path / "pypi" / "gamma" / "json").write_text(json.dumps({
            "info": {"name": "gamma", "version": "2.0", "requires_dist": []},
            "releases": {"1.0": [{
                "filename": "gamma-1.0-cp312-cp312-win_amd64.whl",
                "packagetype": "bdist_wheel",
                "url": (files_dir / "gamma-1.0-cp312-cp312-win_amd64.whl").as_uri(),
                "digests": {"sha256": "0" * 64},
            }], "2.0": [{
                "filename": "gamma-2.0-cp312-cp312-win_amd64.whl",
                "packagetype": "bdist_wheel",
                "url": (files_dir / "missing-2.0.whl").as_uri(),
                "digests": {"sha256": "0" * 64},
            }]},
        }), encoding="utf-8")
        with pytest.raises(libsdl.LibsError):
            libsdl.upgrade("gamma", index=_index(tmp_path))
        assert libsdl.list_installed()["gamma"]["version"] == "1.0"
        assert (libs_dir / "gamma" / "value.txt").read_bytes() == b"old"
        assert not [p.name for p in libs_dir.glob(".dl-*")]

    def test_broken_wheel_keeps_the_installed_version(self, tmp_path, libs_dir):
        _add_pkg(tmp_path, "gamma", "1.0", payload={"gamma/value.txt": b"old"})
        libsdl.fetch(["gamma"], index=_index(tmp_path))
        _add_pkg(tmp_path, "gamma", "2.0", payload={"gamma/value.txt": b"new", "gamma/b.bin": b"x" * 99})
        # The last file is damaged, the checksum of the archive is right.
        page = tmp_path / "pypi" / "gamma" / "json"
        data = json.loads(page.read_text(encoding="utf-8"))
        entry = data["releases"]["2.0"][0]
        wheel = tmp_path / "files" / entry["filename"]
        with zipfile.ZipFile(wheel) as zf:
            info = zf.getinfo("gamma/b.bin")
        body = bytearray(wheel.read_bytes())
        at = info.header_offset + 30 + len(info.filename)
        body[at:at + info.compress_size] = b"\xff" * info.compress_size
        wheel.write_bytes(body)
        entry["digests"]["sha256"] = hashlib.sha256(body).hexdigest()
        page.write_text(json.dumps(data), encoding="utf-8")
        before = libsdl.manifest_digest()
        with pytest.raises(libsdl.LibsError):
            libsdl.upgrade("gamma", index=_index(tmp_path))
        assert libsdl.manifest_digest() == before
        assert (libs_dir / "gamma" / "value.txt").read_bytes() == b"old"
        assert not list(libs_dir.glob(".tmp-*"))

    def test_files_return_if_they_cannot_be_replaced(self, tmp_path, libs_dir, monkeypatch):
        _add_pkg(tmp_path, "gamma", "1.0", payload={"gamma/a.txt": b"old", "gamma/b.txt": b"old"})
        libsdl.fetch(["gamma"], index=_index(tmp_path))
        _add_pkg(tmp_path, "gamma", "2.0", payload={"gamma/a.txt": b"new", "gamma/b.txt": b"new"})
        replace = os.replace

        def refuse(source, target):
            if Path(target) == libs_dir / "gamma" / "b.txt" and Path(source).read_bytes() == b"new":
                raise PermissionError("in use")
            replace(source, target)

        monkeypatch.setattr(libsdl.os, "replace", refuse)
        with pytest.raises(libsdl.LibsError):
            libsdl.upgrade("gamma", index=_index(tmp_path))
        assert libsdl.list_installed()["gamma"]["version"] == "1.0"
        assert [(libs_dir / "gamma" / n).read_bytes() for n in ("a.txt", "b.txt")] == [b"old"] * 2
        assert not list(libs_dir.glob(".tmp-*"))

    def test_upgrade_from_a_source_archive(self, tmp_path, libs_dir):
        other = ("cp27", "cp27", "any")
        _add_pkg(tmp_path, "delta", "1.0", tags=other, sdist={
            "delta/__init__.py": b"V = 1", "delta/gone.py": b""})
        libsdl.fetch(["delta"], index=_index(tmp_path))
        _add_pkg(tmp_path, "delta", "2.0", tags=other, sdist={
            "delta/__init__.py": b"V = 2", "delta/added.py": b""})
        libsdl.upgrade("delta", index=_index(tmp_path))
        assert libsdl.list_installed()["delta"]["version"] == "2.0"
        assert (libs_dir / "delta" / "__init__.py").read_bytes() == b"V = 2"
        assert sorted(p.name for p in (libs_dir / "delta").glob("*.py")) == ["__init__.py", "added.py"]

    def test_withdrawn_versions(self, tmp_path, libs_dir):
        pages = []
        page = tmp_path / "pypi" / "iota" / "json"
        for version in ("1.0", "2.0"):
            _add_pkg(tmp_path, "iota", version)
            pages.append(json.loads(page.read_text(encoding="utf-8")))
        pages[1]["releases"]["2.0"][0]["yanked"] = True
        pages[1]["releases"].update(pages[0]["releases"])
        page.write_text(json.dumps(pages[1]), encoding="utf-8")
        libsdl.fetch(["iota"], index=_index(tmp_path))
        assert libsdl.list_installed()["iota"]["version"] == "1.0"
        libsdl.fetch(["iota==2.0"], index=_index(tmp_path))
        assert libsdl.list_installed()["iota"]["version"] == "2.0"

    def test_connection_that_breaks_off(self, tmp_path, libs_dir, monkeypatch):
        def boom(req, timeout=None):
            raise ConnectionResetError("reset by peer")

        monkeypatch.setattr(urllib.request, "urlopen", boom)
        with pytest.raises(libsdl.LibsError, match="cannot reach"):
            libsdl.fetch(["alpha"], index="http://127.0.0.1:1")

    def test_stale_temp_files_cleaned_not_fresh(self, tmp_path, libs_dir):
        stale_file = libs_dir / ".dl-alpha-999.whl"
        fresh_file = libs_dir / ".dl-zeta-1.whl"
        stale_dir = libs_dir / ".tmp-alpha-998"
        stale_file.parent.mkdir(parents=True)
        stale_file.write_bytes(b"x")
        fresh_file.write_bytes(b"y")
        stale_dir.mkdir()
        (stale_dir / "part").write_bytes(b"z")
        old = time.time() - (libsdl._STALE_TEMP * 2)
        os.utime(stale_file, (old, old))
        os.utime(stale_dir, (old, old))
        _add_pkg(tmp_path, "alpha", "1.0")
        libsdl.fetch(["alpha"], index=_index(tmp_path))
        assert not stale_file.exists() and not stale_dir.exists()
        assert fresh_file.exists()  # young leftovers belong to a live process

    def test_reinstall_satisfied_is_noop(self, tmp_path, libs_dir):
        _add_pkg(tmp_path, "alpha", "1.0")
        libsdl.fetch(["alpha"], index=_index(tmp_path))
        before = libsdl.manifest_digest()
        libsdl.fetch(["alpha"], index=_index(tmp_path))
        assert libsdl.manifest_digest() == before
        libsdl.fetch(["alpha>=1"], index=_index(tmp_path))
        assert libsdl.manifest_digest() == before

    def test_partial_fetch_keeps_finished_packages(self, tmp_path, libs_dir):
        _add_pkg(tmp_path, "alpha", "1.0")
        with pytest.raises(libsdl.LibsError):
            libsdl.fetch(["alpha", "missing-dist"], index=_index(tmp_path))
        assert "alpha" in libsdl.list_installed()
        assert (libs_dir / "alpha" / "__init__.py").is_file()

    def test_unreachable_index_raises(self, tmp_path, libs_dir, monkeypatch):
        def boom(req, timeout=None):
            raise urllib.error.URLError("connection refused")

        monkeypatch.setattr(urllib.request, "urlopen", boom)
        with pytest.raises(libsdl.LibsError, match="cannot reach"):
            libsdl.fetch(["alpha"], index="http://127.0.0.1:1")


class TestEmbedAutoInclude:
    def test_installed_lib_ships_into_embed_build(self, tmp_path, libs_dir):
        from pytopyx.compilers import build_embed, find_compiler

        if sys.platform != "win32" or find_compiler() is None:
            pytest.skip("no C compiler available on this machine")

        (libs_dir / "mylib").mkdir(parents=True)
        (libs_dir / "mylib" / "__init__.py").write_text("VALUE = 41\n", encoding="utf-8")
        libsdl._write_layout({
            "target": libsdl._target(),
            "packages": {
                "mylib": {
                    "version": "1.0",
                    "sha256": "",
                    "dist_info": "mylib-1.0.dist-info",
                    "files": ["mylib/__init__.py"],
                }
            },
        })

        main = tmp_path / "main.py"
        main.write_text(
            "import mylib\n"
            "def main():\n"
            "    print('answer', mylib.VALUE + 1)\n"
            "main()\n",
            encoding="utf-8",
        )
        out_dir = tmp_path / "dist"
        exe = build_embed(
            [main],
            out_dir=out_dir,
            mode="dir",
            auto=True,
            cache=False,
        )
        mylib_dir = out_dir / "_libs" / "mylib"
        assert mylib_dir.exists(), sorted(p.name for p in (out_dir / "_libs").glob("*"))
        result = subprocess.run([str(exe)], capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stderr
        assert "answer 42" in result.stdout