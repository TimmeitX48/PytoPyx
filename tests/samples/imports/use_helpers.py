import helpers

from helpers import compute


def run(a, b):
    total = helpers.compute(a, b)
    return total


def run_direct(x, y):
    return compute(x, y)
