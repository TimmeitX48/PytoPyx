/// vpk — asset packer to the .pak format (GPAK)
///
/// Commands:
///   vpk pack <folder> <output.pak> [--level 1-19] [--key <key>] [--out <folder>]
///   vpk info <file.pak> [--key <key>]
///
/// Examples:
///   vpk pack assets/ game.pak
///   vpk pack assets/ game.pak --key s3cret
///   vpk pack assets/ game.pak --level 3 --key s3cret
///   vpk pack assets/ game.pak --level 19 --out dist/
///   vpk info game.pak
///   vpk info game.pak --key s3cret
///
/// GPAK v1 format (default, plain):
///   [HEADER]  4B magic "GPAK" | 4B version (u32 LE) | 4B count (u32 LE)
///   [INDEX]   per file: 2B name_len | NB name (UTF-8) | 8B offset | 8B comp_size | 8B orig_size
///   [DATA]    zstd-compressed blobs
///
/// GPAK v2 format (with --key):
///   HEADER   24B: magic "GPAK"^K[0..4] | version=2 | 8B salt | count | flags
///   INDEX    XOR-keyed with blake3(K, b"index"); per file:
///            2B name_len | name | 8B offset | 8B disk_size | 8B orig_size | 12B nonce
///   TRAILER  16B tag authenticating header+index (K, zero nonce)
///   DATA     ChaCha20-Poly1305 ciphertext of zstd payload, aad = entry name
///   K        = blake3(key || salt)
///
/// GPAK v3 format (with --key, default):
///   HEADER   32B: magic "GPAK"^K[0..4] | version=3 | 16B salt | masked count | 4B pad
///   INDEX    XOR-keyed with ke (blake3 domain-separated "gpak/v3"); per file:
///            2B name_len | name | 8B offset | 8B disk_size | 8B orig_size | 12B nonce
///   TRAILER  16B tag authenticating header+index
///   DATA     ChaCha20-Poly1305 ciphertext of zstd payload, aad = entry name
///   K        = blake3(b"gpak/v3" || key || salt); ke = blake3_keyed(K, b"index/v3")
///   count    is XOR-masked with ke[0..4]; count/flags are never plaintext

#[path = "unpack/shared.rs"]
mod shared;

#[path = "unpack/pack.rs"]
mod pack;

use shared::*;

use std::fs::{self, File};
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::time::Instant;
use walkdir::WalkDir;

const DEFAULT_LEVEL: i32 = 9;

fn fmt_size(bytes: u64) -> String {
    if bytes >= 1024 * 1024 {
        format!("{:.1} MB", bytes as f64 / (1024.0 * 1024.0))
    } else if bytes >= 1024 {
        format!("{:.1} KB", bytes as f64 / 1024.0)
    } else {
        format!("{} B", bytes)
    }
}

fn die(msg: &str) -> ! {
    eprintln!("Error: {}", msg);
    std::process::exit(1);
}

struct Args {
    command: String,
    positional: Vec<String>,
    level: i32,
    key: Option<String>,
    out_dir: Option<PathBuf>,
}

impl Args {
    fn parse(mut argv: impl Iterator<Item = String>) -> Self {
        argv.next();
        let command = argv.next().unwrap_or_default();
        let mut positional = Vec::new();
        let mut level = DEFAULT_LEVEL;
        let mut key = None;
        let mut out_dir = None;

        let tokens: Vec<String> = argv.collect();
        let mut i = 0;
        while i < tokens.len() {
            match tokens[i].as_str() {
                "--level" | "-l" => {
                    i += 1;
                    level = tokens
                        .get(i)
                        .and_then(|s| s.parse().ok())
                        .unwrap_or_else(|| die("--level requires a number from 1 to 19"));
                    if !(1..=19).contains(&level) {
                        die("--level must be between 1 and 19");
                    }
                }
                "--key" | "-k" => {
                    i += 1;
                    key = Some(
                        tokens
                            .get(i)
                            .unwrap_or_else(|| die("--key requires a value"))
                            .clone(),
                    );
                }
                "--out" | "-o" => {
                    i += 1;
                    out_dir = Some(PathBuf::from(
                        tokens.get(i).unwrap_or_else(|| die("--out requires a path")),
                    ));
                }
                other => positional.push(other.to_string()),
            }
            i += 1;
        }

        Args { command, positional, level, key, out_dir }
    }
}

