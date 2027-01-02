import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "gui"))
sys.path.insert(0, str(REPO / "src"))


def test_native_window_roundtrip():
    """Real wry window: JS 'ready' must reach Python; close must exit cleanly.

    Requires appkit.pyd in tooling/repo target\release and a desktop session;
    gated behind PYTOPYX_GUI_SMOKE=1 so the default suite stays hermetic.
    """
    if not os.environ.get("PYTOPYX_GUI_SMOKE"):
        pytest.skip("set PYTOPYX_GUI_SMOKE=1 to exercise the native window")
    from pytopyx_gui import _bridge

    if not _bridge.available:
        pytest.skip("appkit.pyd not found")
    from pytopyx_gui.settings import BuildSettings

    cfg = BuildSettings.from_dict(
        {"sources": ["a.py"], "main": "a.py", "pack_assets": True}
    ).to_dict()
    _bridge.bridge.show(cfg)

    seen = set()
    deadline = time.time() + 20
    while time.time() < deadline:
        ev = _bridge.bridge.poll(timeout_ms=300)
        if ev:
            seen.add(ev.get("type"))
            if "window_ready" in seen:
                break
    assert "window_ready" in seen, f"window never ready; saw {sorted(seen)}"

    # Waiting for events must leave the interpreter to the build thread.
    ticks = []
    stop = threading.Event()

    def work():
        while not stop.is_set():
            ticks.append(1)
            time.sleep(0.001)

    thread = threading.Thread(target=work)
    thread.start()
    _bridge.bridge.poll(timeout_ms=500)
    during = len(ticks)
    stop.set()
    thread.join()
    assert during > 20, f"poll() blocks other threads ({during} ticks)"
    _bridge.bridge.close()


def test_settings_roundtrip(tmp_path):
    from pytopyx_gui.settings import BuildSettings

    s = BuildSettings.from_dict(
        {"sources": ["a.py"], "out": "dist-x", "windowed": True,
         "pack_assets": True, "vpk_level": 17, "jobs": 4}
    )
    assert s.windowed is True
    assert s.pack_assets is True
    assert s.vpk_level == 17
    assert s.jobs == 4
    p = tmp_path / "cfg.json"
    s.save(p)
    restored = BuildSettings.load(p)
    assert restored.to_dict() == s.to_dict()


def test_build_worker_emits_done_phase_on_error(tmp_path):
    """A failing build must not leave the UI frozen on the phase it died in."""
    import queue

    from pytopyx_gui.backend import BuildWorker

    events: "queue.Queue" = queue.Queue()
    # Empty sources: build_embed fails immediately, well before any phase.
    worker = BuildWorker({"sources": [], "out_dir": str(tmp_path)}, events)
    worker.start()
    worker.join(timeout=60)
    assert not worker.is_alive()

    got = []
    while True:
        try:
            got.append(events.get_nowait())
        except queue.Empty:
            break
    assert ("phase", "done", None, None) in got
    assert any(ev[0] == "error" for ev in got)


def test_settings_coercion():
    from pytopyx_gui.settings import BuildSettings

    s = BuildSettings()
    s.set("windowed", "true")
    s.set("jobs", "6")
    s.set("data", ["x", "y"])
    assert s.windowed is True
    assert s.jobs == 6
    assert s.data == ["x", "y"]


def test_to_kwargs_cover_build_embed_surface():
    from pytopyx_gui.settings import BuildSettings

    s = BuildSettings()
    kwargs = s.to_kwargs()
    assert kwargs["sources"] == []
    assert kwargs["windowed"] is False
    assert kwargs["vpk_key"] is None
    assert kwargs["autodownload"] is False
    for key in ("pack_assets", "assets_mode", "vpk_level", "cache",
                "exe_name", "main_module", "jobs"):
        assert key in kwargs


def test_vpk_key():
    from pytopyx_gui.settings import gen_vpk_key

    assert len(gen_vpk_key()) == 64


def test_picked_updates_sources():
    from pytopyx_gui.app import _AppState, _handle

    app = _AppState()
    assert _handle(app, {"type": "picked", "key": "sources",
                         "paths": ["C:\\proj\\main.py", "C:\\proj\\src\\ui.py"]})
    assert app.settings.sources == ["C:\\proj\\main.py", "C:\\proj\\src\\ui.py"]


