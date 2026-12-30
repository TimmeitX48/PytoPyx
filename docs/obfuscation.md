# Python source obfuscation before Cython

[Overview](../README.md) · **English** · [Русский](obfuscation_ru.md)

Use this feature to protect intellectual property in your own code. Do not use it to
conceal malicious functionality. Choose **Python obfuscation** in the GUI or use
Python 3.9–3.13 with pytest installed for the CLI.

```bash
pytopyx project -o protected --level basic
pytopyx obfuscate app.py -o checked --level full --whitelist App,load
pytopyx build checked/app.py -o binaries --exact
```

For a single build step, select **Obfuscate before building** for a PYD, EXE or installer.
The equivalent CLI commands are

```bash
pytopyx build app.py -o binaries --exact --obfuscate
pytopyx embed main.py -o dist --obfuscate
```

The checkbox applies **strings** to project modules in memory before Cython translation.
Module names stay unchanged. No intermediate Python project is written. Use the
standalone obfuscation mode to run pytest or customize exclusions.

Start with **basic** for conservative renaming of locals and internal variables,
classes, functions and methods. Parameters, dataclass fields, decorated definitions,
literal `__all__` exports and names referenced in strings are preserved. A single
ambiguous use can reserve a name across the project. Public API changes require
`--rename-public`. Use `--whitelist` for dynamic access, plugins, serialization and external callers.

**strings** adds import-time XOR decoding of ordinary string literals. The embedded key
offers no secrecy. F-string text, annotations, match patterns and docstrings are kept.
**full** also renames eligible internal files imported via simple relative imports
such as `from ._impl import f`. Optional `--strip` removes docstrings and comments except
shebangs and encoding declarations. This changes `__doc__`.

Use an empty output directory outside the source tree. Keep the original sources for
debugging and rollback. Tracebacks show transformed names. The XOR decoder adds one line.
Every string becomes a variable of the module. A compiled module declares them in C, so
reading one is as fast as reading a literal.
Its implementation is in [string_obfuscation/xor.py](../src/pytopyx/string_obfuscation/xor.py).

Only the selected tree is processed. Imports are never followed into system or
third-party libraries. Common virtual environments, site-packages, vendor, third_party,
build, dist, caches and symlinks are skipped. Separate any other vendored code first.
Other resources and tests are copied, so review the output before distributing it.

**Run only on trusted projects.** The Windows executables use the first `python.exe`
on `PATH` for pytest. Activate your project environment before starting PytoPyx.
Pytest runs with your privileges in two temporary
copies. A single input file `app.py` uses adjacent `test_app.py`, `app_test.py` and
`conftest.py`. Select the whole project for dependencies and other tests.
No passing baseline, failures or changed test outcomes prevent publication.
Mismatches produce a diff. Use `--no-test` to explicitly skip execution.
Tests cover only exercised paths. Reflection, string identity and metadata can change.
Check compiled binaries separately after the Cython step.
