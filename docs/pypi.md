# PytoPyx

PytoPyx converts Python to Cython. It infers types from your code, writes an editable `.pyx` file and can build an extension module, or a standalone `.exe` or an installer on Windows.

[Website](https://timmeitx48.github.io/) | [Documentation](https://github.com/TimmeitX48/PytoPyx#readme) | [FAQ](https://timmeitx48.github.io/faq/)

## Install

```
pip install pytopyx
```

There is also a version with a window that needs no Python: [download it from GitHub](https://github.com/TimmeitX48/PytoPyx/releases/latest).

## Speed up a module

Save a slow function as `words.py`:

```python
def count_words(text):
    words = 0
    prev = " "
    for ch in text:
        if ch.isalpha() and not prev.isalpha():
            words += 1
        prev = ch
    return words
```

Build it. The module `words.pyd` (`.so` on Linux and macOS) appears next to `words.py`:

```bash
pytopyx build words.py -o .
```

Import it as before. Python prefers the compiled module to `words.py` in the same folder:

```python
import words

print(words.__file__)  # ends with .pyd or .so
print(words.count_words("The quick brown fox"))
```

Add `--speed` to see which functions run in C, which lines stay in Python and why.

After changing `words.py`, build it again. Delete the compiled module to go back to plain Python.

## Convert Python to Cython

```
pytopyx example.py example.pyx
```

Before:

```python
def sum_indices(n):
    total = 0.0
    for i in range(n):
        total += float(i)
    return total
```

After (generated comments are left out):

```cython
def sum_indices(n):
    cdef double total
    cdef Py_ssize_t i
    total = 0.0
    for i in range(n):
        total += float(i)
    return total
```

Type hints are not required. Compiled, this function runs about 70 times faster than in Python 3.12. Typical gains for other code:

| Code | Speedup over Python 3.12 |
| --- | --- |
| Loops over numpy arrays | 100 to 560 times |
| Loops over the characters of a string | 10 to 60 times |
| Calculations with floating-point numbers | 8 to 60 times |
| Checksums, hashes and other loops over ints with known bounds | 50 to 200 times |
| Sums and products over lists of floats | 10 to 35 times |
| Other integer code | 1.5 to 4 times |
| Code that mostly works with objects or calls libraries | little or nothing |

The numpy loops are compared with the same loops in Python, not with numpy's vectorized functions. [Measurements](https://github.com/TimmeitX48/PytoPyx#speed).

## Build

| Result | Command |
| --- | --- |
| Extension module (`.pyd`, `.so` on Linux and macOS) | `pytopyx build example.py` |
| Folder with an `.exe` that runs without Python | `pytopyx embed main.py` |
| The same without a console window | `pytopyx embed main.py --windowed` |
| Installer | `pytopyx embed main.py --mode setup` |

Annotations such as `x: float` make functions in a `.pyd` faster if callers keep to them. An `.exe`, and a module built with `--exact`, always gives the same results as Python.

Guides: [Python to exe](https://timmeitx48.github.io/python-to-exe/), [.py to .pyd](https://timmeitx48.github.io/py-to-pyd/).

## Requirements

- Creating a `.pyx` file needs only Python.
- Extension modules need a C compiler: gcc or clang on Linux and macOS. `.exe` builds need 64-bit Windows.
- On Windows, unpack [w64devkit](https://github.com/skeeto/w64devkit/releases/latest) to `C:\w64devkit`, or install Visual Studio Build Tools with C++. `pytopyx compilers` shows what was found.
- Installers need [Inno Setup](https://jrsoftware.org/isinfo.php): set `PYTOPYX_ISCC` to the path of `ISCC.exe`. Encrypted resources (`--pack-assets`) need extra DLLs. The GitHub download already includes both.

MIT license.
