"""Runs builds on a background thread and reports them as events."""

from __future__ import annotations

import contextlib
import hashlib
import queue
import stat
import threading
import traceback
from pathlib import Path

from .messages import tr


class BuildCancelled(Exception):
    """Raised inside the build when the user asks to stop it.

    The exception unwinds the embed pipeline from the progress callback (the
    next per-file/per-phase tick), so the stop is cooperative and best-effort
    -- long external tools (link, GPAK pack) finish before the unwind.
    """


def resolve_compiler(prefer: str = "gcc", path: "str | None" = None):
    """Pick a C compiler the same way the CLI does."""
    from pytopyx.compilers import (
        NO_COMPILER_MESSAGE,
        CompilerError,
        compiler_from_path,
        find_compiler,
    )

    if path:
        if not Path(path).exists():
            raise CompilerError(tr("bad_compiler", path=path))
        return compiler_from_path(path)
    compiler = find_compiler(prefer)
    if compiler is None:
        raise CompilerError(NO_COMPILER_MESSAGE)
    return compiler


class CompilerScan(threading.Thread):
    """Looks for C compilers off the UI thread; emits ("compilers", list)."""

    def __init__(self, events: "queue.Queue") -> None:
        super().__init__(daemon=True)
        self._events = events

    def run(self) -> None:
        from pytopyx.compilers import discover_compilers

        try:
            found = [{"kind": c.kind, "name": c.name, "path": str(c.cc)}
                     for c in discover_compilers()]
        except Exception:
            found = []
        self._events.put(("compilers", found))


def _snapshot(paths, cancelled):
    """Track tree membership and file versions. Failure always forces a rebuild."""
    files = {}

    def visit(path):
        if cancelled.is_set():
            raise BuildCancelled()
        if path in files:
            return
        info = path.lstat()
        attributes = getattr(info, "st_file_attributes", 0)
        if stat.S_ISLNK(info.st_mode) or attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise OSError("linked directory or file")
        if stat.S_ISDIR(info.st_mode):
            files[path] = None
            for child in path.iterdir():
                visit(child)
        elif stat.S_ISREG(info.st_mode):
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    if cancelled.is_set():
                        raise BuildCancelled()
                    digest.update(chunk)
            files[path] = digest.digest()
        else:
            raise OSError("unsupported file type")

    try:
        for path in paths:
            visit(Path(path))
    except OSError:
        return None
    return files


