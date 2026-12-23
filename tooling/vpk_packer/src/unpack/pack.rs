//! GPAK pack (write) side. Shared by `vpk.exe`, `vpk.dll` and the assetsrv
//! integration tests.

use crate::shared::*;
use std::fmt;
use std::fs::{self, File};
use std::io::{self, BufWriter, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::mpsc;
use std::thread;

use walkdir::WalkDir;

#[derive(Debug)]
pub enum PackError {
    /// The input is not a folder.
    Dir,
    /// A path is not valid Unicode.
    Utf8(PathBuf),
    Io(String),
    /// A file is too large or its name is too long for the format.
    Size(String),
    Other(String),
}

impl fmt::Display for PackError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            PackError::Dir => write!(f, "input is not a folder"),
            PackError::Utf8(p) => write!(f, "path is not valid Unicode: {}", p.display()),
            PackError::Io(e) => write!(f, "read failed: {}", e),
            PackError::Size(n) => write!(f, "file is 2 GB or larger, or its name is too long: {}", n),
            PackError::Other(e) => write!(f, "{}", e),
        }
    }
}

pub type Progress<'a> = &'a mut dyn FnMut(usize, usize, &str);

#[derive(Debug)]
pub struct Rec {
    pub name: String,
    pub data: Vec<u8>,
    pub orig: u64,
    pub nonce: Option<[u8; NONCE_LEN]>,
}

/// v3 key material: `(salt16, k, ke)`.
pub type PackKey = ([u8; SALT_V3], [u8; 32], [u8; 32]);

/// Writes through a temporary file next to `path`, so a failed write never
/// leaves a partial archive or damages the previous one.
fn write_file(path: &Path, body: impl FnOnce(&mut BufWriter<File>) -> io::Result<()>) -> io::Result<()> {
    if let Some(parent) = path.parent() {
        if !parent.as_os_str().is_empty() {
            fs::create_dir_all(parent)?;
        }
    }
    let mut tmp = path.as_os_str().to_owned();
    tmp.push(format!(".{}.tmp", std::process::id()));
    let tmp = PathBuf::from(tmp);
    let result = File::create(&tmp)
        .and_then(|f| {
            let mut w = BufWriter::new(f);
            body(&mut w)?;
            w.flush()
        })
        .and_then(|_| fs::rename(&tmp, path));
    if result.is_err() {
        let _ = fs::remove_file(&tmp);
    }
    result
}

fn show_summary(records: &[Rec], output_path: &Path, encrypted: bool) {
    let pak_size = fs::metadata(output_path).map(|m| m.len()).unwrap_or(0);
    let total_comp = records.iter().map(|r| r.data.len() as u64).sum::<u64>();
    let total_orig = records.iter().map(|r| r.orig).sum::<u64>();
    println!("\nDone -> {}", output_path.display());
    println!("Format    : {}", if encrypted { "GPAK v3 (encrypted, ChaCha20-Poly1305)" } else { "GPAK v1 (plain)" });
    println!("Pak size  : {}", fmt_size(pak_size));
    println!("Original  : {}", fmt_size(total_orig));
    println!("Stored    : {}", fmt_size(total_comp));
    println!("Savings   : {:.0}%", (1.0 - total_comp as f64 / total_orig.max(1) as f64) * 100.0);
}

pub fn write_v1_inner(records: &[Rec], output_path: &Path) -> io::Result<()> {
    let count = records.len() as u32;
    let index_size: u64 = records.iter().map(|r| 2 + r.name.len() as u64 + 24).sum();
    let data_base = HEADER_V1 as u64 + index_size;

    let mut offsets = Vec::with_capacity(records.len());
    let mut cursor = data_base;
    for r in records {
        offsets.push(cursor);
        cursor += r.data.len() as u64;
    }

    write_file(output_path, |w| {
        w.write_all(&magic_bytes())?;
        write_u32(w, VERSION_V1)?;
        write_u32(w, count)?;
        for (i, r) in records.iter().enumerate() {
            let nb = r.name.as_bytes();
            write_u16(w, nb.len() as u16)?;
            w.write_all(nb)?;
            write_u64(w, offsets[i])?;
            write_u64(w, r.data.len() as u64)?;
            write_u64(w, r.orig)?;
        }
        for r in records {
            w.write_all(&r.data)?;
        }
        Ok(())
    })
}

pub fn write_v1(records: &[Rec], output_path: &Path) -> io::Result<()> {
    write_v1_inner(records, output_path)?;
    show_summary(records, output_path, false);
    Ok(())
}

