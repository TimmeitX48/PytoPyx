"""Build settings: the arguments of ``build_embed``, stored as JSON."""

from __future__ import annotations

import json
import os
import secrets
from dataclasses import asdict, dataclass, field, fields
from datetime import date
from pathlib import Path

from .messages import system_language


def gen_vpk_key() -> str:
    """Fresh 256-bit GPAK key (64 hex chars), baked into the exe at build."""
    return secrets.token_hex(32)


def _defaults_path() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / "pytopyx-gui" / "settings.json"


@dataclass
class BuildSettings:
    language: str = field(default_factory=system_language)  # "ru" or "en"
    sources: "list[str]" = field(default_factory=list)
    main: "str | None" = None
    out: str = "dist"
    exe_name: "str | None" = None
    windowed: bool = False
    mode: str = "dir"
    obf_level: str = "basic"
    obfuscate: bool = False
    obf_strip: bool = False
    obf_public: bool = False
    obf_check: bool = True
    obf_keep: str = ""
    auto: bool = True
    autodownload: bool = False
    data: "list[str]" = field(default_factory=list)
    add_libs: "list[str]" = field(default_factory=list)
    skip_libs: "list[str]" = field(default_factory=list)
    jobs: "int | None" = None
    prefer: str = "gcc"
    compiler: "str | None" = None
    cache: bool = True
    log: "str | None" = None
    dump_imports: "str | None" = None
    pack_assets: bool = False
    assets_mode: str = "serve"
    vpk_key: str = ""
    vpk_level: int = 9
    vpk: "str | None" = None
    assets_dll: "str | None" = None
    vpk_dll: "str | None" = None
    strip_assets: bool = False
    vpk_no_hidden: bool = False
    setup_iss: "str | None" = None
    exact: bool = False
    system_python: bool = False
    full_python: bool = False
    _extra: "dict" = field(default_factory=dict, repr=False)

    @classmethod
    def defaults(cls) -> "BuildSettings":
        return cls(sources=[])

    def to_dict(self) -> dict:
        d = asdict(self)
        d.pop("_extra", None)
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "BuildSettings":
        known = {f.name for f in fields(cls)}
        obj = cls()
        extra: dict = {}
        for k, v in (d or {}).items():
            if k in known and k != "_extra":
                setattr(obj, k, v)
            else:
                extra[k] = v
        obj._extra = extra
        return obj

    def set(self, key: str, value: object) -> None:
        """Coerce *value* to the declared field type and assign it."""
        for f in fields(self):
            if f.name == key and f.name != "_extra":
                setattr(self, key, self._cast(f.type, f.default, value))
                return
        self._extra[key] = value

    def set_list(self, key: str, items: "list[str]") -> None:
        if hasattr(self, key):
            setattr(self, key, [str(i) for i in (items or [])])
        else:
            self._extra[key] = list(items or [])

    @staticmethod
    def _cast(typ: str, default: object, value: object) -> object:
        if value is None:
            return value
        t = (typ or "").strip("\"'")
        if "bool" in t:
            if isinstance(value, str):
                return value.strip().lower() in ("1", "true", "yes", "on")
            return bool(value)
        if t == "int":
            return int(value)
        if "list[str]" in t:
            if isinstance(value, list):
                return [str(i) for i in value]
            return [str(value)]
        if t == "str":
            return str(value)
        if t.startswith("str"):
            return str(value) if value else None
        if t.startswith("int"):
            return int(value) if value not in (None, "") else None
        return value

    def to_kwargs(self) -> dict:
        """Keyword arguments accepted by ``pytopyx.compilers.build_embed``."""
        if self.mode == "obfuscate":
            return dict(mode=self.mode, main_module=self.main, out_dir=self.out,
                        options=dict(level=self.obf_level, strip=self.obf_strip,
                                     check=self.obf_check, rename_public=self.obf_public,
                                     whitelist=[s.strip() for s in self.obf_keep.split(",")]))
        return {
            "sources": list(self.sources),
            "out_dir": self.out,
            "main_module": self.main,
            "mode": self.mode,
            "obfuscate": self.obfuscate and self.mode in ("pyd", "dir", "setup"),
            "auto": self.auto,
            "autodownload": self.autodownload,
            "data": list(self.data),
            "exe_name": self.exe_name,
            "windowed": self.windowed,
            "add_libs": list(self.add_libs),
            "skip_libs": list(self.skip_libs),
            "pack_assets": self.pack_assets,
            "assets_mode": self.assets_mode,
            "vpk_key": self.vpk_key or None,
            "vpk": self.vpk,
            "vpk_level": self.vpk_level,
            "assets_dll": self.assets_dll,
            "vpk_dll": self.vpk_dll,
            "strip_assets": self.strip_assets,
            "vpk_no_hidden": self.vpk_no_hidden,
            "setup_iss": self.setup_iss,
            "standalone": not self.system_python,
            "full_python": self.full_python,
            "log": self.log,
            "dump_imports": self.dump_imports,
            "jobs": self.jobs,
            "cache": self.cache,
        }

    def save(self, path: "str | Path | None" = None) -> Path:
        p = Path(path) if path else _defaults_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        body = self.to_dict()
        body["_saved"] = date.today().isoformat()
        p.write_text(json.dumps(body, indent=2, ensure_ascii=False), encoding="utf-8")
        return p

    @classmethod
    def load(cls, path: "str | Path | None" = None) -> "BuildSettings":
        p = Path(path) if path else _defaults_path()
        if not p.is_file():
            return cls.defaults()
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cls.defaults()
        return cls.from_dict(data)
