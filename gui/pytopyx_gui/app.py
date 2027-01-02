"""The GUI itself: keeps the state, handles window events, starts builds."""

from __future__ import annotations

import os
import queue
import subprocess
import sys
import webbrowser
from pathlib import Path

from . import _bridge
from .backend import BuildWorker, CompilerScan
from .messages import set_language, tr
from .settings import BuildSettings, gen_vpk_key

EVENT_QUEUE: "queue.Queue" = queue.Queue()


def _collect_py_sources(folder: "str | Path") -> "list[str]":
    """Recursively collect ``.py`` files under *folder* (sorted, absolute)."""
    root = Path(folder)
    if not root.is_dir():
        return []
    found = sorted(
        (p.resolve() for p in root.rglob("*.py") if p.is_file()),
        key=lambda p: str(p).lower(),
    )
    return [str(p) for p in found]

# Ordered build phases with their cumulative share of the progress bar
# (must sum to ~1.0; constant across rebuilds so the bar reads consistently).
PHASE_SLICE = (
    ("graph", 0.06),
    ("translate", 0.16),
    ("cythonize", 0.40),
    ("compile", 0.85),
    ("link", 0.88),
    ("runtime", 0.91),
    ("ship", 0.98),
    ("data", 1.00),
    ("done", 1.00),
)


def _phase_progress(phase: str, i: "int | None", n: "int | None") -> None:
    start = 0.0
    end_frac = 0.0
    for name, slice_frac in PHASE_SLICE:
        if name == phase:
            end_frac = slice_frac
            break
        start = slice_frac
    if phase == "obfuscate":
        start, end_frac = 0.0, 0.6
    elif phase == "pytest":
        start, end_frac = 0.6, 0.95
    if end_frac == 0.0 and phase not in {"done", ""}:
        return
    frac = start
    if i is not None and n:
        frac = start + (end_frac - start) * min(1.0, i / n)
    label = tr(phase) if phase else ""
    if i is not None and n:
        label = f"{label} {i}/{n}"
    _bridge.bridge.progress(frac)
    _bridge.bridge.status(label)


def _open_folder(path: "str") -> None:
    if sys.platform.startswith("win"):
        os.startfile(path)  # type: ignore[attr-defined]
    else:
        subprocess.Popen(["xdg-open", path])


def _run_program(path: str, mode: str, windowed: bool) -> None:
    """Start the program that was built, in its own folder."""
    folder = os.path.dirname(path)
    if mode == "setup":
        os.startfile(path)  # type: ignore[attr-defined]  # may ask for administrator rights
    elif windowed:
        subprocess.Popen([path], cwd=folder)
    else:
        # The console stays open until a key is pressed.  The path goes through
        # a variable, because cmd would expand a % in it.
        subprocess.Popen(
            'cmd /d /v:off /c ""%PYTOPYX_PROGRAM%" & pause"', cwd=folder,
            env={**os.environ, "PYTOPYX_PROGRAM": path},
            creationflags=subprocess.CREATE_NEW_CONSOLE)


def _log(level: str, text: str) -> None:
    _bridge.bridge.log(text, level)


def _cmd_quote(value: "str | Path | int | None") -> str:
    """Quote *value* for a shell command line when it needs escaping."""
    out = str(value)
    if out and " " not in out and "\t" not in out:
        return out
    return '"' + out.replace('"', '\\"') + '"'