/// Index, tag and blobs; the same for v2 and v3.
fn write_keyed(records: &[Rec], output_path: &Path, header: &[u8], k: &[u8; 32], ke: &[u8; 32]) -> io::Result<()> {
    let index_len: usize = records.iter().map(|r| 2 + r.name.len() + 36).sum();
    let mut offset = (header.len() + index_len + TAG_LEN) as u64;

    let mut raw = Vec::with_capacity(index_len);
    for r in records {
        let nb = r.name.as_bytes();
        raw.extend_from_slice(&(nb.len() as u16).to_le_bytes());
        raw.extend_from_slice(nb);
        raw.extend_from_slice(&offset.to_le_bytes());
        raw.extend_from_slice(&(r.data.len() as u64).to_le_bytes());
        raw.extend_from_slice(&r.orig.to_le_bytes());
        raw.extend_from_slice(r.nonce.as_ref().unwrap());
        offset += r.data.len() as u64;
    }
    xor_stream(&mut raw, ke);

    let mut aad = header.to_vec();
    aad.extend_from_slice(&raw);
    let tag = mac_tag(&cipher(k), &aad).unwrap();

    write_file(output_path, |w| {
        w.write_all(header)?;
        w.write_all(&raw)?;
        w.write_all(&tag)?;
        for r in records {
            w.write_all(&r.data)?;
        }
        Ok(())
    })
}

pub fn write_v2_inner(records: &[Rec], output_path: &Path, salt: [u8; 8], k: &[u8; 32], ke: &[u8; 32]) -> io::Result<()> {
    let count = records.len() as u32;

    let mut magic = magic_bytes();
    for i in 0..4 {
        magic[i] ^= k[i];
    }
    let mut header = Vec::new();
    header.extend_from_slice(&magic);
    header.extend_from_slice(&VERSION_V2.to_le_bytes());
    header.extend_from_slice(&salt);
    header.extend_from_slice(&count.to_le_bytes());
    header.extend_from_slice(&FLAG_ENCRYPTED.to_le_bytes());

    write_keyed(records, output_path, &header, k, ke)
}

/// GPAK v3 payloads: count/flags live *inside* the MAC-authenticated region so
/// only obscfuscated magic + version + 16-byte salt + random pad are visible in
/// the header, and the count bytes are XOR-masked with the derived `ke`.
pub fn write_v3_inner(records: &[Rec], output_path: &Path, salt: [u8; SALT_V3], k: &[u8; 32], ke: &[u8; 32]) -> io::Result<()> {
    let count = records.len() as u32;

    let mut magic = magic_bytes();
    for i in 0..4 {
        magic[i] ^= k[i];
    }
    let count_masked = count ^ u32::from_le_bytes([ke[0], ke[1], ke[2], ke[3]]);
    let mut pad = [0u8; 4];
    getrandom::fill(&mut pad).map_err(|_| io::Error::other("rng failure"))?;

    let mut header = Vec::new();
    header.extend_from_slice(&magic);
    header.extend_from_slice(&VERSION_V3.to_le_bytes());
    header.extend_from_slice(&salt);
    header.extend_from_slice(&count_masked.to_le_bytes());
    header.extend_from_slice(&pad);

    write_keyed(records, output_path, &header, k, ke)
}

pub fn write_v3(records: &[Rec], output_path: &Path, salt: [u8; SALT_V3], k: &[u8; 32], ke: &[u8; 32]) -> io::Result<()> {
    write_v3_inner(records, output_path, salt, k, ke)?;
    show_summary(records, output_path, true);
    Ok(())
}

fn rng_error(e: getrandom::Error) -> PackError {
    PackError::Other(format!("rng failure: {}", e))
}

/// Files of `input_dir` sorted by name, as `(name in the archive, path)`.
/// Anything unreadable is an error: skipping it would lose files silently.
pub fn list_files(input_dir: &Path) -> Result<Vec<(String, PathBuf)>, PackError> {
    if !input_dir.is_dir() {
        return Err(PackError::Dir);
    }
    let mut files = Vec::new();
    for entry in WalkDir::new(input_dir).follow_links(true).sort_by_file_name() {
        let entry = match entry {
            Ok(e) => e,
            // A link to its own parent: those files are already in the list.
            Err(e) if e.loop_ancestor().is_some() => continue,
            Err(e) => return Err(PackError::Io(e.to_string())),
        };
        if !entry.file_type().is_file() {
            continue;
        }
        let path = entry.into_path();
        let name = path
            .strip_prefix(input_dir)
            .ok()
            .and_then(|p| p.to_str())
            .map(|p| p.replace('\\', "/"))
            .ok_or_else(|| PackError::Utf8(path.clone()))?;
        files.push((name, path));
    }
    Ok(files)
}