def test_picked_sets_out_folder():
    from pytopyx_gui.app import _AppState, _handle

    app = _AppState()
    app.settings.pack_assets = True
    assert _handle(app, {"type": "picked", "key": "out",
                         "paths": ["C:\\proj\\dist"]})
    assert app.settings.out == "C:\\proj\\dist"


def test_picked_appends_sources_dedupe():
    from pytopyx_gui.app import _AppState, _handle

    app = _AppState()
    app.settings.sources = ["C:\\a\\main.py"]
    assert _handle(app, {"type": "picked", "key": "sources",
                         "paths": ["C:\\b\\ui.py", "C:\\a\\main.py"]})
    assert app.settings.sources == ["C:\\a\\main.py", "C:\\b\\ui.py"]


def test_bridge_fallback_available_flags():
    from pytopyx_gui import _bridge

    if not _bridge.available:
        assert _bridge.bridge.name == "console fallback"
        assert _bridge.bridge.poll(timeout_ms=1) is None
    else:
        assert _bridge.bridge.version()


def test_worker_emits_error_without_build(tmp_path):
    import queue

    from pytopyx_gui.backend import BuildWorker

    q = queue.Queue()
    worker = BuildWorker(
        {"sources": [str(tmp_path / "missing.py")], "prefer": "gcc",
         "compiler": None},
        q,
    )
    worker.run()
    evs = []
    while not q.empty():
        evs.append(q.get())
    kinds = {e[0] for e in evs}
    assert "error" in kinds or "done" in kinds


def test_worker_stop_emits_stopped(tmp_path):
    """Calling request_stop() before the build must unwind it into a
    ('stopped',) event (never a 'done' or a full error traceback)."""
    import queue

    from pytopyx.compilers import discover_compilers
    from pytopyx_gui.backend import BuildWorker

    if sys.platform != "win32" or not any(c.kind == "gcc" for c in discover_compilers()):
        pytest.skip("no gcc for Windows on this machine")

    main = tmp_path / "main.py"
    main.write_text("print('hi')\n", encoding="utf-8")

    q = queue.Queue()
    worker = BuildWorker(
        {"sources": [str(main)], "out_dir": str(tmp_path / "dist"),
         "mode": "dir", "auto": False, "exe_name": "app",
         "prefer": "gcc", "compiler": None, "cache": True},
        q,
    )
    worker.request_stop()
    worker.run()

    evs = []
    while not q.empty():
        evs.append(q.get())
    assert ("stopped", None) in evs, f"missing stopped; events={evs}"
    assert not any(ev[0] == "done" for ev in evs)
    assert not any(ev[0] == "error" for ev in evs)


def test_worker_on_progress_raises_cancel_after_stop():
    import queue

    from pytopyx_gui.backend import BuildCancelled, BuildWorker

    worker = BuildWorker({}, queue.Queue())
    worker._on_progress({"phase": "graph", "i": None, "n": None})
    worker.request_stop()
    with pytest.raises(BuildCancelled):
        worker._on_progress({"phase": "compile", "i": 1, "n": 4})


def test_handle_stop_without_worker_is_noop():
    from pytopyx_gui.app import _AppState, _handle

    app = _AppState()
    assert _handle(app, {"type": "stop"}) is True


def test_drain_worker_handles_stopped_event():
    import queue

    from pytopyx_gui import _bridge
    from pytopyx_gui.app import _AppState, _drain_worker

    events = []

    class Stub:
        available = False

        def __init__(self):
            pass

        def __getattr__(self, name):
            def missing(*a, **k):
                events.append((name,) + a)
            return missing

    stub = Stub()
    old = _bridge.bridge
    _bridge.bridge = stub
    try:
        app = _AppState()
        q = queue.Queue()
        q.put(("phase", "done", None, None))
        q.put(("stopped", None))
        _drain_worker(app, q)
    finally:
        _bridge.bridge = old

    statuses = [e for e in events if e[0] == "status"]
    assert statuses and statuses[-1][1] == "Сборка остановлена"


