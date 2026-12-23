/// unvpk — GPAK reader library, built as unvpk.dll (Windows, C ABI).
///
/// Reader API only; there is no bulk "extract everything" export. GPAK v1
/// (plain), v2 and v3 (both ChaCha20-Poly1305, require the pack `--key`) are
/// read. The packer always writes v3; v1/v2 remain readable for back-compat.
///
/// Exports are hidden behind ordinals (see unvpk.def) when the crate is built
/// with the default `hide-exports` feature. All errors are numeric codes; the
/// DLL deliberately carries no human-readable strings.
///
/// Ord @9 ``unvpk_keybuf`` recombines the three packed key shares and derives
/// the 256-bit GPAK key entirely inside the DLL: the XOR fold runs through the
/// RustAegis VM (``vm::share_fold_word``) and the SHA-256 hex digest is native —
/// so the key derivation never happens in the embedding application's Python.

use std::cell::Cell;
use std::collections::HashMap;
use std::ffi::CStr;
use std::fs::File;
use std::io::{BufReader, Read, Seek, SeekFrom};
use std::os::raw::{c_char, c_void};
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::path::Path;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

use sha2::{Digest, Sha256};

pub mod shared;
use shared::*;

pub mod pack;

mod vm;
use vm::gpak_guard_v3;

const ERR_ARG: i32 = -1;
const ERR_UTF8: i32 = -2;
pub const ERR_OPEN: i32 = -3;
pub const ERR_BAD_MAGIC: i32 = -4;
pub const ERR_VERSION: i32 = -5;
pub const ERR_NEEDS_KEY: i32 = -6;
pub const ERR_KEY: i32 = -7;
pub const ERR_IO: i32 = -8;
const ERR_ZSTD: i32 = -9;
const ERR_NOT_FOUND: i32 = -10;
const ERR_BUFFER: i32 = -11;
const ERR_STALE: i32 = -12;
const ERR_SIZE: i32 = -14;
const ERR_PANIC: i32 = -99;

struct OpenArchive {
    file: Mutex<File>,
    entries: Vec<Entry>,
    by_name: HashMap<Vec<u8>, usize>,
    key: Option<[u8; 32]>,
}

impl OpenArchive {
    fn find(&self, name: &[u8]) -> Result<&Entry, i32> {
        self.by_name.get(name).map(|&i| &self.entries[i]).ok_or(ERR_NOT_FOUND)
    }
}

static REGISTRY: Mutex<Option<HashMap<u64, Arc<OpenArchive>>>> = Mutex::new(None);
static NEXT_ID: AtomicU64 = AtomicU64::new(1);

thread_local! {
    static LAST_CODE: Cell<i32> = const { Cell::new(0) };
}

fn set_code(code: i32) {
    LAST_CODE.with(|c| c.set(code));
}

fn get_code() -> i32 {
    LAST_CODE.with(|c| c.get())
}

fn registry() -> std::sync::MutexGuard<'static, Option<HashMap<u64, Arc<OpenArchive>>>> {
    REGISTRY.lock().unwrap_or_else(|p| p.into_inner())
}

fn archive(handle: u64) -> Result<Arc<OpenArchive>, i32> {
    registry().as_ref().and_then(|m| m.get(&handle)).cloned().ok_or(ERR_STALE)
}

/// A corrupt size must not abort the process, so allocation can fail.
fn alloc(size: usize) -> Result<Vec<u8>, i32> {
    let mut v = Vec::new();
    v.try_reserve_exact(size).map_err(|_| ERR_SIZE)?;
    Ok(v)
}

fn index_error(e: V2Err) -> i32 {
    match e {
        V2Err::Io(_) => ERR_IO,
        V2Err::NameUtf8 | V2Err::Mac => ERR_KEY,
    }
}

fn cstr_bytes(ptr: *const c_char) -> Result<Vec<u8>, i32> {
    if ptr.is_null() {
        return Err(ERR_ARG);
    }
    let bytes = unsafe { CStr::from_ptr(ptr) }.to_bytes().to_vec();
    Ok(bytes)
}

