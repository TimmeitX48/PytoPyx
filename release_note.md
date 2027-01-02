# PytoPyx 2.6.1

Checksums, hashes and sums over lists of floats now run in C. This release also fixes a wrong result on Windows, `match` statements that did not compile and the loss of a library when its upgrade failed.

## Faster

- **Integers with known bounds.** Bit operations and remainders such as `& 0xffffffff` and `% 65521` tell how large a number can get, so the calculation stays in C. Checksums, hashes and random number generators run 50 to 200 times faster than Python.
- **`bytes` in arguments.** An element of `bytes` is a number in C.
- **Lists of floats in arguments.** Sums and dot products run 10 to 35 times faster. If an element is not a `float`, the function starts over in the ordinary code, so the result is the same as in Python.

No annotations are needed. The [README](https://github.com/TimmeitX48/PytoPyx#speed) has the measurements.

## Fixed

- On Windows `ord(c) * 100000` and similar products gave a wrong number in compiled code.
- Cython failed on some `match` statements. They are now translated to `if` and `elif`.
- A failed upgrade of a library in `pytopyx install` deleted the installed version. Now it stays in place.
- `pytopyx install` evaluates the conditions of dependencies as PEP 508 defines them and skips versions withdrawn from PyPI.
- `pytopyx a.py -o a.pyx` started the obfuscation instead of the translation.
- A missing file or a syntax error is reported in one line, without a traceback.
- Reading a variable after `del` gives an explanation instead of Cython's message.
- `"a" + "b"` as the first statement of a function no longer becomes its docstring.
- Programs built with `--assets-mode extract` delete the extracted files when they end.

## Other changes

- The build cache is cleaned once a day and kept below 1 GB. `pytopyx clean-cache` deletes it.

## Install

```bash
pip install --upgrade pytopyx
```

Or download `pytopyx-2.6.1-win64.zip` for Windows x64 and extract the whole archive. It contains the window (`pytopyx-gui.exe`) and the command line (`pytopyx.exe`), Python is included. Building a `.pyd` or `.exe` needs [w64devkit](https://github.com/skeeto/w64devkit/releases/latest) or Visual Studio Build Tools with C++.

The programs are not signed, so Windows SmartScreen may show a warning. SHA-256 of the archive:

```text
2fe21bb5dfef75f1d94634ef59cb68340de278bbd34ae4dc9e2201c3de0753c5
```

[User guide](https://timmeitx48.github.io/) · [Руководство на русском](https://timmeitx48.github.io/ru/)