def test_worker_builds_real_exe(tmp_path):
    """End-to-end: the GUI worker must translate a real .py and link an exe.

    Proves the capture/event plumbing works for a *successful* build (not just
    the early-error path), not just that errors surface.
    """
    import queue

    from pytopyx.compilers import discover_compilers
    from pytopyx_gui.backend import BuildWorker

    if sys.platform != "win32" or not any(c.kind == "gcc" for c in discover_compilers()):
        pytest.skip("no gcc for Windows on this machine")

    main = tmp_path / "main.py"
    main.write_text("print('hello from pytopyx')\n", encoding="utf-8")
    out_dir = tmp_path / "dist"

    q = queue.Queue()
    worker = BuildWorker(
        {
            "sources": [str(main)],
            "out_dir": str(out_dir),
            "mode": "dir",
            "auto": False,
            "exe_name": "app",
            "windowed": False,
            "prefer": "gcc",
            "compiler": None,
            "cache": True,
        },
        q,
    )
    worker.run()

    evs = []
    while not q.empty():
        evs.append(q.get())
    kinds = {e[0] for e in evs}
    assert "done" in kinds, f"expected done in events, kinds={sorted(kinds)}"
    out_path = Path(next(e[1] for e in evs if e[0] == "done"))
    assert out_path.is_file(), f"exe not produced: {out_path}"

    result = subprocess.run(
        [str(out_path)], capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert "hello from pytopyx" in result.stdout
    assert (out_dir / "python{}{}.dll".format(*sys.version_info)).is_file()


def test_worker_builds_packed_assets(tmp_path):
    """Packed (GPAK) build through the worker resolves vpk.dll and ships a pak.

    Verifies the asset pipeline a packaged GUI needs: ``vpk.dll`` packing and
    ``assetsrv.dll`` being placed under ``_resources\\vpk``.  The DLLs resolve
    from ``<repo>/tooling`` in dev and ``<exe_dir>/tooling`` in the packaged
    app (same resolution order).
    """
    import queue

    from pytopyx.compilers import discover_compilers
    from pytopyx_gui.backend import BuildWorker

    if sys.platform != "win32" or not any(c.kind == "gcc" for c in discover_compilers()):
        pytest.skip("no gcc for Windows on this machine")

    main = tmp_path / "main.py"
    main.write_text("print('packed run')\n", encoding="utf-8")
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "hello.txt").write_text("hi", encoding="utf-8")
    out_dir = tmp_path / "dist"

    q = queue.Queue()
    worker = BuildWorker(
        {
            "sources": [str(main)],
            "out_dir": str(out_dir),
            "mode": "dir",
            "auto": False,
            "exe_name": "packed",
            "windowed": False,
            "prefer": "gcc",
            "compiler": None,
            "cache": True,
            "pack_assets": True,
            "assets_mode": "serve",
            "vpk_key": "ab" * 32,
            "vpk_level": 1,
            "data": [str(assets)],
        },
        q,
    )
    worker.run()

    evs = []
    while not q.empty():
        evs.append(q.get())
    kinds = {e[0] for e in evs}
    assert "done" in kinds, f"expected done in events, kinds={sorted(kinds)}"
    out_path = Path(next(e[1] for e in evs if e[0] == "done"))
    assert out_path.is_file(), f"exe not produced: {out_path}"
    pak = out_dir / "_resources" / "assets" / "assets.pak"
    assert pak.is_file(), f"pak not produced: {pak}"
    assert (out_dir / "_resources" / "vpk" / "assetsrv.dll").is_file()


