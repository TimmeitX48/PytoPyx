"""Internals of :mod:`pytopyx.compilers.embed_build`, split by concern.

The public entry point (:func:`~pytopyx.compilers.embed.build.build_embed`)
and the shared ``_build_embed`` orchestration live in
:mod:`pytopyx.compilers.embed.build`; the smaller helpers are grouped here by
stage so the orchestrator stays readable:

* :mod:`~pytopyx.compilers.embed.cc`  — Cython/``gcc -c``/link helpers,
* :mod:`~pytopyx.compilers.embed.libs` — ``_libs/`` ship plan + package data,
* :mod:`~pytopyx.compilers.embed.pack` — ``--pack-assets`` GPAK packing,
* :mod:`~pytopyx.compilers.embed.bootstrap` — generated bootstrap/installer,
* :mod:`~pytopyx.compilers.embed.assets_module` — ``_pytopyx_assets`` runtime.

The old single-file module (``embed_build.py``) is kept as a thin
re-exporting facade so imports do not change.
"""

from .build import build_embed, _build_embed

__all__ = ["build_embed", "_build_embed"]