//! assetsrv — embedded read-only HTTP server for GPAK packs.
//!
//! Serves files from `*.pak` archives found in a directory over loopback
//! (`127.0.0.1`) HTTP. Exposed to C callers through ordinal-only exports
//! (see assetsrv.def). The server deliberately carries no human-readable
//! strings: every failure is a numeric error code reported via
//! `assetsrv_error_code` or the export's negative return value.
//!
//! Error codes (assetsrv extends the unvpk table):
//!   -1  ERR_ARG      bad argument (null pointer, unsupported flags)
//!   -7  ERR_KEY      environment refused: debugger attached at start
//!   -20 ERR_BIND     failed to bind 127.0.0.1 / spawn workers
//!   -21 ERR_PATH     directory missing / not a dir / no *.pak / open failed
//!   -22 ERR_RUNNING  start called while already running
//!   -23 ERR_ADDR     requested port in 1..=1023
//!   -99 ERR_PANIC    unexpected panic while handling the call

use std::cell::Cell;
use std::collections::{HashMap, VecDeque};
use std::ffi::{CStr, CString};
use std::fs;
use std::io::{self, Cursor, Read};
use std::os::raw::c_char;
use std::path::{Path, PathBuf};
use std::ptr;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::{self, JoinHandle};
use std::time::Duration;

use unvpk::blocks::BLOCK_SIZE;
use unvpk::ArchiveFile;

use teeny_http::{Header, Method, Request, Response, Server, StatusCode};

mod range;
mod router;

use range::RangeSpec;
use router::normalize;

// ---- error codes (assetsrv slice of the shared -1..-99 table) ----
const ERR_ARG: i32 = -1;
const ERR_KEY: i32 = -7;
const ERR_PANIC: i32 = -99;
const ERR_BIND: i32 = -20;
const ERR_PATH: i32 = -21;
const ERR_RUNNING: i32 = -22;
const ERR_ADDR: i32 = -23;

const API_VERSION: u32 = 0x100;

const POLL_MS: u64 = 50;
const MAX_WORKERS: usize = 8;

const CACHE_MAX_ENTRIES: usize = 8;
const CACHE_MAX_BYTES: usize = 8 * 1024 * 1024;
const MAX_BLOB_BYTES: usize = 512 * 1024 * 1024;

#[cfg(windows)]
#[link(name = "Kernel32")]
extern "system" {
    fn IsDebuggerPresent() -> i32;
}

struct Pak {
    stem: String,
    lstem: String,
    handle: u64,
}

struct Ctx {
    paks: Vec<Pak>,
    cache: Mutex<Cache>,
}

struct ServerCore {
    server: Arc<Server>,
    stop: Arc<AtomicBool>,
    ctx: Arc<Ctx>,
    workers: Vec<JoinHandle<()>>,
}

static STATE: Mutex<Option<ServerCore>> = Mutex::new(None);

thread_local! {
    static LAST_ERR: Cell<i32> = const { Cell::new(0) };
}

fn set_code(code: i32) {
    LAST_ERR.with(|c| c.set(code));
}

// ---------- response helpers ----------

fn hdr(field: &'static str, value: &str) -> Header {
    Header::from_bytes(field.as_bytes(), value.as_bytes()).expect("header")
}

type Body = Box<dyn Read>;

fn build(status: StatusCode, headers: Vec<Header>, body: Body, len: usize, head: bool) -> Response<Body> {
    let reader = if head { Box::new(io::empty()) } else { body };
    // data_length drives an explicit Content-Length header; the huge chunked
    // threshold keeps tiny-http on identity transfer (no Transfer-Encoding).
    Response::new(status, headers, reader, Some(len), None).with_chunked_threshold(usize::MAX)
}

fn text(status: StatusCode, msg: &'static str, extra: Vec<Header>, head: bool) -> Response<Body> {
    let body = format!("{}\r\n", msg).into_bytes();
    let mut headers = vec![
        hdr("Content-Type", "text/plain; charset=utf-8"),
        hdr("Cache-Control", "no-store"),
    ];
    headers.extend(extra);
    let len = body.len();
    build(status, headers, Box::new(Cursor::new(body)), len, head)
}