def test_command_text_renders_cli_line():
    """The Output tab's command box must mirror the settings as a runnable
    ``pytopyx embed`` line (used by the frontend command box)."""
    from pytopyx_gui.app import _command_text
    from pytopyx_gui.settings import BuildSettings

    s = BuildSettings.from_dict(
        {
            "sources": [r"C:\proj\main.py", r"C:\proj\src\ui.py"],
            "main": r"C:\proj\main.py",
            "exe_name": "demo-app",
            "windowed": True,
            "auto": False,
            "data": [r"assets\*", r"loc\ru.txt"],
            "add_libs": ["openpyxl"],
            "skip_libs": ["tkinter", "unittest"],
            "jobs": 4,
            "pack_assets": True,
            "assets_mode": "extract",
            "vpk_key": "DEADBEEF" * 8,
            "vpk_level": 17,
            "vpk_no_hidden": True,
            "dump_imports": r"C:\proj\imports.json",
            "prefer": "cl",
        }
    )
    line = _command_text(s, r"C:\proj\dist")
    assert line.startswith("pytopyx embed ")
    assert r"C:\proj\main.py" in line
    assert "--main C:\\proj\\main.py" in line
    assert "-o C:\\proj\\dist" in line
    assert "--exe-name demo-app" in line
    assert "--windowed" in line
    assert "--no-auto" in line
    assert r"--data assets\*" in line
    assert "--include openpyxl" in line
    assert "--skip-libs tkinter" in line
    assert "--skip-libs unittest" in line
    assert "--pack-assets" in line
    assert "--assets-mode extract" in line
    assert "--vpk-key " in line
    assert "--vpk-level 17" in line
    assert "--vpk-no-hidden" in line
    assert "--dump-imports" in line
    assert "--prefer cl" in line
    assert "--jobs 4" in line

    defaults = BuildSettings.from_dict({"sources": ["a.py"]})
    default_line = _command_text(defaults, "dist")
    assert "-o dist" in default_line
    assert "--mode" not in default_line
    assert "--pack-assets" not in default_line


def test_command_quote_spaces():
    from pytopyx_gui.app import _cmd_quote

    assert _cmd_quote(r"C:\path with spaces\a.py") == r'"C:\path with spaces\a.py"'
    assert _cmd_quote("plain.py") == "plain.py"
    assert _cmd_quote("") == '""'


def test_push_emits_live_command():
    """Every settings push must refresh the Output tab's command box, not just
    the start of a build."""
    from pytopyx_gui import _bridge
    from pytopyx_gui.app import _AppState, _push

    events = []

    class Stub:
        available = False

        def update(self, cfg):
            events.append(("update", cfg))

        def log(self, text, level):
            events.append(("log", text, level))

    stub = Stub()
    old = _bridge.bridge
    _bridge.bridge = stub
    try:
        app = _AppState()
        app.settings.sources = [r"C:\proj\main.py"]
        app.settings.main = r"C:\proj\main.py"
        app.settings.windowed = True
        _push(app)
    finally:
        _bridge.bridge = old

    log_ev = next((e for e in events if e[0] == "log"), None)
    assert log_ev is not None
    cmd_line = log_ev[1]
    assert cmd_line.startswith(_bridge.CMD_PREFIX)
    body = cmd_line[len(_bridge.CMD_PREFIX):]
    assert body.startswith("pytopyx embed ")
    assert r"C:\proj\main.py" in body
    assert "--windowed" in body
    assert any(kind == "update" for kind, *_ in events)

def test_a_script_given_to_the_program_is_not_overwritten(tmp_path, monkeypatch):
    from pytopyx_gui.app import _AppState, _load, _push

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "settings"))
    script = tmp_path / "main.py"
    script.write_text("print(1)", encoding="utf-8")
    app = _AppState()
    app.autosave = True
    _load(app, str(script))
    _push(app)
    assert app.settings.main == str(script)
    assert script.read_text(encoding="utf-8") == "print(1)"

    config = tmp_path / "build.json"
    _load(app, str(config))
    _push(app)
    assert config.is_file()


def test_choosing_another_program_replaces_the_previous_one():
    from pytopyx_gui.app import _AppState, _dropped, _set_main

    app = _AppState()
    _set_main(app, r"C:\p\one.py")
    app.settings.set_list("sources", [r"C:\p\one.py", r"C:\p\extra.py"])
    _set_main(app, r"C:\p\two.py")
    assert app.settings.main == r"C:\p\two.py"
    assert app.settings.sources == [r"C:\p\two.py", r"C:\p\extra.py"]

    _dropped(app, [r"C:\p\three.py", r"C:\p\images"])
    assert app.settings.main == r"C:\p\three.py"
    assert app.settings.data == [r"C:\p\images"]


