from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from ..discovery import Compiler, CompilerError, PythonEnv
from ...proc import run_tool
from ..toolkit import (
    _c_headers_digest,
    _ccache_get,
    _ccache_key,
    _ccache_put,
    _mingw_import_lib,
    _pxd_digest,
    _vcvarsall_for,
    _cythonize,
    _run_cython,
)


def _unique_flat_names(names: "Iterable[str]") -> "Dict[str, str]":
    """Map dotted module names to globally-unique flat identifiers.

    ``name.replace('.', '_')`` is lossy: ``pkg.a.b`` and ``pkg.a_b`` both
    flatten to ``pkg_a_b``.  The flat form feeds file names, the Cython
    ``PyInit`` symbol and the "--embed-modules" inittab reference, all of
    which must agree per module — so collisions get a deterministic numeric
    suffix (assigned in sorted order) instead of silently clobbering one
    another.
    """
    used: "set[str]" = set()
    out: "Dict[str, str]" = {}
    for name in sorted(names):
        base = name.replace(".", "_")
        cand = base
        n = 2
        while cand in used:
            cand = f"{base}_{n}"
            n += 1
        used.add(cand)
        out[name] = cand
    return out


def _mangle_py_init_symbols(
    c_file: Path,
    module_name: "Optional[str]" = None,
    flat_map: "Optional[Dict[str, str]]" = None,
) -> None:
    """Make ``PyInit`` symbols valid and unique in *c_file*.

    Cython derives each init symbol from the *last* component of the module
    name (``pkg.sibling`` -> ``PyInit_sibling``), which the ``--embed-modules``
    bootstrap then references as the dotted name verbatim
    (``PyImport_AppendInittab("pkg.sibling", PyInit_pkg.sibling)``) — an
    invalid C identifier.  Two rewrites align everything on the unique flat
    form ``PyInit_pkg_sibling`` without touching the dotted *runtime* name
    (module definition / inittab import string):

    * *module_name* with dots: ``PyInit_sibling`` -> ``PyInit_pkg_sibling``;
    * dotted ``PyInit_pkg.sibling`` tokens (bootstrap) -> ``PyInit_pkg_sibling``.

    *flat_map* (``dotted name -> flat identifier``) must be injective; when
    given it wins over the lossy ``replace('.', '_')`` default so distinct
    modules such as ``pkg.a.b`` and ``pkg.a_b`` keep distinct symbols.  The
    module-level ``PyInit___init__`` export wrapper that Cython emits for every
    Windows module is also renamed (*flat_map* required) so two or more
    embedded modules do not collide on it.
    """
    text = c_file.read_text(encoding="utf-8")
    n = 0
    if module_name:
        flat = (flat_map or {}).get(module_name, module_name.replace(".", "_"))
        if "." in module_name:
            leaf = module_name.rsplit(".", 1)[1]
            text, n = re.subn(
                r"\bPyInit_" + re.escape(leaf) + r"\b", f"PyInit_{flat}", text
            )
        if flat_map is not None:
            # Rename Cython's per-module `PyInit___init__` export wrapper to a
            # per-module symbol so a multi-module build links cleanly.
            text, k = re.subn(
                r"\bPyInit___init__\b", f"PyInit_{flat}___init__", text
            )
            n += k
    if flat_map:
        # Resolve every dotted `PyInit_pkg.sibling` token against the real
        # (injective) flat form.  Longest name first so a prefix of another
        # module (pkg.a vs pkg.a.b) cannot swallow part of a longer token.
        for name in sorted(flat_map, key=len, reverse=True):
            text, k = re.subn(
                r"\bPyInit_" + re.escape(name) + r"\b",
                "PyInit_" + flat_map[name],
                text,
            )
            n += k
    dotted = re.compile(r"\bPyInit(?:_[A-Za-z0-9_]+)*(?:\.[A-Za-z0-9_]+)+")
    text, n2 = dotted.subn(lambda m: m.group(0).replace(".", "_"), text)
    if n or n2:
        c_file.write_text(text, encoding="utf-8")


