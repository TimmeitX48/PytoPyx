"""Pack ``dist\\pytopyx`` for a release: ``dist\\release-X`` gets the archive and
``release_note.md`` with its SHA-256.
"""

import hashlib
import re
import sys
import zipfile
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))

from pytopyx._version import __version__  # noqa: E402


def _private_paths() -> "list[bytes]":
    home = str(Path.home())
    forms = {home, home.replace("\\", "/"), home.replace("\\", "\\\\")}
    return [f.encode(code) for f in forms for code in ("utf-8", "utf-16-le")]


def pack(folder: Path, notes: Path, out: Path, version: str) -> Path:
    """Write the archive of *folder* and the notes into *out*."""
    text = notes.read_text(encoding="utf-8")
    if f"pytopyx-{version}-win64.zip" not in text:
        raise SystemExit(f"error: {notes.name} is not about {version}")
    files = sorted(
        p for p in folder.rglob("*") if p.is_file() and "__pycache__" not in p.parts)
    private = _private_paths()
    found = [p for p in files if any(path in p.read_bytes() for path in private)]
    if found:
        raise SystemExit(f"error: {found[0]} contains the path of the home folder")
    out.mkdir(parents=True, exist_ok=True)
    archive = out / f"pytopyx-{version}-win64.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for p in files:
            z.write(p, f"pytopyx-{version}/{p.relative_to(folder).as_posix()}")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    text, count = re.subn(r"(?<=```text\n)(SHA256|[0-9a-f]{64})(?=\n```)", digest, text)
    if count != 1:
        raise SystemExit(f"error: no place for the SHA-256 in {notes.name}")
    (out / notes.name).write_bytes(text.encode("utf-8"))
    return archive


def main() -> int:
    folder = _REPO / "dist" / "pytopyx"
    if not (folder / "pytopyx.exe").is_file():
        print("error: run exe\\build.py first", file=sys.stderr)
        return 2
    print(pack(folder, _REPO / "release_note.md",
               _REPO / "dist" / f"release-{__version__}", __version__))
    return 0


if __name__ == "__main__":
    sys.exit(main())
