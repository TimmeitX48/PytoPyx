"""Backend abstraction for PytoPyx.

The idea behind the backend seam is simple: the analysis pipeline
(parse -> infer -> generate) produces a *typed IR* (the annotation maps
from :class:`~pytopyx.models.TypeInfo` / ``FunctionInfo``) that is independent
of the final output format.  Today the only shipped backend renders Cython
``.pyx`` source.  A future Rust/PyO3 backend can reuse the very same inference
results to compile hot internal functions straight into a binary ``.pyd``
extension, giving the largest speed-up for numerically dense code paths.

By depending on an abstract :class:`Backend` rather than on the concrete
Cython generator, ``Translator`` keeps the door open to plugging in the
PyO3/maturin toolchain without changing the analysis code.

This module intentionally contains no executable hot-path logic yet; it is a
contract and a placeholder so the surrounding architecture is PyO3-ready.
"""

from __future__ import annotations

import abc
from typing import List, Optional

from .models import Annotation


class Backend(abc.ABC):
    """Abstract output backend for a translated module."""

    name: str = "abstract"

    @abc.abstractmethod
    def generate(self, source_tree, annotations: List[Annotation]) -> str:
        """Render the target representation (e.g. source text) for *tree*.

        ``source_tree`` is the parsed module ``ast`` and ``annotations`` the
        list of inferred annotations produced by the analysis pass.
        """
        raise NotImplementedError


class CythonBackend(Backend):
    """The default backend: emit annotated Cython (``.pyx``) source."""

    name = "cython"

    def __init__(self, inferencer) -> None:
        from .prover import ProvenTypes

        # The Cython output relies on proven types only.
        self._types = inferencer if isinstance(inferencer, ProvenTypes) else None

    def generate(self, source_tree, annotations: List[Annotation]) -> str:
        from .generator import PyxGenerator
        from .matching import lower_match
        from .prover import ProvenTypes

        types = self._types
        if types is None:
            source_tree = lower_match(source_tree)
            types = ProvenTypes(cross_module=False).infer(source_tree)
        return PyxGenerator(types).generate(source_tree)


class RustPyO3Backend(Backend):
    """Rust/PyO3 backend: emit a PyO3 ``lib.rs`` for the module.

    The rendered module mirrors the original Python API.  Hot functions (pure
    arithmetic over typed locals, ``range`` loops, conditionals) are compiled
    to native Rust ``#[pyfunction]`` bodies; every other function and member
    is re-exported from a verbatim ``_<stem>_slow`` copy of the module, so the
    compiled ``.pyd`` stays fully functional even when only part of the module
    is hot (see :mod:`pytopyx.rustgen` for the exact grammar).

    ``module_name`` names the Rust crate and the ``#[pymodule]`` entry;
    ``slow_name`` is the dotted name of the fallback module and defaults to
    ``'_<module_name>_slow'``.  After :meth:`generate` the ``need_slow`` flag
    tells the builder whether a ``_<stem>_slow.py`` file must be shipped.
    """

    name = "rust"

    def __init__(
        self,
        inferencer=None,
        module_name: str = "pytopyx_module",
        slow_name: "Optional[str]" = None,
    ) -> None:
        from .rustgen import RustRenderer

        self._inferencer = inferencer
        self._renderer = RustRenderer
        self._module_name = module_name
        self._slow_name = slow_name or f"_{module_name}_slow"
        self.need_slow = False

    def generate(self, source_tree, annotations: "List[Annotation]") -> str:
        renderer = self._renderer(
            self._inferencer,
            module_name=self._module_name,
            slow_name=self._slow_name,
        )
        out = renderer.render(source_tree)
        self.need_slow = renderer.need_slow
        return out


def make_backend(name: str, inferencer):
    """Factory to select a backend by name (defaults to Cython)."""
    if name == "cython":
        return CythonBackend(inferencer)
    if name in ("rust", "pyo3", "rust-pyO3"):
        return RustPyO3Backend(inferencer)
    raise ValueError(f"unknown backend: {name!r}")
