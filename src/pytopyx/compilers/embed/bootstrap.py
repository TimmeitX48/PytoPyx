from __future__ import annotations

import json
from pathlib import Path
from types import MappingProxyType
from typing import List, Mapping, Sequence


_ERROR_BOX = '''\
cdef extern from *:
    """
    #include <windows.h>
    #ifdef _MSC_VER
    #pragma comment(lib, "user32.lib")
    #endif
    static void ptp_error_box(PyObject *title, PyObject *text) {
        wchar_t *a = PyUnicode_AsWideCharString(title, NULL);
        wchar_t *b = PyUnicode_AsWideCharString(text, NULL);
        if (a && b) {
            Py_BEGIN_ALLOW_THREADS
            MessageBoxW(NULL, b, a, MB_ICONERROR | MB_SETFOREGROUND);
            Py_END_ALLOW_THREADS
        }
        PyErr_Clear();
        PyMem_Free(a);
        PyMem_Free(b);
    }
    """
    void ptp_error_box(object title, object text)

def _show_error(text):
    # With a console or a redirected stderr the text is printed as usual.
    if sys.__stderr__ is None:
        title = os.path.splitext(os.path.basename(sys.executable))[0]
        ptp_error_box(title, text.replace('\\0', '')[-3000:])

try:
    _bootstrap()
except SystemExit as exc:
    if isinstance(exc.code, str):
        _show_error(exc.code)
    raise
except Exception as exc:
    import traceback
    _show_error(''.join(traceback.format_exception(
        type(exc), exc, exc.__traceback__)))
    raise
'''


def _write_bootstrap_pyx(
    work: Path,
    main_module: str,
    packages: "List[str]",
    assets_shim: bool = False,
    files: "Mapping[str, str]" = MappingProxyType({}),
    windowed: bool = False,
) -> Path:
    """Generate the embedded entry module that sets up ``sys.path`` for the
    shipped ``_libs`` directory and then imports the real main module.  A
    plain ``import`` (via ``importlib.import_module``) is used because --embed-
    modules registers the app under Cython's meta path finder, which resolves
    ``import`` calls but not ``runpy``/``find_spec``.  Importing the module
    runs its top-level code (the PytoPyx entry contract), e.g. ``main()``.

    Dotted embedded modules are registered in Cython's inittab under their
    dotted import name, but the import machinery refuses to look them up while
    their parent package has no ``__path__``.  *packages* lists those parent
    packages (e.g. ``pkg`` for ``pkg.mod``): they are imported and given an
    empty ``__path__`` so submodule imports resolve through the meta path.

    With *assets_shim*, ``_pytopyx_assets.patch_pygame()`` is installed right
    after ``sys.path`` is set up and before embedded packages are imported, so
    game code whose asset paths come from ``os.path.dirname(__file__)``
    (mini-D rewritten to the virtual root) resolves them through the
    in-process pak reader instead of a None file.  Patching must happen before
    package import because an embedded package's top-level code may already
    load assets (e.g. ``pygame.image.load`` at import time).

    *files* maps every embedded module to its path relative to the project;
    ``__file__`` becomes that path below the exe's directory, where ``--data``
    copies are as well.

    A *windowed* program has nowhere to print an unhandled exception to, so
    it is shown in a message box."""
    bootstrap = work / "_pytopyx_bootstrap.pyx"
    pkg_lines = "".join(f"{pkg!r}: None,\n        " for pkg in packages)
    shim_block = (
        "    try:\n"
        "        import _pytopyx_assets as _pytopyx_assets\n"
        "        _pytopyx_assets.patch_pygame()\n"
        "    except Exception:\n"
        "        pass\n"
        "    import _pytopyx_assets\n"
        "    _pytopyx_assets.patch_files()\n"
        "\n"
        if assets_shim
        else ""
    )
    run = "_bootstrap()\n"
    if windowed:
        run = _ERROR_BOX
    text = (
        "# generated bootstrap entry for PytoPyx embed auto-mode\n"
        "import os\n"
        "import sys\n"
        "import importlib\n"
        "import importlib.util\n"
        "import _imp\n"
        "\n"
        "_EMBEDDED_PACKAGES = {\n"
        f"        {pkg_lines}}}\n"
        f"_FILES = {dict(sorted(files.items()))!r}\n"
        "\n"
        "_dll_dirs = []\n"
        "\n"
        "class _PytopyxInittabFinder:\n"
        "    \"\"\"Resolve dotted modules registered in Cython's inittab.\n"
        "    The stock BuiltinImporter only looks those up when the parent has\n"
        "    no ``__path__``; embedded packages carry an empty one, so a\n"
        "    submodule like ``pkg.sub.mod`` needs this meta-path finder that\n"
        "    accepts *any* path.\"\"\"\n"
        "    def find_spec(self, fullname, path=None, target=None):\n"
        "        try:\n"
        "            module = _imp.create_builtin(type('_ImpliedSpec', (),\n"
        "                                            {'name': fullname})())\n"
        "        except Exception:\n"
        "            module = None\n"
        "        if module is None:\n"
        "            return None\n"
        "        spec = importlib.util.spec_from_loader(fullname,\n"
        "                                               _PytopyxInittabLoader(module),\n"
        "                                               origin='built-in')\n"
        "        return spec\n"
        "\n"
        "class _PytopyxInittabLoader:\n"
        "    def __init__(self, module):\n"
        "        self._module = module\n"
        "    def create_module(self, spec):\n"
        "        return self._module\n"
        "    def exec_module(self, module):\n"
        "        rel = _FILES.get(module.__name__)\n"
        "        if rel is not None:\n"
        "            module.__file__ = os.path.join(os.path.dirname(\n"
        "                os.path.abspath(sys.executable)), *rel.split('/'))\n"
        "        _imp.exec_builtin(module)\n"
        "\n"
        "def _ensure_embedded_packages():\n"
        "    for pkg in _EMBEDDED_PACKAGES:\n"
        "        if pkg not in sys.modules:\n"
        "            importlib.import_module(pkg)\n"
        "        mod = sys.modules.get(pkg)\n"
        "        if mod is not None and getattr(mod, '__path__', None) is None:\n"
        "            try:\n"
        "                setattr(mod, '__path__', [])\n"
        "            except Exception:\n"
        "                pass\n"
        "\n"
        "def _bootstrap():\n"
        "    if not any(type(f) is _PytopyxInittabFinder\n"
        "               for f in sys.meta_path):\n"
        "        sys.meta_path.insert(0, _PytopyxInittabFinder())\n"
        "    exe_dir = os.path.dirname(os.path.abspath(sys.executable))\n"
        "    libs = os.path.join(exe_dir, '_libs')\n"
        "    if os.path.isdir(libs) and os.path.normcase(libs) not in map(\n"
        "            os.path.normcase, sys.path):\n"
        "        sys.path.insert(0, libs)\n"
        # Wheels like kivy_deps look for their DLLs below sys.prefix, which is
        # another folder when the program runs on an installed Python.
        "    share = os.path.join(exe_dir, 'share')\n"
        "    for name in os.listdir(share) if os.path.isdir(share) else ():\n"
        "        folder = os.path.join(share, name, 'bin')\n"
        "        if os.path.isdir(folder):\n"
        "            _dll_dirs.append(os.add_dll_directory(folder))\n"
        "    if not any(p.endswith('.zip') and os.path.isfile(p)\n"
        "               or os.path.isdir(os.path.join(p, 'encodings'))\n"
        "               for p in sys.path if p):\n"
        "        sys.stderr.write(\n"
        "            'pytopyx: the standard library is not reachable on this '\n"
        "            'machine. Pure stdlib (os, json, ...) comes from the Python '\n"
        "            'install used at build time; install a matching CPython or '\n"
        "            'ship the stdlib alongside the app.\\n')\n"
        + shim_block
        + "    _ensure_embedded_packages()\n"
        "    importlib.import_module(" + repr(main_module) + ")\n"
        + "\n"
        + run
    )
    bootstrap.write_text(text, encoding="utf-8")
    return bootstrap


