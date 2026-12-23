def outer(a):
    def inner(x):
        return x * 2
    return inner(a)


def main():
    result = 0
    for i in range(10):
        result += i
    return result
