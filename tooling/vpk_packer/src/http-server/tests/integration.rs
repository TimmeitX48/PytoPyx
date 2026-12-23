//! End-to-end tests for assetsrv.dll (built as an rlib here).
//!
//! The server keeps a single process-global instance, so every test below
//! serializes behind the `SERIAL` mutex (cargo runs #[test] fns on threads
//! in parallel by default).

use std::ffi::CString;
use std::fs;
use std::io::Read;
use std::path::Path;
use std::ptr;
use std::sync::Mutex;

static SERIAL: Mutex<()> = Mutex::new(());

fn tmp_dir(tag: &str) -> std::path::PathBuf {
    let d = std::env::temp_dir().join(format!(
        "assetsrv_test_{}_{}",
        std::process::id(),
        tag
    ));
    let _ = fs::remove_dir_all(&d);
    fs::create_dir_all(&d).unwrap();
    d
}

fn build_pak(dir: &Path, pak_name: &str, entries: Vec<(String, Vec<u8>)>, key: Option<&[u8]>) {
    let out = dir.join(format!("{}.pak", pak_name));
    unvpk::pack::pack_records(entries, 9, key, None).unwrap().write(&out).unwrap();
}

struct ServerGuard {
    port: u16,
}

impl ServerGuard {
    fn start(dir: &Path, key: Option<&[u8]>, flags: u32, requested_port: u16) -> (i32, u16) {
        let cdir = CString::new(dir.to_string_lossy().as_bytes()).unwrap();
        let (kp, kl) = match key {
            Some(k) => (k.as_ptr(), k.len() as u32),
            None => (ptr::null(), 0),
        };
        let mut out_port = requested_port;
        let code = assetsrv::assetsrv_start(cdir.as_ptr(), kp, kl, flags, &mut out_port);
        (code, out_port)
    }

    fn start_ok(dir: &Path, key: Option<&[u8]>) -> ServerGuard {
        let (code, port) = Self::start(dir, key, 0, 0);
        assert_eq!(code, 0, "start failed");
        assert_ne!(port, 0, "ephemeral port must be written back");
        assert_eq!(assetsrv::assetsrv_active(), 1);
        ServerGuard { port }
    }

    fn url(&self, path: &str) -> String {
        format!("http://127.0.0.1:{}{}", self.port, path)
    }
}

impl Drop for ServerGuard {
    fn drop(&mut self) {
        assetsrv::assetsrv_stop();
        assert_eq!(assetsrv::assetsrv_active(), 0);
    }
}

fn get(url: &str) -> Result<ureq::Response, ureq::Error> {
    ureq::get(url).call()
}

fn head(url: &str) -> Result<ureq::Response, ureq::Error> {
    ureq::head(url).call()
}

fn body_bytes(r: ureq::Response) -> Vec<u8> {
    let mut v = Vec::new();
    r.into_reader().read_to_end(&mut v).unwrap();
    v
}

fn ok_text(r: ureq::Response, expect: &[u8]) {
    assert_eq!(r.status(), 200);
    assert_eq!(r.header("Content-Type").unwrap(), "text/plain; charset=utf-8");
    assert_eq!(r.header("Accept-Ranges").unwrap(), "bytes");
assert_eq!(r.header("Cache-Control").unwrap(), "no-store");
    assert_eq!(body_bytes(r), expect);
}

fn simple_corrupt(path: &Path, offset: usize) {
    use std::io::{Seek, SeekFrom, Write};
    let mut f = fs::OpenOptions::new().read(true).write(true).open(path).unwrap();
    f.seek(SeekFrom::Start(offset as u64)).unwrap();
    f.write_all(&[0xEE]).unwrap();
}