class BuildWorker(threading.Thread):
    """Runs a build in the background; emits tuples into ``events``.

    Event tuples:
        ("log", level, text),
        ("status", text),
        ("progress", fraction),
        ("phase", phase, i, n),
        ("modules", names),
        ("speed", report),
        ("done", out_path)   |   ("error", message)
    """

    def __init__(self, kwargs: dict, events: "queue.Queue", previous=None) -> None:
        super().__init__(daemon=True)
        self._kwargs = dict(kwargs)
        self._config = dict(kwargs)
        self._previous = previous
        self.snapshot = None
        self.unchanged = False
        self._inputs = list(kwargs.get("sources", [])) + list(kwargs.get("data", []))
        for key in ("main_module", "setup_iss", "compiler", "vpk", "assets_dll", "vpk_dll"):
            if kwargs.get(key):
                self._inputs.append(kwargs[key])
        self._before = None
        self._modules: "list[str]" = []
        self._speed: "dict | None" = None
        self._events = events
        self._cancelled = threading.Event()


    def request_stop(self) -> None:
        """Ask the running build to stop at the next progress tick."""
        self._cancelled.set()

    def _emit(self, ev: tuple) -> None:
        self._events.put(ev)

    def _on_progress(self, info: dict) -> None:
        if self._cancelled.is_set():
            raise BuildCancelled()
        if "inputs" in info and self._config.get("cache", True):
            self._inputs.extend(info["inputs"])
            self._before = _snapshot(self._inputs, self._cancelled)
        if "modules" in info:
            self._modules = info["modules"]
            self._emit(("modules", self._modules))
        self._emit(
            ("phase", info.get("phase", ""), info.get("i"), info.get("n"))
        )

    def run(self) -> None:
        try:
            previous, self._previous = self._previous, None
            if previous and previous["config"] == self._config:
                self._emit(("status", tr("checking")))
                current = _snapshot(previous["paths"], self._cancelled)
                if current is not None and current == previous["files"]:
                    self.snapshot = previous
                    self.unchanged = True
                    self._emit(("modules", previous["modules"]))
                    self._emit(("speed", previous["speed"]))
                    self._emit(("done", previous["out"]))
                    return
            if self._config.get("cache", True) and self._config.get("mode") in ("pyx", "pyd"):
                self._before = _snapshot(self._inputs, self._cancelled)
            self._build()
        except BuildCancelled:
            self._emit(("stopped", None))

    def _finish(self, out_path):
        if self._before is not None:
            after = _snapshot(self._inputs, self._cancelled)
            outputs = [out_path]
            if self._config.get("mode", "dir") in ("dir", "setup"):
                outputs.append(self._config["out_dir"])
            for key in ("log", "dump_imports"):
                if self._config.get(key):
                    outputs.append(self._config[key])
            result = _snapshot(outputs, self._cancelled)
            if after == self._before and result is not None:
                self.snapshot = dict(config=self._config, paths=self._inputs + outputs,
                                     files={**after, **result}, out=str(out_path),
                                     modules=self._modules, speed=self._speed)
        self._emit(("done", str(out_path)))

    def _build(self) -> None:
        from pytopyx.compilers import CompilerError, build_embed

        mode = self._kwargs.get("mode", "dir")
        exact = bool(self._kwargs.pop("exact", False))
        if mode == "obfuscate":
            from pytopyx.obfuscate import obfuscate

            def progress(phase, i, n):
                self._on_progress(dict(phase=phase, i=i, n=n))

            self._run_simple(lambda: obfuscate(
                self._main_file(), self._kwargs["out_dir"], progress=progress,
                **self._kwargs["options"]))
            return
        if mode == "pyx":
            self._run_simple(lambda: self._translate(exact), exact)
            return
        self._emit(("status", tr("find_compiler")))
        try:
            compiler = resolve_compiler(
                self._kwargs.pop("prefer", "gcc"),
                self._kwargs.pop("compiler", None),
            )
        except Exception as exc:
            self._emit(("phase", "done", None, None))
            self._emit(("error", str(exc)))
            return
        self._emit(("log", "info", tr("compiler", name=compiler.name, path=compiler.cc)))
        if mode == "pyd":
            from pytopyx.compilers import build_pyd

            self._emit(("phase", "compile", None, None))
            self._run_simple(lambda: build_pyd(
                self._main_file(), self._kwargs["out_dir"], compiler,
                exact=exact, obfuscate=self._kwargs.get("obfuscate", False)), exact)
            return
        cap = _Capture(self._emit)
        try:
            with contextlib.redirect_stdout(cap), contextlib.redirect_stderr(cap):
                out_path = build_embed(
                    compiler=compiler, progress=self._on_progress, **self._kwargs
                )
        except BuildCancelled:
            self._emit(("phase", "done", None, None))
            self._emit(("stopped", None))
            return
        except CompilerError as exc:
            self._emit(("phase", "done", None, None))
            self._emit(("error", str(exc)))
            return
        except Exception as exc:
            tb = traceback.format_exc()
            self._emit(("phase", "done", None, None))
            self._emit(("log", "error", tb))
            self._emit(("error", str(exc)))
            return
        cap.flush()
        self._finish(out_path)


    def _main_file(self) -> Path:
        return Path(self._kwargs.get("main_module") or self._kwargs["sources"][0])

    def _translate(self, exact: bool) -> Path:
        from pytopyx.compilers import module_stem
        from pytopyx.translator import Translator

        source = self._main_file()
        dest = Path(self._kwargs["out_dir"]) / (module_stem(source) + ".pyx")
        dest.parent.mkdir(parents=True, exist_ok=True)
        self._emit(("phase", "translate", None, None))
        Translator(trust_annotations=not exact).translate(source, dest)
        return dest

    def _report_speed(self, exact: bool) -> None:
        """Which functions run in C; a failure must not spoil the build."""
        from pytopyx.speed import speed_report

        try:
            self._speed = speed_report(
                self._main_file(), exact=exact, cross_module=self._config["mode"] == "pyx")
        except Exception as exc:
            self._emit(("log", "warn", tr("no_speed", error=exc)))
        else:
            self._emit(("speed", self._speed))

    def _run_simple(self, job, exact: "bool | None" = None) -> None:
        """Run a short single-step *job* and report its result, with the speed
        of the functions if *exact* tells how they were translated."""
        cap = _Capture(self._emit)
        try:
            with contextlib.redirect_stdout(cap), contextlib.redirect_stderr(cap):
                out_path = job()
        except BuildCancelled:
            raise
        except Exception as exc:
            self._emit(("error", str(exc)))
            return
        cap.flush()
        if exact is not None:
            self._report_speed(exact)
        self._finish(out_path)


class _Capture:
    """File-like object that streams complete lines to an event sink."""

    def __init__(self, sink) -> None:
        self._sink = sink
        self._buf = ""

    def write(self, s: str) -> int:
        self._buf += s
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            if line:
                self._sink(("log", "info", line))
        return len(s)

    def flush(self) -> None:
        if self._buf:
            self._sink(("log", "info", self._buf.rstrip()))
            self._buf = ""
