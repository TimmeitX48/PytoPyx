# cython: language_level=3, infer_types=False, annotation_typing=False
# workload.py typed by hand: the speed PytoPyx should reach by itself.
from libc.math cimport sqrt
import heapq
import numpy as np

def particles(double[:,::1] p, double dt):
    cdef Py_ssize_t i
    cdef double vy,y
    for i in range(len(p)):
        vy = p[i, 3] - 9.81 * dt
        y = p[i, 1] + vy * dt
        if y < 0.0:
            y = -y
            vy = -0.8 * vy
        p[i, 0] += p[i, 2] * dt
        p[i, 1] = y
        p[i, 3] = vy
    return p.base

def bodies(double[:,::1] p, double dt):
    cdef Py_ssize_t i
    cdef double x,y,vx,vy,angle,w
    cdef Py_ssize_t j  # inferred: Py_ssize_t (counter of a range() loop)
    for i in range(len(p)):
        x, y, vx, vy, angle, w = p[i, 0], p[i, 1], p[i, 2], p[i, 3], p[i, 4], p[i, 5]
        for j in range(10):
            vx -= (x * 0.3 + vx * 0.1) * dt
            vy -= (y * 0.3 + vy * 0.1 + 9.81) * dt
            x += vx * dt
            y += vy * dt
            angle += w * dt
            if y < 0.0:
                y = -y
                vy *= -0.75
                w += vx * 0.01
        p[i, 0], p[i, 1], p[i, 2], p[i, 3], p[i, 4], p[i, 5] = (x, y, vx, vy, angle, w)
    return p.base

def bots(double[:,::1] p, double[:,::1] food):
    cdef Py_ssize_t i,j,target
    cdef double x,y,r,best,dx,dy,d
    cdef double step  # inferred: double (every assigned value is a float)
    for i in range(len(p)):
        x, y, r = p[i, 0], p[i, 1], p[i, 2]
        best = 1e+20
        target = 0
        for j in range(len(food)):
            dx = food[j, 0] - x
            dy = food[j, 1] - y
            d = dx * dx + dy * dy
            if d < best:
                best = d
                target = j
        if best < r * r:
            p[i, 2] = sqrt(r * r + 1.0)
            food[target, 0] = (food[target, 0] + 417.0) % 1000.0
            food[target, 1] = (food[target, 1] + 233.0) % 1000.0
        else:
            step = min(1.0, 4.0 / sqrt(best))
            p[i, 0] += (food[target, 0] - x) * step
            p[i, 1] += (food[target, 1] - y) * step
    return (p.base, food.base)

def project(double[:,::1] p, double[:,::1] out):
    cdef Py_ssize_t i
    cdef double x,z
    for i in range(len(p)):
        x = p[i, 0] * 0.8 + p[i, 2] * 0.6
        z = p[i, 2] * 0.8 - p[i, 0] * 0.6 + 2.0
        out[i, 0] = 960.0 + 900.0 * x / z
        out[i, 1] = 540.0 - 900.0 * p[i, 1] / z
    return out.base

def astar(long long[:,::1] grid, long long[:,::1] dist):
    cdef Py_ssize_t n,end,f,g,x,y,a,b,xx,yy
    cdef list queue  # inferred: list (every assigned value is a list)
    n = len(grid)
    end = n - 1
    queue = [(2 * end, 0, 0, 0)]
    dist[0, 0] = 0
    while queue:
        f, g, x, y = heapq.heappop(queue)
        if x == end and y == end:
            return g
        if dist[x, y] != g:
            continue
        for a, b in ((1, 0), (0, 1), (-1, 0), (0, -1)):
            xx = x + a
            yy = y + b
            if 0 <= xx < n and 0 <= yy < n and (grid[xx, yy] == 0) and (g + 1 < dist[xx, yy]):
                dist[xx, yy] = g + 1
                heapq.heappush(queue, (g + 1 + 2 * end - xx - yy, g + 1, xx, yy))
    return -1

def car(n, double dt, double speed):
    cdef double distance  # inferred: double (every assigned value is a float)
    cdef Py_ssize_t i  # inferred: Py_ssize_t (counter of a range() loop)
    cdef double force  # inferred: double (every assigned value is a float)
    distance = 0.0
    for i in range(n):
        force = 4500.0
        if speed > 42.0:
            force = -9000.0
        speed += (force - 0.42 * speed * speed - 180.0) * dt / 1350.0
        distance += speed * dt
    return (distance, speed)

def collisions(double[:,::1] p):
    cdef Py_ssize_t i,j,hits
    cdef double dx,dy,r
    hits = 0
    for i in range(len(p)):
        for j in range(i + 1, len(p)):
            dx = p[j, 0] - p[i, 0]
            if dx > 10.0:
                break
            dy = p[j, 1] - p[i, 1]
            r = p[i, 2] + p[j, 2]
            if dx * dx + dy * dy < r * r:
                hits += 1
    return hits

def matmul(double[:,::1] a, double[:,::1] b, Py_ssize_t n):
    cdef Py_ssize_t i,j,k
    cdef double s
    cdef double[:,::1] c = np.zeros((n, n), dtype=np.float64)
    for i in range(n):
        for j in range(n):
            s = 0.0
            for k in range(n):
                s += a[i, k] * b[k, j]
            c[i, j] = s
    return c.base