def _cython_embed_modules(
    modules: List[str],
    embed_into: str,
    pyx_file: Path,
    output_c: Path,
    include_dirs: "Iterable[Path]" = (),
) -> None:
    """Generate a main C file via ``cython --embed --embed-modules=...``.

    *modules* lists every module that should be statically linked (excluding
    *embed_into* which is the module whose C file gets the ``main()``).
    """

    embed_list = ",".join(m for m in modules if m != embed_into)
    args: List[str] = ["--embed"]
    if embed_list:
        args += [f"--embed-modules={embed_list}"]
    args += ["-3", "--module-name", embed_into,
             "-o", str(Path(output_c).resolve())]
    for inc in include_dirs:
        args += ["-I", str(Path(inc).resolve())]
    result = _run_cython(pyx_file, args)
    if result.returncode != 0:
        raise CompilerError(
            f"cython --embed failed:\n{result.stdout}\n{result.stderr}"
        )


# ---------------------------------------------------------------------------
# Cached compile helpers.  Each step ("pyx -> .c" and ".c -> .o") is keyed by
# the SHA-256 of every input it depends on, so a warm build copies the cached
# artifact back instead of re-running Cython / the compiler.
# ---------------------------------------------------------------------------
_compiler_versions: "Dict[str, str]" = {}


def _compiler_fingerprint(compiler: Compiler) -> str:
    """A string identifying a specific compiler binary (path, size/mtime and
    version), so cached objects are invalidated when the toolchain changes."""
    cc = Path(compiler.cc)
    try:
        stat = cc.stat()
        stamp = f"{stat.st_size}:{stat.st_mtime_ns}"
    except OSError:
        stamp = "?"
    key = f"{compiler.kind}|{os.path.normcase(str(cc.resolve()))}|{stamp}"
    if key not in _compiler_versions:
        version = ""
        if compiler.kind == "gcc":
            try:
                res = run_tool(
                    [str(cc), "-dumpversion"], timeout=30,
                )
                if res.returncode == 0:
                    version = res.stdout.strip()
            except (OSError, subprocess.SubprocessError):
                version = ""
        _compiler_versions[key] = version
    return key + "|" + _compiler_versions[key]


def _cythonize_cached(
    pyx: Path,
    c_file: Path,
    module_name: "Optional[str]",
    cython_version: "Optional[tuple[int, int, int]]",
    include_dirs: "Iterable[Path]" = (),
    cache: bool = True,
    flat_map: "Optional[Dict[str, str]]" = None,
) -> None:
    """Cythonize *pyx* into *c_file*, mangling the ``PyInit`` symbol, and
    reusing a ``.c`` already produced for the exact same inputs (module_name +
    Cython version + the pxd closure)."""
    includes = list(include_dirs)

    def _produce() -> None:
        _cythonize(pyx, c_file, includes, module_name)
        _mangle_py_init_symbols(c_file, module_name, flat_map)

    if not cache:
        _produce()
        return
    key = _ccache_key(
        "cythonize:v2:" + (module_name or ""),
        pyx.read_bytes(),
        repr(cython_version),
        _pxd_digest(includes),
        repr((flat_map or {}).get(module_name)),
    )
    cached = _ccache_get("c", key)
    if cached is not None:
        shutil.copy2(cached, c_file)
        return
    _produce()
    _ccache_put("c", key, c_file)


def _cython_embed_cached(
    modules: List[str],
    embed_into: str,
    pyx_file: Path,
    output_c: Path,
    cython_version: "Optional[tuple[int, int, int]]",
    include_dirs: "Iterable[Path]" = (),
    cache: bool = True,
    flat_map: "Optional[Dict[str, str]]" = None,
) -> None:
    """Like :func:`_cython_embed_modules`, with a ``.c`` cache keyed on the
    whole embed set (the generated file embeds the module list).  The
    ``PyInit`` symbol of *output_c* is aligned with the flattened module
    before caching."""
    includes = list(include_dirs)

    def _produce() -> None:
        _cython_embed_modules(modules, embed_into, pyx_file, output_c, includes)
        _mangle_py_init_symbols(output_c, embed_into, flat_map)
        _patch_embed_main(output_c)

    if not cache:
        _produce()
        return
    module_key = "\x00".join(sorted(m for m in modules if m != embed_into))
    key = _ccache_key(
        "embed:" + embed_into,
        module_key,
        pyx_file.read_bytes(),
        repr(cython_version),
        _pxd_digest(includes),
        repr(sorted((flat_map or {}).items())),
        # Bump when the post-cython embed source patches change, so cached
        # .c files from before a patch land are not reused.
        "main-patches:v4",
    )
    cached = _ccache_get("c", key)
    if cached is not None:
        shutil.copy2(cached, output_c)
        return
    _produce()
    _ccache_put("c", key, output_c)