fn content_type(name: &str) -> &'static str {
    match Path::new(name).extension().and_then(|e| e.to_str()).unwrap_or("").to_ascii_lowercase().as_str() {
        "png" => "image/png",
        "jpg" | "jpeg" => "image/jpeg",
        "gif" => "image/gif",
        "webp" => "image/webp",
        "avif" => "image/avif",
        "svg" => "image/svg+xml",
        "ico" => "image/x-icon",
        "bmp" => "image/bmp",
        "json" | "map" => "application/json",
        "wasm" => "application/wasm",
        "js" | "mjs" => "text/javascript",
        "css" => "text/css",
        "html" | "htm" => "text/html; charset=utf-8",
        "txt" | "log" | "lua" => "text/plain; charset=utf-8",
        "xml" => "application/xml",
        "ttf" => "font/ttf",
        "otf" => "font/otf",
        "woff" => "font/woff",
        "woff2" => "font/woff2",
        "mp3" => "audio/mpeg",
        "ogg" => "audio/ogg",
        "wav" => "audio/wav",
        "flac" => "audio/flac",
        "mp4" => "video/mp4",
        "webm" => "video/webm",
        _ => "application/octet-stream",
    }
}

// ---------- LRU cache (v1: whole-file entries) ----------

struct Cache {
    map: HashMap<(String, String), Vec<u8>>,
    order: VecDeque<(String, String)>,
    bytes: usize,
}

impl Cache {
    fn new() -> Self {
        Cache { map: HashMap::new(), order: VecDeque::new(), bytes: 0 }
    }

    fn get(&mut self, key: &(String, String)) -> Option<Vec<u8>> {
        if let Some(pos) = self.order.iter().position(|k| k == key) {
            let k = self.order.remove(pos).unwrap();
            self.order.push_back(k);
            return self.map.get(key).cloned();
        }
        None
    }

    fn put(&mut self, key: (String, String), value: Vec<u8>) {
        let len = value.len();
        if len > CACHE_MAX_BYTES {
            return; // too big to ever fit the budget: do not cache
        }
        if let Some(existing) = self.map.get_mut(&key) {
            self.bytes = self.bytes.saturating_sub(existing.len()) + len;
            *existing = value;
            return;
        }
        while self.bytes + len > CACHE_MAX_BYTES || self.order.len() >= CACHE_MAX_ENTRIES {
            match self.order.pop_front() {
                Some(old) => {
                    if let Some(v) = self.map.remove(&old) {
                        self.bytes = self.bytes.saturating_sub(v.len());
                    }
                }
                None => break,
            }
        }
        self.bytes += len;
        self.map.insert(key.clone(), value);
        self.order.push_back(key);
    }
}

// ---------- data access ----------

enum Data {
    Whole(Vec<u8>),
    /// Too large for the cache: unpacked block by block while it is sent.
    Blocks(ArchiveFile),
}

impl Data {
    fn len(&self) -> u64 {
        match self {
            Data::Whole(v) => v.len() as u64,
            Data::Blocks(f) => f.size(),
        }
    }

    /// Bytes `start..end`; fails if the first of them cannot be read.
    fn body(self, start: u64, end: u64) -> io::Result<Body> {
        Ok(match self {
            Data::Whole(v) => {
                let mut c = Cursor::new(v);
                c.set_position(start);
                Box::new(c.take(end - start))
            }
            Data::Blocks(file) => {
                let mut r = BlockReader { file, pos: start, end, block: Cursor::new(Vec::new()) };
                r.next_block()?;
                Box::new(r)
            }
        })
    }
}

struct BlockReader {
    file: ArchiveFile,
    pos: u64,
    end: u64,
    block: Cursor<Vec<u8>>,
}

