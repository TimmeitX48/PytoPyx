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

use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::time::Instant;

use unvpk::pack;
use unvpk::shared::{fmt_size, VERSION_V1};

const DEFAULT_LEVEL: i32 = 9;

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

    let files = pack::list_files(input_dir).unwrap_or_else(|e| die(&e.to_string()));
    println!("Found {} files, compressing (zstd level {})...", files.len(), args.level);

    let n = files.len();
    let started = Instant::now();
    let mut out = std::io::stdout();
    let (records, keyed) = pack::pack_files(
        &files,
        args.level,
        args.key.as_deref().map(|s| s.as_bytes()),
        Some(&mut |i, total, name| {
            let pct = if total > 0 { (i + 1) * 100 / total } else { 100 };
            write!(out, "\r  [{:>3}/{}] {:>3}%  {}", i + 1, total, pct, name).unwrap();
            out.flush().unwrap();
        }),
    )
    .unwrap_or_else(|e| die(&e.to_string()));
    println!("\r  [{}/{}] 100%  ...done in {:.1}s", n, n, started.elapsed().as_secs_f32());

    match &keyed {
        Some((salt, k, ke)) => pack::write_v3(&records, &output_path, *salt, k, ke),
        None => pack::write_v1(&records, &output_path),
    }
    .unwrap_or_else(|e| die(&format!("Failed to write '{}': {}", output_path.display(), e)));
}

fn cmd_info(args: &Args) {
    if args.positional.is_empty() {
        die("info requires: <file.pak>");
    }
    let pak_path = Path::new(&args.positional[0]);
    let pak_size = fs::metadata(pak_path).map(|m| m.len()).unwrap_or(0);

    let index = unvpk::read_index(pak_path, args.key.as_deref().map(str::as_bytes)).unwrap_or_else(|code| {
        die(&match code {
            unvpk::ERR_OPEN => format!("Failed to open '{}'", pak_path.display()),
            unvpk::ERR_BAD_MAGIC => "invalid format (not GPAK)".to_string(),
            unvpk::ERR_VERSION => "unsupported version".to_string(),
            unvpk::ERR_NEEDS_KEY => "encrypted archive, requires --key".to_string(),
            unvpk::ERR_KEY => "wrong key or modified archive".to_string(),
            unvpk::ERR_IO => "archive is truncated or unreadable".to_string(),
            other => format!("cannot read archive (code {})", other),
        })
    });

    let kind = if index.version == VERSION_V1 { "plain" } else { "encrypted, ChaCha20-Poly1305" };
    println!("File     : {}", pak_path.display());
    println!("Size     : {}", fmt_size(pak_size));
    println!("Format   : GPAK v{} ({})", index.version, kind);
    println!("Files    : {}", index.entries.len());
    let rows: Vec<Row> = index
        .entries
        .iter()
        .map(|e| Row { name: String::from_utf8_lossy(&e.name).into_owned(), comp: e.disk, orig: e.orig })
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