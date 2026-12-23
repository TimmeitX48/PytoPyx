//! Shared GPAK bytes-and-crypto helpers for the `vpk` packer and `unvpk.dll`.

#![allow(dead_code)]

use std::io::{self, Read, Write};

use chacha20poly1305::{
    aead::{Aead, KeyInit, Payload},
    ChaCha20Poly1305, Key, Nonce,
};

/// Deobfuscated GPAK magic, reconstructed at runtime so the 4-byte "GPAK"
/// literal never sits in the DLL as plaintext.  The value is only produced
/// transiently while it is hashed/XORed, so it never lands in an obvious
/// data section either.
#[inline(always)]
pub fn magic_bytes() -> [u8; 4] {
    *obfstr::obfbytes!(b"GPAK")
}
pub const VERSION_V1: u32 = 1;
pub const VERSION_V2: u32 = 2;
pub const VERSION_V3: u32 = 3;
pub const HEADER_V1: usize = 12;
pub const HEADER_V2: usize = 24;
pub const HEADER_V3: usize = 32;
pub const SALT_V2: usize = 8;
pub const SALT_V3: usize = 16;
pub const NONCE_LEN: usize = 12;
pub const TAG_LEN: usize = 16;
pub const FLAG_ENCRYPTED: u32 = 1;
/// Smallest index records (empty name): used to reject a bogus entry count.
pub const MIN_ENTRY_V1: u64 = 26;
pub const MIN_ENTRY_KEYED: u64 = 38;
/// `unvpk_read` returns the size as `i32`.
pub const MAX_FILE_SIZE: u64 = i32::MAX as u64;
pub const ZERO12: [u8; 12] = [0; 12];

pub struct Entry {
    pub name: Vec<u8>,
    pub offset: u64,
    pub disk: u64,
    pub orig: u64,
    pub nonce: Option<[u8; NONCE_LEN]>,
}

#[derive(Debug)]
pub enum V2Err {
    Io(io::Error),
    NameUtf8,
    Mac,
}

impl V2Err {
    pub fn message(&self) -> String {
        match self {
            V2Err::Io(e) => e.to_string(),
            V2Err::NameUtf8 => "invalid UTF-8 in entry name".to_string(),
            V2Err::Mac => "archive integrity check failed".to_string(),
        }
    }
}

pub fn read_u16(f: &mut impl Read) -> io::Result<u16> {
    let mut b = [0u8; 2];
    f.read_exact(&mut b)?;
    Ok(u16::from_le_bytes(b))
}

pub fn read_u32(f: &mut impl Read) -> io::Result<u32> {
    let mut b = [0u8; 4];
    f.read_exact(&mut b)?;
    Ok(u32::from_le_bytes(b))
}

pub fn read_u64(f: &mut impl Read) -> io::Result<u64> {
    let mut b = [0u8; 8];
    f.read_exact(&mut b)?;
    Ok(u64::from_le_bytes(b))
}

/// Fails when `count` index records cannot fit into a file of `file_len` bytes.
pub fn check_count(count: u32, min_entry: u64, file_len: u64) -> io::Result<()> {
    if count as u64 * min_entry > file_len {
        return Err(io::ErrorKind::UnexpectedEof.into());
    }
    Ok(())
}

pub fn write_u16(w: &mut impl Write, v: u16) -> io::Result<()> {
    w.write_all(&v.to_le_bytes())
}

pub fn write_u32(w: &mut impl Write, v: u32) -> io::Result<()> {
    w.write_all(&v.to_le_bytes())
}

pub fn write_u64(w: &mut impl Write, v: u64) -> io::Result<()> {
    w.write_all(&v.to_le_bytes())
}

pub fn fmt_size(bytes: u64) -> String {
    if bytes >= 1024 * 1024 {
        format!("{:.1} MB", bytes as f64 / (1024.0 * 1024.0))
    } else if bytes >= 1024 {
        format!("{:.1} KB", bytes as f64 / 1024.0)
    } else {
        format!("{} B", bytes)
    }
}

pub fn derive_key(key: &[u8], salt: [u8; 8]) -> ([u8; 32], [u8; 32]) {
    let mut h = blake3::Hasher::new();
    h.update(key);
    h.update(&salt);
    let k: [u8; 32] = h.finalize().into();
    let ke: [u8; 32] = blake3::keyed_hash(&k, &obfstr::obfbytes!(b"index")[..]).into();
    (k, ke)
}

/// GPAK v3 key derivation, domain-separated from v2 by an obfuscated tag.
/// The ``label`` argument must be a compile-time byte literal; the tag is
/// deobfuscated only for the duration of the hashing call so the plaintext
/// purpose strings never sit in the DLL.
pub fn derive_key_v3(key: &[u8], salt: [u8; 16]) -> ([u8; 32], [u8; 32]) {
    let mut h = blake3::Hasher::new();
    h.update(&obfstr::obfbytes!(b"gpak/v3")[..]);
    h.update(key);
    h.update(&salt);
    let k: [u8; 32] = h.finalize().into();
    let ke: [u8; 32] = blake3::keyed_hash(&k, &obfstr::obfbytes!(b"index/v3")[..]).into();
    (k, ke)
}

