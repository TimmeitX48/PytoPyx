# PytoPyx 2.6.2

This release fixes wrong results for ints given in place of floats, makes calculations in `.exe` programs faster and shows which functions run in C.

## Fixed

- A function that calculates with floats could return a wrong result when several arguments were ints: `x - y` of 5 and 3 gave `2.0` instead of `2`, and very large ints could differ in the last digit. Some calls with ints now run in the ordinary code and are slower. Calls with floats are as fast as before.

## Faster

- **`.exe` programs and `--exact`.** A function with many float arguments, or one that first gives an argument another name (`h = height`), now runs in C there too. The demo ray tracer is 60 times faster than Python. In 2.6.1 it was 2.5 times faster.

## New

- **`--speed`** tells which functions run in C, which lines stay in Python and why. It works with `pytopyx example.py` and `pytopyx build example.py`. The window shows the same list after building a `.pyd` or `.pyx`.
- **Run** in the window starts the finished program or installer.

## Install

```bash
pip install --upgrade pytopyx
```

Or download `pytopyx-2.6.2-win64.zip` for Windows x64 and extract the whole archive. It contains the window (`pytopyx-gui.exe`) and the command line (`pytopyx.exe`), Python is included. Building a `.pyd` or `.exe` needs [w64devkit](https://github.com/skeeto/w64devkit/releases/latest) or Visual Studio Build Tools with C++.

The programs are not signed, so Windows SmartScreen may show a warning. SHA-256 of the archive:

```text
dd06efa2f3b05b49aa01abd9fab1bb01e6a0ae37cc418283848894f1bb03b05a
```

[User guide](https://timmeitx48.github.io/) · [Руководство на русском](https://timmeitx48.github.io/ru/)
