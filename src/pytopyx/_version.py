"""Single source of truth for the PyToPyX version.

Import it anywhere (CLI, package metadata, docs) so a release bumps exactly
one value.

Versioning policy: bump ``0.0.*`` for a patch, ``0.*.0`` for a minor change,
and ``x.0.0`` for a major release, every time anything user-visible changes.
"""

__version__ = "2.1.1"