# PytoPyx

PytoPyx converts Python to Cython. It infers types from your code, writes an editable `.pyx` file and can build a `.pyd` module, a standalone `.exe` or an installer on Windows.

[Website](https://timmeitx48.github.io/) | [Documentation](https://github.com/TimmeitX48/PytoPyx#readme) | [FAQ](https://timmeitx48.github.io/faq/)

## Install

```
pip install pytopyx
```

There is also a version with a window that needs no Python: [download it from GitHub](https://github.com/TimmeitX48/PytoPyx/releases/latest).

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

Type hints are not required. Compiled, this function runs about 70 times faster than in Python 3.12. Other calculations with floating-point numbers gain 8 to 50 times, integer code 1.5 to 4 times, and code that mostly calls libraries gains nothing: [measurements](https://timmeitx48.github.io/faq/).

## Build

| Result | Command |
| --- | --- |
| Extension module (`.pyd`) | `pytopyx build example.py` |
| Folder with an `.exe` that runs without Python | `pytopyx embed main.py` |
| The same without a console window | `pytopyx embed main.py --windowed` |
| Installer | `pytopyx embed main.py --mode setup` |

Guides: [Python to exe](https://timmeitx48.github.io/python-to-exe/), [.py to .pyd](https://timmeitx48.github.io/py-to-pyd/).

## Requirements

- Creating a `.pyx` file needs only Python.
- `.pyd` and `.exe` builds need 64-bit Windows and a C compiler. Unpack [w64devkit](https://github.com/skeeto/w64devkit/releases/latest) to `C:\w64devkit`, or install Visual Studio Build Tools with C++. `pytopyx compilers` shows what was found.
- Installers need [Inno Setup](https://jrsoftware.org/isinfo.php): set `PYTOPYX_ISCC` to the path of `ISCC.exe`. Encrypted resources (`--pack-assets`) need extra DLLs. The GitHub download already includes both.

MIT license.
