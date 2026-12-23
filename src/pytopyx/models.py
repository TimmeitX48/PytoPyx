"""Shared data model for PyToPyx.

Holds the small dataclasses that flow between the ``TypeInferencer`` and the
``PyxGenerator``. Keeping them in a dedicated module avoids circular imports
between the two visitors.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


@dataclass
class TypeInfo:
    """The outcome of type inference for a single symbol."""

    #: Cython type name, e.g. "int", "double", "str", "double[:]".
    cython_type: Optional[str] = None
    #: Short human-readable reason used for the CLI report and the
    #: "# inferred: ..." comment in the generated .pyx file.
    reason: str = ""
    #: What kind of symbol this is. One of: "var", "arg", "ret".
    kind: str = "var"
    #: Whether the type was still being inferred when this record was written.
    #: Used for function arguments / return values discovered during the pass.
    tentative: bool = False


@dataclass
class Annotation:
    """A single annotation that was applied by the translator.

    Used both for the CLI summary and (through the generator) for the
    ``# inferred: <type> (<reason>)`` comments emitted into the .pyx source.
    """

    #: The annotated symbol / function name.
    name: str
    #: The Cython type that was applied.
    cython_type: str
    #: Why the type was chosen.
    reason: str
    #: The enclosing scope ("<module>" for module level, else a function name).
    scope: str = "<module>"
    #: One of "cdef", "cpdef", "arg", "ret", "loop_var".
    kind: str = "cdef"


@dataclass
class ClassInfo:
    """Inference result for a single ``class`` definition.

    Determines whether a class is eligible to be emitted as a Cython
    ``cdef class`` (a zero-base class whose ``self.<attr>`` assignments are all
    statically typed).  When not eligible the generator falls back to a plain
    Python ``class``.
    """

    #: name of the class
    name: str = ""
    #: typed instance attributes: attr name -> Cython type, gathered from
    #: ``self.<attr> = <typed value>`` assignments inside methods.
    attrs: dict = field(default_factory=dict)
    #: reasons for each typed attribute, attr name -> reason string.
    attr_reasons: dict = field(default_factory=dict)
    #: True if the class may be emitted as a ``cdef class``.
    eligible: bool = False
    #: Why the class is (or is not) eligible.
    reason: str = ""


@dataclass
class FunctionInfo:
    """Inference result for a single function definition."""

    #: Inferred Cython type of each argument, keyed by argument name.
    arg_types: dict = field(default_factory=dict)
    #: Inferred Cython return type, or None if unknown.
    return_type: Optional[str] = None
    #: True if the function is only referenced from other functions (never
    #: called at module scope / from Python-facing code) -> eligible for cdef.
    internal_only: bool = True
    #: True if a nested function (defined inside another function).
    is_nested: bool = False
    #: Reason string collector describing how arg/return types were decided.
    reasons: list = field(default_factory=list)
