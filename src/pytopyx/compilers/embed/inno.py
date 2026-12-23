from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

from ..discovery import CompilerError
from ...proc import run_tool

_INNO_FILES = (
    "Default.isl",
    "ISCC.exe",
    "ISCmplr.dll",
    "ISCmplr.dll.issig",
    "ISPP.dll",
    "ISPP.dll.issig",
    "ISPPBuiltins.iss",
    "Setup.e32",
    "Setup.e32.issig",
    "SetupLdr.e32",
    "SetupLdr.e32.issig",
    "islzma-x64.dll",
    "islzma-x64.dll.issig",
)


def _repo_root() -> "Path | None":
    """Repository root (the folder that holds ``tooling\\``); this module
    lives at ``<root>/src/pytopyx/compilers/embed/inno.py``.

    Returns ``None`` when the module runs embedded (no real ``__file__``),
    so callers fall back to the next resolution candidate."""
    try:
        return Path(__file__).resolve().parents[4]
    except (NameError, TypeError):
        return None


def _resolve_iscc() -> "Path | None":
    """Locate ``iscc.exe`` for the ``setup`` build mode.

    Resolution order: ``PYTOPYX_ISCC`` env -> ``<exe_dir>/tooling/inno/ISCC.exe``
    -> ``<exe_dir>/ISCC.exe`` -> ``tooling\\inno\\ISCC.exe`` in the repo root."""
    env = os.environ.get("PYTOPYX_ISCC")
    if env:
        p = Path(env)
        if p.is_file():
            return p.resolve()
    exe_dir = Path(sys.executable).resolve().parent
    for cand in (exe_dir / "tooling" / "inno" / "ISCC.exe", exe_dir / "ISCC.exe"):
        if cand.is_file():
            return cand.resolve()
    root = _repo_root()
    if root is not None:
        cand = (root / "tooling" / "inno" / "ISCC.exe").resolve()
        if cand.is_file():
            return cand
    return None


def _run_installer(out_dir: "str | Path") -> "Path | None":
    """Build ``setup.exe`` from the generated ``setup.iss``.

    Uses the local ``iscc.exe`` (see :func:`_resolve_iscc`).  When the
    compiler is unavailable the ``dir`` output and ``setup.iss`` are left in
    place and ``None`` is returned (soft-warn: GUI/CLI keep working, the user
    can run ``iscc setup.iss`` later).  A real failure raises
    :class:`CompilerError` so the caller can surface iscc's output."""
    out_dir = Path(out_dir)
    script = out_dir / "setup.iss"
    if not script.is_file():
        raise CompilerError(f"installer script missing: {script}")
    iscc = _resolve_iscc()
    if iscc is None:
        return None
    proc = run_tool(
        [str(iscc), script.name],
        cwd=str(out_dir),
        timeout=600,
    )
    out = (proc.stdout + "\n" + proc.stderr).strip()
    if proc.returncode != 0:
        detail = out[-4000:] if out else "no output"
        raise CompilerError(
            f"Inno Setup compiler failed (iscc returned {proc.returncode}):\n{detail}"
        )
    setup = _locate_setup_exe(out_dir, script)
    if setup is None:
        raise CompilerError(
            "Inno Setup compiler succeeded but produced no -setup.exe. "
            f"\n{out[-2000:]}"
        )
    shutil.rmtree(out_dir / "Output", ignore_errors=True)
    return setup


def _locate_setup_exe(out_dir: Path, script: Path) -> "Path | None":
    """Find the setup executable referenced in *script*.

    Reads ``OutputDir``/``OutputBaseFilename`` (or the ``-setup.exe`` glob
    convention) so a custom installer script with a non-default output name
    is still detected after ``iscc`` runs."""
    try:
        text = script.read_text(encoding="utf-8")
    except OSError:
        return next(out_dir.glob("*-setup.exe"), None)
    base = next(
        (line.split("=", 1)[1].strip() for line in text.splitlines()
         if line.strip().lower().startswith("outputbasefilename=")),
        None,
    )
    outdir = next(
        (line.split("=", 1)[1].strip() for line in text.splitlines()
         if line.strip().lower().startswith("outputdir=")),
        None,
    )
    if base:
        cands = [out_dir / f"{base}.exe"]
        if outdir and outdir not in (".", "{sourcepath}"):
            cands.insert(0, (out_dir / outdir) / f"{base}.exe")
        for cand in cands:
            if cand.is_file():
                return cand
    return next(out_dir.glob("*-setup.exe"), None)


def _inno_source() -> Path:
    """Directory holding the full Inno Setup install (source for staging).

    Resolution order: ``PYTOPYX_INNO_ROOT`` env -> ``%ProgramFiles%\\Inno Setup 7``
    -> repo-local ``tooling\\inno`` (dev convenience copy)."""
    env = os.environ.get("PYTOPYX_INNO_ROOT")
    if env and (Path(env) / "ISCC.exe").is_file():
        return Path(env)
    pf = os.environ.get("ProgramFiles", "C:\\Program Files")
    parents = Path(pf) / "Inno Setup 7"
    if (parents / "ISCC.exe").is_file():
        return parents
    root = _repo_root()
    if root is not None:
        local = root / "tooling" / "inno"
        if (local / "ISCC.exe").is_file():
            return local
    raise CompilerError(
        "Inno Setup 7 not found. Install it or set PYTOPYX_INNO_ROOT to the "
        "folder that contains ISCC.exe."
    )


def _stage_inno(dest: "str | Path") -> "Path":
    """Copy the minimal Inno Setup compiler subset into ``<dest>\\tooling\\inno``.

    Returns the created directory so staging callers can log it."""
    dest_dir = Path(dest) / "tooling" / "inno"
    dest_dir.mkdir(parents=True, exist_ok=True)
    source = _inno_source()
    for name in _INNO_FILES:
        src = source / name
        if src.is_file():
            shutil.copy2(src, dest_dir / name)
    return dest_dir