def _command_text(settings: "BuildSettings", out_dir: str) -> str:
    """Render the equivalent ``pytopyx embed`` command for the current settings.

    Only shown to the user, never executed.
    """
    s = settings
    if s.mode == "obfuscate":
        parts = ["pytopyx obfuscate", _cmd_quote(s.main or ""), "-o", _cmd_quote(out_dir),
                 "--level", s.obf_level]
        if s.obf_strip:
            parts.append("--strip")
        if s.obf_public:
            parts.append("--rename-public")
        if s.obf_keep:
            parts.extend(["--whitelist", _cmd_quote(s.obf_keep)])
        if not s.obf_check:
            parts.append("--no-test")
        return " ".join(parts)
    if s.mode in ("pyd", "pyx"):
        source = s.main or (s.sources[0] if s.sources else "")
        parts = ["pytopyx"] + (["build"] if s.mode == "pyd" else [])
        parts.append(_cmd_quote(source))
        if s.mode == "pyd":
            parts += ["-o", _cmd_quote(out_dir)]
            if s.obfuscate:
                parts.append("--obfuscate")
            if s.prefer != "gcc":
                parts += ["--prefer", s.prefer]
            if s.compiler:
                parts += ["--compiler", _cmd_quote(s.compiler)]
        else:
            parts.append(_cmd_quote(Path(out_dir) / (Path(source).stem + ".pyx")))
        if s.exact:
            parts.append("--exact")
        return " ".join(parts)
    parts = ["pytopyx", "embed"]
    if s.obfuscate:
        parts.append("--obfuscate")
    for src in s.sources:
        parts.append(_cmd_quote(src))
    if s.main:
        parts += ["--main", _cmd_quote(s.main)]
    parts += ["-o", _cmd_quote(out_dir)]
    if s.exe_name:
        parts += ["--exe-name", _cmd_quote(s.exe_name)]
    if s.mode != "dir":
        parts += ["--mode", s.mode]
    if s.mode == "setup" and s.setup_iss:
        parts += ["--setup-iss", _cmd_quote(s.setup_iss)]
    if not s.auto:
        parts.append("--no-auto")
    if s.autodownload:
        parts.append("--autodownload")
    if s.system_python:
        parts.append("--system-python")
    elif s.full_python:
        parts.append("--full-python")
    for d in s.data:
        parts += ["--data", _cmd_quote(d)]
    for lib in s.add_libs:
        parts += ["--include", _cmd_quote(lib)]
    for lib in s.skip_libs:
        parts += ["--skip-libs", _cmd_quote(lib)]
    if s.windowed:
        parts.append("--windowed")
    if s.pack_assets:
        parts.append("--pack-assets")
        if s.assets_mode != "serve":
            parts += ["--assets-mode", s.assets_mode]
        if s.vpk_key:
            parts += ["--vpk-key", _cmd_quote(s.vpk_key)]
        if s.vpk:
            parts += ["--vpk", _cmd_quote(s.vpk)]
        if s.vpk_level != 9:
            parts += ["--vpk-level", str(s.vpk_level)]
        if s.assets_dll:
            parts += ["--assets-dll", _cmd_quote(s.assets_dll)]
        if s.vpk_dll:
            parts += ["--vpk-dll", _cmd_quote(s.vpk_dll)]
        if s.strip_assets:
            parts.append("--strip-assets")
        if s.vpk_no_hidden:
            parts.append("--vpk-no-hidden")
    if s.log:
        parts += ["--log", _cmd_quote(s.log)]
    if s.dump_imports:
        parts += ["--dump-imports", _cmd_quote(s.dump_imports)]
    if s.prefer != "gcc":
        parts += ["--prefer", s.prefer]
    if s.compiler:
        parts += ["--compiler", _cmd_quote(s.compiler)]
    if s.jobs:
        parts += ["--jobs", str(s.jobs)]
    if not s.cache:
        parts.append("--no-ccache")
    return " ".join(parts)


def _push(app: _AppState) -> None:
    """Send the whole state to the window and save the settings."""
    _bridge.bridge.update(_ui_state(app))
    _emit_command(app)
    if app.autosave:
        try:
            app.settings.save(app.config_path)
        except OSError as exc:
            _log("warn", tr("not_saved", error=exc))


def _ui_state(app: _AppState) -> dict:
    """Settings plus what the window shows but does not edit: the machine
    (``_env``) and the state of the build (``_build``)."""
    state = app.settings.to_dict()
    state["_env"] = {
        "version": _pytopyx_version(),
        "python": f"{sys.version_info.major}{sys.version_info.minor}",
        "compilers": app.compilers,
        "scanning": app.scanning,
        "out_dir": _out_dir(app.settings),
        "code": _code_entries(app.settings.data),
    }
    state["_build"] = dict(app.build)
    return state


def _code_entries(paths: "list[str]") -> "list[str]":
    """Resources that hold only Python code: they go into the exe."""
    from pytopyx.compilers.embed.pack import _only_code

    return [p for p in paths if _only_code(Path(p))]


def _pytopyx_version() -> str:
    try:
        import pytopyx

        return str(pytopyx.__version__)
    except Exception:
        return ""


def _out_dir(settings: "BuildSettings") -> str:
    """Absolute output folder; a relative one lies next to the main file, not
    in whatever folder the GUI happened to be started from."""
    out = Path(settings.out or "dist")
    main_file = settings.main or (settings.sources[0] if settings.sources else "")
    if not out.is_absolute() and Path(main_file).is_absolute():
        out = Path(main_file).parent / out
    return str(out.resolve())


def _scan_compilers(app: _AppState) -> None:
    if app.scanning:
        return
    app.scanning = True
    CompilerScan(EVENT_QUEUE).start()


def _set_main(app: _AppState, path: str) -> None:
    """Make *path* the program to build, replacing the previous one."""
    s = app.settings
    others = [p for p in s.sources if p not in (s.main, path)]
    s.set_list("sources", [path, *others])
    s.set("main", path)
    app.build = {"state": "idle"}


def _add_data(app: _AppState, paths: "list[str]") -> None:
    merged = list(app.settings.data)
    merged += [p for p in paths if p not in merged]
    app.settings.set_list("data", merged)


