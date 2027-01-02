"""The archive of a release."""

from __future__ import annotations

import hashlib
import importlib.util
import zipfile
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[1] / "exe" / "pack.py"
NOTES = "Download `pytopyx-1.2.3-win64.zip`.\n\n```text\nSHA256\n```\n"


@pytest.fixture
def pack():
    spec = importlib.util.spec_from_file_location("pack", PACK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.pack


@pytest.fixture
def folder(tmp_path):
    folder = tmp_path / "pytopyx"
    (folder / "Lib" / "__pycache__").mkdir(parents=True)
    (folder / "pytopyx.exe").write_bytes(b"MZ")
    (folder / "Lib" / "os.py").write_text("x = 1\n", encoding="utf-8")
    (folder / "Lib" / "__pycache__" / "os.pyc").write_bytes(b"")
    (tmp_path / "release_note.md").write_text(NOTES, encoding="utf-8")
    return folder


def test_archive_and_notes(pack, folder, tmp_path):
    archive = pack(folder, tmp_path / "release_note.md", tmp_path / "out", "1.2.3")
    with zipfile.ZipFile(archive) as z:
        assert sorted(z.namelist()) == ["pytopyx-1.2.3/Lib/os.py", "pytopyx-1.2.3/pytopyx.exe"]
    notes = (tmp_path / "out" / "release_note.md").read_text(encoding="utf-8")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    assert notes == NOTES.replace("SHA256", digest)
    (tmp_path / "release_note.md").write_text(NOTES.replace("SHA256", "0" * 64), encoding="utf-8")
    pack(folder, tmp_path / "release_note.md", tmp_path / "out", "1.2.3")
    assert digest in (tmp_path / "out" / "release_note.md").read_text(encoding="utf-8")


def test_notes_of_another_version(pack, folder, tmp_path):
    with pytest.raises(SystemExit, match="is not about 1.2.4"):
        pack(folder, tmp_path / "release_note.md", tmp_path / "out", "1.2.4")


@pytest.mark.parametrize("code", ["utf-8", "utf-16-le"])
def test_private_path(pack, folder, tmp_path, code):
    (folder / "a.dll").write_bytes(b"\0" + str(Path.home()).encode(code))
    with pytest.raises(SystemExit, match="home folder"):
        pack(folder, tmp_path / "release_note.md", tmp_path / "out", "1.2.3")