impl BlockReader {
    fn next_block(&mut self) -> io::Result<()> {
        let size = BLOCK_SIZE as u64;
        let start = self.pos % size;
        let mut data = self.file.read_block((self.pos / size) as usize).map_err(|_| io::Error::from(io::ErrorKind::InvalidData))?;
        data.truncate((self.end - self.pos + start).min(size) as usize);
        self.pos += data.len() as u64 - start;
        self.block = Cursor::new(data);
        self.block.set_position(start);
        Ok(())
    }
}

impl Read for BlockReader {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        let n = self.block.read(buf)?;
        if n > 0 || buf.is_empty() || self.pos >= self.end {
            return Ok(n);
        }
        self.next_block()?;
        self.block.read(buf)
    }
}

fn fetch(ctx: &Ctx, pak: &Pak, entry: &str) -> Result<Data, ()> {
    let key = (pak.stem.clone(), entry.to_string());
    if let Some(data) = { ctx.cache.lock().unwrap_or_else(|p| p.into_inner()).get(&key) } {
        return Ok(Data::Whole(data));
    }
    let file = ArchiveFile::open(pak.handle, entry.as_bytes()).map_err(|_| ())?;
    if file.has_blocks() && file.size() > CACHE_MAX_BYTES as u64 {
        return Ok(Data::Blocks(file));
    }
    let name = CString::new(entry).map_err(|_| ())?;
    let orig = file.size();
    if orig > MAX_BLOB_BYTES as u64 {
        return Err(());
    }
    let mut buf = vec![0u8; orig as usize];
    let n = unvpk::unvpk_read(pak.handle, name.as_ptr(), buf.as_mut_ptr(), buf.len());
    if n < 0 {
        return Err(());
    }
    buf.truncate(n as usize);
    ctx.cache.lock().unwrap_or_else(|p| p.into_inner()).put(key, buf.clone());
    Ok(Data::Whole(buf))
}

// ---------- HTTP handling ----------

fn worker_loop(server: &Arc<Server>, ctx: &Arc<Ctx>, stop: &AtomicBool) {
    while !stop.load(Ordering::Relaxed) {
        let req = match server.recv_timeout(Duration::from_millis(POLL_MS)) {
            Ok(Some(r)) => r,
            Ok(None) => continue,
            Err(_) => break,
        };
        let method = req.method().clone();
        let url = req.url().to_string();
        let _ = respond(req, ctx, &url, method);
    }
}

fn respond(req: Request, ctx: &Ctx, url: &str, method: Method) -> io::Result<()> {
    let head = matches!(method, Method::Head);
    if !(head || matches!(method, Method::Get)) {
        return req.respond(text(
            StatusCode(405),
            "Method Not Allowed",
            vec![hdr("Allow", "GET, HEAD")],
            head,
        ));
    }

    let segs = match normalize(url) {
        Ok(s) => s,
        Err(()) => return req.respond(text(StatusCode(400), "Bad Request", Vec::new(), head)),
    };

    let first_lower = segs[0].to_lowercase();
    let fixed = ctx.paks.iter().position(|p| p.lstem == first_lower);
    let entry = match fixed {
        Some(idx) => {
            if segs.len() == 1 {
                return req.respond(text(StatusCode(404), "Not Found", Vec::new(), head));
            }
            // dispatch on the (case-insensitive) stem, but reference the entry
            // by the archive's canonical stem name — entry names stay exact.
            format!("{}/{}", ctx.paks[idx].stem, segs[1..].join("/"))
        }
        None => segs.join("/"),
    };

    let data = match fixed {
        Some(idx) => match fetch(ctx, &ctx.paks[idx], &entry) {
            Ok(d) => d,
            Err(()) => return req.respond(text(StatusCode(404), "Not Found", Vec::new(), head)),
        },
        None => {
            // fallback: search the exact entry across all paks, in scan order
            let mut hit = None;
            for p in &ctx.paks {
                if let Ok(d) = fetch(ctx, p, &entry) {
                    hit = Some(d);
                    break;
                }
            }
            match hit {
                Some(d) => d,
                None => return req.respond(text(StatusCode(404), "Not Found", Vec::new(), head)),
            }
        }
    };

    let range = req
        .headers()
        .iter()
        .find(|h| h.field.equiv("Range"))
        .map(|h| h.value.as_str().to_string());

    let len = data.len();
    let spec = match &range {
        Some(v) => range::parse_range(v, len),
        None => RangeSpec::Whole,
    };

    let (status, start, end) = match spec {
        RangeSpec::Whole | RangeSpec::Multiple => (200, 0, len),
        RangeSpec::Slice(a, b) => (206, a, b + 1),
        RangeSpec::Unsatisfiable => {
            let cl = format!("bytes */{}", len);
            return req.respond(text(
                StatusCode(416),
                "Range Not Satisfiable",
                vec![hdr("Content-Range", &cl)],
                head,
            ));
        }
    };

    let mut headers = vec![
        hdr("Content-Type", content_type(&entry)),
        hdr("Accept-Ranges", "bytes"),
        hdr("Cache-Control", "no-store"),
    ];
    if status == 206 {
        headers.push(hdr("Content-Range", &format!("bytes {}-{}/{}", start, end - 1, len)));
    }
    match data.body(start, end) {
        Ok(body) => req.respond(build(StatusCode(status), headers, body, (end - start) as usize, head)),
        Err(_) => req.respond(text(StatusCode(404), "Not Found", Vec::new(), head)),
    }
}

