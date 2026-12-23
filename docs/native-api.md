# unvpk.dll — API и формат

`unvpk.dll` — это read-only библиотека для чтения архивов GPAK v1 (обычный),
GPAK v2 и GPAK v3 (шифрованные, ChaCha20-Poly1305). Она предназначена для
встраивания непосредственно в игру. Экспортируются только обработчики;
«распаковка всей папки» в библиотеке не предусмотрена.

`vpk.exe` — та же логика упаковки как консольный инструмент, `vpk.dll` — то же
самое как in-process DLL (загружается через `ctypes` без дочернего процесса; см.
раздел «vpk.dll»).

## Сборка

Исходники лежат в `tooling/vpk_packer/`. Собрать все четыре файла и положить их
в `tooling/` (с `-Test` — ещё и прогнать тесты):

```
powershell -ExecutionPolicy Bypass -File tooling\vpk_packer\build.ps1
```

Скрипт убирает из бинарников локальные пути. Можно собрать и вручную командой
`cargo build --release` из `tooling/vpk_packer/`, результат будет там же в
`target/release/`:

| Файл | Назначение |
|---|---|
| `target/release/vpk.dll` | in-process упаковщик (C ABI) |
| `target/release/vpk.exe` | консольный упаковщик/инспектор |
| `target/release/unvpk.dll` | библиотека для игры |

- Только MSVC-тулчейн (`x86_64-pc-windows-msvc`).
- CRT статический (`VCRUNTIME140.dll` не нужен), это настроено в
  `.cargo/config.toml` через `target-feature=+crt-static`. Цена статики —
  примерно +89 КБ к размеру DLL (~490 КБ против ~410 КБ).
- Экспорты скрыты за ординалами (файл `unvpk.def`, фича `hide-exports`).
  Чтобы собрать DLL с именованными экспортами (удобно при отладке):
  ```
  cargo build --release --no-default-features --lib
  ```
- `panic` в DLL перехватывается (`catch_unwind`), поэтому релизный профиль
  использует unwind, а не `abort`: паника в библиотеке не должна убивать
  процесс игры.

## C ABI

Все функции — `extern "C"`, Windows x64 cdecl. Ошибки возвращаются числовым
кодом (см. таблицу ниже). Человекочитаемых строк в DLL нет.

| Ординал | Сигнатура | Успех |
|---|---|---|
| 1 | `uint64_t unvpk_open(const char* path, const uint8_t* key, uint32_t key_len, uint32_t flags)` | handle (>0) |
| 2 | `int32_t unvpk_read(uint64_t handle, const char* name, uint8_t* dst, size_t cap)` | число записанных байт |
| 3 | `int32_t unvpk_stat(uint64_t handle, const char* name, uint64_t* out_orig)` | 0 |
| 4 | `int32_t unvpk_list(uint64_t handle, void (*cb)(const char* name, void* ctx), void* ctx)` | 0 |
| 5 | `int32_t unvpk_close(uint64_t handle)` | 0 |
| 6 | `int32_t unvpk_version(void)` | `0x300` |
| 7 | `int32_t unvpk_error_code(void)` | код последней ошибки текущего потока |
| 8 | `int32_t unvpk_recombine(const uint8_t* s1, const uint8_t* s2, const uint8_t* s3, uint32_t len, uint8_t* out)` | 0 |
| 9 | `int32_t unvpk_keybuf(const uint8_t* s1, const uint8_t* s2, const uint8_t* s3, uint32_t len, uint8_t* out)` | 0 |

Назначение:

- `unvpk_open` — открыть архив. Для GPAK v2 и v3 `key` обязателен (сырые байты
  ключа, `key_len` — их число); если ключа нет — `ERR_NEEDS_KEY`. `flags`
  всегда 0. При ошибке возвращает 0, код ошибки — через `unvpk_error_code`.
- `unvpk_read` — прочитать файл по точному имени. `cap` — размер буфера;
  если реальный размер больше `cap` — `ERR_BUFFER`. Возвращает количество
  записанных байт либо отрицательный код ошибки.
- `unvpk_stat` — получить оригинальный (несжатый) размер файла.
- `unvpk_list` — вызвать `cb(name, ctx)` для каждого имени. Указатель `name`
  валиден только внутри вызова `cb`.
