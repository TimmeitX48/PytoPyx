"""Cloth dynamics in plain Python. Each point stores xyz, previous xyz, inverse mass."""
import math


def integrate(p, dt: float, clock: float, wind: float):
    for i in range(len(p)):
        if p[i, 6] > 0.0:
            x = p[i, 0]
            y = p[i, 1]
            z = p[i, 2]
            gust = math.sin(2.6 * clock - 2.0 * x + 1.7 * y)
            ripple = math.cos(4.9 * clock - 3.7 * x - 2.3 * y)
            ax = wind * (3.5 + 2.0 * gust)
            az = wind * (3.0 + 7.0 * gust + 3.0 * ripple)
            p[i, 0] = x + 0.994 * (x - p[i, 3]) + ax * dt * dt
            p[i, 1] = y + 0.994 * (y - p[i, 4]) - 9.81 * dt * dt
            p[i, 2] = z + 0.994 * (z - p[i, 5]) + az * dt * dt
            p[i, 3] = x
            p[i, 4] = y
            p[i, 5] = z


def relax(p, q, rest):
    # A zero rest length marks a severed thread. Pinned points have zero weight.
    for i in range(len(rest)):
        length = rest[i]
        if length > 0.0:
            wi = p[i, 6]
            wj = q[i, 6]
            dx = q[i, 0] - p[i, 0]
            dy = q[i, 1] - p[i, 1]
            dz = q[i, 2] - p[i, 2]
            d = math.sqrt(dx * dx + dy * dy + dz * dz)
            if d > 0.000001 and wi + wj > 0.0:
                correction = (1.0 - length / d) / (wi + wj)
                p[i, 0] += dx * correction * wi
                p[i, 1] += dy * correction * wi
                p[i, 2] += dz * correction * wi
                q[i, 0] -= dx * correction * wj
                q[i, 1] -= dy * correction * wj
                q[i, 2] -= dz * correction * wj


def collide(p, cx: float, cy: float, cz: float, radius: float):
    for i in range(len(p)):
        if p[i, 6] > 0.0:
            dx = p[i, 0] - cx
            dy = p[i, 1] - cy
            dz = p[i, 2] - cz
            d2 = dx * dx + dy * dy + dz * dz
            if d2 < radius * radius:
                if d2 < 1e-12:
                    p[i, 2] = cz + radius
                else:
                    scale = radius / math.sqrt(d2)
                    p[i, 0] = cx + dx * scale
                    p[i, 1] = cy + dy * scale
                    p[i, 2] = cz + dz * scale
            if p[i, 1] < -1.65:
                p[i, 1] = -1.65
                p[i, 4] = -1.65
                p[i, 3] += 0.35 * (p[i, 0] - p[i, 3])
                p[i, 5] += 0.35 * (p[i, 2] - p[i, 5])