def _write_installer_script(
    out_dir: Path, exe_name: str, extra: "Sequence[str]" = ()
) -> None:
    """Emit an Inno Setup script that packages the ``dir`` output into a
    single ``setup.exe``.  The script is written so the user can build it
    with ``iscc`` (Inno Setup).  Pure-python dir output is expected to sit
    directly under *out_dir*."""
    app_name = Path(exe_name).stem
    script = (
        "; Inno Setup script generated by PytoPyx embed (--mode=setup).\n"
        "; Build with:  iscc setup.iss   (from the Inno Setup compiler)\n"
        f"[Setup]\n"
        f"AppName={app_name}\n"
        f"AppVersion=1.0\n"
        f"DefaultDirName={{autopf}}\\{app_name}\n"
        f"DefaultGroupName={app_name}\n"
        f"OutputDir=.\n"
        f"OutputBaseFilename={app_name}-setup\n"
        f"Compression=lzma2\n"
        f"SolidCompression=yes\n"
        f"[Files]\n"
        f'Source: "{exe_name}"; DestDir: "{{app}}"\n'
        f'Source: "python*.dll"; DestDir: "{{app}}"\n'
    )
    for name in dict.fromkeys(extra):
        if (out_dir / name).is_dir():
            script += (
                f'Source: "{name}\\*"; DestDir: "{{app}}\\{name}"; '
                f'Flags: recursesubdirs\n'
            )
        elif not (name.startswith("python") and name.endswith(".dll")):
            script += f'Source: "{name}"; DestDir: "{{app}}"\n'
    if (out_dir / "_libs").is_dir():
        script += (
            f'Source: "_libs\\*"; DestDir: "{{app}}\\_libs"; '
            f'Flags: recursesubdirs\n'
        )
    if (out_dir / "_resources").is_dir():
        script += (
            f'Source: "_resources\\*"; DestDir: "{{app}}\\_resources"; '
            f'Flags: recursesubdirs\n'
        )
        if (out_dir / "_resources" / "vpk").is_dir():
            script += (
                "[Dirs]\n"
                f'Name: "{{app}}\\_resources\\vpk"; Attributes: hidden system\n'
            )
    script += (
        f"[Icons]\n"
        f'Name: "{{group}}\\{app_name}"; Filename: "{{app}}\\{exe_name}"\n'
    )
    (out_dir / "setup.iss").write_text(script, encoding="utf-8")


def _write_imports_manifest(path: "str | Path", graph) -> None:
    """Write the auto-collection resolution snapshot to *path* as JSON.

    This is the ``imports.json`` diagnostic: an exact record of which modules
    PytoPyx found (project + stdlib + third-party), what each one imports and
    how strictly, which imports could not be resolved, and which ``__init__.py``
    files the universal-package fixup auto-created.  Use it when an import
    graph is "not what it should be" (e.g. assets reached via ``__file__``
    instead of an import)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(graph.to_manifest(), indent=2, sort_keys=True),
        encoding="utf-8",
    )