- `unvpk_close` — закрыть handle и освободить ресурсы.
- `unvpk_version` — старшая версия формата, поддерживаемая библиотекой (3),
  со сдвигом на 8 бит: `3 << 8 = 0x300`. Чтение GPAK v1/v2 сохраняется.
- `unvpk_recombine` — служебный экспорт механизма ключа, используемый
  совместимыми прежними модулями. Возвращает 0 при успехе.
- `unvpk_keybuf` — служебный экспорт восстановления ключа: вычисление
  выполняется целиком внутри DLL, Python получает только готовый ключ.
  Именно этот экспорт использует генератор `_pytopyx_assets`, чтобы ключ
  никогда не собирался на стороне Python. Возвращает 0 при успехе.

### Коды ошибок

| Код | Имя | Причина |
|---|---|---|
| -1 | ERR_ARG | некорректные аргументы (например, `NULL`-указатель) |
| -2 | ERR_UTF8 | имя файла не в UTF-8 |
| -3 | ERR_OPEN | не удалось открыть файл архива |
| -4 | ERR_BAD_MAGIC | не похоже на GPAK |
| -5 | ERR_VERSION | неподдерживаемая версия формата |
| -6 | ERR_NEEDS_KEY | GPAK v2/v3, а ключ не передан |
| -7 | ERR_KEY | неверный ключ / нарушена целостность (MAC или blob) |
| -8 | ERR_IO | ошибка чтения файла |
| -9 | ERR_ZSTD | не удалось распаковать (zstd) |
| -10 | ERR_NOT_FOUND | файл с таким именем не найден |
| -11 | ERR_BUFFER | буфер слишком мал |
| -12 | ERR_STALE | неизвестный (закрытый/несуществующий) handle |
| -99 | ERR_PANIC | внутренняя паника Rust |

Код ошибки — `thread_local`, его нужно читать в том же потоке, где была
ошибка. Handle потокобезопасны: чтение разными потоками разных файлов из
открытого архива сериализуется на внутреннем мьютексе.

### Пример (Python ctypes)

Экспорты скрыты за ординалами, доступ — через `GetProcAddress(h, n)`:
**LoadLibraryW/GetProcAddress должны иметь `restype = c_void_p`**, иначе 64-битный
handle обрежется до 32 бит.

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

