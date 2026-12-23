//! vpk — GPAK asset packer as a C ABI DLL (`vpk.dll`).
//!
//! In-process replacement for the standalone `vpk.exe`: the host application
//! (PyToPyX) loads this DLL via `ctypes` and calls [`vpk_pack`], so packing
//! needs no child process while producing byte-identical GPAK archives (the
//! writer is the same `pack` module the CLI uses). Keyed archives are GPAK v3;
//! keyless archives remain GPAK v1.
//!
//! Exports:
//!   vpk_pack(input_dir, output_pak, key, key_len, level) -> i32
//!   vpk_error_code() -> i32      last error code of the calling thread
//! vpk_version() -> i32   API version ((3 << 8) = 0x300 for the GPAK v3 writer)
//!
//! Error codes:
//!   -1  ERR_ARG    bad argument (null/empty path, level out of 1..=19)
//!   -2  ERR_UTF8   non-UTF-8 path / entry name
//!   -3  ERR_DIR    input is not a readable directory
//!   -8  ERR_IO     read / write failure
//!   -13 ERR_PACK   pack (rng) failure before writing
//!   -99 ERR_PANIC  unexpected panic during the call

use std::cell::Cell;
use std::ffi::CStr;
use std::fs::File;
use std::io::Read;
use std::os::raw::{c_char, c_uint};
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::path::{Path, PathBuf};

use unvpk::pack;
use walkdir::WalkDir;

const ERR_ARG: i32 = -1;
const ERR_UTF8: i32 = -2;
const ERR_DIR: i32 = -3;
const ERR_IO: i32 = -8;
const ERR_PACK: i32 = -13;
const ERR_PANIC: i32 = -99;

const API_VERSION: i32 = 0x300;
const MIN_LEVEL: i32 = 1;
const MAX_LEVEL: i32 = 19;

thread_local! {
    static LAST_CODE: Cell<i32> = const { Cell::new(0) };
}

fn set_code(code: i32) {
    LAST_CODE.with(|c| c.set(code));
}

fn cstr_to_path(ptr: *const c_char) -> Result<PathBuf, i32> {
    if ptr.is_null() {
        return Err(ERR_ARG);
    }
    let bytes = unsafe { CStr::from_ptr(ptr) }.to_bytes();
    if bytes.is_empty() {
        return Err(ERR_ARG);
    }
    let s = std::str::from_utf8(bytes).map_err(|_| ERR_UTF8)?;
    Ok(PathBuf::from(s))
}

/// Walk *input_dir* (sorted, following links) and read every file, returning
/// entries keyed by their `/`-normalized path relative to the folder root.
fn collect_entries(input_dir: &Path) -> Result<Vec<(String, Vec<u8>)>, i32> {
    if !input_dir.is_dir() {
        return Err(ERR_DIR);
    }
    let mut entries = Vec::new();
    for entry in WalkDir::new(input_dir)
        .follow_links(true)
        .sort_by_file_name()
        .into_iter()
        .filter_map(|e| e.ok())
        .filter(|e| e.file_type().is_file())
    {
        let path = entry.path();
        let rel = path
            .strip_prefix(input_dir)
            .map_err(|_| ERR_IO)?
            .to_str()
            .ok_or(ERR_UTF8)?
            .replace('\\', "/");
        let mut raw = Vec::new();
        File::open(path).map_err(|_| ERR_IO)?.read_to_end(&mut raw).map_err(|_| ERR_IO)?;
        entries.push((rel, raw));
    }
    Ok(entries)
}

fn pack_inner(
    input_dir: &Path,
    output_path: &Path,
    key: Option<&[u8]>,
    level: i32,
) -> Result<(), i32> {
    if !(MIN_LEVEL..=MAX_LEVEL).contains(&level) {
        return Err(ERR_ARG);
    }
    let entries = collect_entries(input_dir)?;
    let (records, keyed) =
        pack::pack_records(entries, level, key, None).map_err(|_| ERR_PACK)?;
    match &keyed {
        Some((salt, k, ke)) => {
            pack::write_v3_inner(&records, output_path, *salt, k, ke).map_err(|_| ERR_IO)
        }
        None => pack::write_v1_inner(&records, output_path).map_err(|_| ERR_IO),
    }
}

/// Pack *input_dir* into the GPAK archive *output_pak*. When *key* is given
/// the archive is GPAK v3 (ChaCha20-Poly1305, encrypted index); otherwise
/// plain GPAK v1. Returns 0 on success, a negative error code otherwise.
#[no_mangle]
pub extern "C" fn vpk_pack(
    input_dir: *const c_char,
    output_pak: *const c_char,
    key: *const u8,
    key_len: c_uint,
    level: i32,
) -> i32 {
    let result = catch_unwind(AssertUnwindSafe(|| {
        let input = cstr_to_path(input_dir)?;
        let output = cstr_to_path(output_pak)?;
        let key_bytes = if key.is_null() || key_len == 0 {
            None
        } else {
            Some(unsafe { std::slice::from_raw_parts(key, key_len as usize) })
        };
        pack_inner(&input, &output, key_bytes, level)
    }));
    match result {
        Ok(Ok(())) => {
            set_code(0);
            0
        }
        Ok(Err(code)) => {
            set_code(code);
            code
        }
        Err(_) => {
            set_code(ERR_PANIC);
            ERR_PANIC
        }
    }
}

/// Last error reported by [`vpk_pack`] on this thread (0 = success).
#[no_mangle]
pub extern "C" fn vpk_error_code() -> i32 {
    LAST_CODE.with(|c| c.get())
}

/// API version: `(3 << 8)` for the GPAK v3 writer.
#[no_mangle]
pub extern "C" fn vpk_version() -> i32 {
    API_VERSION
}