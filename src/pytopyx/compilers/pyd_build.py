from __future__ import annotations

import platform
import shutil
import tempfile
from pathlib import Path
from typing import List, Optional

from .discovery import (
    MACOS,
    MODULE_SUFFIX,
    UNIX,
    NO_COMPILER_MESSAGE,
    Compiler,
    CompilerError,
    PythonEnv,
    find_compiler,
    get_cython_version,
    module_stem,
    source_kind,
)
from .toolkit import (
    _c_headers_digest,
    _ccache_get,
    _ccache_key,
    _ccache_put,
    _compiler_fingerprint,
    _cythonize,
    _mingw_import_lib,
    _pxd_digest,
    _run_cl,
    _work_dir,
    _write_pxd_deps,
    _check_reserved,
)
from ..translator import Translator
from ..proc import run_tool



"""Build native extension modules (.pyd, .so on Linux and macOS) and whole packages from
PytoPyx-generated Cython source, without setuptools or distutils."""

def _link(compiler: Compiler, c_file: Path, out_pyd: Path) -> None:
    py = PythonEnv.detect()
    if UNIX:
        _compile_on_unix(compiler, c_file, out_pyd, py)
    elif compiler.kind == "gcc":
        _compile_with_gcc(compiler, c_file, out_pyd, py)
    elif compiler.kind == "cl":
        _compile_with_msvc(compiler, c_file, out_pyd, py)
    else:
        raise CompilerError(f"unsupported compiler kind: {compiler.kind}")
def build_pyd(
    source: "str | Path",
    out_dir: "str | Path",
    compiler: "Optional[Compiler]" = None,
    *,
    exact: bool = False,
    cache: bool = True,
    obfuscate: bool = False,
) -> Path:
    """Compile *source* (.py or .pyx) into ``<out_dir>/<stem>.pyd``, on Linux
    and macOS into a ``.so`` named as this Python expects (``<stem>.cpython-312-….so``).

    ``exact`` ignores ``float`` annotations (see :class:`Translator`).
    ``cache`` reuses the module built earlier from the same ``.py`` code; a
    ``.pyx`` may include files that are not tracked and is always compiled.
    Returns the path of the freshly built extension module.
    """
    src = Path(source)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    compiler = compiler or find_compiler()
    if compiler is None:
        raise CompilerError(NO_COMPILER_MESSAGE)

    stem = module_stem(src)
    kind = source_kind(src)
    temp_work = False
    if kind == "py":
        # Sibling modules are not compiled along, so they cannot be cimported.
        t = Translator(cross_module=False, trust_annotations=not exact)
        if obfuscate:
            from ..obfuscation import build_sources
            try:
                text = build_sources({stem: src})[stem]
            except KeyError as exc:
                raise CompilerError(f"Cannot obfuscate vendor source: {src}") from exc
            except (ValueError, SyntaxError, OSError) as exc:
                raise CompilerError(f"Obfuscation failed: {exc}") from exc
            t.translate(src, dest=None, source_text=text)
        else:
            t.translate(src, dest=None)
        _check_reserved(t, src)
        pyx_src = t.result_source
        work = Path(tempfile.mkdtemp(prefix="pytopyx-build-"))
        temp_work = True
        pyx = work / (stem + ".pyx")
        pyx.write_text(pyx_src, encoding="utf-8")
        _write_pxd_deps(work, t.pxd_files)
    elif kind == "pyx":
        if obfuscate:
            raise CompilerError("--obfuscate requires Python source (.py)")
        pyx = src.resolve()
        work = pyx.parent
    else:
        raise CompilerError(
            f"cannot determine whether {src.name} is Python or Cython source"
        )

    try:
        out_pyd = out_dir / (stem + MODULE_SUFFIX)
        key = None
        if cache and kind == "py":
            py = PythonEnv.detect()
            key = _ccache_key(
                "pyd:v2", stem, MODULE_SUFFIX, pyx.read_bytes(), _pxd_digest((work,)),
                repr(get_cython_version()), _compiler_fingerprint(compiler),
                py.pyname, _c_headers_digest(py.include_dir),
            )
            cached = _ccache_get("pyd", key)
            if cached is not None:
                shutil.copy2(cached, out_pyd)
                return out_pyd
        c_file = work / (stem + ".c")
        _cythonize(pyx, c_file, (work,) if kind == "py" else ())
        _link(compiler, c_file, out_pyd)

        if not out_pyd.is_file():
            raise CompilerError(f"build finished but {out_pyd} was not produced")
        if key is not None:
            _ccache_put("pyd", key, out_pyd)
        return out_pyd
    finally:
        if temp_work:
            shutil.rmtree(work, ignore_errors=True)
def build_package(
    package_dir: "str | Path",
    out_dir: "str | Path",
    compiler: "Optional[Compiler]" = None,
) -> "List[Path]":
    """Translate and compile every ``.py`` module of a package directory into a
    ``.pyd`` (``.so`` on Linux and macOS) each, wiring up cross-module ``cimport`` interfaces.

    The built modules are laid out *as a real package* under ``out_dir``
    (``out_dir/<pkgname>/<module>.pyd``), so dotted ``cimport pkg.mod`` and the
    corresponding runtime imports resolve correctly against the compiled tree.

    ``__init__.py`` is deliberately **not** compiled: Cython compiles it to a
    ``.pyd`` exporting ``PyInit___init__``, which Python's ``import pkg`` does
    not accept (it looks for ``PyInit_pkg``).  Instead the original ``__init__.py``
    is copied through verbatim so the package root imports cleanly.

    Returns the list of built ``.pyd`` paths.
    """
    with _work_dir("pytopyx_pkg_") as work:
        return _build_package(package_dir, out_dir, compiler, work)