key = (ctypes.c_ubyte * 5).from_buffer_copy(b"s3cret")
f_open = ctypes.cast(k32.GetProcAddress(h, ctypes.c_void_p(1)), OPEN)
handle = f_open(b"data.pak", key, 5, 0)
```

## Формат GPAK v1

```
HEADER    12B: magic "GPAK" (4) | version u32 = 1 | count u32
INDEX     count × ( 2B name_len | name | 8B offset | 8B disk | 8B orig )
DATA      blobs по порядку записи: zstd(payload) при disk != orig, иначе payload как есть
```

- `disk` — размер байт блоба на диске; `orig` — несжатый размер.
- Для v1 блоб — это zstd-поток сжатых данных.

## Формат GPAK v3 (с `--key`)

```
HEADER    32B: magic' (4) | version u32 = 3 | salt (16) | count' u32 | pad u32
INDEX     count × ( 2B name_len | name | 8B offset | 8B disk | 8B orig | nonce (12) )
TRAILER   16B: Poly1305 tag над header+index
DATA      blobs: ChaCha20-Poly1305 (ct||tag) от zstd(payload)
```

Криптографическая постройка (полностью в `src/unpack/shared.rs`):

```
K   = blake3("gpak/v3" || key || salt)      // 32 байта, ключ шифрования (domain-separated от v2)
Ke  = blake3::keyed_hash(K, b"index/v3")    // 32 байта, ключ обфускации индекса
magic'  = "GPAK" XOR K[0..4]                // маскировка сигнатуры
count'  = count XOR Ke[0..4]                // маскировка числа записей
INDEX   = raw_index XOR Ke, повторяющегося по кругу с позиции 0
TAG     = ChaCha20-Poly1305::seal(K, nonce=0000…00, aad = header_disk || raw_index_on_disk)
blob    = ChaCha20-Poly1305::seal(K, nonce=пер-файловый random12, aad = имя файла) над zstd(payload)
```

- `raw_index_on_disk` — именно те байты индекса, что лежат в файле (т.е. уже
  заXOR-енные), `header_disk` — ровно 32 байта заголовка как на диске.
- `offset` каждого файла отсчитывается от начала файла; для v3
  `data_base = 32 + len(index) + 16` (16 — размер trailer), блобы идут сразу
  после trailer.
- `disk_size` блоба включает 16-байтный ChaCha20-Poly1305 tag.
- Ключ — сырые байты строки `--key` (любые байты, без хеширования; длина
  произвольная). Соль (16 байт) генерируется случайно при каждой упаковке.
### Отличия от GPAK v2

- Соль 8 → 16 байт, заголовок 24 → 32 байта (добавлен `pad u32`).
- Честная domain-сепарация KDF: префикс тега `"gpak/v3"` + отдельный label
  `"index/v3"` — ключи v3 никогда не совпадут с v2 даже при том же ключе/соли.
- Маскируется не только magic, но и число записей `count`.
- `flags` убран (архив с ключом — всегда encryption; `flags` = резерв `pad`).

### Гарантии и пределы

- Целостность: любое изменение заголовка, индекса или любого блоба приводит к
  ошибке `ERR_KEY` при открытии или чтении. Подмена одного блоба на другой из
  этого же архива тоже ловится (другой nonce/aad).
- Ключ хранится внутри программы, которая читает архив: он разбит на части,
  которые собирает `unvpk_keybuf`. Это защищает от простого просмотра файлов,
  но не от того, кто готов разбирать программу. Секреты так хранить нельзя.
- Имена файлов доступны только после успешной проверки MAC индекса.

## Ограничения читателя

- Чтение одного файла требует памяти `disk_size` (включая tag); декомпрессия —
  буфер `orig`.
- Большой архив целиком в память не грузится: индекс хранится в RAM, блобы
  читаются выборочно по `seek`.

## Закрытые замечания

- В DLL нет строк нашего кода (проверяется `strings`): остаются только
  системные строки рантайма (panic/форматирование std) и константа `"GPAK"`.
- PDB/пути линкера в DLL — служебные, от нашего кода не зависят.

## vpk.dll — упаковщик (C ABI)

`vpk.dll` — in-process замена консольного `vpk.exe`: хост-приложение загружает
DLL через `ctypes` и вызывает `vpk_pack`, поэтому пакинг идёт без дочернего
процесса и даёт байт-в-байт те же архивы, что и CLI (общий writer в `pack`).
С ключом создаётся GPAK v3, без ключа — GPAK v1.

Экспорты именованные (`.def` не нужен):

| Функция | Сигнатура | Успех |
|---|---|---|
| `vpk_pack` | `int32_t vpk_pack(const char* input_dir, const char* output_pak, const uint8_t* key, uint32_t key_len, int32_t level)` | 0 |
| `vpk_error_code` | `int32_t vpk_error_code(void)` | код последней ошибки потока |
| `vpk_version` | `int32_t vpk_version(void)` | `0x300` |

- `vpk_pack` — рекурсивно обойти `input_dir` (сортировка по имени, следование
  ссылкам) и записать `output_pak`. `key == NULL` / `key_len == 0` → GPAK v1;
  иначе ключ передаётся как есть и архив собирается как GPAK v3. `level` —
  уровень zstd, диапазон `1..=19`.
- Коды ошибок: `-1 ERR_ARG`, `-2 ERR_UTF8`, `-3 ERR_DIR`, `-8 ERR_IO`,
  `-13 ERR_PACK`, `-99 ERR_PANIC`. Код thread-local — его нужно читать через
  `vpk_error_code` в том же потоке.
- Паника внутри вызова перехватывается и возвращается как `ERR_PANIC`.
- Сборка: `cargo build --release -p vpkpack` (crate `vpkpack`, lib-имя `vpk`).

## assetsrv.dll — встроенный HTTP-сервер

`assetsrv.dll` — вторая библиотека для игры: read-only HTTP-сервер, который
раздаёт файлы из GPAK-архивов в папке поверх локального интерфейса
`127.0.0.1`. Игра/веб-движок обращаются к нему обычными HTTP-запросами
`http://127.0.0.1:<port>/...` и не знают о `.pak`.

### Сборка

Собирается вместе с остальными, см. раздел «Сборка» выше.

| Файл | Назначение |
|---|---|
| `target/release/assetsrv.dll` | сервер для игры (~1.2 МБ, статический CRT) |

- Требования к DLL те же, что у `unvpk.dll`: только MSVC, `crt-static`,
  экспорты скрыты за ординалами (`assetsrv.def`), `panic=unwind`.
