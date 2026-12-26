# PytoPyx 2.5.0

PytoPyx can now obfuscate a Python file or a project before you compile it with Cython. The new **Python obfuscation** mode is available in the Windows GUI and on the command line.

## What changed

- Select **Obfuscate before building** for a PYD, EXE or installer to rename internal names and mask strings in memory before Cython runs. The same option is available as `pytopyx build app.py --obfuscate` and `pytopyx embed main.py --obfuscate`. This shortcut preserves module names and skips pytest.
- **Basic** renames local variables and eligible internal functions, classes and methods. Public names and function parameters are preserved by default.
- **Strings** adds reversible XOR masking for ordinary string literals. The generated module contains the key, so keep secrets out of the source.
- **Full** also renames eligible internal modules and updates their relative imports.
- Use `--whitelist App,load` to protect names used by plugins, reflection or serialization. Use `--strip` only when your program can run without docstrings.
- Standalone obfuscation compares syntax trees and runs pytest on separate copies of the project. A failing baseline, no passing tests or changed test results prevent publication of the output. The source tree stays intact.

## Try it

Choose a trusted project containing tests and an empty output folder outside the project.

```bash
pytopyx obfuscate project -o protected --level basic
```

The Windows executables run tests with the first `python.exe` on `PATH`. Activate an environment with pytest and the project's dependencies before launching PytoPyx. To skip test execution, clear **Run pytest before and after** in the GUI or pass `--no-test` on the command line.

Keep the original sources for debugging. Tracebacks can show transformed names. Test the compiled application separately, especially if it relies on dynamic imports or introspection.

## Windows x64

Extract the entire `pytopyx-2.5.0-win64.zip` archive. It includes Python 3.12, the English and Russian GUI (`pytopyx-gui.exe`) and the CLI (`pytopyx.exe`). Source obfuscation works without a C compiler. Building a `.pyd` or `.exe` requires [w64devkit](https://github.com/skeeto/w64devkit/releases/latest) or Visual Studio Build Tools with C++.

The executables are unsigned. Windows SmartScreen may display a warning.

[User guide](https://timmeitx48.github.io/) · [Руководство на русском](https://timmeitx48.github.io/ru/)
