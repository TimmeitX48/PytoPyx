"""Micro-benchmarks for the translation pipeline.

Each function is written in the idiomatic style PytoPyx can speed up: index
loops over typed numpy arrays, accumulators, and element-wise math.  Run with
``tooling/bench.py`` which translates, builds a native module and reports the
speedup ratio versus plain CPython.  Numbers are informational (no assertions).
"""

import numpy as np

WINDOW = 3
SIZE = 200_000


def dot_product(u, v):
    acc = 0.0
    for i in range(len(u)):
        acc = acc + u[i] * v[i]
    return acc


def smoothing(x):
    n = len(x)
    out = np.zeros(n)
    for i in range(n):
        total = 0.0
        for j in range(WINDOW):
            total += x[(i + j) % n]
        out[i] = total / WINDOW
    return out


def frobenius_norm(m):
    total = 0.0
    for i in range(m.shape[0]):
        for j in range(m.shape[1]):
            total += m[i, j] * m[i, j]
    return total ** 0.5


def count_words(text):
    words = 0
    prev = " "
    for ch in text:
        if ch.isalpha() and not prev.isalpha():
            words += 1
        prev = ch
    return words


def crc32(data):
    crc = 0xFFFFFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = crc >> 1 ^ 0xEDB88320 if crc & 1 else crc >> 1
    return crc ^ 0xFFFFFFFF


def list_dot(a, b):
    total = 0.0
    for i in range(len(a)):
        total += a[i] * b[i]
    return total


def build_inputs():
    rng = np.random.default_rng(7)
    u = rng.random(SIZE)
    v = rng.random(SIZE)
    m = rng.random((400, 400))
    return u, v, m