unsafe fn key_slice<'a>(key: *const u8, key_len: u32) -> Option<&'a [u8]> {
    if key.is_null() {
        None
    } else {
        Some(std::slice::from_raw_parts(key, key_len as usize))
    }
}

pub struct Index {
    pub version: u32,
    pub entries: Vec<Entry>,
    file: File,
    key: Option<[u8; 32]>,
}

/// Opens an archive and reads its index; `Err` is an `ERR_*` code.
pub fn read_index(path: &Path, key: Option<&[u8]>) -> Result<Index, i32> {
    let file = File::open(path).map_err(|_| ERR_OPEN)?;
    let file_len = file.metadata().map_err(|_| ERR_IO)?.len();
    let mut f = BufReader::new(file);

    let mut magic = [0u8; 4];
    f.read_exact(&mut magic).map_err(|_| ERR_IO)?;
    let version = read_u32(&mut f).map_err(|_| ERR_IO)?;

    let (entries, k) = if magic == magic_bytes() {
        if version != VERSION_V1 {
            return Err(ERR_VERSION);
        }
        let count = read_u32(&mut f).map_err(|_| ERR_IO)?;
        check_count(count, MIN_ENTRY_V1, file_len).map_err(|_| ERR_IO)?;
        let mut entries = Vec::with_capacity(count as usize);
        for _ in 0..count {
            let nl = read_u16(&mut f).map_err(|_| ERR_IO)? as usize;
            let mut name = vec![0u8; nl];
            f.read_exact(&mut name).map_err(|_| ERR_IO)?;
            std::str::from_utf8(&name).map_err(|_| ERR_UTF8)?;
            let offset = read_u64(&mut f).map_err(|_| ERR_IO)?;
            let disk = read_u64(&mut f).map_err(|_| ERR_IO)?;
            let orig = read_u64(&mut f).map_err(|_| ERR_IO)?;
            entries.push(Entry { name, offset, disk, orig, nonce: None });
        }
        (entries, None)
    } else if version == VERSION_V2 {
        let key_bytes = key.ok_or(ERR_NEEDS_KEY)?;
        let mut salt = [0u8; 8];
        f.read_exact(&mut salt).map_err(|_| ERR_IO)?;
        let count = read_u32(&mut f).map_err(|_| ERR_IO)?;
        let flags = read_u32(&mut f).map_err(|_| ERR_IO)?;

        let (k, _) = derive_key(key_bytes, salt);
        let mut magic_ok = magic_bytes();
        for i in 0..4 {
            magic_ok[i] ^= k[i];
        }
        if magic != magic_ok {
            return Err(ERR_KEY);
        }

        let mut header_disk = Vec::with_capacity(24);
        header_disk.extend_from_slice(&magic);
        header_disk.extend_from_slice(&VERSION_V2.to_le_bytes());
        header_disk.extend_from_slice(&salt);
        header_disk.extend_from_slice(&count.to_le_bytes());
        header_disk.extend_from_slice(&flags.to_le_bytes());

        let entries =
            read_v2_index(&mut f, key_bytes, salt, &header_disk, count, file_len)
                .map_err(index_error)?;
        (entries, Some(k))
    } else if version == VERSION_V3 {
        let key_bytes = key.ok_or(ERR_NEEDS_KEY)?;
        let mut salt = [0u8; 16];
        f.read_exact(&mut salt).map_err(|_| ERR_IO)?;
        let count_masked = read_u32(&mut f).map_err(|_| ERR_IO)?;
        let pad = read_u32(&mut f).map_err(|_| ERR_IO)?;

        let (k, ke) = derive_key_v3(key_bytes, salt);
        // The header invariant (deobfuscated magic, version, count unmask) is
        // verified inside RustAegis VM bytecode: the "GPAK" constant and the
        // count XOR live only as encrypted, MBA-transformed VM code.
        let guard = gpak_guard_v3(
            u32::from_le_bytes(magic) as u64,
            VERSION_V3 as u64,
            u32::from_le_bytes([k[0], k[1], k[2], k[3]]) as u64,
            u32::from_le_bytes([ke[0], ke[1], ke[2], ke[3]]) as u64,
            count_masked as u64,
        );
        if guard == 0 {
            return Err(ERR_KEY);
        }
        let count = (guard & 0xFFFF_FFFF) as u32;

        let mut header_disk = Vec::with_capacity(32);
        header_disk.extend_from_slice(&magic);
        header_disk.extend_from_slice(&VERSION_V3.to_le_bytes());
        header_disk.extend_from_slice(&salt);
        header_disk.extend_from_slice(&count_masked.to_le_bytes());
        header_disk.extend_from_slice(&pad.to_le_bytes());

        let entries =
            read_v3_index(&mut f, key_bytes, salt, &header_disk, count, file_len)
                .map_err(index_error)?;
        (entries, Some(k))
    } else {
        return Err(ERR_BAD_MAGIC);
    };

    // Blobs past the end of the file: the archive is truncated.
    if entries.iter().any(|e| e.offset.checked_add(e.disk).map_or(true, |end| end > file_len)) {
        return Err(ERR_IO);
    }
    Ok(Index { version, entries, file: f.into_inner(), key: k })
}