// ---------- lifecycle ----------

fn close_paks(ctx: &Ctx) {
    for p in &ctx.paks {
        let _ = unvpk::unvpk_close(p.handle);
    }
}

fn scan_and_open(dir: &Path, key: Option<&[u8]>, key_len: u32) -> Result<Vec<Pak>, i32> {
    let mut paths: Vec<PathBuf> = Vec::new();
    for entry in fs::read_dir(dir).map_err(|_| ERR_PATH)? {
        let entry = entry.map_err(|_| ERR_PATH)?;
        let p = entry.path();
        if p.is_file()
            && p.extension().map(|x| x.eq_ignore_ascii_case("pak")).unwrap_or(false)
        {
            paths.push(p);
        }
    }
    if paths.is_empty() {
        return Err(ERR_PATH);
    }
    paths.sort();

    let mut paks = Vec::with_capacity(paths.len());
    for p in paths {
        let stem = p
            .file_stem()
            .map(|s| s.to_string_lossy().into_owned())
            .unwrap_or_default();
        let cpath = match p.to_str().map(CString::new) {
            Some(Ok(c)) => c,
            _ => return Err(ERR_PATH),
        };
        let handle = unvpk::unvpk_open(
            cpath.as_ptr(),
            key.map(|k| k.as_ptr()).unwrap_or(ptr::null()),
            key_len,
            0,
        );
        if handle == 0 {
            return Err(ERR_PATH);
        }
        paks.push(Pak { stem: stem.clone(), lstem: stem.to_lowercase(), handle });
    }
    Ok(paks)
}

