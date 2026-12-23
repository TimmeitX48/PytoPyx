def scale(value, factor=2):
    return value * factor


async def load():
    return 1


def half(n):
    return n / 2


total: int = 0
ratio: float = 1.5


def pos(a, /, b=1):
    return a + b


def kw(*, scale=3):
    return scale * 2


def power(a, b):
    return a ** b