def _patch_embed_main(main_c: Path) -> None:
    """Fix two things in the ``main`` that ``cython --embed`` generates.

    - ``Could not find platform independent libraries <prefix>`` was printed
      on every start: a standalone exe has no such prefix.
    - After an unhandled exception it returned without shutting Python down,
      which lost buffered output and skipped ``atexit`` handlers.
    """
    text = main_c.read_text(encoding="utf-8")
    init = "PyConfig_InitPythonConfig(&config);"
    if "pathconfig_warnings = 0" not in text:
        text = text.replace(
            init, init + "\n    config.pathconfig_warnings = 0;")
    text = re.sub(r"(PyErr_Print\(\);)(\s*)(return 1;)",
                  r"\1\2Py_FinalizeEx();\2\3", text)
    main_c.write_text(text, encoding="utf-8")


def _compile_c_to_obj_cached(
    compiler: Compiler,
    c_file: Path,
    obj_file: Path,
    py: PythonEnv,
    include_dirs: "Iterable[Path]" = (),
    cache: bool = True,
) -> None:
    """Compile *c_file* to *obj_file*, reusing the ``.o`` produced for the same
    inputs (compiler fingerprint + flags + the C source)."""
    if not cache:
        _compile_c_to_obj(compiler, c_file, obj_file, py, include_dirs)
        return
    includes = list(include_dirs)
    key = _ccache_key(
        "obj",
        "NDEBUG",
        _compiler_fingerprint(compiler),
        c_file.read_bytes(),
        py.pyname,
        _c_headers_digest(py.include_dir),
        # include *content*, not the (ephemeral) build dir path, so a warm
        # rebuild hits even though `work/` is recreated fresh each time.
        _pxd_digest(includes),
    )
    cached = _ccache_get("o", key)
    if cached is not None:
        shutil.copy2(cached, obj_file)
        return
    _compile_c_to_obj(compiler, c_file, obj_file, py, includes)
    _ccache_put("o", key, obj_file)


def _compile_c_to_obj(
    compiler: Compiler,
    c_file: Path,
    obj_file: Path,
    py: PythonEnv,
    include_dirs: "Iterable[Path]" = (),
) -> None:
    """Compile a single C file to an object file without linking."""
    if compiler.kind == "gcc":
        cmd = [str(compiler.cc), "-c", "-O2", "-DNDEBUG", "-DMS_WIN64",
               "-I", str(py.include_dir),
               str(c_file), "-o", str(obj_file)]
        for inc in include_dirs:
            cmd += ["-I", str(inc)]
        result = run_tool(cmd)
        if result.returncode != 0:
            raise CompilerError(f"gcc -c failed:\n{result.stdout}\n{result.stderr}")
    elif compiler.kind == "cl":
        vcvars = _vcvarsall_for(compiler.cc)
        inc_flags = " ".join(f'/I "{i}"' for i in include_dirs) if include_dirs else ""
        command = (
            f'call "{vcvars}" x64 >nul && '
            f'"{compiler.cc}" /nologo /c /O2 /DNDEBUG '
            f'/I "{py.include_dir}" {inc_flags} "{c_file}" /Fo:"{obj_file}"'
        )
        result = run_tool(["cmd", "/c", command])
        if result.returncode != 0:
            raise CompilerError(f"cl /c failed:\n{result.stdout}\n{result.stderr}")
    else:
        raise CompilerError(f"unsupported compiler kind: {compiler.kind}")