fn cmd_pack(args: &Args) {
    if args.positional.len() < 2 {
        die("pack requires: <folder> <output.pak>");
    }

    let input_dir = Path::new(&args.positional[0]);
    let pak_name = &args.positional[1];
    let output_path = match &args.out_dir {
        Some(dir) => {
            fs::create_dir_all(dir).unwrap_or_else(|e| die(&format!("Failed to create --out: {}", e)));
            dir.join(pak_name)
        }
        None => PathBuf::from(pak_name),
    };

    if !input_dir.is_dir() {
        die(&format!("'{}' is not a folder", input_dir.display()));
    }

    let mut entries: Vec<(String, Vec<u8>)> = Vec::new();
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
            .unwrap()
            .to_str()
            .expect("non-UTF8 path")
            .replace('\\', "/");
        let mut raw = Vec::new();
        File::open(path).unwrap().read_to_end(&mut raw).unwrap();
        entries.push((rel, raw));
    }

    println!("Found {} files, compressing (zstd level {})...", entries.len(), args.level);

    let n = entries.len();
    let started = Instant::now();
    let mut out = std::io::stdout();
    let (records, keyed) = pack::pack_records(
        entries,
        args.level,
        args.key.as_deref().map(|s| s.as_bytes()),
        Some(&mut |i, total, name| {
            let pct = if total > 0 { (i + 1) * 100 / total } else { 100 };
            write!(out, "\r  [{:>3}/{}] {:>3}%  {}", i + 1, total, pct, name).unwrap();
            out.flush().unwrap();
        }),
    )
    .unwrap_or_else(|e| die(&e));
    println!("\r  [{}/{}] 100%  ...done in {:.1}s", n, n, started.elapsed().as_secs_f32());

    match &keyed {
        Some((salt, k, ke)) => pack::write_v3(&records, &output_path, *salt, k, ke),
        None => pack::write_v1(&records, &output_path),
    }
}

fn cmd_info(args: &Args) {
    if args.positional.is_empty() {
        die("info requires: <file.pak>");
    }
    let pak_path = Path::new(&args.positional[0]);
    let pak_size = fs::metadata(pak_path).map(|m| m.len()).unwrap_or(0);

    let mut f = File::open(pak_path)
        .unwrap_or_else(|_| die(&format!("Failed to open '{}'", pak_path.display())));

    let mut magic = [0u8; 4];
    f.read_exact(&mut magic).unwrap();
    let version = read_u32(&mut f).unwrap();

    if magic == magic_bytes() {
        if version != VERSION_V1 {
            die(&format!("unsupported version: {}", version));
        }
        let count = read_u32(&mut f).unwrap();

        let mut rows = Vec::with_capacity(count as usize);
        for _ in 0..count {
            let nl = read_u16(&mut f).unwrap() as usize;
            let mut nb = vec![0u8; nl];
            f.read_exact(&mut nb).unwrap();
            let name = String::from_utf8(nb).unwrap();
            let _off = read_u64(&mut f).unwrap();
            let comp = read_u64(&mut f).unwrap();
            let orig = read_u64(&mut f).unwrap();
            rows.push(Row { name, comp, orig });
        }

        println!("File    : {}", pak_path.display());
        println!("Size    : {}", fmt_size(pak_size));
        println!("Format  : GPAK v1 (plain)");
        println!("Files   : {}", rows.len());
        print_rows(&rows);
    } else if version == VERSION_V2 || version == VERSION_V3 {
        let kb = args
            .key
            .as_deref()
            .unwrap_or_else(|| die("encrypted archive, requires --key"));

        if version == VERSION_V2 {
            let mut salt = [0u8; 8];
            f.read_exact(&mut salt).unwrap();
            let count = read_u32(&mut f).unwrap();
            let flags = read_u32(&mut f).unwrap();
            let (k, _) = derive_key(kb.as_bytes(), salt);
            let mut expected = magic_bytes();
            for i in 0..4 {
                expected[i] ^= k[i];
            }
            if magic != expected {
                die("wrong key");
            }
            let mut header_disk = Vec::with_capacity(24);
            header_disk.extend_from_slice(&magic);
            header_disk.extend_from_slice(&VERSION_V2.to_le_bytes());
            header_disk.extend_from_slice(&salt);
            header_disk.extend_from_slice(&count.to_le_bytes());
            header_disk.extend_from_slice(&flags.to_le_bytes());
            let entries = read_v2_index(&mut f, kb.as_bytes(), salt, &header_disk, count)
                .unwrap_or_else(|e| die(&e.message()));
            print_encrypted(&entries, &pak_path, pak_size, "GPAK v2 (encrypted, ChaCha20-Poly1305)");
        } else {
            let mut salt = [0u8; 16];
            f.read_exact(&mut salt).unwrap();
            let count_masked = read_u32(&mut f).unwrap();
            let pad = read_u32(&mut f).unwrap();
            let (k, ke) = derive_key_v3(kb.as_bytes(), salt);
            let mut expected = magic_bytes();
            for i in 0..4 {
                expected[i] ^= k[i];
            }
            if magic != expected {
                die("wrong key");
            }
            let count = count_masked ^ u32::from_le_bytes([ke[0], ke[1], ke[2], ke[3]]);
            let mut header_disk = Vec::with_capacity(32);
            header_disk.extend_from_slice(&magic);
            header_disk.extend_from_slice(&VERSION_V3.to_le_bytes());
            header_disk.extend_from_slice(&salt);
            header_disk.extend_from_slice(&count_masked.to_le_bytes());
            header_disk.extend_from_slice(&pad.to_le_bytes());
            let entries = read_v3_index(&mut f, kb.as_bytes(), salt, &header_disk, count)
                .unwrap_or_else(|e| die(&e.message()));
            print_encrypted(&entries, &pak_path, pak_size, "GPAK v3 (encrypted, ChaCha20-Poly1305)");
        }
    } else {
        die("invalid format (not GPAK)");
    }
}

