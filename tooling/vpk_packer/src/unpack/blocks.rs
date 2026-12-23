//! GPAK v4: every file is split into blocks that are compressed and encrypted
//! on their own, so a part of a file can be read without the rest of it.
//!
//!   HEADER  32B: "GPAK" | version=4 | flags | index_len | 16B salt
//!   INDEX   count, then per file: 2B name_len | name | 8B size | 4B per block
//!   DATA    blocks of all files, in index order
//!
//! A block word is the block size on disk; the top bit marks a block stored
//! without compression.  With a key the index and each block are sealed with
//! ChaCha20-Poly1305 (16B tag at the end), the header is the index AAD.

use crate::shared::*;

pub const BLOCK_SIZE: usize = 256 * 1024;
pub const FLAG_ENCRYPTED: u32 = 1;

const STORED: u32 = 1 << 31;
const MIN_ENTRY: usize = 10;
const INDEX_NONCE: [u8; NONCE_LEN] = [0xFF; NONCE_LEN];

/// The key is unique per archive (random salt), so the position of a block is
/// a safe nonce, and it also keeps blocks from being swapped.
fn block_nonce(file: usize, block: usize) -> [u8; NONCE_LEN] {
    let mut n = [0u8; NONCE_LEN];
    n[..4].copy_from_slice(&(file as u32).to_le_bytes());
    n[4..].copy_from_slice(&(block as u64).to_le_bytes());
    n
}

pub fn disk_size(word: u32) -> usize {
    (word & !STORED) as usize
}

/// Unpacked size of block number `block` in a file of `size` bytes.
pub fn block_len(size: u64, block: usize) -> usize {
    size.saturating_sub(block as u64 * BLOCK_SIZE as u64).min(BLOCK_SIZE as u64) as usize
}

/// Returns the blocks one after another and their words for the index.
pub fn pack_blocks(raw: &[u8], level: i32, key: Option<&[u8; 32]>, file: usize) -> Result<(Vec<u8>, Vec<u32>), String> {
    let mut zstd = zstd::bulk::Compressor::new(level).map_err(|e| e.to_string())?;
    let mut data = Vec::new();
    let mut words = Vec::with_capacity(raw.len().div_ceil(BLOCK_SIZE));
    for (i, part) in raw.chunks(BLOCK_SIZE).enumerate() {
        let compressed = zstd.compress(part).map_err(|e| e.to_string())?;
        // A gain below 3% is not worth unpacking.
        let stored = compressed.len() + part.len() / 32 >= part.len();
        let body = if stored { part } else { &compressed[..] };
        let start = data.len();
        match key {
            Some(k) => {
                let sealed = encrypt_blob(&cipher(k), &block_nonce(file, i), &[], body);
                data.extend_from_slice(&sealed.map_err(|_| "encryption failed")?);
            }
            None => data.extend_from_slice(body),
        }
        words.push((data.len() - start) as u32 | if stored { STORED } else { 0 });
    }
    Ok((data, words))
}

pub enum BlockError {
    Key,
    Data,
}

pub fn unpack_block(disk: Vec<u8>, word: u32, len: usize, key: Option<&[u8; 32]>, file: usize, block: usize) -> Result<Vec<u8>, BlockError> {
    let body = match key {
        Some(k) => decrypt_blob(&cipher(k), &block_nonce(file, block), &[], &disk).map_err(|_| BlockError::Key)?,
        None => disk,
    };
    let raw = if word & STORED != 0 {
        body
    } else {
        zstd::bulk::decompress(&body, len).map_err(|_| BlockError::Data)?
    };
    if raw.len() != len {
        return Err(BlockError::Data);
    }
    Ok(raw)
}

/// Header and index of an archive with `files` given as (name, size, words).
pub fn write_index<'a>(
    files: impl ExactSizeIterator<Item = (&'a str, u64, &'a [u32])>,
    salt: &[u8; SALT_V4],
    key: Option<&[u8; 32]>,
) -> Result<Vec<u8>, String> {
    let mut index = (files.len() as u32).to_le_bytes().to_vec();
    for (name, size, words) in files {
        index.extend_from_slice(&(name.len() as u16).to_le_bytes());
        index.extend_from_slice(name.as_bytes());
        index.extend_from_slice(&size.to_le_bytes());
        for w in words {
            index.extend_from_slice(&w.to_le_bytes());
        }
    }
    let len = index.len() + if key.is_some() { TAG_LEN } else { 0 };
    let len = u32::try_from(len).map_err(|_| "too many files")?;

    let mut out = Vec::with_capacity(HEADER_V4 + len as usize);
    out.extend_from_slice(&magic_bytes());
    out.extend_from_slice(&VERSION_V4.to_le_bytes());
    out.extend_from_slice(&(if key.is_some() { FLAG_ENCRYPTED } else { 0 }).to_le_bytes());
    out.extend_from_slice(&len.to_le_bytes());
    out.extend_from_slice(salt);
    if let Some(k) = key {
        index = encrypt_blob(&cipher(k), &INDEX_NONCE, &out, &index).map_err(|_| "encryption failed")?;
    }
    out.extend_from_slice(&index);
    Ok(out)
}

pub fn decrypt_index(index: &[u8], header: &[u8], key: &[u8; 32]) -> Result<Vec<u8>, ()> {
    decrypt_blob(&cipher(key), &INDEX_NONCE, header, index)
}

fn take<'a>(buf: &mut &'a [u8], n: usize) -> Option<&'a [u8]> {
    if n > buf.len() {
        return None;
    }
    let (head, tail) = buf.split_at(n);
    *buf = tail;
    Some(head)
}

/// `None` when the index contradicts itself. `offset` is where the data starts.
pub fn parse_index(mut index: &[u8], mut offset: u64, encrypted: bool) -> Option<Vec<Entry>> {
    let tag = if encrypted { TAG_LEN } else { 0 };
    let buf = &mut index;
    let count = u32::from_le_bytes(take(buf, 4)?.try_into().ok()?) as usize;
    if count > buf.len() / MIN_ENTRY {
        return None;
    }
    let mut entries = Vec::with_capacity(count);
    for _ in 0..count {
        let name_len = u16::from_le_bytes(take(buf, 2)?.try_into().ok()?) as usize;
        let name = take(buf, name_len)?.to_vec();
        std::str::from_utf8(&name).ok()?;
        let orig = u64::from_le_bytes(take(buf, 8)?.try_into().ok()?);
        let blocks = usize::try_from(orig.div_ceil(BLOCK_SIZE as u64)).ok()?;
        let words: Vec<u32> = take(buf, blocks.checked_mul(4)?)?
            .chunks_exact(4)
            .map(|w| u32::from_le_bytes(w.try_into().unwrap()))
            .collect();
        let mut disk = 0u64;
        for (i, &w) in words.iter().enumerate() {
            let (size, max) = (disk_size(w), block_len(orig, i) + tag);
            if size > max || (w & STORED != 0 && size != max) {
                return None;
            }
            disk += size as u64;
        }
        entries.push(Entry { name, offset, disk, orig, nonce: None, blocks: Some(words) });
        offset = offset.checked_add(disk)?;
    }
    buf.is_empty().then_some(entries)
}