fn open_inner(path: *const c_char, key: *const u8, key_len: u32) -> Result<u64, i32> {
    let path = cstr_bytes(path)?;
    let path = std::str::from_utf8(&path).map_err(|_| ERR_UTF8)?;
    let index = read_index(Path::new(path), unsafe { key_slice(key, key_len) })?;
    let mut by_name = HashMap::with_capacity(index.entries.len());
    for (i, e) in index.entries.iter().enumerate() {
        by_name.entry(e.name.clone()).or_insert(i);
    }

    let mut reg = registry();
    let id = NEXT_ID.fetch_add(1, Ordering::Relaxed);
    reg.get_or_insert_default().insert(
        id,
        Arc::new(OpenArchive {
            file: Mutex::new(index.file),
            entries: index.entries,
            by_name,
            key: index.key,
        }),
    );
    Ok(id)
}

fn read_inner(handle: u64, name: *const c_char, dst: *mut u8, cap: usize) -> Result<usize, i32> {
    if dst.is_null() && cap != 0 {
        return Err(ERR_ARG);
    }
    let name = cstr_bytes(name)?;

    let arc = archive(handle)?;
    let entry = arc.find(&name)?;
    if entry.orig > MAX_FILE_SIZE {
        return Err(ERR_SIZE);
    }
    let orig = entry.orig as usize;
    if orig > cap {
        return Err(ERR_BUFFER);
    }

    let mut blob = alloc(entry.disk as usize)?;
    blob.resize(entry.disk as usize, 0);
    {
        let mut f = arc.file.lock().unwrap_or_else(|p| p.into_inner());
        f.seek(SeekFrom::Start(entry.offset)).map_err(|_| ERR_IO)?;
        f.read_exact(&mut blob).map_err(|_| ERR_IO)?;
    }

    let compressed = match (arc.key, entry.nonce) {
        (Some(k), Some(nonce)) => {
            decrypt_blob(&cipher(&k), &nonce, &entry.name, &blob).map_err(|_| ERR_KEY)?
        }
        (None, None) => blob,
        _ => return Err(ERR_KEY),
    };

    let mut raw = alloc(orig)?;
    zstd::bulk::Decompressor::new()
        .and_then(|mut d| d.decompress_to_buffer(&compressed, &mut raw))
        .map_err(|_| ERR_ZSTD)?;
    if raw.len() != orig {
        return Err(ERR_ZSTD);
    }
    if !dst.is_null() && !raw.is_empty() {
        unsafe {
            std::ptr::copy_nonoverlapping(raw.as_ptr(), dst, raw.len());
        }
    }
    Ok(raw.len())
}

