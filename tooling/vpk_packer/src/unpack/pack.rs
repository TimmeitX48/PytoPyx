#![allow(dead_code)]

//! GPAK pack (write) side. Shared by the `vpk` binary and by the assetsrv
//! integration tests (to create fixture archives in-memory without spawning
//! `vpk.exe`).

use crate::shared::*;
use std::fs::{self, File};
use std::io::{self, BufWriter, Write};
use std::path::Path;

pub struct Rec {
    pub name: String,
    pub data: Vec<u8>,
    pub orig: u64,
    pub nonce: Option<[u8; NONCE_LEN]>,
}

/// v3 key material: `(salt16, k, ke)`.
pub type PackKey = ([u8; SALT_V3], [u8; 32], [u8; 32]);

fn ensure_parent(path: &Path) {
    if let Some(parent) = path.parent() {
        if !parent.as_os_str().is_empty() {
            fs::create_dir_all(parent).ok();
        }
    }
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

    ensure_parent(output_path);
    let mut w = BufWriter::new(File::create(output_path)?);
    w.write_all(&magic_bytes())?;
    write_u32(&mut w, VERSION_V1)?;
    write_u32(&mut w, count)?;
    for (i, r) in records.iter().enumerate() {
        let nb = r.name.as_bytes();
        write_u16(&mut w, nb.len() as u16)?;
        w.write_all(nb)?;
        write_u64(&mut w, offsets[i])?;
        write_u64(&mut w, r.data.len() as u64)?;
        write_u64(&mut w, r.orig)?;
    }
    for r in records {
        w.write_all(&r.data)?;
    }
    w.flush()?;
    Ok(())
}

pub fn write_v1(records: &[Rec], output_path: &Path) {
    write_v1_inner(records, output_path).unwrap();
    show_summary(records, output_path, false);
}

pub fn write_v2_inner(records: &[Rec], output_path: &Path, salt: [u8; 8], k: &[u8; 32], ke: &[u8; 32]) -> io::Result<()> {
    let c = cipher(k);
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

    let index_len: usize = records.iter().map(|r| 2 + r.name.len() + 36).sum();
    let data_base = (HEADER_V2 + index_len + TAG_LEN) as u64;

    let mut offsets = Vec::with_capacity(records.len());
    let mut cursor = data_base;
    for r in records {
        offsets.push(cursor);
        cursor += r.data.len() as u64;
    }

    let mut raw = Vec::with_capacity(index_len);
    for (r, off) in records.iter().zip(&offsets) {
        let nb = r.name.as_bytes();
        raw.extend_from_slice(&(nb.len() as u16).to_le_bytes());
        raw.extend_from_slice(nb);
        raw.extend_from_slice(&off.to_le_bytes());
        raw.extend_from_slice(&(r.data.len() as u64).to_le_bytes());
        raw.extend_from_slice(&r.orig.to_le_bytes());
        raw.extend_from_slice(r.nonce.as_ref().unwrap());
    }
    xor_stream(&mut raw, ke);

    let mut aad = header.clone();
    aad.extend_from_slice(&raw);
    let tag = mac_tag(&c, &aad).unwrap();

    ensure_parent(output_path);
    let mut w = BufWriter::new(File::create(output_path)?);
    w.write_all(&header)?;
    w.write_all(&raw)?;
    w.write_all(&tag)?;
    for r in records {
        w.write_all(&r.data)?;
    }
    w.flush()?;
    Ok(())
}

pub fn write_v2(records: &[Rec], output_path: &Path, salt: [u8; 8], k: &[u8; 32], ke: &[u8; 32]) {
    write_v2_inner(records, output_path, salt, k, ke).unwrap();
    show_summary(records, output_path, true);
}

