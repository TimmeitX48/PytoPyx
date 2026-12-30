"""A rectangular cloth with independent warp, weft and diagonal constraints."""
import importlib.util
from pathlib import Path

import numpy as np

import fabric

NATIVE = Path(fabric.__file__).suffix != ".py"
DT = 1 / 100
RADIUS = 0.61
SKEW = np.array([0.30, -0.25])


def reference():
    spec = importlib.util.spec_from_file_location("reference", Path(__file__).with_name("fabric.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def project(points):
    return points[:, :2] + SKEW * points[:, 2:3]


class Cloth:
    def __init__(self, engine=fabric, cols=81, rows=53):
        self.engine = engine
        self.cols, self.rows = cols, rows
        self.wind = True
        self.time = 0.0
        self.ball = np.array([1.88, -0.74, 0.35])
        self.grab = None
        self.grip = None
        self.cuts = 0
        self.revision = 0
        self.points = p = np.ones((rows * cols, 7))
        uv = np.indices((rows, cols)).reshape(2, -1).T[:, ::-1] / [cols - 1, rows - 1]
        self.uv = uv.astype("f4")
        p[:, 0] = (uv[:, 0] - 0.5) * 3.92
        p[:, 1] = 1.48 - 2.86 * uv[:, 1]
        p[:, 2] = 0.085 * np.sin(uv[:, 0] * 16 * np.pi)
        p[:, 3:6] = p[:, :3]
        self.pins = np.linspace(0, cols - 1, 9, dtype=int)
        p[self.pins, 6] = 0.0
        self.links = []
        # Each pair of slices aliases the same array. The second is displaced
        # by a row, a column or a diagonal, with zero-length padding at seams.
        for across, down in [(1, 0), (0, 1), (1, 1), (-1, 1)]:
            offset = down * cols + across
            length = np.hypot(across * 4.40 / (cols - 1), down * 2.86 / (rows - 1))
            rest = np.full(len(p) - offset, length)
            j = np.arange(len(rest)) % cols + across
            rest[(j < 0) | (j >= cols)] = 0.0
            self.links.append((p[:-offset], p[offset:], rest))
        self.a = np.arange(len(p)).reshape(rows, cols)[:-1, :-1].ravel()
        self.rebuild()

    def rebuild(self):
        a = self.a
        b = a + 1
        c = a + self.cols
        d = c + 1
        h, v, diag, _ = (pair[2] > 0 for pair in self.links)
        upper = h[a] & v[b] & diag[a]
        lower = v[a] & h[c] & diag[a]
        self.faces = np.vstack([np.column_stack((a, d, b))[upper],
                                np.column_stack((a, c, d))[lower]]).astype("i4")
        self.revision += 1

    def cut(self, start, end):
        # Sweep a small blade along the mouse segment, even between frames.
        delta = end - start
        scale = max(1e-9, delta @ delta)
        removed = 0
        for left, right, rest in self.links:
            mid = (project(left) + project(right)) * 0.5 - start
            t = np.clip((mid[:, 0]*delta[0] + mid[:, 1]*delta[1]) / scale, 0, 1)
            d = mid - t[:, None] * delta
            mask = (rest > 0) & (d[:, 0]**2 + d[:, 1]**2 < 0.072**2)
            removed += np.count_nonzero(mask)
            rest[mask] = 0.0
        if removed:
            self.cuts += removed
            self.rebuild()

    def pick(self, cursor):
        self.release()
        disp = project(self.points) - cursor
        dist = np.sum(disp * disp, axis=1)
        dist[self.points[:, 6] == 0] = np.inf
        i = np.argmin(dist)
        if dist[i] < 0.16**2:
            self.grab = i
            self.points[i, 6] = 0.0
            self.grip = self.points[i, :3].copy()

    def drag(self, cursor):
        if self.grab is not None:
            self.grip[:2] = cursor - self.grip[2] * SKEW

    def release(self):
        if self.grab is not None:
            self.points[self.grab, 6] = 1.0
            self.grab = None

    def drop(self):
        self.release()
        self.points[self.pins, 6] = 1.0
        self.pins = np.array([], dtype=int)

    def step(self):
        self.time += DT
        p = self.points
        if self.grab is not None:
            point = p[self.grab]
            point[:3] += np.clip(self.grip - point[:3], -0.065, 0.065)
            point[3:6] = point[:3]
        self.engine.integrate(p, DT, self.time, 1.0 if self.wind else 0.0)
        x, y, z = self.ball.tolist()
        for iteration in range(6):
            for left, right, rest in self.links:
                self.engine.relax(left, right, rest)
            self.engine.collide(p, x, y, z, RADIUS + 0.014)