def _link_embed(
    compiler: Compiler,
    objects: List[Path],
    out_exe: Path,
    py: PythonEnv,
    windowed: bool = False,
) -> None:
    """Link *objects* into a standalone executable.

    All modules are already compiled into *objects* (registered via the
    interpreter's inittab), so the only external link is the Python library,
    which CPython ships as a DLL on Windows.  The caller copies that DLL next
    to the exe so the folder runs standalone.

    *windowed* picks the PE subsystem: ``False`` (default) produces a console
    app (subsystem 3), ``True`` a GUI app with no console window
    (subsystem 2).  Cython's ``--embed`` generates ``wmain`` on Windows, so a
    GUI build just switches the so far console-only subsystem/entry to the GUI
    CRT startup.
    """
    if compiler.kind == "gcc":
        implib = _mingw_import_lib(compiler.cc, py)
        cmd = [str(compiler.cc), "-s", "-O2", "-DMS_WIN64"]
        # Cython's --embed generates `wmain` on Windows; -municode makes the
        # MinGW CRT pick it up as the entry point.
        if sys.platform == "win32":
            cmd += ["-municode"]
        if windowed:
            cmd += ["-mwindows"]
        cmd += [str(o) for o in objects]
        cmd += ["-L", str(implib.parent), f"-l{py.pyname}", "-o", str(out_exe)]
        result = run_tool(cmd)
        if result.returncode != 0:
            raise CompilerError(f"gcc link failed:\n{result.stdout}\n{result.stderr}")
    elif compiler.kind == "cl":
        vcvars = _vcvarsall_for(compiler.cc)
        pylib = py.libs_dir / f"{py.pyname}.lib"
        objs = " ".join(f'"{o}"' for o in objects)
        subsystem = " /SUBSYSTEM:WINDOWS /ENTRY:wmainCRTStartup" if windowed else ""
        command = (
            f'call "{vcvars}" x64 >nul && '
            f'"{compiler.cc}" /nologo /O2 {objs} '
            f'"{pylib}"{subsystem} /Fe:"{out_exe}"'
        )
        result = run_tool(["cmd", "/c", command])
        if result.returncode != 0:
            raise CompilerError(f"cl link failed:\n{result.stdout}\n{result.stderr}")
    else:
        raise CompilerError(f"unsupported compiler kind: {compiler.kind}")


def _link_embed_cached(
    compiler: Compiler,
    main_c: Path,
    objects: List[Path],
    out_exe: Path,
    py: PythonEnv,
    windowed: bool = False,
    cache: bool = True,
) -> None:
    """Link *objects* into *out_exe*, reusing a previously linked exe when
    every input is unchanged (the main C file, every module object, the
    toolchain fingerprint, the Python import library and the link flavor).

    On a warm rebuild every ``.o`` and the ``main.c`` come back from the
    ``.c``/``.o`` ccache, so the inputs hash byte-identically and the whole
    ``gcc``/``cl`` link (the single most expensive step) is skipped, replaced
    by a cheap copy of the cached executable."""
    if not cache:
        _link_embed(compiler, objects, out_exe, py, windowed=windowed)
        return
    implib = _mingw_import_lib(compiler.cc, py) if compiler.kind == "gcc" else None
    key = _ccache_key(
        "python-embed-link",
        "win" if sys.platform == "win32" else "posix",
        py.pyname,
        "windowed" if windowed else "console",
        _compiler_fingerprint(compiler),
        main_c.read_bytes(),
        b"\x00".join(
            o.read_bytes() for o in sorted(objects, key=lambda p: str(p))
        ),
        implib.read_bytes() if implib is not None else b"",
        # Bump when the link command line changes below.
        "link-flags:v2:-s:-O2:-DMS_WIN64",
    )
    cached = _ccache_get("exe", key)
    if cached is not None:
        shutil.copy2(cached, out_exe)
        return
    _link_embed(compiler, objects, out_exe, py, windowed=windowed)
    _ccache_put("exe", key, out_exe)


def _pe_subsystem(path: "str | Path") -> int:
    """Return the ``Subsystem`` field of the PE executable *path*.

    2 = Windows GUI (``--windowed``), 3 = Windows console (default).  Used by
    the test suite to verify the link flavor without pulling in ``pefile``;
    the field sits at offset ``0x44`` of the optional header, identical for
    both PE32 (0x10B) and PE32+ (0x20B) formats."""
    data = Path(path).read_bytes()
    if len(data) < 0x40 or data[:2] != b"MZ":
        raise ValueError(f"not a PE file: {path}")
    e_lfanew = int.from_bytes(data[0x3C:0x40], "little")
    if data[e_lfanew:e_lfanew + 4] != b"PE\0\0":
        raise ValueError(f"missing PE signature: {path}")
    opt = e_lfanew + 4 + 20
    magic = int.from_bytes(data[opt:opt + 2], "little")
    if magic not in (0x10B, 0x20B):
        raise ValueError(f"unsupported optional-header magic {magic:#x}: {path}")
    return int.from_bytes(data[opt + 0x44:opt + 0x46], "little")