def test_relative_output_is_next_to_the_program(tmp_path):
    from pytopyx_gui.app import _out_dir
    from pytopyx_gui.settings import BuildSettings

    main = str(tmp_path / "main.py")
    s = BuildSettings.from_dict({"sources": [main], "main": main, "out": "dist"})
    assert Path(_out_dir(s)) == (tmp_path / "dist").resolve()


@pytest.mark.parametrize("mode", ["pyx", "pyd"])
def test_worker_single_file_modes(tmp_path, mode):
    import queue

    from pytopyx.compilers import MODULE_SUFFIX, discover_compilers
    from pytopyx_gui.backend import BuildWorker
    from pytopyx_gui.settings import BuildSettings

    if mode == "pyd" and not discover_compilers():
        pytest.skip("no C compiler")
    src = tmp_path / "fast.py"
    src.write_text("def twice(n: int):\n    return n * 2\n", encoding="utf-8")
    kwargs = BuildSettings.from_dict(
        {"sources": [str(src)], "main": str(src), "mode": mode}).to_kwargs()
    kwargs["out_dir"] = str(tmp_path / "out")
    events = queue.Queue()
    worker = BuildWorker(kwargs, events)
    worker.run()
    seen = list(events.queue)
    done = [e for e in seen if e[0] == "done"]
    assert done, seen
    assert Path(done[0][1]).is_file()
    suffix = MODULE_SUFFIX if mode == "pyd" else ".pyx"
    assert Path(done[0][1]).name == "fast" + suffix
    speed = [e for e in seen if e[0] == "speed"]
    assert speed[0][1] == {"functions": [], "others": 1}
    again = queue.Queue()
    repeat = BuildWorker(kwargs, again, worker.snapshot)
    repeat.run()
    assert repeat.unchanged and speed[0] in list(again.queue)


def test_a_failed_speed_report_does_not_spoil_the_build(tmp_path, monkeypatch):
    import queue

    from pytopyx_gui.backend import BuildWorker

    main = tmp_path / "demo.py"
    main.write_text("print(1)")

    def fail(*args, **options):
        raise RuntimeError("no report")

    monkeypatch.setattr("pytopyx.speed.speed_report", fail)
    events = queue.Queue()
    BuildWorker(dict(sources=[str(main)], out_dir=str(tmp_path / "out"), mode="pyx"),
                events).run()
    seen = list(events.queue)
    assert seen[-1][0] == "done"
    assert any(e[0] == "log" and "no report" in e[2] for e in seen)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_run_the_built_program(tmp_path, monkeypatch):
    from pytopyx_gui import app as gui

    exe = tmp_path / "100% & more.exe"
    exe.write_bytes(b"")
    started, opened, logged = [], [], []
    monkeypatch.setattr(gui.subprocess, "Popen", lambda cmd, **o: started.append((cmd, o)))
    monkeypatch.setattr(gui.os, "startfile", opened.append)
    monkeypatch.setattr(gui, "_log", lambda level, text: logged.append(level))
    state = gui._AppState()
    run = {"type": "run_program"}

    gui._handle(state, run)  # nothing has been built
    state.build, state.last_out = {"state": "done"}, str(exe)
    state.settings.windowed = True
    gui._handle(state, run)
    assert started.pop() == ([str(exe)], {"cwd": str(tmp_path)})
    state.settings.windowed = False
    gui._handle(state, run)
    command, options = started.pop()
    assert str(exe) not in command and options["env"]["PYTOPYX_PROGRAM"] == str(exe)
    state.settings.mode = "setup"
    gui._handle(state, run)
    assert opened == [str(exe)] and not started and not logged
    state.settings.mode = "pyd"
    gui._handle(state, run)
    assert len(opened) == 1 and not started
    state.settings.mode = "dir"
    exe.unlink()
    gui._handle(state, run)
    assert logged == ["warn"]


