"""CPU ray tracer. No renderer bindings or Cython syntax in the hot loop."""
import math


def trace(image, balls, yaw: float, height: float, distance: float, zoom: float,
          light_x: float, light_z: float, jitter_x: float, jitter_y: float,
          film_height: float, top: float):
    # Look at (0, 0.92, 0). The film plane uses the image height as its unit.
    w = image.shape[1]
    h = film_height
    sy = math.sin(yaw)
    cy = math.cos(yaw)
    slope = (height - 0.92) / distance
    pitch = 1.0 / math.sqrt(1.0 + slope * slope)
    for row in range(image.shape[0]):
        v = (0.5 * h - row - top - jitter_y) * zoom / h
        for col in range(image.shape[1]):
            u = (col + jitter_x - 0.5 * w) * zoom / h
            inv = 1.0 / math.sqrt(1.0 + u * u + v * v)
            forward = pitch * (1.0 + slope * v)
            dx = (cy * u - sy * forward) * inv
            dy = (v - slope) * pitch * inv
            dz = (-sy * u - cy * forward) * inv
            x = sy * distance
            y = height
            z = cy * distance
            red = 0.0
            green = 0.0
            blue = 0.0
            kr = 1.0
            kg = 1.0
            kb = 1.0
            for bounce in range(6):
                # Find the nearest positive ray hit. Kind 0 is sky, 1 is floor.
                near = 1000.0
                kind = 0.0
                nx = 0.0
                ny = 1.0
                nz = 0.0
                radius = 1.0
                if dy < -0.00001:
                    near = -y / dy
                    kind = 1.0
                for j in range(len(balls)):
                    a = float(balls[j, 0]) - x
                    b = float(balls[j, 1]) - y
                    c = float(balls[j, 2]) - z
                    t = dx * a + dy * b + dz * c
                    r = float(balls[j, 3])
                    disc = t * t + r * r - (a*a + b*b + c*c)
                    if disc > 0.0:
                        hit = t - math.sqrt(disc)
                        if 0.0001 < hit < near:
                            near = hit
                            kind = float(balls[j, 4])
                            radius = r
                            nx = (dx * hit - a) / r
                            ny = (dy * hit - b) / r
                            nz = (dz * hit - c) / r

                if kind == 0.0:
                    # A dusk sky, the solar disc and two studio strip lights.
                    sx = dx - 0.016
                    sz = dz + 0.996
                    dist = math.sqrt(sx*sx + (dy-0.091)*(dy-0.091) + sz*sz)
                    sun = 0.004 / (dist * dist + 0.0025)
                    if dist < 0.062:
                        sun += 7.0
                    horizon = math.exp(-29.0 * dy)
                    band = math.exp(-420.0 * (dy-0.063)*(dy-0.063))
                    sr = 0.008 + 1.18*horizon + 0.21*band + sun
                    sg = 0.018 + 0.30*horizon + 0.012*band + sun*0.36
                    sb = 0.068 + 0.21*horizon + 0.076*band + sun*0.08
                    if dz > 0.0:
                        if 0.25 < dy < 0.39 and dx < 0.12:
                            sr += 1.5
                            sg += 3.2
                            sb += 4.2
                        if 0.51 < dx < 0.56 and dy > 0.09:
                            sr += 4.0
                            sg += 2.1
                            sb += 0.8
                    if dx < -0.78:
                        edge = math.exp(-55.0 * (dy-0.25)*(dy-0.25))
                        sg += 0.58 * edge
                        sb += 1.3 * edge
                    red += kr * sr
                    green += kg * sg
                    blue += kb * sb
                    break

                x += near * dx
                y += near * dy
                z += near * dz
                cos_i = -(dx * nx + dy * ny + dz * nz)
                grazing = (1.0 - cos_i) ** 5
                # Sample a square area light. Subsequent frames use other samples.
                lx = light_x - x
                ly = 5.2 - y
                lz = light_z - z
                l2 = lx * lx + ly * ly + lz * lz
                ld = math.sqrt(l2)
                lx /= ld
                ly /= ld
                lz /= ld
                ndl = nx*lx + ny*ly + nz*lz
                direct = 0.0
                if ndl > 0.0:
                    direct = 22.0 * ndl / l2
                    for j in range(len(balls)):
                        a = float(balls[j, 0]) - x
                        b = float(balls[j, 1]) - y
                        c = float(balls[j, 2]) - z
                        t = lx*a + ly*b + lz*c
                        r = float(balls[j, 3])
                        if 0.0001 < t < ld and a*a + b*b + c*c - t*t < r*r:
                            if float(balls[j, 4]) == 3.0:
                                direct *= 0.54
                            else:
                                direct = 0.0
                                break

                rx = dx + 2.0*cos_i*nx
                ry = dy + 2.0*cos_i*ny
                rz = dz + 2.0*cos_i*nz
                spec = rx*lx + ry*ly + rz*lz
                if spec > 0.0:
                    shine = direct * 6.0 * spec ** 160
                    red += kr * shine
                    green += kg * shine
                    blue += kb * shine
                if kind == 1.0:
                    # Dark enamel tiles with fine seams, fading at the horizon.
                    tile = 0.058
                    if (x % 2.4 < 1.2) == (z % 2.4 < 1.2):
                        tile = 0.096
                    if x % 1.2 < 0.012 or z % 1.2 < 0.012:
                        tile = 0.012
                    # Contact occlusion underneath each sphere.
                    ao = 1.0
                    for j in range(len(balls)):
                        a = float(balls[j, 0]) - x
                        c = float(balls[j, 2]) - z
                        r = float(balls[j, 3])
                        ao *= 1.0 - 0.97 * r*r / (r*r + 2.5*(a*a + c*c))
                    tile *= (0.07 + direct) * ao
                    red += kr * tile * 0.32
                    green += kg * tile * 0.56
                    blue += kb * tile
                    gloss = (0.14 + 0.40 * grazing) * ao
                    kr *= gloss
                    kg *= gloss
                    kb *= gloss
                elif kind == 3.0 and cos_i > 0.12:
                    # Snell refraction at entry and exit. The second intersection
                    # is exactly one chord away along the transmitted ray.
                    green += kg * (0.012 + 0.42 * grazing)
                    blue += kb * (0.025 + 0.72 * grazing)
                    # Approximate the reflection of two softboxes on the glass.
                    if rz > 0.0:
                        fresnel = 0.04 + 0.96 * grazing
                        if 0.25 < ry < 0.39 and rx < 0.12:
                            red += kr * 1.5 * fresnel
                            green += kg * 3.2 * fresnel
                            blue += kb * 4.2 * fresnel
                        if 0.51 < rx < 0.56 and ry > 0.09:
                            red += kr * 4.0 * fresnel
                            green += kg * 2.1 * fresnel
                            blue += kb * 0.8 * fresnel
                    eta = 1.0 / 1.48
                    cos_t = math.sqrt(1.0 - eta * eta * (1.0 - cos_i * cos_i))
                    k = eta * cos_i - cos_t
                    tx = eta*dx + k*nx
                    ty = eta*dy + k*ny
                    tz = eta*dz + k*nz
                    chord = 2.0 * radius * cos_t
                    x += chord * tx
                    y += chord * ty
                    z += chord * tz
                    nx += 2.0 * cos_t * tx
                    ny += 2.0 * cos_t * ty
                    nz += 2.0 * cos_t * tz
                    k = cos_i - 1.48 * cos_t
                    rx = 1.48 * tx + k * nx
                    ry = 1.48 * ty + k * ny
                    rz = 1.48 * tz + k * nz
                    kr *= math.exp(-1.85 * chord)
                    kg *= math.exp(-0.35 * chord)
                    kb *= math.exp(-0.06 * chord)
                elif kind == 4.0:
                    red += kr * (0.085 + direct * 0.85)
                    green += kg * (0.008 + direct * 0.047)
                    blue += kb * (0.018 + direct * 0.015)
                    gloss = 0.17 + 0.8 * grazing
                    kr *= gloss
                    kg *= gloss
                    kb *= gloss
                elif kind == 5.0:
                    kr *= 0.98
                    kg *= 0.56 + 0.41 * grazing
                    kb *= 0.16 + 0.8 * grazing
                else:
                    kr *= 0.86
                    kg *= 0.90
                    kb *= 0.95

                x += 0.0001 * nx
                y += 0.0001 * ny
                z += 0.0001 * nz
                dx = rx
                dy = ry
                dz = rz
            image[row, col, 0] = red
            image[row, col, 1] = green
            image[row, col, 2] = blue
