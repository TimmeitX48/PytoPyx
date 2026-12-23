from numpy import zeros, ones

import numpy as np


def direct_zeros(n):
    arr = zeros(n)
    return arr


def alias_ones(n, m):
    arr = np.ones((n, m))
    return arr