#[test]
fn lifecycle_and_version() {
    let _g = SERIAL.lock().unwrap();
    let dir = tmp_dir("lifecycle");
    build_pak(
        &dir,
        "frontend",
        vec![("frontend/main.txt".to_string(), b"hi".to_vec())],
        None,
);

    assert_eq!(assetsrv::assetsrv_version(), 0x100);
    assert_eq!(assetsrv::assetsrv_active(), 0);
    assert_eq!(assetsrv::assetsrv_error_code(), 0);

    // double start
    let guard = ServerGuard::start_ok(&dir, None);
    let again = ServerGuard::start(&dir, None, 0, 0);
    assert_eq!(again.0, -22); // ERR_RUNNING
    drop(guard);

    // idempotent stop
    assert_eq!(assetsrv::assetsrv_stop(), 0);
    assert_eq!(assetsrv::assetsrv_stop(), 0);
    assert_eq!(assetsrv::assetsrv_active(), 0);

    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn start_errors() {
    let _g = SERIAL.lock().unwrap();
    let dir = tmp_dir("start_errors");
    assert_eq!(ServerGuard::start(&dir, None, 0, 0).0, -21); // no *.pak
    let missing = dir.join("nope");
    assert_eq!(ServerGuard::start(&missing, None, 0, 0).0, -21);
    // port below 1024 is rejected
    build_pak(
        &dir,
        "frontend",
        vec![("frontend/main.txt".to_string(), b"hi".to_vec())],
        None,
    );
    assert_eq!(ServerGuard::start(&dir, None, 0, 80).0, -23); // ERR_ADDR

    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn serves_plain() {
    let _g = SERIAL.lock().unwrap();
    let dir = tmp_dir("v1");
    let payload = "hello assetsrv\n".repeat(100).into_bytes();
    build_pak(
        &dir,
        "frontend",
        vec![("frontend/main.txt".to_string(), payload.clone())],
        None,
    );
    let guard = ServerGuard::start_ok(&dir, None);

    // GET
    ok_text(get(&guard.url("/frontend/main.txt")).unwrap(), &payload);
    // HEAD: same headers, empty body
    let h = head(&guard.url("/frontend/main.txt")).unwrap();
    assert_eq!(h.status(), 200);
    assert_eq!(h.header("Content-Length").unwrap(), payload.len().to_string());
    assert_eq!(h.header("Content-Type").unwrap(), "text/plain; charset=utf-8");
    assert!(body_bytes(h).is_empty());

    // matching the exact (case-sensitive) entry
    assert!(matches!(
        get(&guard.url("/frontend/MAIN.TXT")),
        Err(ureq::Error::Status(404, _))
    ));
    // nonexistent entry in an existing stem pack
    assert!(matches!(
        get(&guard.url("/frontend/nope.txt")),
        Err(ureq::Error::Status(404, _))
    ));
    // stem with no entry at all
    assert!(matches!(
        get(&guard.url("/frontend")),
        Err(ureq::Error::Status(404, _))
    ));

// 400 on traversal / drive / double-slash / bad percent.
    // ureq's URL parser normalizes some of these away, so drive them raw.
    for bad in [
        "/frontend/../etc/passwd",
        "/frontend/%zz",
        "/frontend//x",
        "/C:/windows",
        "/frontend/x%00y",
    ] {
        let (status, _) = raw_get(guard.port, bad);
        assert_eq!(status, 400, "expected 400 for {}", bad);
    }

    // method not allowed
    let r = ureq::post(&guard.url("/frontend/main.txt")).call();
    assert!(matches!(r, Err(ureq::Error::Status(405, _))));

    drop(guard);
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn serves_encrypted() {
    let _g = SERIAL.lock().unwrap();
    let dir = tmp_dir("v2");
    let payload = vec![0u8; 8192];
    build_pak(
        &dir,
        "game",
        vec![("game/map.bin".to_string(), payload.clone())],
        Some(b"hunter2"),
    );
// wrong / missing key -> the pak cannot open -> start fails (ERR_PATH)
    assert_eq!(ServerGuard::start(&dir, None, 0, 0).0, -21);
    assert_eq!(ServerGuard::start(&dir, Some(b"wrong"), 0, 0).0, -21);
    assert_eq!(assetsrv::assetsrv_error_code(), -21);

let guard = ServerGuard::start_ok(&dir, Some(b"hunter2"));
    assert_eq!(write_bytes(&guard.url("/game/map.bin")), payload);
    drop(guard);

    // Damage the last byte, which is in the data: the entry goes 404.
    let pak = dir.join("game.pak");
    simple_corrupt(&pak, fs::metadata(&pak).unwrap().len() as usize - 1);
    let guard2 = ServerGuard::start_ok(&dir, Some(b"hunter2"));
    assert!(matches!(
        get(&guard2.url("/game/map.bin")),
        Err(ureq::Error::Status(404, _))
    ));

    drop(guard2);
    let _ = fs::remove_dir_all(&dir);
}

fn raw_get(port: u16, path: &str) -> (u16, String) {
    use std::io::{Read as _, Write as _};
    use std::net::TcpStream;
    let mut s = TcpStream::connect(("127.0.0.1", port)).unwrap();
    s.set_read_timeout(Some(std::time::Duration::from_secs(5))).unwrap();
    let req = format!(
        "GET {} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n",
        path
    );
    s.write_all(req.as_bytes()).unwrap();
    let mut buf = Vec::new();
    s.read_to_end(&mut buf).unwrap();
    let text = String::from_utf8_lossy(&buf).into_owned();
    let status = text
        .split_whitespace()
        .nth(1)
        .and_then(|x| x.parse().ok())
        .unwrap_or(0);
    (status, text)
}

fn write_bytes(url: &str) -> Vec<u8> {
    let r = get(url).unwrap();
    body_bytes(r)
}

#[test]
fn ranges_and_types() {
    let _g = SERIAL.lock().unwrap();
    let dir = tmp_dir("ranges");
    let blob: Vec<u8> = (0..1000u32).map(|i| (i % 251) as u8).collect();
    build_pak(
        &dir,
        "frontend",
        vec![
            ("frontend/data.bin".to_string(), blob.clone()),
            ("frontend/logo.png".to_string(), vec![0x89u8, 0x50, 0x4E, 0x47, 0x0D, 0x0A]),
        ],
        None,
    );
    let guard = ServerGuard::start_ok(&dir, None);
    let len = blob.len() as u64;

    // content-type mapping
    let r = get(&guard.url("/frontend/logo.png")).unwrap();
    assert_eq!(r.header("Content-Type").unwrap(), "image/png");
    let r = get(&guard.url("/frontend/data.bin")).unwrap();
    assert_eq!(r.header("Content-Type").unwrap(), "application/octet-stream");

    // closed range
    let r = ureq::get(&guard.url("/frontend/data.bin")).set("Range", "bytes=0-3").call().unwrap();
    assert_eq!(r.status(), 206);
    assert_eq!(r.header("Content-Range").unwrap(), format!("bytes 0-3/{}", len));
    assert_eq!(r.header("Content-Length").unwrap(), "4");
    assert_eq!(body_bytes(r), &blob[0..4]);

    // open range
    let r = ureq::get(&guard.url("/frontend/data.bin")).set("Range", "bytes=4-").call().unwrap();
    let got = body_bytes(r);
    assert_eq!(got.len(), 996);
    assert_eq!(&got[..4], &blob[4..8]);

    // suffix range
    let r = ureq::get(&guard.url("/frontend/data.bin")).set("Range", "bytes=-10").call().unwrap();
    let got = body_bytes(r);
    assert_eq!(got, blob[len as usize - 10..]);

    // unsatisfiable
    let err = ureq::get(&guard.url("/frontend/data.bin")).set("Range", "bytes=9999-").call();
    assert!(matches!(err, Err(ureq::Error::Status(416, _))));
    let err = ureq::get(&guard.url("/frontend/data.bin")).set("Range", "bytes=").call();
    assert!(matches!(err, Err(ureq::Error::Status(416, _))));

    // multiple ranges -> full 200
    let r = ureq::get(&guard.url("/frontend/data.bin")).set("Range", "bytes=0-3,4-7").call().unwrap();
    assert_eq!(r.status(), 200);

    // unknown unit -> full 200
    let r = ureq::get(&guard.url("/frontend/data.bin")).set("Range", "items=0-3").call().unwrap();
    assert_eq!(r.status(), 200);

    drop(guard);
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn fallback_and_case() {
    let _g = SERIAL.lock().unwrap();
    let dir = tmp_dir("fallback");
    build_pak(
        &dir,
        "a",
        vec![("common.txt".to_string(), b"A".to_vec())],
        None,
    );
    build_pak(
        &dir,
        "b",
        vec![("common.txt".to_string(), b"B".to_vec())],
        None,
    );
    build_pak(
        &dir,
        "FrontEnd",
        vec![("FrontEnd/Main.Txt".to_string(), b"C".to_vec())],
        None,
    );
    let guard = ServerGuard::start_ok(&dir, None);

    // fallback: first segment is not a stem -> exact entry searched across paks
    // paks sorted by filename: a.pak before b.pak
    let r = get(&guard.url("/common.txt")).unwrap();    assert_eq!(body_bytes(r), b"A");
    // stem-pack hit takes precedence
    assert_eq!(write_bytes(&guard.url("/frontend/Main.Txt")), b"C");
    // stem matching is case-insensitive
    assert_eq!(write_bytes(&guard.url("/FRONTEND/Main.Txt")), b"C");
    // strict entry names: wrong case inside a fallback search = 404
    assert!(matches!(
        get(&guard.url("/COMMON.TXT")),
        Err(ureq::Error::Status(404, _))
    ));

    drop(guard);
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn percent_and_concurrency() {
    let _g = SERIAL.lock().unwrap();
    let dir = tmp_dir("conc");
    let blob: Vec<u8> = (0..65536u32).map(|i| (i % 97) as u8).collect();
    build_pak(
        &dir,
        "frontend",
        vec![("frontend/main space.txt".to_string(), blob.clone())],
        None,
    );
    let guard = ServerGuard::start_ok(&dir, None);

    // percent-decoded request reaches the exact entry
    let got = write_bytes(&guard.url("/frontend/main%20space.txt"));
    assert_eq!(got, blob);
    // query string is stripped before routing
    let got = write_bytes(&guard.url("/frontend/main%20space.txt?download=1"));
    assert_eq!(got, blob);

    // 8 threads hitting GET + Range simultaneously
    let base = format!("http://127.0.0.1:{}", guard.port);
    let workers: Vec<_> = (0..8)
        .map(|_| {
            let base = base.clone();
            let blob = blob.clone();
            std::thread::spawn(move || {
                for _ in 0..10 {
                    let r = get(&format!("{}/frontend/main%20space.txt", base)).unwrap();                    assert_eq!(r.status(), 200);
                    assert_eq!(body_bytes(r), blob);
                    let r = ureq::get(&format!("{}/frontend/main%20space.txt", base))
                        .set("Range", "bytes=0-99")
                        .call()
                        .unwrap();
                    assert_eq!(r.status(), 206);
                    assert_eq!(r.header("Content-Range").unwrap(), "bytes 0-99/65536");
                }
            })
        })
        .collect();
    for w in workers {
        w.join().unwrap();
    }

    drop(guard);
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn content_types_for_web_files() {
    let _g = SERIAL.lock().unwrap();
    let dir = tmp_dir("mime");
    let types = [
        ("a.mjs", "text/javascript"),
        ("a.wasm", "application/wasm"),
        ("a.avif", "image/avif"),
        ("a.mp4", "video/mp4"),
        ("a.webm", "video/webm"),
    ];
    let entries = types.iter().map(|(n, _)| (format!("web/{}", n), b"x".to_vec())).collect();
    build_pak(&dir, "web", entries, None);
    let guard = ServerGuard::start_ok(&dir, None);
    for (name, expected) in types {
        let r = get(&guard.url(&format!("/web/{}", name))).unwrap();
        assert_eq!(r.header("Content-Type").unwrap(), expected);
    }
}

#[test]
fn large_file_is_sent_in_blocks() {
    let _g = SERIAL.lock().unwrap();
    let dir = tmp_dir("large");
    // Over the 8 MB cache limit; every 4 bytes are unique.
    let data: Vec<u8> = (0..2_500_000u32).flat_map(|i| i.to_le_bytes()).collect();
    let block = unvpk::blocks::BLOCK_SIZE;
    let files = vec![("m/v.mp4".to_string(), data.clone()), ("m/empty.txt".to_string(), Vec::new())];
    build_pak(&dir, "m", files, Some(b"k"));
    let guard = ServerGuard::start_ok(&dir, Some(b"k"));
    let url = guard.url("/m/v.mp4");

    assert!(body_bytes(get(&url).unwrap()) == data);
    let h = head(&url).unwrap();
    assert_eq!(h.header("Content-Length").unwrap(), data.len().to_string());

    let last = data.len() - 1;
    for (a, b) in [(0, 0), (5, 9), (block - 1, block), (block, 2 * block - 1), (block * 3 + 7, block * 6 + 1), (last, last), (last - block, last)] {
        let r = ureq::get(&url).set("Range", &format!("bytes={}-{}", a, b)).call().unwrap();
        assert_eq!(r.status(), 206);
        assert_eq!(r.header("Content-Range").unwrap(), format!("bytes {}-{}/{}", a, b, data.len()));
        assert_eq!(r.header("Content-Length").unwrap(), (b - a + 1).to_string());
        assert!(body_bytes(r) == data[a..=b], "{}-{}", a, b);
    }

    let r = get(&guard.url("/m/empty.txt")).unwrap();
    assert_eq!(r.status(), 200);
    assert!(body_bytes(r).is_empty());
}
