//! GPAK pack (write) side. Shared by `vpk.exe`, `vpk.dll` and the assetsrv
//! integration tests.

use crate::blocks::{pack_blocks, write_index};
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

struct Rec {
    name: String,
    data: Vec<u8>,
    orig: u64,
    blocks: Vec<u32>,
}

/// Compressed files, ready to be written as a GPAK v4 archive.
pub struct Packed {
    records: Vec<Rec>,
    salt: [u8; SALT_V4],
    key: Option<[u8; 32]>,
}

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

impl Packed {
    fn new(key: Option<&[u8]>) -> Result<Packed, PackError> {
        let mut salt = [0u8; SALT_V4];
        getrandom::fill(&mut salt).map_err(rng_error)?;
        Ok(Packed { records: Vec::new(), salt, key: key.map(|k| derive_key_v4(k, &salt)) })
    }

    pub fn write(&self, path: &Path) -> io::Result<()> {
        let files = self.records.iter().map(|r| (r.name.as_str(), r.orig, &r.blocks[..]));
        let index = write_index(files, &self.salt, self.key.as_ref()).map_err(io::Error::other)?;
        write_file(path, |w| {
            w.write_all(&index)?;
            self.records.iter().try_for_each(|r| w.write_all(&r.data))
        })
    }

    pub fn show_summary(&self, path: &Path) {
        let pak_size = fs::metadata(path).map(|m| m.len()).unwrap_or(0);
        let stored = self.records.iter().map(|r| r.data.len() as u64).sum::<u64>();
        let orig = self.records.iter().map(|r| r.orig).sum::<u64>();
        println!("\nDone -> {}", path.display());
        println!("Format    : GPAK v4 ({})", if self.key.is_some() { "encrypted, ChaCha20-Poly1305" } else { "plain" });
        println!("Pak size  : {}", fmt_size(pak_size));
        println!("Original  : {}", fmt_size(orig));
        println!("Stored    : {}", fmt_size(stored));
        println!("Savings   : {:.0}%", (1.0 - stored as f64 / orig.max(1) as f64) * 100.0);
    }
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

fn make_record(name: &str, raw: &[u8], level: i32, key: Option<&[u8; 32]>, number: usize) -> Result<Rec, PackError> {
    check_size(name, raw.len() as u64)?;
    let (data, blocks) = pack_blocks(raw, level, key, number)
        .map_err(|e| PackError::Other(format!("cannot pack '{}': {}", name, e)))?;
    Ok(Rec { name: name.to_string(), data, orig: raw.len() as u64, blocks })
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

/// Compress (+encrypt when `key` is given) entries.
pub fn pack_records(
    entries: Vec<(String, Vec<u8>)>,
    level: i32,
    key: Option<&[u8]>,
    on_progress: Option<Progress>,
) -> Result<Packed, PackError> {
    let mut packed = Packed::new(key)?;
    let make = |i: usize| make_record(&entries[i].0, &entries[i].1, level, packed.key.as_ref(), i);
    packed.records = run_parallel(entries.len(), make, on_progress)?;
    Ok(packed)
}

/// Same as [`pack_records`], but each file is read only when its turn comes.
pub fn pack_files(
    files: &[(String, PathBuf)],
    level: i32,
    key: Option<&[u8]>,
    on_progress: Option<Progress>,
) -> Result<Packed, PackError> {
    let mut packed = Packed::new(key)?;
    let make = |i: usize| {
        let (name, path) = &files[i];
        let io_error = |e: io::Error| PackError::Io(format!("{}: {}", path.display(), e));
        check_size(name, fs::metadata(path).map_err(io_error)?.len())?;
        let raw = fs::read(path).map_err(io_error)?;
        make_record(name, &raw, level, packed.key.as_ref(), i)
    };
    packed.records = run_parallel(files.len(), make, on_progress)?;
    Ok(packed)
}