- Импорты: только `KERNEL32`, `bcryptprimitives`, `api-ms-win-core-synch-l1-2-0`,
  `ntdll`, `WS2_32`. Никакого `VCRUNTIME140` и никаких строк нашего кода.
- Разовая сборка всех артефактов: `cargo build --release` из `tooling/vpk_packer/` (workspace).
  Тесты: `cargo test -p assetsrv`.

### C ABI

| Ординал | Сигнатура | Успех |
|---|---|---|
| 1 | `int32_t assetsrv_start(const char* dir, const uint8_t* key, uint32_t key_len, uint32_t flags, uint16_t* out_port)` | 0 |
| 2 | `void assetsrv_stop(void)` | — |
| 3 | `int32_t assetsrv_active(void)` | 1 |
| 4 | `int32_t assetsrv_error_code(void)` | код последней ошибки текущего потока |
| 5 | `int32_t assetsrv_version(void)` | `0x100` |

- `assetsrv_start` — сканирует `dir` на `*.pak` (сортировка по имени файла),
  открывает каждый через `unvpk_open` (для v2/v3 обязателен корректный `key`;
  если хоть один архив не открывается — вся операция откатывается и старт
  не происходит), затем слушает `127.0.0.1`. `flags` всегда 0.
- `out_port` — и in, и out: если `*out_port == 0`, порт выбирается
  эфемерный и фактический записывается обратно. Запрос порта из диапазона
  `1..=1023` отклоняется (`ERR_ADDR`).
- Один процесс — один сервер: повторный вызов `assetsrv_start` без `stop`
  вернёт `ERR_RUNNING`.
- `assetsrv_stop` — останавливает сервер и закрывает все архивы; дозволяется
  вызывать, когда сервер не запущен (no-op). Конкурентные вызовы из других
  потоков сериализуются внутренним мьютексом.
- Код ошибки — `thread_local` (как в `unvpk.dll`): читается в том же потоке,
  где была ошибка.

### Коды ошибок

| Код | Имя | Причина |
|---|---|---|
| -1 | ERR_ARG | некорректные аргументы (`NULL`, ненулевые `flags`) |
| -7 | ERR_KEY | при старте к процессу присоединён отладчик |
| -20 | ERR_BIND | не удалось занять `127.0.0.1:<port>` / поднять воркеры |
| -21 | ERR_PATH | папки нет / не папка / нет `*.pak` / архив не открылся |
| -22 | ERR_RUNNING | `start` при уже запущенном сервере |
| -23 | ERR_ADDR | запрошенный порт в диапазоне `1..=1023` |
| -99 | ERR_PANIC | внутренняя паника Rust |

### HTTP-семантика

- Методы: `GET`, `HEAD` (без тела). Всё остальное — `405` с `Allow: GET, HEAD`.
- Путь нормализуется: снимаются `?query` и `#fragment`, `%xx` декодируется,
  `\` → `/`, отрезки `.`/`..` и `://` отклоняются. Некорректный URL — `400`.
- Максимальная длина URL — 8 КБ.
- `Range` (один диапазон `a-b`, `a-`, `-n`): частичный ответ `206` с
  `Content-Range`; нарушение диапазона — `416` с `Content-Range: bytes */len`;
  несколько диапазонов или неизвестная единица — ответ целиком `200`.
- Для каждого ответа: `Cache-Control: no-store`, `Accept-Ranges: bytes`,
  `Content-Type` по расширению, `HEAD` без тела. Все файлы отдаются сразу:
  блокировки/чанков нет.
- Ошибки чтения архива (битый blob, нарушенный MAC у v2/v3) — `404`.

### Отображение URL → файл

- Имя файла архива служит «приставкой» (stem): `frontend.pak` определяет
  пространство путей `/frontend/...`. Внутри пак хранятся полные имена с
  приставкой (`frontend/main.txt`), поэтому `/<stem>/<path>` — точный поиск
  по имени записи.
- Первый отрезок пути сравнивается с приставками без учёта регистра;
  остальные отрезки — с учётом регистра (имена записей точны).
- Если первый отрезок не совпал ни с одним `stem` — имя ищется как есть
  по всем архивам в порядке сортировки имён файлов (fallback).
- Голый `/stem` без файла — `404`.
- Кэш последних прочитанных файлов (до 8 записей / 8 МБ): повторные запросы
  не читают диск; модификация `.pak` на диске после кэширования не ломает
  уже отданные файлы.