def _build_package(
    package_dir: "str | Path",
    out_dir: "str | Path",
    compiler: "Optional[Compiler]",
    work: Path,
) -> "List[Path]":
    """Shared implementation of :func:`build_package` given a prepared *work*
    directory that the caller owns (and cleans up)."""
    pkg = Path(package_dir)
    out_dir = Path(out_dir)
    if not pkg.is_dir():
        raise CompilerError(f"package directory not found: {pkg}")

    compiler = compiler or find_compiler()
    if compiler is None:
        raise CompilerError(NO_COMPILER_MESSAGE)

    sources = sorted(
        p for p in pkg.glob("*.py")
        if p.name not in ("run.py", "__init__.py")
    )
    if not sources:
        raise CompilerError(f"no .py modules found in {pkg}")

    pkg_name = pkg.name
    pkg_out = out_dir / pkg_name
    pkg_out.mkdir(parents=True, exist_ok=True)

    # Keep __init__.py as a plain Python module: compiled .pyd init symbol
    # (PyInit___init__) does not satisfy Python's ``import pkg``.
    init_src = pkg / "__init__.py"
    if init_src.is_file():
        (pkg_out / "__init__.py").write_text(
            init_src.read_text(encoding="utf-8"), encoding="utf-8"
        )

    # Pass A: translate every module, collecting the full set of .pxd deps so
    # cross-file cimports resolve regardless of declaration order.
    translated = {}  # stem -> (pyx_path, Translator)
    all_pxds: dict = {}
    for src in sources:
        t = Translator()
        t.translate(src, dest=None)
        _check_reserved(t, src)
        stem = module_stem(src)
        pyx = work / (stem + ".pyx")
        pyx.write_text(t.result_source, encoding="utf-8")
        translated[stem] = (pyx, t)
        all_pxds.update(t.pxd_files)
    _write_pxd_deps(work, all_pxds)

    # Pass B: compile and link each module.  Point the Cython include path at
    # *work* so ``cimport pkg.mod`` resolves against the written ``.pxd`` tree.
    built: List[Path] = []
    for stem, (pyx, _) in translated.items():
        c_file = work / (stem + ".c")
        # Under its full name Cython finds the module's own .pxd and exports what
        # the other modules cimport.
        _cythonize(pyx, c_file, (work,), f"{pkg_name}.{stem}")
        out_pyd = pkg_out / (stem + MODULE_SUFFIX)
        _link(compiler, c_file, out_pyd)
        if not out_pyd.is_file():
            raise CompilerError(f"build finished but {out_pyd} was not produced")
        built.append(out_pyd)
    return built
def _compile_with_gcc(
    compiler: Compiler, c_file: Path, out_pyd: Path, py: PythonEnv
) -> None:
    implib = _mingw_import_lib(compiler.cc, py)
    cmd = [
        str(compiler.cc),
        "-shared",
        "-s",
        "-O2",
        "-D", "NDEBUG",
        "-D", "MS_WIN64",
        "-I", str(py.include_dir),
        str(c_file),
        "-L", str(implib.parent),
        f"-l{py.pyname}",
        "-o", str(out_pyd),
    ]
    result = run_tool(cmd)
    if result.returncode != 0:
        raise CompilerError(
            f"gcc failed:\n{result.stdout}\n{result.stderr}"
        )
def _compile_on_unix(
    compiler: Compiler, c_file: Path, out_so: Path, py: PythonEnv
) -> None:
    if not (py.include_dir / "Python.h").is_file():
        raise CompilerError(
            f"no Python.h in {py.include_dir}: install the headers of Python "
            "(on Debian and Ubuntu: apt install python3-dev)"
        )
    if MACOS:
        # The names of Python are found in the program that loads the module.
        # A universal Python needs the code for the processor it runs on.
        kind = ["-bundle", "-undefined", "dynamic_lookup", "-arch", platform.machine()]
    else:
        kind = ["-shared", "-fPIC", "-s"]
    result = run_tool([
        str(compiler.cc), *kind, "-O2", "-DNDEBUG",
        # a * b + c must round twice, as in Python.
        "-ffp-contract=off",
        f"-I{py.include_dir}", str(c_file), "-o", str(out_so), "-lm",
    ])
    if result.returncode != 0:
        raise CompilerError(
            f"{compiler.cc.name} failed:\n{result.stdout}\n{result.stderr}"
        )
def _compile_with_msvc(
    compiler: Compiler, c_file: Path, out_pyd: Path, py: PythonEnv
) -> None:
    pylib = py.libs_dir / f"{py.pyname}.lib"
    with _work_dir("pytopyx-cl-") as work:
        # cl and the linker leave .obj, .lib and .exp files behind.
        result = _run_cl(compiler.cc, [
            "/O2", "/DNDEBUG", "/LD", f"/I{py.include_dir}", str(c_file),
            str(pylib), f"/Fo:{work / 'module.obj'}", f"/Fe:{out_pyd}",
            "/link", f"/IMPLIB:{work / 'module.lib'}",
        ])
    if result.returncode != 0:
        raise CompilerError(
            f"MSVC cl failed:\n{result.stdout}\n{result.stderr}"
        )