fn print_encrypted(entries: &[shared::Entry], pak_path: &Path, pak_size: u64, format: &str) {
    let rows: Vec<(String, u64, u64)> = entries
        .iter()
        .map(|e| (String::from_utf8(e.name.clone()).unwrap(), e.disk, e.orig))
        .collect();

    println!("File     : {}", pak_path.display());
    println!("Size     : {}", fmt_size(pak_size));
    println!("Format   : {}", format);
    println!("Files    : {}", rows.len());
    let rows: Vec<Row> = rows
        .into_iter()
        .map(|(name, comp, orig)| Row { name, comp, orig })
        .collect();
    print_rows(&rows);
}

struct Row {
    name: String,
    comp: u64,
    orig: u64,
}

fn print_rows(rows: &[Row]) {
    println!("{:-<72}", "");
    println!("{:<44} {:>9} {:>9} {:>6}", "Name", "Original", "Stored", "Ratio");
    println!("{:-<72}", "");

    let mut total_orig = 0u64;
    let mut total_comp = 0u64;
    for r in rows {
        let ratio = r.comp as f64 / r.orig.max(1) as f64 * 100.0;
        println!(
            "{:<44} {:>9} {:>9} {:>5.0}%",
            r.name, fmt_size(r.orig), fmt_size(r.comp), ratio
        );
        total_orig += r.orig;
        total_comp += r.comp;
    }

    println!("{:-<72}", "");
    println!(
        "{:<44} {:>9} {:>9} {:>5.0}%",
        "TOTAL",
        fmt_size(total_orig),
        fmt_size(total_comp),
        total_comp as f64 / total_orig.max(1) as f64 * 100.0,
    );
    println!(
        "Savings: {:.0}%",
        (1.0 - total_comp as f64 / total_orig.max(1) as f64) * 100.0
    );
}

fn print_help() {
    println!(
        r#"vpk — asset packer (GPAK format)

COMMANDS:
  pack <folder> <output.pak> [--level 1-19] [--key <key>] [--out <folder>]
  info <file.pak> [--key <key>]

OPTIONS:
  --level, -l   zstd compression level: 1 (fast) .. 19 (max). Default: 9
  --key,   -k   Encrypt the archive (GPAK v3, ChaCha20-Poly1305)
  --out,   -o   Output folder for pack

EXAMPLES:
  vpk pack assets/ game.pak
  vpk pack assets/ game.pak --key s3cret
  vpk pack assets/ game.pak --level 19 --out dist/
  vpk info game.pak
  vpk info game.pak --key s3cret
"#
    );
}

fn main() {
    let args = Args::parse(std::env::args());

    match args.command.as_str() {
        "pack" => cmd_pack(&args),
        "info" => cmd_info(&args),
        "help" | "--help" | "-h" | "" => print_help(),
        other => {
            eprintln!("Unknown command: '{}'\n", other);
            print_help();
            std::process::exit(1);
        }
    }
}