@pytest.mark.parametrize("fields", [
    {"mode": "setup", "setup_iss": "my.iss", "autodownload": True,
     "system_python": True, "windowed": True},
    {"mode": "pyd"},
    {"mode": "pyx"},
])
def test_shown_command_is_accepted_by_the_cli(fields, monkeypatch, tmp_path):
    """The command the window shows must be one the CLI really understands."""
    import shlex

    from pytopyx import cli
    from pytopyx_gui.app import _command_text
    from pytopyx_gui.settings import BuildSettings

    src = tmp_path / "a.py"
    src.write_text("x = 1\n", encoding="utf-8")
    s = BuildSettings.from_dict({"sources": [str(src)], "main": str(src), **fields})
    line = _command_text(s, str(tmp_path)).replace("\\", "/")
    seen = {}
    monkeypatch.setattr(cli, "_pick_compiler", lambda *a: object())
    monkeypatch.setattr(cli, "build_embed", lambda **k: seen.update(k) or "x")
    monkeypatch.setattr(cli, "build_pyd", lambda *a, **k: seen.update(k) or "x")
    assert cli.main(shlex.split(line)[1:]) == 0, line
    if s.mode == "setup":
        assert seen["autodownload"] and seen["windowed"]
        assert seen["setup_iss"] == "my.iss"
        assert seen["standalone"] is False
    if s.mode == "pyx":
        assert (tmp_path / "a.pyx").is_file()


def test_language_switch(monkeypatch):
    from pytopyx_gui import app as gui
    from pytopyx_gui import messages

    monkeypatch.setattr(messages, "_language", "ru")
    state = gui._AppState()
    gui._handle(state, {"type": "set_field", "key": "language", "value": "en"})
    assert messages.tr("compile") == "Compiling"
    assert gui._ui_state(state)["language"] == "en"
    gui._handle(state, {"type": "set_field", "key": "language", "value": "ru"})
    assert messages.tr("compile") == "Компиляция"
    for phase, _ in gui.PHASE_SLICE:
        assert messages.tr(phase)


def test_window_texts_exist_in_both_languages():
    """Every ``$t("key")`` on the page is defined with two texts."""
    import re

    from pytopyx.speed import _KIND_TEXT, WHY

    src = REPO / "gui" / "native" / "frontend" / "src"
    table = (src / "texts.js").read_text(encoding="utf-8")
    defined = set(re.findall(r"^  (\w+): \[", table, re.M))
    used = {"mode_" + m for m in ("dir", "setup", "pyd", "pyx", "obfuscate")}
    used |= {"speed_c", "speed_partly", "speed_python"}
    used |= {"kind_" + k for k in _KIND_TEXT} | {"why_" + w for w in WHY}
    used.update({"obf_basic", "obf_strings", "obf_full", "obf_start", "start", "main", "obf_source"})
    for page in [*src.glob("*.svelte"), src / "files.js"]:
        used |= set(re.findall(r"""\bt\("(\w+)"[,)]""", page.read_text(encoding="utf-8")))
    assert used == defined


@pytest.mark.parametrize("mode", ["pyd", "dir", "setup", "pyx"])
def test_build_obfuscation_option(tmp_path, monkeypatch, mode):
    import queue
    from pytopyx import compilers
    from pytopyx_gui import backend
    from pytopyx_gui.app import _command_text
    from pytopyx_gui.settings import BuildSettings
    from types import SimpleNamespace

    source = str(tmp_path / "app.py")
    s = BuildSettings(main=source, sources=[source], mode=mode, out=str(tmp_path))
    assert not s.to_kwargs()["obfuscate"]
    s.obfuscate = True
    expected = mode != "pyx"
    assert s.to_kwargs()["obfuscate"] == expected
    assert ("--obfuscate" in _command_text(s, s.out)) == expected
    if not expected:
        return
    monkeypatch.setattr(backend, "resolve_compiler", lambda *args: SimpleNamespace(name="gcc", cc="gcc"))
    received = {}

    def compile_app(*args, **kwargs):
        received.update(kwargs)
        return tmp_path / "result"

    monkeypatch.setattr(compilers, "build_pyd" if mode == "pyd" else "build_embed", compile_app)
    backend.BuildWorker(s.to_kwargs(), queue.Queue()).run()
    assert received["obfuscate"] is True