fn start_inner(
    dir: *const c_char,
    key: *const u8,
    key_len: u32,
    flags: u32,
    out_port: *mut u16,
) -> Result<(), i32> {
    if flags != 0 || dir.is_null() || out_port.is_null() {
        return Err(ERR_ARG);
    }
    let dir_c = unsafe { CStr::from_ptr(dir) };
    let dir_path = String::from_utf8_lossy(dir_c.to_bytes()).into_owned();
    let dir = Path::new(&dir_path);
    if !dir.is_dir() {
        return Err(ERR_PATH);
    }

    let key_opt = if key.is_null() { None } else { Some(unsafe { std::slice::from_raw_parts(key, key_len as usize) }) };

    let requested = unsafe { ptr::read_unaligned(out_port) };
    if requested != 0 && (requested as u32) < 1024 {
        return Err(ERR_ADDR);
    }

    // anti-debug (anti-emulator deliberately not implemented)
    if unsafe { IsDebuggerPresent() } != 0 {
        return Err(ERR_KEY);
    }

    {
        let mut guard = STATE.lock().unwrap_or_else(|p| p.into_inner());
        if guard.is_some() {
            return Err(ERR_RUNNING);
        }

        let mut paks = match scan_and_open(&dir, key_opt, key_len) {
            Ok(p) => p,
            Err(code) => return Err(code),
        };

        let bind_addr = if requested == 0 {
            "127.0.0.1:0".to_string()
        } else {
            format!("127.0.0.1:{}", requested)
        };
        let server = match Server::http(bind_addr.as_str()) {
            Ok(s) => s,
            Err(_) => {
                for p in &paks {
                    let _ = unvpk::unvpk_close(p.handle);
                }
                return Err(ERR_BIND);
            }
        };

        let ctx = Arc::new(Ctx { paks: std::mem::take(&mut paks), cache: Mutex::new(Cache::new()) });
        let server = Arc::new(server);
        let stop = Arc::new(AtomicBool::new(false));

        let n_threads = thread::available_parallelism()
            .map(|n| n.get())
            .unwrap_or(4)
            .clamp(1, MAX_WORKERS);
        let mut workers = Vec::with_capacity(n_threads);
        for _ in 0..n_threads {
            let s = Arc::clone(&server);
            let c = Arc::clone(&ctx);
            let st = Arc::clone(&stop);
            match thread::Builder::new()
                .name("assetsrv-worker".into())
                .spawn(move || worker_loop(&s, &c, &st))
            {
                Ok(h) => workers.push(h),
                Err(_) => {
                    stop.store(true, Ordering::SeqCst);
                    for h in workers {
                        let _ = h.join();
                    }
                    close_paks(&ctx);
                    return Err(ERR_BIND);
                }
            }
        }

        *guard = Some(ServerCore { server, stop, ctx, workers });
    }

    let port = {
        let guard = STATE.lock().unwrap_or_else(|p| p.into_inner());
        let core = guard.as_ref().ok_or(ERR_PANIC)?;
        core.server.server_addr().to_ip().map(|sa| sa.port()).unwrap_or(0)
    };
    unsafe { ptr::write_unaligned(out_port, port as u16) };
    Ok(())
}

fn stop_inner() -> Result<(), i32> {
    let mut guard = STATE.lock().unwrap_or_else(|p| p.into_inner());
    let core = match guard.take() {
        Some(c) => c,
        None => return Ok(()), // idempotent
    };
    let ServerCore { server, stop, ctx, workers } = core;
    stop.store(true, Ordering::SeqCst);
    for h in workers {
        let _ = h.join();
    }
    close_paks(&ctx);
    drop(ctx);
    drop(server); // last Arc<Server> released -> the listening socket closes
    Ok(())
}

fn active_inner() -> i32 {
    match STATE.lock() {
        Ok(guard) => u8::from(guard.is_some()) as i32,
        Err(_) => 1,
    }
}

// ---------- C ABI exports (ordinal-only, see assetsrv.def) ----------

#[no_mangle]
pub extern "C" fn assetsrv_start(
    dir: *const c_char,
    key: *const u8,
    key_len: u32,
    flags: u32,
    out_port: *mut u16,
) -> i32 {
    match catch_panic(|| start_inner(dir, key, key_len, flags, out_port)) {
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

#[no_mangle]
pub extern "C" fn assetsrv_stop() -> i32 {
    match catch_panic(stop_inner) {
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

#[no_mangle]
pub extern "C" fn assetsrv_active() -> i32 {
    active_inner()
}

#[no_mangle]
pub extern "C" fn assetsrv_error_code() -> i32 {
    LAST_ERR.with(|c| c.get())
}

#[no_mangle]
pub extern "C" fn assetsrv_version() -> u32 {
    API_VERSION
}

fn catch_panic<F: FnOnce() -> Result<(), i32>>(f: F) -> std::thread::Result<Result<(), i32>> {
    std::panic::catch_unwind(std::panic::AssertUnwindSafe(f))
}