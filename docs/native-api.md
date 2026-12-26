# unvpk.dll: API and format

**English** · [Русский](native-api_ru.md)

`unvpk.dll` is a read-only library for GPAK v4 archives and the older versions:
v1 (not encrypted), v2 and v3 (ChaCha20-Poly1305). It is meant to be built
directly into a game. Only the functions below are exported; the library
deliberately has no "unpack the whole folder" function.

`vpk.exe` is the packer as a console tool, and `vpk.dll` is the same packer as an
in-process DLL (loaded through `ctypes`, without a child process; see
[vpk.dll](#vpkdll-the-packer-c-abi)).

## Building

The sources are in `tooling/vpk_packer/`. To build all four files and put them in
`tooling/` (add `-Test` to run the tests as well):

```
powershell -ExecutionPolicy Bypass -File tooling\vpk_packer\build.ps1
```

The script removes local paths from the binaries and builds in its own folder,
`build\target`. `aegis_vm` keeps a build key in the `target` folder, and if builds
with different flags are mixed there, `unvpk.dll` cannot run its own bytecode.
You can also build by hand with `cargo build --release` from
`tooling/vpk_packer/`; the result is in `target/release/` there:

| File | Purpose |
|---|---|
| `target/release/vpk.dll` | in-process packer (C ABI) |
| `target/release/vpk.exe` | console packer and inspector |
| `target/release/unvpk.dll` | library for the game |

- MSVC toolchain only (`x86_64-pc-windows-msvc`).
- The CRT is static (`VCRUNTIME140.dll` is not needed). This is set in
  `.cargo/config.toml` with `target-feature=+crt-static` and adds about 89 KB to
  the DLL (~490 KB instead of ~410 KB).
- Exports are available by ordinal only (the `unvpk.def` file, the `hide-exports`
  feature). To build a DLL with named exports, which is handy for debugging:
  ```
  cargo build --release --no-default-features --lib
  ```
- A `panic` inside the DLL is caught (`catch_unwind`), so the release profile uses
  unwind and not `abort`: a panic in the library must not kill the game process.

## C ABI

All functions are `extern "C"`, Windows x64 cdecl. Errors are returned as numeric
codes (see the table below). The DLL contains no human-readable messages.

| Ordinal | Signature | On success |
|---|---|---|
| 1 | `uint64_t unvpk_open(const char* path, const uint8_t* key, uint32_t key_len, uint32_t flags)` | handle (>0) |
| 2 | `int32_t unvpk_read(uint64_t handle, const char* name, uint8_t* dst, size_t cap)` | number of bytes written |
| 3 | `int32_t unvpk_stat(uint64_t handle, const char* name, uint64_t* out_orig)` | 0 |
| 4 | `int32_t unvpk_list(uint64_t handle, void (*cb)(const char* name, void* ctx), void* ctx)` | 0 |
| 5 | `int32_t unvpk_close(uint64_t handle)` | 0 |
| 6 | `int32_t unvpk_version(void)` | `0x400` |
| 7 | `int32_t unvpk_error_code(void)` | last error code of the current thread |
| 8 | `int32_t unvpk_recombine(const uint8_t* s1, const uint8_t* s2, const uint8_t* s3, uint32_t len, uint8_t* out)` | 0 |
| 9 | `int32_t unvpk_keybuf(const uint8_t* s1, const uint8_t* s2, const uint8_t* s3, uint32_t len, uint8_t* out)` | 0 |

What they do:

- `unvpk_open` opens an archive. Encrypted archives require `key` (the raw key
  bytes, `key_len` is their number); without a key the error is `ERR_NEEDS_KEY`.
  `flags` is always 0. Returns 0 on failure; get the error code from
  `unvpk_error_code`.
- `unvpk_read` reads a file by its exact name. `cap` is the buffer size; if the
  file is larger than `cap`, the error is `ERR_BUFFER`. Returns the number of bytes
  written or a negative error code.
- `unvpk_stat` returns the original (uncompressed) size of a file.
- `unvpk_list` calls `cb(name, ctx)` for every name. The `name` pointer is valid
  only during the `cb` call.
- `unvpk_close` closes the handle and frees its resources.
- `unvpk_version` returns the highest format version the library supports (4),
  shifted by 8 bits: `4 << 8 = 0x400`. GPAK v1–v3 can still be read.
- `unvpk_recombine` is an internal export of the key mechanism, used by compatible
  older modules. Returns 0 on success.
- `unvpk_keybuf` is an internal export that restores the key. The computation is
  done entirely inside the DLL, and Python receives only the finished key. The
  generated `_pytopyx_assets` module uses this export, so the key is never
  assembled on the Python side. Returns 0 on success.

### Error codes

| Code | Name | Cause |
|---|---|---|
| -1 | ERR_ARG | invalid arguments (a `NULL` pointer, for example) |
| -2 | ERR_UTF8 | the file name is not UTF-8 |
| -3 | ERR_OPEN | the archive file could not be opened |
| -4 | ERR_BAD_MAGIC | not a GPAK archive |
| -5 | ERR_VERSION | unsupported format version |
| -6 | ERR_NEEDS_KEY | the archive is encrypted and no key was given |
| -7 | ERR_KEY | wrong key or failed integrity check (MAC or blob) |
| -8 | ERR_IO | read error, truncated archive, or sizes in the index that go beyond the file |
| -9 | ERR_ZSTD | decompression failed (zstd) |
| -10 | ERR_NOT_FOUND | no file with this name |
| -11 | ERR_BUFFER | the buffer is too small |
| -12 | ERR_STALE | unknown handle (closed or never existed) |
| -14 | ERR_SIZE | a file in the archive is 2 GB or larger, or there is not enough memory |
| -99 | ERR_PANIC | internal Rust panic |

The error code is `thread_local`: read it in the thread where the error happened.
Handles are thread-safe. Threads wait for each other only while reading from disk;
decryption and decompression run in parallel.

### Example (Python ctypes)

The exports have no names, so they are looked up with `GetProcAddress(h, n)`.
**LoadLibraryW and GetProcAddress must have `restype = c_void_p`**, otherwise the
64-bit handle is cut to 32 bits.

```python
import ctypes
k32 = ctypes.windll.kernel32
k32.LoadLibraryW.argtypes = [ctypes.c_wchar_p]
k32.LoadLibraryW.restype = ctypes.c_void_p
k32.GetProcAddress.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
k32.GetProcAddress.restype = ctypes.c_void_p

h = k32.LoadLibraryW(r"path\to\unvpk.dll")
OPEN = ctypes.CFUNCTYPE(ctypes.c_uint64, ctypes.c_char_p,
                        ctypes.POINTER(ctypes.c_ubyte), ctypes.c_uint32, ctypes.c_uint32)
f_open = ctypes.cast(k32.GetProcAddress(h, ctypes.c_void_p(1)), OPEN)

secret = b"s3cret"
key = (ctypes.c_ubyte * len(secret)).from_buffer_copy(secret)
handle = f_open(b"data.pak", key, len(secret), 0)
```

## GPAK v4 format

The packer writes only v4, with or without a key.

```
HEADER    32B: "GPAK" | version u32 = 4 | flags u32 | index_len u32 | salt (16)
INDEX     count u32, then count × ( 2B name_len | name | 8B size | u32 × number of blocks )
DATA      the blocks of all files in a row, in index order
```

- A file is split into 256 KB blocks, the last one may be shorter; an empty file has
  no blocks. The number of blocks follows from `size`, the offsets from the block
  sizes.
- The `u32` of a block is its size on disk. The highest bit means that the block is
  stored uncompressed (zstd would have saved less than 3%). All other blocks are
  compressed with zstd independently of each other, so part of a file can be read
  without unpacking the rest.
- `flags`: bit 0 means the archive is encrypted. `index_len` is the size of the
  index on disk.

With a key, the index and every block are encrypted separately, and each becomes
16 bytes larger (the Poly1305 tag):

```
K      = blake3("gpak/v4" || key || salt)
INDEX  = ChaCha20-Poly1305::seal(K, nonce = FF × 12, aad = HEADER)
block  = ChaCha20-Poly1305::seal(K, nonce = file number u32 || block number u64)
```

The salt is random for every archive, so `K` never repeats and the block number is
suitable as a nonce. It also prevents blocks from being swapped. Without the key,
only the header, the index size and the total data size are visible. An archive
without a key is not protected against tampering.

## GPAK v1 format (read only)

```
HEADER    12B: magic "GPAK" (4) | version u32 = 1 | count u32
INDEX     count × ( 2B name_len | name | 8B offset | 8B disk | 8B orig )
DATA      blobs in the order they were written: zstd(payload)
```

- `disk` is the size of the blob on disk in bytes, `orig` is the uncompressed size.
- In v1 a blob is a zstd stream.

## GPAK v3 format (read only)

```
HEADER    32B: magic' (4) | version u32 = 3 | salt (16) | count' u32 | pad u32
INDEX     count × ( 2B name_len | name | 8B offset | 8B disk | 8B orig | nonce (12) )
TRAILER   16B: Poly1305 tag over header+index
DATA      blobs: ChaCha20-Poly1305 (ct||tag) of zstd(payload)
```

The cryptographic construction (all of it in `src/unpack/shared.rs`):

```
K   = blake3("gpak/v3" || key || salt)      // 32 bytes, encryption key (domain-separated from v2)
Ke  = blake3::keyed_hash(K, b"index/v3")    // 32 bytes, index obfuscation key
magic'  = "GPAK" XOR K[0..4]                // hides the signature
count'  = count XOR Ke[0..4]                // hides the number of entries
INDEX   = raw_index XOR Ke, repeated cyclically from position 0
TAG     = ChaCha20-Poly1305::seal(K, nonce=0000…00, aad = header_disk || raw_index_on_disk)
blob    = ChaCha20-Poly1305::seal(K, nonce=per-file random12, aad = file name) over zstd(payload)
```

- `raw_index_on_disk` is the index bytes exactly as they are in the file (already
  XORed), `header_disk` is exactly the 32 header bytes as on disk.
- The `offset` of every file is counted from the start of the archive. For v3
  `data_base = 32 + len(index) + 16` (16 is the trailer size), and the blobs start
  right after the trailer.
- The `disk_size` of a blob includes the 16-byte ChaCha20-Poly1305 tag.
- The key is the raw bytes of the `--key` string (any bytes, any length, not
  hashed). The 16-byte salt is generated randomly for every archive.

### Differences from GPAK v2

- The salt grew from 8 to 16 bytes and the header from 24 to 32 bytes (`pad u32` was
  added).
- Proper domain separation in the KDF: the `"gpak/v3"` prefix and a separate
  `"index/v3"` label. v3 keys never match v2 keys, even with the same key and salt.
- The number of entries `count` is hidden as well as the magic.
- `flags` was removed: an archive with a key is always encrypted, and `pad` is
  reserved.

### Guarantees and limits

- Integrity: any change to the header, index or data of an encrypted archive causes
  an error on opening or reading: `ERR_KEY`, or `ERR_IO` if the archive is truncated
  or the number of entries does not fit in the file. Replacing one blob with another
  from the same archive is detected too (different nonce/aad).
- The key is stored inside the program that reads the archive, split into parts that
  `unvpk_keybuf` puts together. This stops people from simply opening the files, but
  not someone willing to take the program apart. Do not store secrets this way.
- In v2 and v3 the index is covered by a repeating 32-byte key, so file names and
  sizes can be recovered without the key. v4 fixes this.

## Reader limits

- Files of 2 GB and larger are not supported: `unvpk_read` returns the size as
  `int32_t`. The packer rejects them with `ERR_SIZE`.
- A v4 file is read one block at a time. v1–v3 need memory for the whole compressed
  file.
- A large archive is never loaded into memory as a whole: the index is kept in RAM,
  and blobs are read selectively with `seek`.

## Strings in the binary

- The DLL contains no strings from our code (checked with `strings`), only runtime
  strings (std panic and formatting) and the constant `"GPAK"`.
- The PDB and linker paths in the DLL are service data and do not depend on our code.

## vpk.dll: the packer (C ABI)

`vpk.dll` is an in-process replacement for the `vpk.exe` console tool. The host
application loads the DLL through `ctypes` and calls `vpk_pack`, so packing needs no
child process and uses the same writer as the CLI (`pack`). It creates GPAK v4:
encrypted with a key, plain without one.

The exports are named (no `.def` needed):

| Function | Signature | On success |
|---|---|---|
| `vpk_pack` | `int32_t vpk_pack(const char* input_dir, const char* output_pak, const uint8_t* key, uint32_t key_len, int32_t level)` | 0 |
| `vpk_error_code` | `int32_t vpk_error_code(void)` | last error code of the thread |
| `vpk_version` | `int32_t vpk_version(void)` | `0x400` |

- `vpk_pack` walks `input_dir` recursively (sorted by name, following links) and
  writes `output_pak`. `key == NULL` or `key_len == 0` gives an archive without
  encryption; otherwise the key is used as is. `level` is the zstd level, `1..=19`.
- Files are compressed in parallel on all cores. If a file or folder cannot be read,
  packing stops with `ERR_IO`. The archive is written to a temporary file next to the
  target and then renamed, so an error leaves the previous archive unchanged.
- Error codes: `-1 ERR_ARG`, `-2 ERR_UTF8`, `-3 ERR_DIR`, `-8 ERR_IO`,
  `-13 ERR_PACK`, `-14 ERR_SIZE`, `-99 ERR_PANIC`. The code is thread-local: read it
  with `vpk_error_code` in the same thread.
- A panic inside the call is caught and returned as `ERR_PANIC`.
- To build: `cargo build --release -p vpkpack` (crate `vpkpack`, library name `vpk`).

## assetsrv.dll: the built-in HTTP server

`assetsrv.dll` is the second library for the game: a read-only HTTP server that
serves files from the GPAK archives in a folder on the local interface `127.0.0.1`.
The game or web engine sends ordinary HTTP requests to
`http://127.0.0.1:<port>/...` and knows nothing about `.pak` files.

### Building the server

It is built together with the rest, see [Building](#building) above.

| File | Purpose |
|---|---|
| `target/release/assetsrv.dll` | server for the game (~1.2 MB, static CRT) |

- The requirements are the same as for `unvpk.dll`: MSVC only, `crt-static`, exports
  by ordinal only (`assetsrv.def`), `panic=unwind`.
- Imports: only `KERNEL32`, `bcryptprimitives`, `api-ms-win-core-synch-l1-2-0`,
  `ntdll`, `WS2_32`. No `VCRUNTIME140` and no strings from our code.
- To build everything at once: `cargo build --release` from `tooling/vpk_packer/`
  (workspace). Tests: `cargo test -p assetsrv`.

### Server C ABI

| Ordinal | Signature | On success |
|---|---|---|
| 1 | `int32_t assetsrv_start(const char* dir, const uint8_t* key, uint32_t key_len, uint32_t flags, uint16_t* out_port)` | 0 |
| 2 | `void assetsrv_stop(void)` | — |
| 3 | `int32_t assetsrv_active(void)` | 1 |
| 4 | `int32_t assetsrv_error_code(void)` | last error code of the current thread |
| 5 | `int32_t assetsrv_version(void)` | `0x100` |

- `assetsrv_start` looks for `*.pak` files in `dir` (sorted by file name), opens each
  one with `unvpk_open` (encrypted archives need the correct `key`; if any archive
  fails to open, everything is rolled back and the server does not start), then
  listens on `127.0.0.1`. `flags` is always 0.
- `out_port` is both input and output: if `*out_port == 0`, an ephemeral port is
  chosen and the actual number is written back. Ports `1..=1023` are rejected
  (`ERR_ADDR`).
- One server per process: calling `assetsrv_start` again without `stop` returns
  `ERR_RUNNING`.
- `assetsrv_stop` stops the server and closes all archives. It may be called when the
  server is not running (no-op). Concurrent calls from other threads are serialized
  by an internal mutex.
- The error code is `thread_local`, as in `unvpk.dll`: read it in the thread where
  the error happened.

### Server error codes

| Code | Name | Cause |
|---|---|---|
| -1 | ERR_ARG | invalid arguments (`NULL`, non-zero `flags`) |
| -7 | ERR_KEY | a debugger was attached to the process at startup |
| -20 | ERR_BIND | could not bind `127.0.0.1:<port>` or start the workers |
| -21 | ERR_PATH | the folder does not exist, is not a folder, has no `*.pak`, or an archive did not open |
| -22 | ERR_RUNNING | `start` while the server is already running |
| -23 | ERR_ADDR | the requested port is in the range `1..=1023` |
| -99 | ERR_PANIC | internal Rust panic |

### HTTP semantics

- Methods: `GET` and `HEAD` (no body). Anything else gets `405` with
  `Allow: GET, HEAD`.
- The path is normalized: `?query` and `#fragment` are removed, `%xx` is decoded,
  `\` becomes `/`, and `.`/`..` segments and `://` are rejected. An invalid URL gets
  `400`.
- The maximum URL length is 8 KB.
- `Range` (a single range `a-b`, `a-`, `-n`) gives a partial `206` response with
  `Content-Range`. A range outside the file gives `416` with
  `Content-Range: bytes */len`. Several ranges or an unknown unit give the whole file
  with `200`.
- Every response has `Cache-Control: no-store`, `Accept-Ranges: bytes` and a
  `Content-Type` based on the extension; `HEAD` has no body. v4 files larger than
  8 MB are unpacked block by block while they are sent, and `Range` reads only the
  blocks it needs. Other files are unpacked as a whole.
- Archive read errors (damaged or altered data) give `404`. If a v4 file is larger
  than 8 MB and the damaged block is not the first one requested, the response is cut
  off.

### Mapping URLs to files

- The archive's file name is the prefix (stem): `frontend.pak` defines the path space
  `/frontend/...`. The pak stores full names including the prefix
  (`frontend/main.txt`), so `/<stem>/<path>` is an exact lookup by entry name.
- The first path segment is compared with the stems case-insensitively; the other
  segments are case-sensitive (entry names are exact).
- If the first segment matches no stem, the name is looked up as is in all archives,
  in file name order (fallback).
- A bare `/stem` without a file gives `404`.
- The most recently read files are cached (up to 8 entries / 8 MB): repeated requests
  do not touch the disk, and changing a `.pak` on disk after caching does not break
  files that were already served.