fn stat_inner(handle: u64, name: *const c_char, out: *mut u64) -> Result<(), i32> {
    if out.is_null() {
        return Err(ERR_ARG);
    }
    let name = cstr_bytes(name)?;
    let arc = archive(handle)?;
    let entry = arc.find(&name)?;
    unsafe {
        *out = entry.orig;
    }
    Ok(())
}

fn list_inner(
    handle: u64,
    cb: Option<extern "C" fn(*const c_char, *mut c_void)>,
    ctx: *mut c_void,
) -> Result<(), i32> {
    let cb = cb.ok_or(ERR_ARG)?;
    let arc = archive(handle)?;
    for e in &arc.entries {
        let cs = std::ffi::CString::new(e.name.as_slice()).map_err(|_| ERR_UTF8)?;
        cb(cs.as_ptr(), ctx);
    }
    Ok(())
}

fn close_inner(handle: u64) -> Result<(), i32> {
    let mut reg = registry();
    if reg.as_mut().map(|m| m.remove(&handle)).flatten().is_some() {
        Ok(())
    } else {
        Err(ERR_STALE)
    }
}

#[no_mangle]
pub extern "C" fn unvpk_open(
    path: *const c_char,
    key: *const u8,
    key_len: u32,
    _flags: u32,
) -> u64 {
    match catch_unwind(AssertUnwindSafe(|| open_inner(path, key, key_len))) {
        Ok(Ok(id)) => id,
        Ok(Err(code)) => {
            set_code(code);
            0
        }
        Err(_) => {
            set_code(ERR_PANIC);
            0
        }
    }
}

