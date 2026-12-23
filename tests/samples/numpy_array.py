import numpy as np


def scale(data, factor):
    result = np.zeros(data.shape[0])
    for i in range(data.shape[0]):
        result[i] = data[i] * factor
    return result


def make_2d(n, m):
    arr = np.zeros((n, m))
    return arr
