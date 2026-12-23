"""Connection to the native window (``appkit.pyd``), or a text console when
the extension cannot be loaded.  Rust never calls Python: events are polled."""

from __future__ import annotations

import json
import os
import queue
import sys
import threading
from pathlib import Path

from .messages import tr

# Marks a ``log`` line as the build command, shown apart from the log.
CMD_PREFIX = "\x1ePTPCMD\x1e"


def _pyd_candidates() -> "list[Path]":
    """Ordered list of plausible locations of ``appkit.pyd``."""
    cands: "list[Path]" = []
    env = os.environ.get("PYTOPYX_GUI")
    if env:
        p = Path(env)
        cands.append(p if p.is_dir() else p)
    exe_dir = Path(sys.executable).resolve().parent
    cands.append(exe_dir / "appkit.pyd")
    cands.append(exe_dir / "_libs" / "appkit.pyd")
    here = Path(__file__).resolve().parent if "__file__" in globals() else None
    if here is not None:
        repo = here.parent.parent
        cands.append(repo / "target" / "release" / "appkit.pyd")
        cands.append(repo / "tooling" / "appkit.pyd")
    return cands


def _try_native() -> "object | None":
    """Import the Rust extension; returns the module or None."""
    for cand in _pyd_candidates():
        d = cand if cand.is_dir() else cand.parent
        if not Path(d).is_dir():
            continue
        if str(d) not in sys.path:
            sys.path.insert(0, str(d))
        if str(d) not in os.environ.get("PATH", ""):
            os.environ["PATH"] = str(d) + os.pathsep + os.environ.get("PATH", "")
        try:
            if cand.is_dir() or cand.exists():
                import appkit  # noqa: F401

                return appkit
        except Exception:
            pass
    return None


class _Native:
    """Thin wrapper over the Rust ``appkit`` module."""

    available = True
    name = "appkit (Rust/wry)"

    def __init__(self, mod: "object") -> None:
        self._m = mod

    def show(self, cfg: "dict") -> None:
        self._m.show(json.dumps(cfg, ensure_ascii=False))

    def poll(self, timeout_ms: int = 100) -> "dict | None":
        raw = self._m.poll(timeout_ms)
        if not raw:
            return None
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            return {"type": "raw", "value": str(raw)}

    def log(self, text: str, level: str = "info") -> None:
        self._m.log(str(text), str(level))

    def progress(self, frac: float) -> None:
        self._m.progress(float(frac))

    def status(self, text: str) -> None:
        self._m.status(str(text))

    def update(self, cfg: "dict") -> None:
        self._m.update(json.dumps(cfg, ensure_ascii=False))

    def close(self) -> None:
        try:
            self._m.close()
        except Exception:
            pass

    def version(self) -> str:
        try:
            return str(self._m.version())
        except Exception:
            return "0.0.0"


class _Console:
    """No-window fallback: prompts on stdin, echoes log lines to stdout."""

    available = False
    name = "console fallback"

    def __init__(self) -> None:
        self._events: "queue.Queue[str]" = queue.Queue()
        self._quit = threading.Event()
        t = threading.Thread(target=self._reader, daemon=True)
        t.start()

    def _reader(self) -> None:
        while not self._quit.is_set():
            try:
                line = input()
            except (EOFError, KeyboardInterrupt, OSError):
                self._quit.set()
                return
            line = line.strip().lower()
            if line == "quit" or line == "exit":
                self._quit.set()
            self._events.put(line)

    def show(self, cfg: "dict") -> None:
        print(tr("commands"))

    def poll(self, timeout_ms: int = 100) -> "dict | None":
        try:
            line = self._events.get(timeout=timeout_ms / 1000.0)
        except queue.Empty:
            return None
        if self._quit.is_set():
            return {"type": "quit"}
        return {"type": "input", "value": line}

    def log(self, text: str, level: str = "info") -> None:
        if text.startswith(CMD_PREFIX):
            return
        tag = {"info": "  ", "ok": " + ", "warn": " ! ", "error": " x "}[level]
        print(f"{tag}{text}")

    def progress(self, frac: float) -> None:
        bar = "=" * int(frac * 20)
        print(f"[{bar:<20}] {frac:4.0%}", end="\r", flush=True)

    def status(self, text: str) -> None:
        if text:
            print(text, flush=True)

    def update(self, cfg: "dict") -> None:
        pass

    def close(self) -> None:
        self._quit.set()

    def version(self) -> str:
        return "0.0.0+console"


class _Proxy:
    def __init__(self, impl: "object") -> None:
        self._impl = impl
        self.available = getattr(impl, "available", False)
        self.name = getattr(impl, "name", "?")
        for attr in ("show", "poll", "log", "progress", "status", "update",
                     "close", "version"):
            setattr(self, attr, getattr(impl, attr))


_native = _try_native()
bridge: _Proxy = _Proxy(_Native(_native) if _native is not None else _Console())
available: bool = bridge.available
version: str = bridge.version()