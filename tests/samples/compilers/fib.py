def add(a, b):
    return a + b


def fib(n):
    total = 0
    a, b = 0, 1
    for i in range(n):
        total += a
        a, b = b, a + b
    return total