def safe_divide(a, b):
    try:
        result = a / b
    except ZeroDivisionError:
        result = -1.0
    finally:
        return result


def read_text(path):
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def kind_of(x):
    match x:
        case 1:
            return "one"
        case _:
            return "other"