def test_obfuscation_worker(tmp_path):
    import queue
    from pytopyx_gui.app import _command_text
    from pytopyx_gui.backend import BuildWorker
    from pytopyx_gui.settings import BuildSettings

    source = tmp_path / "demo.py"
    source.write_text("def greet():\n    message = 'hello'\n    return message\n")
    dest = tmp_path / "out"
    settings = BuildSettings(main=str(source), mode="obfuscate", out=str(dest),
                             obf_level="strings", obf_check=False, obf_keep="greet")
    command = _command_text(settings, str(dest))
    assert "obfuscate" in command and "--level strings" in command and "--no-test" in command
    events = queue.Queue()
    BuildWorker(settings.to_kwargs(), events).run()
    assert list(events.queue)[-1] == ("done", str(dest))
    assert "hello" not in (dest / source.name).read_text()


def test_repeat_translation(tmp_path):
    import queue
    from pytopyx_gui.backend import BuildWorker

    main = tmp_path / "demo.py"
    main.write_text("print(1)")
    settings = dict(sources=[str(main)], out_dir=str(tmp_path / "dist"), mode="pyx")

    def build(previous=None):
        events = queue.Queue()
        worker = BuildWorker(settings, events, previous)
        worker.run()
        assert list(events.queue)[-1][0] == "done", list(events.queue)
        return worker

    first = build()
    second = build(first.snapshot)
    assert second.unchanged
    Path(second.snapshot["out"]).unlink()
    third = build(second.snapshot)
    assert not third.unchanged
    modified = main.stat().st_mtime_ns
    main.write_text("print(2)")
    os.utime(main, ns=(modified, modified))
    fourth = build(third.snapshot)
    assert not fourth.unchanged
    settings["exact"] = True
    assert not build(fourth.snapshot).unchanged
    settings["cache"] = False
    assert build().snapshot is None


def test_repeat_embed_and_empty_folders(tmp_path):
    import queue
    from pytopyx.compilers import discover_compilers
    from pytopyx_gui.backend import BuildWorker

    if sys.platform != "win32" or not discover_compilers():
        pytest.skip("no compiler for Windows")
    main = tmp_path / "main.py"
    main.write_text("import helper\nprint(helper.x)")
    helper = tmp_path / "helper.py"
    helper.write_text("x = 1")
    data = tmp_path / "assets"
    empty = data / "empty" / "nested"
    empty.mkdir(parents=True)
    resource = data / "file.txt"
    resource.write_text("hello")
    out = tmp_path / "dist"
    untouched = out / "unrelated"
    untouched.mkdir(parents=True)
    settings = dict(sources=[str(main)], data=[str(data)], out_dir=str(out),
                    mode="dir", auto=True, standalone=False)

    def build(previous=None):
        events = queue.Queue()
        worker = BuildWorker(settings, events, previous)
        worker.run()
        assert list(events.queue)[-1][0] == "done", list(events.queue)
        return worker

    first = build()
    assert empty.is_dir() and untouched.is_dir()
    assert not (out / "assets" / "empty").exists()
    assert (out / "assets" / "file.txt").is_file()
    assert build(first.snapshot).unchanged
    helper.write_text("x = 22")
    second = build(first.snapshot)
    assert not second.unchanged
    resource.write_text("changed")
    third = build(second.snapshot)
    assert not third.unchanged
    assert (out / "assets" / "file.txt").read_text() == "changed"
    assert build(third.snapshot).unchanged
    (out / "assets" / "file.txt").unlink()
    assert not build(third.snapshot).unchanged


def test_every_message_accepts_its_values():
    import string

    from pytopyx_gui.messages import _MESSAGES, tr

    for name, texts in _MESSAGES.items():
        for text in texts:
            fields = {f for _, f, _, _ in string.Formatter().parse(text) if f}
            assert tr(name, **{f: "x" for f in fields})


def test_encryption_key_is_generated(monkeypatch):
    from pytopyx_gui import app as gui

    app = gui._AppState()
    app.settings.set_list("sources", ["a.py"])
    gui._handle(app, {"type": "set_field", "key": "pack_assets", "value": True})
    gui._handle(app, {"type": "set_field", "key": "vpk_key", "value": "auto"})
    assert len(app.settings.vpk_key) == 64

    # A build without a key makes one as well.
    monkeypatch.setattr(gui.BuildWorker, "start", lambda self: None)
    app.settings.vpk_key = ""
    gui._start_build(app)
    assert len(app.settings.vpk_key) == 64