pub fn cipher(k: &[u8; 32]) -> ChaCha20Poly1305 {
    ChaCha20Poly1305::new(Key::from_slice(k))
}

pub fn xor_stream(buf: &mut [u8], ke: &[u8; 32]) {
    for (i, b) in buf.iter_mut().enumerate() {
        *b ^= ke[i % ke.len()];
    }
}

pub fn encrypt_blob(
    c: &ChaCha20Poly1305,
    nonce: &[u8; 12],
    aad: &[u8],
    msg: &[u8],
) -> Result<Vec<u8>, ()> {
    c.encrypt(Nonce::from_slice(nonce), Payload { msg, aad }).map_err(|_| ())
}

pub fn decrypt_blob(
    c: &ChaCha20Poly1305,
    nonce: &[u8; 12],
    aad: &[u8],
    ct: &[u8],
) -> Result<Vec<u8>, ()> {
    c.decrypt(Nonce::from_slice(nonce), Payload { msg: ct, aad }).map_err(|_| ())
}

pub fn mac_tag(c: &ChaCha20Poly1305, aad: &[u8]) -> Result<[u8; TAG_LEN], ()> {
    let v = encrypt_blob(c, &ZERO12, aad, &[])?;
    let mut t = [0u8; TAG_LEN];
    t.copy_from_slice(&v);
    Ok(t)
}

pub fn check_mac(c: &ChaCha20Poly1305, tag: &[u8], aad: &[u8]) -> Result<(), ()> {
    decrypt_blob(c, &ZERO12, aad, tag).map(|_| ())
}

/// Parses and MAC-verifies an obfuscated v2 index. `header_disk` is the raw
/// 24-byte header exactly as stored; `f` is positioned just past it.
pub fn read_v2_index(
    f: &mut impl Read,
    key: &[u8],
    salt: [u8; 8],
    header_disk: &[u8],
    count: u32,
    file_len: u64,
) -> Result<Vec<Entry>, V2Err> {
    let (k, ke) = derive_key(key, salt);
    read_index_inner(f, count, file_len, &cipher(&k), &ke, header_disk)
}

/// GPAK v3 index reader: same on-disk layout as v2, but v3 key derivation and a
/// 16-byte salt. `header_disk` is the raw 32-byte v3 header; `f` sits past it.
pub fn read_v3_index(
    f: &mut impl Read,
    key: &[u8],
    salt: [u8; 16],
    header_disk: &[u8],
    count: u32,
    file_len: u64,
) -> Result<Vec<Entry>, V2Err> {
    let (k, ke) = derive_key_v3(key, salt);
    read_index_inner(f, count, file_len, &cipher(&k), &ke, header_disk)
}

fn read_index_inner(
    f: &mut impl Read,
    count: u32,
    file_len: u64,
    c: &ChaCha20Poly1305,
    ke: &[u8; 32],
    header_disk: &[u8],
) -> Result<Vec<Entry>, V2Err> {
    check_count(count, MIN_ENTRY_KEYED, file_len).map_err(V2Err::Io)?;
    let mut raw = Vec::new();
    let mut entries = Vec::with_capacity(count as usize);
    let mut pos = 0usize;

    for _ in 0..count {
        let mut nl_b = [0u8; 2];
        f.read_exact(&mut nl_b).map_err(V2Err::Io)?;
        raw.extend_from_slice(&nl_b);
        for (j, b) in nl_b.iter_mut().enumerate() {
            *b ^= ke[(pos + j) % 32];
        }
        let nl = u16::from_le_bytes(nl_b) as usize;
        pos += 2;

        let mut name = vec![0u8; nl];
        f.read_exact(&mut name).map_err(V2Err::Io)?;
        raw.extend_from_slice(&name);
        for (j, b) in name.iter_mut().enumerate() {
            *b ^= ke[(pos + j) % 32];
        }
        pos += nl;
        std::str::from_utf8(&name).map_err(|_| V2Err::NameUtf8)?;

        let mut fixed = [0u8; 36];
        f.read_exact(&mut fixed).map_err(V2Err::Io)?;
        raw.extend_from_slice(&fixed);
        for (j, b) in fixed.iter_mut().enumerate() {
            *b ^= ke[(pos + j) % 32];
        }
        pos += 36;

        let off_b: [u8; 8] = fixed[0..8].try_into().unwrap();
        let disk_b: [u8; 8] = fixed[8..16].try_into().unwrap();
        let orig_b: [u8; 8] = fixed[16..24].try_into().unwrap();
        let mut nonce = [0u8; 12];
        nonce.copy_from_slice(&fixed[24..36]);

        entries.push(Entry {
            name,
            offset: u64::from_le_bytes(off_b),
            disk: u64::from_le_bytes(disk_b),
            orig: u64::from_le_bytes(orig_b),
            nonce: Some(nonce),
        });
    }

    let mut tag = [0u8; TAG_LEN];
    f.read_exact(&mut tag).map_err(V2Err::Io)?;

    let mut aad = Vec::with_capacity(header_disk.len() + raw.len());
    aad.extend_from_slice(header_disk);
    aad.extend_from_slice(&raw);
    check_mac(c, &tag, &aad).map_err(|_| V2Err::Mac)?;

    Ok(entries)
}