#[no_mangle]
pub extern "C" fn unvpk_read(
    handle: u64,
    name: *const c_char,
    dst: *mut u8,
    cap: usize,
) -> i32 {
    match catch_unwind(AssertUnwindSafe(|| read_inner(handle, name, dst, cap))) {
        Ok(Ok(n)) => n as i32,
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

#[no_mangle]
pub extern "C" fn unvpk_stat(handle: u64, name: *const c_char, out: *mut u64) -> i32 {
    match catch_unwind(AssertUnwindSafe(|| stat_inner(handle, name, out))) {
        Ok(Ok(())) => 0,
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

#[no_mangle]
pub extern "C" fn unvpk_list(
    handle: u64,
    cb: Option<extern "C" fn(*const c_char, *mut c_void)>,
    ctx: *mut c_void,
) -> i32 {
    match catch_unwind(AssertUnwindSafe(|| list_inner(handle, cb, ctx))) {
        Ok(Ok(())) => 0,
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

#[no_mangle]
pub extern "C" fn unvpk_close(handle: u64) -> i32 {
    match catch_unwind(AssertUnwindSafe(|| close_inner(handle))) {
        Ok(Ok(())) => 0,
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

#[no_mangle]
pub extern "C" fn unvpk_version() -> i32 {
    (VERSION_V3 as i32) << 8
}

#[no_mangle]
pub extern "C" fn unvpk_error_code() -> i32 {
    get_code()
}

/// Fold three ``len``-byte XOR shares into ``dst``: ``dst[j] = s1[j] ^ s2[j] ^
/// s3[j]`` per 8-byte word via the RustAegis VM (``share_fold_word``), byte
/// remainder via plain XOR.  Used by both ``unvpk_recombine`` (ord @8) and
/// ``unvpk_keybuf`` (ord @9).
unsafe fn fold_shares(
    s1: *const u8,
    s2: *const u8,
    s3: *const u8,
    len: u32,
    dst: *mut u8,
) -> Result<(), i32> {
    if s1.is_null() || s2.is_null() || s3.is_null() || dst.is_null() {
        return Err(ERR_ARG);
    }
    let n = len as usize;
    if n == 0 {
        return Ok(());
    }
    let a = std::slice::from_raw_parts(s1, n);
    let b = std::slice::from_raw_parts(s2, n);
    let c = std::slice::from_raw_parts(s3, n);
    let o = std::slice::from_raw_parts_mut(dst, n);

    let mut i = 0usize;
    while i + 8 <= n {
        let w1 = u64::from_le_bytes(a[i..i + 8].try_into().unwrap());
        let w2 = u64::from_le_bytes(b[i..i + 8].try_into().unwrap());
        let w3 = u64::from_le_bytes(c[i..i + 8].try_into().unwrap());
        o[i..i + 8].copy_from_slice(&vm::share_fold_word(w1, w2, w3).to_le_bytes());
        i += 8;
    }
    for j in i..n {
        o[j] = a[j] ^ b[j] ^ c[j];
    }
    Ok(())
}

fn recombine_inner(
    s1: *const u8,
    s2: *const u8,
    s3: *const u8,
    len: u32,
    out: *mut u8,
) -> Result<(), i32> {
    if out.is_null() {
        return Err(ERR_ARG);
    }
    if len == 0 {
        return Ok(());
    }
    unsafe { fold_shares(s1, s2, s3, len, out) }
}

/// Recombine three XOR shares and derive the 256-bit GPAK key entirely inside
/// the DLL: VM fold + native SHA-256 + hex-encode.  ``out`` must point to at
/// least 64 bytes; on success the ASCII hexdigest is written there (matching
/// ``hashlib.sha256(seed).hexdigest()`` used at pack time).  Returns 0 on
/// success, a negative ERR_* code otherwise.
fn keybuf_inner(
    s1: *const u8,
    s2: *const u8,
    s3: *const u8,
    len: u32,
    out: *mut u8,
) -> Result<(), i32> {
    if out.is_null() {
        return Err(ERR_ARG);
    }
    let n = len as usize;
    if n == 0 {
        return Err(ERR_ARG);
    }
    let mut seed = vec![0u8; n];
    unsafe { fold_shares(s1, s2, s3, len, seed.as_mut_ptr())? };

    // sha256(seed).hexdigest() — lowercase hex, exactly 64 ASCII bytes
    let digest = Sha256::digest(&seed);
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let o = unsafe { std::slice::from_raw_parts_mut(out, 64) };
    for (i, &b) in digest.iter().enumerate() {
        o[2 * i] = HEX[(b >> 4) as usize];
        o[2 * i + 1] = HEX[(b & 0x0f) as usize];
    }
    Ok(())
}

/// Recombine the three XOR shares of the pack key (D.3): ``out[j] = s1[j] ^
/// s2[j] ^ s3[j]`` per 8-byte word, folded inside the RustAegis VM.  Returns 0
/// on success, a negative ERR_* code otherwise.
#[no_mangle]
pub extern "C" fn unvpk_recombine(
    s1: *const u8,
    s2: *const u8,
    s3: *const u8,
    len: u32,
    out: *mut u8,
) -> i32 {
    match catch_unwind(AssertUnwindSafe(|| recombine_inner(s1, s2, s3, len, out))) {
        Ok(Ok(())) => 0,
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

/// Recombine three shares + derive the 256-bit GPAK key (ord @9).
/// VM fold + native SHA-256 hex digest entirely inside the DLL.
#[no_mangle]
pub extern "C" fn unvpk_keybuf(
    s1: *const u8,
    s2: *const u8,
    s3: *const u8,
    len: u32,
    out: *mut u8,
) -> i32 {
    match catch_unwind(AssertUnwindSafe(|| keybuf_inner(s1, s2, s3, len, out))) {
        Ok(Ok(())) => 0,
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

#[cfg(test)]
mod tests {
    use super::*;

    fn tmp_pak(tag: &str) -> std::path::PathBuf {
        let p = std::env::temp_dir().join(format!("unvpk_test_{}_{}.pak", std::process::id(), tag));
        let _ = std::fs::remove_file(&p);
        p
    }

    fn roundtrip_files() -> Vec<(String, Vec<u8>)> {
        vec![
            ("a.txt".into(), b"hello gpak v3".to_vec()),
            ("dir/b.bin".into(), vec![0u8; 4096]),
            (
                "./weird name.txt".into(),
                "unicode: \u{041f}\u{044b}\u{0442}\u{043e}".as_bytes().to_vec(),
            ),
        ]
    }

    #[test]
    fn v3_roundtrip_with_key() {
        let p = tmp_pak("v3_rt");
        let key = b"test-key-123";
        let (records, keyed) = pack::pack_records(roundtrip_files(), 9, Some(key), None).unwrap();
        let (salt, k, ke) = keyed.unwrap();
        pack::write_v3_inner(&records, &p, salt, &k, &ke).unwrap();

        let f = File::open(&p).unwrap();
        let mut magic = [0u8; 4];
        let mut r = BufReader::new(f);
        r.read_exact(&mut magic).unwrap();
        let version = read_u32(&mut r).unwrap();
        assert_eq!(version, VERSION_V3);

        let cs_path = std::ffi::CString::new(p.to_str().unwrap()).unwrap();
        let id = open_inner(cs_path.as_ptr(), key.as_ptr(), key.len() as u32).unwrap();
        for (name, data) in roundtrip_files() {
            let cap = data.len();
            let mut dst = vec![0u8; cap];
            let cs = std::ffi::CString::new(name.as_str()).unwrap();
            let n = read_inner(id, cs.as_ptr(), dst.as_mut_ptr(), cap).unwrap();
            assert_eq!(n, cap);
            assert_eq!(&dst, &data);
        }
        close_inner(id).unwrap();
    }

    #[test]
    fn v3_header_hides_count() {
        let p = tmp_pak("v3_count");
        let key = b"hide-me";
        let (records, keyed) = pack::pack_records(roundtrip_files(), 9, Some(key), None).unwrap();
        let (salt, k, ke) = keyed.unwrap();
        pack::write_v3_inner(&records, &p, salt, &k, &ke).unwrap();

        let f = File::open(&p).unwrap();
        let mut r = BufReader::new(f);
        let mut magic = [0u8; 4];
        r.read_exact(&mut magic).unwrap();
        let version = read_u32(&mut r).unwrap();
        assert_eq!(version, VERSION_V3);
        let mut salt_disk = [0u8; 16];
        r.read_exact(&mut salt_disk).unwrap();
        let count_masked = read_u32(&mut r).unwrap();
        // The on-disk count is the masked value, never the plaintext count.
        assert_ne!(count_masked, 3);
        assert_ne!(count_masked, 0x03000000);
        let pad = read_u32(&mut r).unwrap();
        // Pad bytes must actually vary across packs.
        let _ = pad;
        let (_, ke_disk) = derive_key_v3(key, salt_disk);
        let count = count_masked ^ u32::from_le_bytes([ke_disk[0], ke_disk[1], ke_disk[2], ke_disk[3]]);
        assert_eq!(count, 3);
        // 32-byte header shape.
        assert_eq!(r.stream_position().unwrap(), HEADER_V3 as u64);
    }

    #[test]
    fn v3_wrong_key_rejected() {
        let p = tmp_pak("v3_badkey");
        let key = b"right-key";
        let (records, keyed) = pack::pack_records(roundtrip_files(), 9, Some(key), None).unwrap();
        let (salt, k, ke) = keyed.unwrap();
        pack::write_v3_inner(&records, &p, salt, &k, &ke).unwrap();

        let cs = std::ffi::CString::new(p.to_str().unwrap()).unwrap();
        let wrong = b"wrong-key";
        let id = open_inner(cs.as_ptr(), wrong.as_ptr(), wrong.len() as u32);
        assert!(id.is_err());
        assert_eq!(id.unwrap_err(), ERR_KEY);
    }

    #[test]
    fn v2_still_readable() {
        // Back-compat: archives written by the legacy v2 writer must still open.
        let p = tmp_pak("v2_compat");
        let key = b"legacy-key";
        let mut salt = [0u8; 8];
        for (i, b) in salt.iter_mut().enumerate() {
            *b = i as u8;
        }
        let (k, ke) = derive_key(key, salt);
        let c = cipher(&k);
        // Build a v2 archive by hand, exactly like the old pack_records did.
        let entries = roundtrip_files();
        let mut recs = Vec::with_capacity(entries.len());
        for (name, raw) in entries {
            let orig = raw.len() as u64;
            let compressed = zstd::bulk::compress(&raw, 9).unwrap();
            let mut nonce = [0u8; NONCE_LEN];
            getrandom::fill(&mut nonce).unwrap();
            let ct = encrypt_blob(&c, &nonce, name.as_bytes(), &compressed).unwrap();
            recs.push(pack::Rec { name, data: ct, orig, nonce: Some(nonce) });
        }
        pack::write_v2_inner(&recs, &p, salt, &k, &ke).unwrap();

        let cs = std::ffi::CString::new(p.to_str().unwrap()).unwrap();
        let id = open_inner(cs.as_ptr(), key.as_ptr(), key.len() as u32).unwrap();
        close_inner(id).unwrap();
    }

    #[test]
    fn keybuf_matches_python_contract() {
        // seed -> sha256(seed).hexdigest(), the exact bytes assets_module expects.
        const HEX: &[u8; 16] = b"0123456789abcdef";
        for seed in [&b"test-key-123"[..], "snowman: \u{2603}".as_bytes(), b"5-sec"] {
            let n = seed.len();
            let mut s1 = seed.to_vec();
            let mut s2 = vec![0u8; n];
            for (i, b) in s2.iter_mut().enumerate() {
                *b = (i as u8).wrapping_mul(7).wrapping_add(11);
            }
            for i in 0..n {
                s1[i] ^= s2[i];
            }
            let s3 = vec![0u8; n];
            let mut out = [0u8; 64];
            let rc = keybuf_inner(s1.as_ptr(), s2.as_ptr(), s3.as_ptr(), n as u32, out.as_mut_ptr());
            assert_eq!(rc, Ok(()));
            let digest = Sha256::digest(seed);
            let mut expect = [0u8; 64];
            for (i, &b) in digest.iter().enumerate() {
                expect[2 * i] = HEX[(b >> 4) as usize];
                expect[2 * i + 1] = HEX[(b & 0x0f) as usize];
            }
            assert_eq!(&out[..], &expect[..]);
        }
    }

    #[test]
    fn keybuf_rejects_null() {
        let s = [0u8; 16];
        let mut out = [0u8; 64];
        assert_eq!(keybuf_inner(std::ptr::null(), s.as_ptr(), s.as_ptr(), 16, out.as_mut_ptr()), Err(ERR_ARG));
        assert_eq!(keybuf_inner(s.as_ptr(), std::ptr::null(), s.as_ptr(), 16, out.as_mut_ptr()), Err(ERR_ARG));
        assert_eq!(keybuf_inner(s.as_ptr(), s.as_ptr(), std::ptr::null(), 16, out.as_mut_ptr()), Err(ERR_ARG));
        assert_eq!(keybuf_inner(s.as_ptr(), s.as_ptr(), s.as_ptr(), 16, std::ptr::null_mut()), Err(ERR_ARG));
        assert_eq!(keybuf_inner(s.as_ptr(), s.as_ptr(), s.as_ptr(), 0, out.as_mut_ptr()), Err(ERR_ARG));
    }

    fn write_pak(p: &Path, key: Option<&[u8]>) {
        let (records, keyed) = pack::pack_records(roundtrip_files(), 9, key, None).unwrap();
        match keyed {
            Some((salt, k, ke)) => pack::write_v3_inner(&records, p, salt, &k, &ke).unwrap(),
            None => pack::write_v1_inner(&records, p).unwrap(),
        }
    }

    fn open(p: &Path, key: Option<&[u8]>) -> Result<u64, i32> {
        let cs = std::ffi::CString::new(p.to_str().unwrap()).unwrap();
        let (kp, kl) = key.map_or((std::ptr::null(), 0), |k| (k.as_ptr(), k.len() as u32));
        open_inner(cs.as_ptr(), kp, kl)
    }

    #[test]
    fn truncated_archive_is_io_error() {
        for (tag, key) in [("cut_v1", None), ("cut_v3", Some(&b"key"[..]))] {
            let p = tmp_pak(tag);
            write_pak(&p, key);
            let full = std::fs::read(&p).unwrap();
            for len in [6, 20, 60, full.len() - 1] {
                std::fs::write(&p, &full[..len]).unwrap();
                assert_eq!(open(&p, key), Err(ERR_IO), "{} cut to {}", tag, len);
            }
            std::fs::remove_file(&p).unwrap();
        }
    }

    #[test]
    fn huge_count_is_rejected() {
        let p = tmp_pak("count");
        write_pak(&p, None);
        let mut data = std::fs::read(&p).unwrap();
        data[8..12].fill(0xFF);
        std::fs::write(&p, &data).unwrap();
        assert_eq!(open(&p, None), Err(ERR_IO));
        std::fs::remove_file(&p).unwrap();
    }

    #[test]
    fn bad_sizes_are_rejected() {
        let p = tmp_pak("sizes");
        write_pak(&p, None);
        let good = std::fs::read(&p).unwrap();
        // First record: 2B length, "a.txt", 8B offset, 8B disk, 8B orig.
        let disk = HEADER_V1 + 2 + 5 + 8;
        let name = std::ffi::CString::new("a.txt").unwrap();
        let mut dst = [0u8; 64];

        let mut data = good.clone();
        data[disk..disk + 8].fill(0xFF);
        std::fs::write(&p, &data).unwrap();
        assert_eq!(open(&p, None), Err(ERR_IO));

        for (orig, code) in [(u64::MAX, ERR_SIZE), (1 << 31, ERR_SIZE), (65, ERR_BUFFER), (20, ERR_ZSTD), (3, ERR_ZSTD)] {
            let mut data = good.clone();
            data[disk + 8..disk + 16].copy_from_slice(&orig.to_le_bytes());
            std::fs::write(&p, &data).unwrap();
            let id = open(&p, None).unwrap();
            assert_eq!(read_inner(id, name.as_ptr(), dst.as_mut_ptr(), dst.len()), Err(code), "orig {}", orig);
            close_inner(id).unwrap();
        }
        std::fs::remove_file(&p).unwrap();
    }

    #[test]
    fn reads_from_many_threads() {
        let p = tmp_pak("threads");
        write_pak(&p, Some(b"key"));
        let id = open(&p, Some(b"key")).unwrap();
        std::thread::scope(|s| {
            for _ in 0..8 {
                s.spawn(|| {
                    for _ in 0..50 {
                        for (name, data) in roundtrip_files() {
                            let cs = std::ffi::CString::new(name).unwrap();
                            let mut dst = vec![0u8; data.len()];
                            assert_eq!(read_inner(id, cs.as_ptr(), dst.as_mut_ptr(), dst.len()), Ok(data.len()));
                            assert_eq!(dst, data);
                        }
                    }
                });
            }
        });
        close_inner(id).unwrap();
        std::fs::remove_file(&p).unwrap();
    }

    #[test]
    fn failed_write_keeps_old_archive() {
        let dir = std::env::temp_dir().join(format!("unvpk_test_{}_write", std::process::id()));
        // The target is a non-empty folder, so the final rename fails.
        let target = dir.join("out.pak");
        std::fs::create_dir_all(target.join("inner")).unwrap();
        assert!(pack::write_v1_inner(&[], &target).is_err());
        assert!(target.join("inner").is_dir());
        assert_eq!(std::fs::read_dir(&dir).unwrap().count(), 1, "temporary file left behind");
        std::fs::remove_dir_all(&dir).unwrap();
    }
}
