"""Reversible XOR masking of literals. The generated module contains its key."""

import secrets
from typing import Iterable


def decoder_assignment(name: str, values: Iterable[str]) -> str:
    """Build one self-contained line that decodes the literals in index order."""
    key = secrets.randbelow(255) + 1
    table = [
        bytes(b ^ key for b in value.encode("utf8", "surrogatepass")).hex()
        for value in values
    ]
    return (
        f"{name} = (lambda data: tuple(bytes(b ^ {key} for b in bytes.fromhex(s))"
        f".decode('utf8', 'surrogatepass') for s in data))({table!r})"
    )
