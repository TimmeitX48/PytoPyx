"""Command-line interface for PytoPyx.

Usage::

    python -m pytopyx input.py output.pyx

By default the generated ``.pyx`` file is written next to the input and a
concise summary is printed to the console.  A *detailed* log (every annotation,
import classification, fallback decision and warning) is written to a ``.log``
file (``<output>.log`` by default) so the terminal stays readable.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

from .compilers import (
    NO_COMPILER_MESSAGE,
    Compiler,
    CompilerError,
    build_embed,
    build_pyd,
    build_rust,
    compiler_from_path,
    discover_compilers,
    find_compiler,
    module_stem,
    source_kind,
)
from .config import Config, ConfigError
from .compilers.toolkit import _STALE_WORK_AGE_DAYS, clean_cache, cleanup_temp_dirs
from . import libsdl
from .loggers import setup_logger
from .speed import as_text, speed_report
from .translator import Translator
from ._version import __version__


def _add_version(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
        help="show the PytoPyx version and exit",
    )


def _add_speed(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--speed", action="store_true",
        help="tell which functions are calculated in C and why others are not",
    )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pytopyx",
        description="Translate a plain Python file into an optimized Cython "
        "(.pyx) file with inferred type annotations.",
        epilog="For Python source obfuscation run pytopyx obfuscate --help.",
    )
    _add_version(parser)
    parser.add_argument("source", metavar="INPUT.py", help="input Python source file")
    parser.add_argument(
        "dest",
        metavar="OUTPUT.pyx",
        nargs="?",
        default=None,
        help="output .pyx file (defaults to <input>.pyx)",
    )
    parser.add_argument(
        "-o",
        "--output",
        metavar="OUTPUT.pyx",
        default=None,
        help="the same as the second argument",
    )
    parser.add_argument(
        "--no-write",
        action="store_true",
        help="generate and report without writing a file",
    )
    parser.add_argument(
        "--log",
        metavar="LOG",
        default=None,
        help="detailed log file (defaults to <output>.log)",
    )
    parser.add_argument(
        "--no-log",
        action="store_true",
        help="do not write a detailed log file",
    )
    parser.add_argument(
        "--config",
        metavar="JSON",
        default=None,
        help="JSON config with 'cdef extern' / 'cimport' declarations to prepend",
    )
    parser.add_argument(
        "--no-cdef-class",
        action="store_true",
        help="disable automatic promotion of eligible classes to 'cdef class'",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="exit with status 1 if any construct was left untyped or skipped",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="do not print the annotation summary to the console",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="also print the detailed log lines to the console",
    )
    _add_speed(parser)
    parser.add_argument(
        "--exact",
        action="store_true",
        help="do not rely on `float` annotations: behave exactly like Python "
        "even when an annotated value is really an int",
    )
    return parser


def build_cmd_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pytopyx build",
        description="Compile a .py/.pyx into a native .pyd extension "
        "(.so on Linux and macOS), auto-detecting a C compiler (gcc first, then MSVC cl).",
    )
    _add_version(parser)
    parser.add_argument("source", metavar="INPUT", help="input .py or .pyx file")
    parser.add_argument("--obfuscate", action="store_true",
                        help="rename internal Python names and mask strings before Cython")
    parser.add_argument(
        "-o",
        "--out",
        metavar="DIR",
        default="build",
        help="output directory for the module (default: ./build)",
    )
    parser.add_argument(
        "--prefer",
        choices=("gcc", "cl"),
        default="gcc",
        help="preferred compiler kind when several are available",
    )
    parser.add_argument(
        "--compiler",
        metavar="PATH",
        default=None,
        help="use this exact C compiler executable instead of auto-detection",
    )
    parser.add_argument(
        "--exact",
        action="store_true",
        help="do not rely on `float` annotations: behave exactly like Python "
        "even when an annotated value is really an int",
    )
    parser.add_argument(
        "--no-ccache",
        action="store_true",
        help="compile again even if the same code was built before",
    )
    _add_speed(parser)
    return parser


def _pick_compiler(args: argparse.Namespace, command: str) -> "Compiler | None":
    """The compiler to use for *command*; prints why when there is none."""
    if args.compiler:
        if not Path(args.compiler).exists():
            print(f"error: compiler not found: {args.compiler}", file=sys.stderr)
            return None
        try:
            compiler = compiler_from_path(args.compiler)
        except CompilerError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return None
    else:
        available = discover_compilers()
        if not available:
            print(f"error: {NO_COMPILER_MESSAGE}", file=sys.stderr)
            return None
        print(f"PytoPyx {command}: compilers found:")
        for c in available:
            print(f"  - [{c.kind}] {c.name}: {c.cc}")
        compiler = find_compiler(args.prefer)
        if compiler is None:
            print(f"error: no compiler of preferred kind '{args.prefer}' found",
                  file=sys.stderr)
            return None
    print(f"PytoPyx {command}: using [{compiler.kind}] {compiler.name}: "
          f"{compiler.cc}")
    return compiler


def _cmd_compilers() -> int:
    """List the C compilers PytoPyx can use; the first one is the default."""
    available = discover_compilers()
    if not available:
        print(NO_COMPILER_MESSAGE)
        return 2
    for i, c in enumerate(available):
        print(f"{'*' if i == 0 else ' '} [{c.kind}] {c.name}: {c.cc}")
    return 0


def _cmd_build(argv: "list[str]") -> int:
    args = build_cmd_parser().parse_args(argv)
    if not Path(args.source).exists():
        print(f"error: source file not found: {args.source}", file=sys.stderr)
        return 1

    compiler = _pick_compiler(args, "build")
    if compiler is None:
        return 2

    try:
        out = build_pyd(
            args.source, args.out, compiler=compiler, exact=args.exact,
            obfuscate=args.obfuscate,
            cache=not args.no_ccache,
        )
    except (CompilerError, OSError, SyntaxError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(f"PytoPyx build: built {out}")
    if args.speed and source_kind(Path(args.source)) == "py":
        print(as_text(speed_report(args.source, exact=args.exact)))
    return 0


# ----------------------------------------------------------------------
# rust subcommand
# ----------------------------------------------------------------------


def rust_cmd_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pytopyx rust",
        description="Compile a .py module into a native .pyd extension via "
        "Rust/PyO3: hot functions (pure arithmetic, range/while loops) are "
        "compiled natively, the rest is re-exported from a _<stem>_slow "
        "fallback module. Requires a Rust toolchain (cargo from rustup).",
    )
    _add_version(parser)
    parser.add_argument("source", metavar="INPUT.py", help="input .py file")
    parser.add_argument(
        "-o",
        "--out",
        metavar="DIR",
        default="build",
        help="output directory for the module (default: ./build)",
    )
    parser.add_argument(
        "--prefer",
        choices=("cargo", "maturin"),
        default="cargo",
        help="build tool: 'cargo' builds the cdylib directly (default); "
        "'maturin' builds a wheel and extracts the .pyd from it",
    )
    return parser


def _cmd_rust(argv: "list[str]") -> int:
    args = rust_cmd_parser().parse_args(argv)
    try:
        out = build_rust(args.source, args.out, prefer=args.prefer)
    except (CompilerError, OSError, SyntaxError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"PytoPyx rust: built {out}")
    return 0


# ----------------------------------------------------------------------
# embed subcommand
# ----------------------------------------------------------------------


def build_embed_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pytopyx embed",
        description="Build a standalone executable with embedded Cython modules.",
    )
    parser.add_argument("--obfuscate", action="store_true",
                        help="rename internal Python names and mask strings before Cython")
    _add_version(parser)
    parser.add_argument(
        "sources",
        nargs="+",
        metavar="INPUT.py",
        help="input .py files (first or --main is the entry point)",
    )
    parser.add_argument(
        "-o",
        "--out",
        metavar="DIR",
        default="dist",
        help="output directory (default: ./dist)",
    )
    parser.add_argument(
        "--main",
        metavar="MODULE",
        default=None,
        help="which module is the entry point (default: first source); "
        "a module name (src.main) or the path to a project .py file",
    )
    parser.add_argument(
        "--mode",
        choices=("dir", "setup"),
        default="dir",
        help="dir: a folder with the exe, _libs/ and python DLL (default); "
        "setup: additionally write an Inno Setup installer script "
        "(setup.iss) that packages the dir result into one setup.exe",
    )
    parser.add_argument(
        "--no-auto",
        action="store_true",
        default=False,
        help="do not auto-collect dependencies; embed only the explicitly "
        "listed sources and ship no libraries",
    )
    parser.add_argument(
        "--autodownload",
        action="store_true",
        default=False,
        help="fetch missing libraries from PyPI and retry the collection",
    )
    parser.add_argument(
        "--setup-iss",
        metavar="FILE",
        default=None,
        help="use this Inno Setup script for --mode setup instead of a "
        "generated one",
    )
    parser.add_argument(
        "--system-python",
        action="store_true",
        default=False,
        help="do not ship the Python runtime; the exe uses the standard library "
        "of a matching Python installed on the machine it runs on",
    )
    parser.add_argument(
        "--full-python",
        action="store_true",
        default=False,
        help="ship the complete standard library; by default the extensions and "
        "development tools the program does not use are left out",
    )
    parser.add_argument(
        "--data",
        action="append",
        default=[],
        metavar="PATH",
        help="extra asset (dir or file) to copy next to the exe, "
        "preserving its top-level name; resolve it at runtime relative to "
        "sys.executable (repeatable). Python modules in it are compiled "
        "into the exe instead",
    )
    parser.add_argument(
        "--exe-name",
        metavar="NAME",
        default=None,
        help="name of the produced executable without extension "
        "(default: the entry module name, e.g. app -> app.exe)",
    )
    subsystem = parser.add_mutually_exclusive_group()
    subsystem.add_argument(
        "--windowed",
        action="store_true",
        dest="windowed",
        default=False,
        help="link as a Windows GUI executable: no console window "
        "(PE subsystem 2 - WINDOWS)",
    )
    subsystem.add_argument(
        "--console",
        action="store_false",
        dest="windowed",
        help="link as a console executable (default; PE subsystem 3 - CONSOLE)",
    )
    parser.add_argument(
        "--skip-libs",
        action="append",
        default=[],
        metavar="PKG",
        help="module-name prefix to skip during auto-collection: neither "
        "shipped nor expanded (e.g. --skip-libs tornado --skip-libs gevent). "
        "Useful for pruning optional server/toolkit stacks; a hard top-level "
        "import of a skipped module is an auto-collection error",
    )
    parser.add_argument(
        "--include",
        dest="add_libs",
        action="append",
        default=[],
        metavar="PKG",
        help="module or package to add although no import leads to it: a plugin, "
        "a module imported by a computed name, an optional part of a library "
        "(repeatable)",
    )
    pack = parser.add_argument_group("protected assets (GPAK v4)")
    pack.add_argument(
        "--pack-assets",
        action="store_true",
        default=False,
        help="pack every --data directory into dist\\_resources\\<stem>\\<stem>.pak "
        "(GPAK v4: ChaCha20-Poly1305 + zstd) and ship assetsrv/unvpk DLLs "
        "under a hidden _resources\\vpk\\ folder. Unpacked --data copies are "
        "never written. The embedded _pytopyx_assets module also patches "
        "pygame loaders (image/font/mixer) so game asset paths read straight "
        "out of the paks in-process",
    )
    pack.add_argument(
        "--assets-mode",
        choices=("serve", "extract", "none"),
        default="serve",
        help="how the generated _pytopyx_assets module exposes the paks: "
        "serve = loopback HTTP server over assetsrv.dll (default); "
        "extract = materialize into a per-run temp dir via unvpk.dll "
        "and return a file:// URI; none = disable paking entirely. "
        "The in-process pygame shim works in any mode",
    )
    pack.add_argument(
        "--vpk-key",
        metavar="KEY",
        default=None,
        help="GPAK v4 encryption key (also: PYTOPYX_VPK_KEY env). Optional with "
        "--pack-assets -- auto-generates a fresh 256-bit seed otherwise; baked "
        "into the exe as split shares (derived with SHA-256 at load time)",
    )
    pack.add_argument(
        "--vpk",
        metavar="VEXE",
        default=None,
        help="path to vpk.dll packer (default: tooling\\vpk.dll, else "
        "target\\release; env PYTOPYX_VPK)",
    )
    pack.add_argument(
        "--vpk-level",
        type=int,
        default=9,
        metavar="N",
        help="zstd compression level for paking (default: 9)",
    )
    pack.add_argument(
        "--assets-dll",
        metavar="DLL",
        default=None,
        help="path to assetsrv.dll HTTP server (default: tooling[]\\assetsrv.dll "
        "etc.; env PYTOPYX_SERVE_DLL)",
    )
    pack.add_argument(
        "--vpk-dll",
        metavar="DLL",
        default=None,
        help="path to unvpk.dll GPAK reader (default: tooling\\unvpk.dll etc.; "
        "env PYTOPYX_VPK_DLL)",
    )
    pack.add_argument(
        "--strip-assets",
        action="store_true",
        default=False,
        help="legacy no-op: packed builds never write unpacked --data copies "
        "(each pak ships as _resources\\<stem>\\<stem>.pak, nothing else)",
    )
    pack.add_argument(
        "--vpk-no-hidden",
        action="store_true",
        default=False,
        help="keep the shipped _resources\\vpk\\ folder stable bits visible "
        "(default hides it with FILE_ATTRIBUTE_HIDDEN|SYSTEM)",
    )
    pack.add_argument(
        "--log",
        metavar="PATH",
        default=None,
        help="write the build log to PATH (default: no log file, diagnostics "
        "only to the console)",
    )
    parser.add_argument(
        "--dump-imports",
        metavar="PATH",
        default=None,
        help="after auto-collection, write a JSON snapshot of every resolved "
        "module and its imports to PATH (imports.json). Use it when an import "
        "graph is not what it should be -- e.g. assets reached via __file__ "
        "instead of an import, or a package missing __init__.py",
    )
    parser.add_argument(
        "--prefer",
        choices=("gcc", "cl"),
        default="gcc",
        help="preferred compiler kind when several are available",
    )
    parser.add_argument(
        "--compiler",
        metavar="PATH",
        default=None,
        help="use this exact C compiler executable instead of auto-detection",
    )
    parser.add_argument(
        "--jobs",
        metavar="N",
        type=int,
        default=None,
        help="number of parallel Cython/gcc workers (default: CPU count; 1 "
        "disables parallelism)",
    )
    parser.add_argument(
        "--no-ccache",
        action="store_true",
        default=False,
        help="disable the persistent Cython/compiler cache "
        "(%%LOCALAPPDATA%%\\pytopyx\\cc): rebuild every module from scratch",
    )
    return parser


def _cmd_clean_temp(argv: "list[str]") -> int:
    """``clean-temp`` subcommand: remove stale PytoPyx temp build dirs."""
    parser = argparse.ArgumentParser(
        prog="pytopyx clean-temp",
        description=(
            "remove temp directories left by interrupted PytoPyx builds "
            "(pytopyx_embed_*, pytopyx_pkg_*, pytopyx-implib-*)"
        ),
    )
    _add_version(parser)
    parser.add_argument(
        "--older-than",
        metavar="DAYS",
        type=int,
        default=_STALE_WORK_AGE_DAYS,
        help=f"only remove dirs older than DAYS days (default: "
        f"{_STALE_WORK_AGE_DAYS})",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="remove matching dirs regardless of age (also deletes dirs of "
        "builds that are currently running)",
    )
    args = parser.parse_args(argv)
    days = 0 if args.all else args.older_than
    removed = cleanup_temp_dirs(older_than_days=days, force=args.all)
    print(f"PytoPyx clean-temp: removed {removed} temp dir(s)")
    return 0


def _cmd_clean_cache(argv: "list[str]") -> int:
    parser = argparse.ArgumentParser(
        prog="pytopyx clean-cache",
        description="delete the build cache; the next build compiles everything again",
    )
    _add_version(parser)
    parser.parse_args(argv)
    removed, size = clean_cache()
    print(f"PytoPyx clean-cache: removed {removed} file(s), {size / 2**20:.0f} MB")
    return 0


def _cmd_embed(argv: "list[str]") -> int:
    args = build_embed_parser().parse_args(argv)

    compiler = _pick_compiler(args, "embed")
    if compiler is None:
        return 2

    # Validate source files
    for src in args.sources:
        if not Path(src).is_file():
            print(f"error: source file not found: {src}", file=sys.stderr)
            return 1

    mode = args.mode
    auto = not args.no_auto

    try:
        out = build_embed(
            sources=args.sources,
            obfuscate=args.obfuscate,
            out_dir=args.out,
            compiler=compiler,
            main_module=args.main,
            mode=mode,
            auto=auto,
            standalone=not args.system_python,
            full_python=args.full_python,
            data=args.data,
            exe_name=args.exe_name,
            windowed=args.windowed,
            skip_libs=args.skip_libs,
            add_libs=args.add_libs,
            autodownload=args.autodownload,
            setup_iss=args.setup_iss,
            pack_assets=args.pack_assets,
            assets_mode=args.assets_mode,
            vpk_key=args.vpk_key,
            vpk=args.vpk,
            vpk_level=args.vpk_level,
            assets_dll=args.assets_dll,
            vpk_dll=args.vpk_dll,
            strip_assets=args.strip_assets,
            vpk_no_hidden=args.vpk_no_hidden,
            log=args.log,
            dump_imports=args.dump_imports,
            jobs=args.jobs,
            cache=not args.no_ccache,
        )
    except (CompilerError, OSError, SyntaxError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(f"PytoPyx embed: built {out}")
    return 0


# ----------------------------------------------------------------------
# install / libs
# ----------------------------------------------------------------------


def _cmd_install(argv: "list[str]") -> int:
    parser = argparse.ArgumentParser(
        prog="pytopyx install",
        description="Download Python libraries (wheels) for embed builds. "
        "Resolutions run against the PyPI JSON API and install into the shared "
        "libs directory, which every embed build auto-includes.",
    )
    _add_version(parser)
    parser.add_argument(
        "packages",
        nargs="+",
        metavar="PKG",
        help="distribution or import name(s), e.g. webview clr; a PEP 440 "
        "specifier may follow a name, e.g. \"pythonnet~=3.2\"",
    )
    parser.add_argument(
        "--no-deps",
        action="store_true",
        help="install only the named packages, not their transitive "
        "dependencies",
    )
    parser.add_argument(
        "--index",
        metavar="URL",
        default=None,
        help="PyPI JSON API base URL (default: https://pypi.org)",
    )
    parser.add_argument(
        "--upgrade",
        action="store_true",
        help="reinstall named packages at the newest compatible versions",
    )
    args = parser.parse_args(argv)
    try:
        installed = libsdl.fetch(
            args.packages,
            upgrade=args.upgrade,
            index=args.index,
            with_deps=not args.no_deps,
        )
    except libsdl.LibsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"pytopyx: {len(installed)} package(s) available for builds")
    print(f"  libs dir: {libsdl.libs_dir()}")
    return 0


def _cmd_libs(argv: "list[str]") -> int:
    if not argv or argv[0] not in ("list", "remove", "upgrade"):
        print("usage: pytopyx libs <list|remove|upgrade> [...]", file=sys.stderr)
        return 2
    act = argv[0]
    rest = argv[1:]
    if act == "list":
        pkgs = libsdl.list_installed()
        if not pkgs:
            print("pytopyx: no libraries installed")
            return 0
        print(f"installed libraries ({libsdl.libs_dir()}):")
        for name, meta in sorted(pkgs.items()):
            print(f"  - {name} {meta['version']}")
        return 0
    if act == "remove":
        if not rest:
            print("usage: pytopyx libs remove <name> [...]", file=sys.stderr)
            return 2
        removed = libsdl.remove(*rest)
        for name in removed:
            print(f"removed {name}")
        if not removed:
            print("pytopyx: nothing removed (not installed)", file=sys.stderr)
            return 1
        return 0
    if not rest:
        print("usage: pytopyx libs upgrade <name> [...]", file=sys.stderr)
        return 2
    try:
        libsdl.upgrade(*rest)
    except libsdl.LibsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


# ----------------------------------------------------------------------
# main
# ----------------------------------------------------------------------


def _cmd_gui(argv: "list[str]") -> int:
    """Open the window, optionally with a project or a ``.py`` file."""
    exe = Path(sys.executable).resolve().parent / "pytopyx-gui.exe"
    if not exe.is_file():
        print("error: the window is part of the PytoPyx download, not of the "
              "Python package: https://github.com/TimmeitX48/PytoPyx/releases",
              file=sys.stderr)
        return 1
    # The window opens files relative to its own folder.
    subprocess.Popen([str(exe), *(str(Path(a).resolve()) for a in argv[:1])])
    return 0


def main(argv: "list[str] | None" = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    # -m module passthrough: enables the embedded pytopyx.exe to act as a
    # Python interpreter for subprocess calls like `cython -m cython ...`.
    if args_list[:2] == ["-m"] or (args_list and args_list[0].startswith("-m")):
        if len(args_list) >= 2 and args_list[0] == "-m":
            module_name = args_list[1]
            rest = args_list[2:]
        elif args_list and args_list[0].startswith("-m") and len(args_list[0]) > 2:
            module_name = args_list[0][2:]
            rest = args_list[1:]
        else:
            print("error: -m requires a module name", file=sys.stderr)
            return 2
        import runpy

        old_argv = sys.argv[:]
        sys.argv = [f"{sys.executable} -m {module_name}"] + rest
        try:
            runpy.run_module(module_name, run_name="__main__", alter_sys=True)
        except SystemExit as exc:
            return exc.code if isinstance(exc.code, int) else 1
        finally:
            sys.argv = old_argv
        return 0
    if args_list and args_list[0] == "compilers":
        return _cmd_compilers()
    if args_list and args_list[0] == "build":
        return _cmd_build(args_list[1:])
    if args_list and args_list[0] == "rust":
        return _cmd_rust(args_list[1:])
    if args_list and args_list[0] == "embed":
        return _cmd_embed(args_list[1:])
    if args_list and args_list[0] == "install":
        return _cmd_install(args_list[1:])
    if args_list and args_list[0] == "libs":
        return _cmd_libs(args_list[1:])
    if args_list and args_list[0] == "gui":
        return _cmd_gui(args_list[1:])
    if args_list and args_list[0] == "clean-temp":
        return _cmd_clean_temp(args_list[1:])
    if args_list and args_list[0] == "clean-cache":
        return _cmd_clean_cache(args_list[1:])
    if args_list[:1] == ["obfuscate"] or any(
            a == "--level" or a.startswith("--level=") for a in args_list):
        from .obfuscate import main as obfuscate_main
        return obfuscate_main(args_list[1:] if args_list[0] == "obfuscate" else args_list)
    parser = build_arg_parser()
    args = parser.parse_args(args_list)
    if args.output is not None:
        if args.dest is not None:
            parser.error("the output file is given twice")
        args.dest = args.output

    source = Path(args.source)
    if source.is_dir():
        print(f"error: {source} is a folder; use 'pytopyx obfuscate' to obfuscate "
              "a project or pass a .py file", file=sys.stderr)
        return 1
    if not source.exists():
        print(f"error: source file not found: {source}", file=sys.stderr)
        return 1
    if args.dest:
        dest = Path(args.dest)
    else:
        dest = source.with_name(module_stem(source) + ".pyx")
    log_path = (
        Path(args.log)
        if args.log
        else None
        if args.no_log
        else dest.with_suffix(".log")
    )

    logger = setup_logger(
        "pytopyx",
        logfile=log_path if not args.quiet else None,
        verbose=args.verbose,
        quiet=args.quiet,
    )

    config: Config | None = None
    if args.config:
        try:
            config = Config.from_file(args.config)
        except ConfigError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    translator = Translator(
        logger=logger,
        enable_cdef_class=not args.no_cdef_class,
        trust_annotations=not args.exact,
        report_speed=args.speed,
    )
    try:
        annotations = translator.translate(
            source, None if args.no_write else dest, config=config)
    except (OSError, SyntaxError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    stats = _count(annotations)

    if not args.quiet:
        what = "generated" if not args.no_write else "translated"
        print(f"PytoPyx: {what} {dest} from {source}")
        print(
            f"  annotations: {len(annotations)} "
            f"(cdef-class {stats['cdef_class']}, cdef-var {stats['cdef']}, "
            f"cpdef-func {stats['cpdef']}, arg {stats['arg']}, "
            f"ret {stats['ret']}, loop-var {stats['loop_var']})"
        )
        if translator.warnings:
            print(f"  warnings: {len(translator.warnings)}")
            for w in translator.warnings:
                print(f"    - {w}")
        if not args.quiet and annotations:
            print("\nApplied annotations:")
            for ann in annotations:
                kind = _KIND.get(ann.kind, ann.kind)
                print(
                    f"  - {ann.scope}:{ann.name:<16} [{kind:<10}] "
                    f"{ann.cython_type or '?':<12} #{ann.reason}"
                )
        if log_path and not args.quiet:
            print(f"  detailed log: {log_path}")
        elif not args.quiet:
            print("  detailed log was suppressed (--no-log or --quiet)")

    if args.speed:
        print(as_text(translator.speed))

    if args.strict and translator.warnings:
        print(f"strict: {len(translator.warnings)} untyped/skipped construct(s)", file=sys.stderr)
        return 1
    return 0


_KIND = {
    "cdef": "cdef-var",
    "cpdef": "cpdef-func",
    "arg": "argument",
    "ret": "return",
    "loop_var": "loop-var",
    "cdef_class": "cdef-class",
}


def _count(annotations) -> dict:
    counts = {
        "cdef_class": 0, "cdef": 0, "cpdef": 0,
        "arg": 0, "ret": 0, "loop_var": 0,
    }
    for ann in annotations:
        if ann.kind in counts:
            counts[ann.kind] += 1
    return counts


if __name__ == "__main__":
    sys.exit(main())
