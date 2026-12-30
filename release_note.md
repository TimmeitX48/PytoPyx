# PytoPyx 2.6.0

Functions that go through a string character by character now run in C. This release also fixes several cases where a compiled module behaved differently from Python, and makes the translator and obfuscated programs faster.

## Faster

- **Strings.** A character is a number in C, so comparisons, `in "abc"`, `ord()` and methods like `isalpha()` and `isdigit()` no longer create Python strings. Loops that mostly do this run 10 to 60 times faster than Python. The type is found automatically, no annotations are needed.
- An index that a function changes, like `pos += 1` in a parser, is typed as well.
- Numbers defined once in a module and tuples from a `heapq` queue are typed in functions that work with numpy arrays.
- Translation and obfuscated strings are faster.

The [README](https://github.com/TimmeitX48/PytoPyx#speed) has a table that compares Python, PytoPyx and Cython typed by hand.

## Fixed

- `"%5s" % (x,)` padded the text on the wrong side in compiled code.
- The translator failed on some loops with `:=`.
- `ord()` of a string with more than one character raised `ValueError` instead of `TypeError`.
- `sizeof` from `ctypes` returned the size of a pointer in compiled code.
- `embed` deleted every `.exe` in the output folder. Now it deletes only the programs its previous build made, and only after a successful build.
- `def f[T](x: T)` and `def f(a=K, K=K)` compile.
- `pytopyx install` respects the Python versions a package supports, picks the newest version and installs only the package from a source archive, without its tests and docs.

## Linux and macOS

`pytopyx build` now makes extension modules (`.so`) with gcc or clang. Building `.exe` files and installers still needs Windows.

## Other changes

- New demos: Vortex (particles), Lunar Silk (cloth) and Afterglow (ray tracing).
- The command reference and the obfuscation guide moved from the README to `docs`.

## Install

```bash
pip install --upgrade pytopyx
```

Or download `pytopyx-2.6.0-win64.zip` for Windows x64 and extract the whole archive. It contains the window (`pytopyx-gui.exe`) and the command line (`pytopyx.exe`), Python is included. Building a `.pyd` or `.exe` needs [w64devkit](https://github.com/skeeto/w64devkit/releases/latest) or Visual Studio Build Tools with C++.

The programs are not signed, so Windows SmartScreen may show a warning. SHA-256 of the archive:

```text
eff55dc554c55ec00a93fee200fa00b82b030ab45fbc847af64e609363b7d345
```

[User guide](https://timmeitx48.github.io/) · [Руководство на русском](https://timmeitx48.github.io/ru/)