/// GPAK v3 payloads: count/flags live *inside* the MAC-authenticated region so
/// only obscfuscated magic + version + 16-byte salt + random pad are visible in
/// the header, and the count bytes are XOR-masked with the derived `ke`.
pub fn write_v3_inner(records: &[Rec], output_path: &Path, salt: [u8; SALT_V3], k: &[u8; 32], ke: &[u8; 32]) -> io::Result<()> {
    let c = cipher(k);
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

    let index_len: usize = records.iter().map(|r| 2 + r.name.len() + 36).sum();
    let data_base = (HEADER_V3 + index_len + TAG_LEN) as u64;

    let mut offsets = Vec::with_capacity(records.len());
    let mut cursor = data_base;
    for r in records {
        offsets.push(cursor);
        cursor += r.data.len() as u64;
    }

    let mut raw = Vec::with_capacity(index_len);
    for (r, off) in records.iter().zip(&offsets) {
        let nb = r.name.as_bytes();
        raw.extend_from_slice(&(nb.len() as u16).to_le_bytes());
        raw.extend_from_slice(nb);
        raw.extend_from_slice(&off.to_le_bytes());
        raw.extend_from_slice(&(r.data.len() as u64).to_le_bytes());
        raw.extend_from_slice(&r.orig.to_le_bytes());
        raw.extend_from_slice(r.nonce.as_ref().unwrap());
    }
    xor_stream(&mut raw, ke);

    let mut aad = header.clone();
    aad.extend_from_slice(&raw);
    let tag = mac_tag(&c, &aad).unwrap();

    ensure_parent(output_path);
    let mut w = BufWriter::new(File::create(output_path)?);
    w.write_all(&header)?;
    w.write_all(&raw)?;
    w.write_all(&tag)?;
    for r in records {
        w.write_all(&r.data)?;
    }
    w.flush()?;
    Ok(())
}

pub fn write_v3(records: &[Rec], output_path: &Path, salt: [u8; SALT_V3], k: &[u8; 32], ke: &[u8; 32]) {
    write_v3_inner(records, output_path, salt, k, ke).unwrap();
    show_summary(records, output_path, true);
}

fn salt_v3() -> Result<[u8; SALT_V3], String> {
    let mut salt = [0u8; SALT_V3];
    getrandom::fill(&mut salt).map_err(|e| format!("rng failure: {}", e))?;
    Ok(salt)
}

/// Compress (+encrypt when `key` is given) entries.
///
/// On success returns `(records, keyed)` where `keyed` is the
/// `(salt, k, ke)` triple required by `write_v3` (or `None` for GPAK v1).
pub fn pack_records(
    entries: Vec<(String, Vec<u8>)>,
    level: i32,
    key: Option<&[u8]>,
    mut on_progress: Option<&mut dyn FnMut(usize, usize, &str)>,
) -> Result<(Vec<Rec>, Option<PackKey>), String> {
    let keyed = key.map(|kb| {
        let salt = salt_v3()?;
        let (k, ke) = derive_key_v3(kb, salt);
        Ok::<PackKey, String>((salt, k, ke))
    });
    let keyed = match keyed {
        Some(r) => Some(r?),
        None => None,
    };

    let n = entries.len();
    let mut records = Vec::with_capacity(n);
    for (i, (name, raw)) in entries.into_iter().enumerate() {
        let orig = raw.len() as u64;
        let compressed = zstd::bulk::compress(&raw, level)
            .unwrap_or_else(|e| panic!("zstd failed for '{}': {}", name, e));
        let (data, nonce) = match &keyed {
            Some((_, kk, _)) => {
                let mut nonce = [0u8; NONCE_LEN];
                getrandom::fill(&mut nonce).map_err(|e| format!("rng failure: {}", e))?;
                let ct = encrypt_blob(&cipher(kk), &nonce, name.as_bytes(), &compressed)
                    .unwrap_or_else(|_| panic!("encrypt failed for '{}'", name));
                (ct, Some(nonce))
            }
            None => (compressed, None),
        };
        if let Some(cb) = on_progress.as_deref_mut() {
            cb(i, n, &name);
        }
        records.push(Rec { name, data, orig, nonce });
    }

    Ok((records, keyed))
}