def _dropped(app: _AppState, paths: "list[str]") -> None:
    """Files dropped on the window: a script becomes the program, anything
    else is shipped next to it."""
    scripts = [p for p in paths if p.lower().endswith((".py", ".pyw"))]
    if scripts:
        _set_main(app, scripts[0])
    rest = [p for p in paths if p not in scripts]
    if rest:
        _add_data(app, rest)


def _emit_command(app: _AppState) -> None:
    """Show the command line that matches the current settings."""
    _log("info", _bridge.CMD_PREFIX
         + _command_text(app.settings, _out_dir(app.settings)))


class _AppState:
    def __init__(self) -> None:
        self.settings = BuildSettings.defaults()
        self.worker: "BuildWorker | None" = None
        self.last_out: "str | None" = None
        self.modules: "list[str]" = []
        self.speed: "dict | None" = None
        self.closed = False
        self.build: dict = {"state": "idle"}
        self.compilers: "list[dict]" = []
        self.scanning = False
        # Only the real window saves settings by itself (see ``main``).
        self.autosave = False
        self.config_path: "str | None" = None


def _drain_worker(app: _AppState, events: "queue.Queue") -> None:
    while True:
        try:
            ev = events.get_nowait()
        except queue.Empty:
            return
        if not ev:
            continue
        kind = ev[0]
        if kind == "log":
            _log(ev[1], ev[2])
        elif kind == "status":
            _bridge.bridge.status(ev[1])
        elif kind == "progress":
            _bridge.bridge.progress(ev[1])
        elif kind == "phase":
            _phase_progress(ev[1], ev[2], ev[3])
        elif kind == "modules":
            app.modules = ev[1]
        elif kind == "speed":
            app.speed = ev[1]
        elif kind == "compilers":
            app.compilers = ev[1]
            app.scanning = False
            _push(app)
        elif kind == "done":
            app.last_out = ev[1]
            unchanged = bool(app.worker and app.worker.unchanged)
            app.build = {"state": "done", "out": ev[1], "unchanged": unchanged,
                         "modules": app.modules, "speed": app.speed}
            _push(app)
            _bridge.bridge.progress(1.0)
            _bridge.bridge.status("")
            _log("ok", tr("unchanged" if unchanged else "built", path=ev[1]))
        elif kind == "error":
            app.build = {"state": "failed", "error": ev[1]}
            _push(app)
            _bridge.bridge.progress(1.0)
            _bridge.bridge.status("")
            _log("error", ev[1])
        elif kind == "stopped":
            app.build = {"state": "idle"}
            _push(app)
            _bridge.bridge.progress(0.0)
            _bridge.bridge.status(tr("stopped"))
            _log("warn", tr("stopped"))


def _start_build(app: _AppState) -> None:
    if app.build["state"] in ("running", "stopping") or (app.worker and app.worker.is_alive()):
        _log("warn", tr("already_running"))
        return
    if not app.settings.sources:
        _log("error", tr("no_main"))
        return
    # A packed build needs a stable GPAK key: generate one up front and
    # keep it in the settings so repeated builds (and saved configs) are
    # reproducible instead of getting a fresh random key per run.
    if app.settings.pack_assets and not app.settings.vpk_key:
        app.settings.vpk_key = gen_vpk_key()
        _log("info", tr("new_key", key=app.settings.vpk_key[:8]))
    kwargs = app.settings.to_kwargs()
    kwargs["prefer"] = app.settings.prefer
    kwargs["compiler"] = app.settings.compiler
    kwargs["exact"] = app.settings.exact
    # Resolve the output folder up front so builds land in the same place
    # regardless of the process working directory.
    kwargs["out_dir"] = _out_dir(app.settings)
    _log("info", _bridge.CMD_PREFIX + _command_text(app.settings, kwargs["out_dir"]))
    previous = app.worker.snapshot if app.worker else None
    app.worker = BuildWorker(kwargs, EVENT_QUEUE, previous)
    app.last_out = None
    app.modules = []
    app.speed = None
    app.worker.start()
    app.build = {"state": "running"}
    _push(app)
    _bridge.bridge.progress(0.0)
    _bridge.bridge.status("")


def _stop_build(app: _AppState) -> None:
    if not app.worker or not app.worker.is_alive():
        _log("warn", tr("not_running"))
        return
    app.worker.request_stop()
    app.build = {"state": "stopping"}
    _push(app)


