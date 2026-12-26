"""Damped particles orbiting a pair of twisted streams in screen space."""

import math


def step(p, dt: float, time: float, mx: float, my: float, force: float):
    tilt = 0.56 + 0.19 * math.sin(0.53 * time)
    for i in range(len(p)):
        angle = p[i, 4] + dt * p[i, 5]
        p[i, 4] = angle
        twist = 3.0 * angle - 1.37 * time + p[i, 6]
        radius = 0.492 + p[i, 7] + 0.128 * math.cos(twist)
        z = 0.163 * math.sin(twist) + p[i, 8]
        u = radius * math.cos(angle)
        v = radius * math.sin(angle)
        # Orthographic projection of the braided orbit onto a tilted plane.
        tx = 1.13 * u - 0.20 * v
        ty = 0.20 * u + tilt * v + 0.75 * z
        x = p[i, 0]
        y = p[i, 1]
        dx = mx - x
        dy = my - y
        pull = force / (0.008 + dx * dx + dy * dy)
        ax = 94.0 * (tx - x) + pull * (dx - 0.42 * dy)
        ay = 94.0 * (ty - y) + pull * (dy + 0.42 * dx)
        vx = p[i, 2] + (ax - 9.5 * p[i, 2]) * dt
        vy = p[i, 3] + (ay - 9.5 * p[i, 3]) * dt
        p[i, 0] = x + vx * dt
        p[i, 1] = y + vy * dt
        p[i, 2] = vx
        p[i, 3] = vy