fn check_size(name: &str, size: u64) -> Result<(), PackError> {
    if size > MAX_FILE_SIZE || name.len() > u16::MAX as usize {
        return Err(PackError::Size(name.to_string()));
    }
    Ok(())
}

fn make_record(name: &str, raw: &[u8], level: i32, keyed: Option<&PackKey>) -> Result<Rec, PackError> {
    check_size(name, raw.len() as u64)?;
    let compressed = zstd::bulk::compress(raw, level)
        .map_err(|e| PackError::Other(format!("zstd failed for '{}': {}", name, e)))?;
    let (data, nonce) = match keyed {
        Some((_, k, _)) => {
            let mut nonce = [0u8; NONCE_LEN];
            getrandom::fill(&mut nonce).map_err(rng_error)?;
            let ct = encrypt_blob(&cipher(k), &nonce, name.as_bytes(), &compressed)
                .map_err(|_| PackError::Other(format!("encrypt failed for '{}'", name)))?;
            (ct, Some(nonce))
        }
        None => (compressed, None),
    };
    Ok(Rec { name: name.to_string(), data, orig: raw.len() as u64, nonce })
}

/// Builds `n` records on all cores and returns them in index order.
fn run_parallel(
    n: usize,
    make: impl Fn(usize) -> Result<Rec, PackError> + Sync,
    mut on_progress: Option<Progress>,
) -> Result<Vec<Rec>, PackError> {
    let threads = thread::available_parallelism().map_or(1, |t| t.get()).min(n);
    let next = AtomicUsize::new(0);
    let mut records: Vec<Option<Rec>> = (0..n).map(|_| None).collect();
    let mut error = None;
    thread::scope(|scope| {
        let (tx, rx) = mpsc::channel();
        for _ in 0..threads {
            let tx = tx.clone();
            let (next, make) = (&next, &make);
            scope.spawn(move || loop {
                let i = next.fetch_add(1, Ordering::Relaxed);
                if i >= n || tx.send((i, make(i))).is_err() {
                    break;
                }
            });
        }
        drop(tx);
        for (done, (i, result)) in rx.iter().enumerate() {
            match result {
                Ok(rec) => {
                    if let Some(cb) = on_progress.as_deref_mut() {
                        cb(done, n, &rec.name);
                    }
                    records[i] = Some(rec);
                }
                Err(e) => {
                    error = Some(e);
                    break;
                }
            }
        }
    });
    match error {
        Some(e) => Err(e),
        None => Ok(records.into_iter().flatten().collect()),
    }
}

fn new_key(key: Option<&[u8]>) -> Result<Option<PackKey>, PackError> {
    let Some(key) = key else { return Ok(None) };
    let mut salt = [0u8; SALT_V3];
    getrandom::fill(&mut salt).map_err(rng_error)?;
    let (k, ke) = derive_key_v3(key, salt);
    Ok(Some((salt, k, ke)))
}

/// Compress (+encrypt when `key` is given) entries.
///
/// On success returns `(records, keyed)` where `keyed` is the
/// `(salt, k, ke)` triple required by `write_v3` (or `None` for GPAK v1).
pub fn pack_records(
    entries: Vec<(String, Vec<u8>)>,
    level: i32,
    key: Option<&[u8]>,
    on_progress: Option<Progress>,
) -> Result<(Vec<Rec>, Option<PackKey>), PackError> {
    let keyed = new_key(key)?;
    let make = |i: usize| make_record(&entries[i].0, &entries[i].1, level, keyed.as_ref());
    let records = run_parallel(entries.len(), make, on_progress)?;
    Ok((records, keyed))
}

/// Same as [`pack_records`], but each file is read only when its turn comes.
pub fn pack_files(
    files: &[(String, PathBuf)],
    level: i32,
    key: Option<&[u8]>,
    on_progress: Option<Progress>,
) -> Result<(Vec<Rec>, Option<PackKey>), PackError> {
    let keyed = new_key(key)?;
    let make = |i: usize| {
        let (name, path) = &files[i];
        let io_error = |e: io::Error| PackError::Io(format!("{}: {}", path.display(), e));
        check_size(name, fs::metadata(path).map_err(io_error)?.len())?;
        let raw = fs::read(path).map_err(io_error)?;
        make_record(name, &raw, level, keyed.as_ref())
    };
    let records = run_parallel(files.len(), make, on_progress)?;
    Ok((records, keyed))
}