def _handle(app: _AppState, ev: "dict | None") -> bool:
    if ev is None:
        return True
    typ = ev.get("type")
    if typ in ("quit", "close", "closed"):
        app.closed = True
        return False
    if typ == "start":
        _start_build(app)
        return True
    if typ == "stop":
        _stop_build(app)
        return True
    if typ in ("picked", "dropped", "set_field", "set_list") and ev.get("key") != "language":
        if app.build["state"] in ("running", "stopping"):
            return True
        app.last_out = None
        app.build = {"state": "idle"}
    if typ == "set_field":
        key = ev.get("key")
        value = ev.get("value")
        if key == "vpk_key" and value in (None, "", "auto"):
            value = gen_vpk_key()
            _log("info", tr("new_key", key=value[:8]))
        try:
            app.settings.set(key, value)
            set_language(app.settings.language)
        except ValueError:
            _log("warn", tr("not_a_number", field=key, value=value))
        _push(app)
        return True
    if typ == "set_list":
        app.settings.set_list(ev.get("key") or "", ev.get("paths") or [])
        _push(app)
        return True
    if typ == "window_ready":
        _scan_compilers(app)
        _push(app)
        return True
    if typ == "rescan":
        _scan_compilers(app)
        _push(app)
        return True
    if typ == "get_compiler":
        from pytopyx.compilers import W64DEVKIT_URL

        webbrowser.open(W64DEVKIT_URL)
        return True
    if typ == "dropped":
        _dropped(app, [str(p) for p in ev.get("paths") or []])
        _push(app)
        return True
    if typ == "picked":
        key = ev.get("key") or ""
        paths = ev.get("paths") or []
        if not paths:
            return True
        if key in ("sources", "data", "add_libs", "skip_libs"):
            merged = list(getattr(app.settings, key, None) or [])
            for p in paths:
                if p not in merged:
                    merged.append(p)
            app.settings.set_list(key, merged)
        elif key == "sources_dir" and app.settings.mode == "obfuscate":
            _set_main(app, str(Path(paths[0]).resolve()))
        elif key == "sources_dir":
            folder = paths[0]
            found = _collect_py_sources(folder)
            if not found:
                _log("warn", tr("no_modules", path=folder))
            merged = list(getattr(app.settings, "sources", None) or [])
            for p in found:
                if p not in merged:
                    merged.append(p)
            app.settings.set_list("sources", merged)
        elif key == "main":
            _set_main(app, str(Path(paths[0]).resolve()))
        elif key in ("data_files", "data_dir"):
            _add_data(app, [str(p) for p in paths])
        elif key in ("out", "compiler", "vpk", "assets_dll", "vpk_dll",
                     "dump_imports", "log", "setup_iss"):
            app.settings.set(key, str(paths[0]))
        else:
            app.settings.set_list(key, paths)
        _push(app)
        return True
    if typ == "open_output":
        out = _out_dir(app.settings)
        if app.last_out and app.settings.mode != "obfuscate":
            out = os.path.dirname(app.last_out)
        if os.path.isdir(out):
            _open_folder(out)
        else:
            _log("warn", tr("no_output", path=out))
        return True
    if typ == "run_program":
        if app.build["state"] != "done" or app.settings.mode not in ("dir", "setup"):
            return True
        if not os.path.isfile(app.last_out or ""):
            _log("warn", tr("no_program", path=app.last_out))
            return True
        try:
            _run_program(app.last_out, app.settings.mode, app.settings.windowed)
        except OSError as exc:
            _log("error", tr("not_started", error=exc))
        return True
    if typ in ("input", "raw"):
        _console_command(app, str(ev.get("value") or ""))
        return True
    return True


def _console_command(app: _AppState, value: str) -> None:
    """Handle a line typed into the text console (no native window)."""
    cmd = value.strip().lower()
    if cmd == "build":
        _start_build(app)
    elif cmd == "open":
        _handle(app, {"type": "open_output"})
    elif cmd == "version":
        _log("info", f"PytoPyx {_pytopyx_version()}, Python {sys.version.split()[0]}")
    elif cmd:
        _log("info", tr("commands"))


def _load(app: _AppState, path: "str | None") -> None:
    """Load the settings.  *path* is a settings file (.json) or a file that was
    dropped on the program's icon; the latter must never be written to."""
    if path and path.lower().endswith(".json"):
        app.settings = BuildSettings.load(path)
        app.config_path = path
        return
    app.settings = BuildSettings.load()
    if path:
        _dropped(app, [os.path.abspath(path)])


def main(path: "str | None" = None) -> int:
    app = _AppState()
    _load(app, path)
    set_language(app.settings.language)

    if not _bridge.available:
        _log("warn", tr("no_window"))
    app.autosave = _bridge.available
    _bridge.bridge.show(_ui_state(app))
    _bridge.bridge.status("")
    _emit_command(app)

    try:
        while not app.closed:
            _drain_worker(app, EVENT_QUEUE)
            try:
                ev = _bridge.bridge.poll(timeout_ms=100)
            except KeyboardInterrupt:
                break
            if not _handle(app, ev):
                break
    finally:
        _bridge.bridge.close()
    return 0
