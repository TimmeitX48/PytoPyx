"""Backwards-compatible facade over the split ``embed`` subpackage.

The implementation moved into :mod:`pytopyx.compilers.embed` (one module per
build stage); this module only re-exports the same public and private names so
existing imports (including the test suite's ``_lib_ship_plan``,
``_pe_subsystem`` etc.) keep working unmodified.
"""

from ..translator import Translator
from .discovery import (
    Compiler,
    CompilerError,
    PythonEnv,
    find_compiler,
    get_cython_version,
    module_stem,
)
from .embed.assets_module import _ASSET_VROOT, _write_assets_module
from .embed.bootstrap import (
    _write_bootstrap_pyx,
    _write_imports_manifest,
    _write_installer_script,
)
from .embed.build import (
    _build_embed,
    _resolve_main_module,
    build_embed,
)
from .embed.cc import (
    _compile_c_to_obj,
    _cython_embed_modules,
    _link_embed,
    _mangle_py_init_symbols,
    _pe_subsystem,
)
from .embed.libs import (
    _NATIVE_SUFFIXES,
    _ancestor_named,
    _companion_libs_dirs,
    _copy_package_data,
    _is_native_backed,
    _lib_ship_plan,
    _on_disk_relative,
    _plan_add,
    _plan_whole_package,
    _safe_dest,
    _write_lib_module_plan,
)
from .embed.pack import (
    _auto_generate_key,
    _copy_data_dir,
    _data_ignore,
    _derive_vpk_key,
    _expected_vpk_sha256,
    _is_ignorable_python,
    _load_vpk,
    _pack_data_dir,
    _repo_root,
    _resolve_native_tool,
    _set_hidden_attributes,
    _sha256_file,
    _vpk_pack,
)
from .toolkit import (
    _cythonize,
    _mingw_import_lib,
    _vcvarsall_for,
    _work_dir,
    _write_pxd_deps,
)

__all__ = [
    "build_embed",
    "_build_embed",
    "_resolve_main_module",
    "_ASSET_VROOT",
    "_mangle_py_init_symbols",
    "_cython_embed_modules",
    "_compile_c_to_obj",
    "_link_embed",
    "_pe_subsystem",
    "_lib_ship_plan",
    "_on_disk_relative",
    "_ancestor_named",
    "_NATIVE_SUFFIXES",
    "_is_native_backed",
    "_companion_libs_dirs",
    "_plan_whole_package",
    "_plan_add",
    "_safe_dest",
    "_write_lib_module_plan",
    "_copy_package_data",
    "_write_assets_module",
    "_write_bootstrap_pyx",
    "_write_imports_manifest",
    "_write_installer_script",
    "_pack_data_dir",
    "_vpk_pack",
    "_load_vpk",
    "_copy_data_dir",
    "_derive_vpk_key",
    "_set_hidden_attributes",
    "_auto_generate_key",
    "_resolve_native_tool",
    "_repo_root",
    "_is_ignorable_python",
    "_data_ignore",
    "_sha256_file",
    "_expected_vpk_sha256",
    "Compiler",
    "CompilerError",
    "PythonEnv",
    "find_compiler",
    "get_cython_version",
    "module_stem",
    "Translator",
]