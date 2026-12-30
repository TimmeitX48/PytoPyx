"""Afterglow | interactive CPU ray tracing with the PyToPyx compiler."""
import argparse
import importlib.util
import math
import os
from pathlib import Path
from statistics import median
import time

os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
import numpy as np
import pygame as pg

import rays

ROOT = Path(__file__).resolve().parent
NATIVE = Path(rays.__file__).suffix != ".py"
WINDOW = (1152, 648)
WIDTHS = (256, 384, 512, 768)
# x, y, z, radius, material (2 chrome, 3 glass, 4 lacquer, 5 gold)
SCENE = np.array([
    [-1.47, 1.00, -0.15, 1.00, 2],
    [1.01, 0.90, 0.04, 0.90, 3],
    [-0.34, 0.43, 1.44, 0.43, 5],
    [2.12, 0.33, 0.72, 0.33, 4],
    [-2.85, 0.32, 0.28, 0.32, 4],
    [3.51, 0.58, -1.45, 0.58, 5],
])


def reference():
    spec = importlib.util.spec_from_file_location("reference", ROOT / "rays.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def halton(n, base):
    value, weight = 0.0, 1.0
    while n:
        weight /= base
        n, digit = divmod(n, base)
        value += weight * digit
    return value


def sample(camera, clock, index):
    yaw, height, distance = camera
    lx = -3.2 * math.cos(clock * 0.81)
    lz = 2.6 + 2.2 * math.sin(clock * 0.81)
    jx = jy = 0.5
    if index:
        jx, jy = halton(index, 2), halton(index, 3)
        lx += 1.8 * (halton(index, 5) - 0.5)
        lz += 1.8 * (halton(index, 7) - 0.5)
    return yaw, height, distance, 0.73, lx, lz, jx, jy


def benchmark():
    if not NATIVE:
        raise SystemExit("Build rays.py first to compare both backends.")
    source = reference()
    timings = []
    for module in (source, rays):
        durations = []
        image = np.empty((90, 160, 3))
        for i in range(5):
            args = sample((0.1 * i, 1.71, 6.35), 0.25 * i, i)
            start = time.perf_counter()
            module.trace(image, SCENE, *args, 90.0, 0.0)
            durations.append((time.perf_counter() - start) * 1000)
            if module is source:
                if i == 0:
                    expected = []
                expected.append(image.copy())
            else:
                np.testing.assert_allclose(image, expected[i], rtol=1e-10, atol=1e-10)
        timings.append(median(durations))
        print(f"{Path(module.__file__).name}: {timings[-1]:.3f} ms")
    print(f"{timings[0]/timings[1]:.1f}x speedup | 160x90 | 5 matching linear RGB frames")


def surface(linear):
    # Tone mapping, gamma and a small optical glow, all on the CPU.
    hdr = linear.astype(np.float32)
    rgb = (255 * (hdr / (hdr + 0.62)) ** 0.55).astype("uint8")
    size = (rgb.shape[1], rgb.shape[0])
    frame = pg.image.frombuffer(rgb, size, "RGB").copy()
    highlights = np.clip((hdr - 0.65) * 13, 0, 64).astype("uint8")
    glow = pg.image.frombuffer(highlights, size, "RGB")
    small = pg.transform.smoothscale(glow, (size[0] // 18, size[1] // 18))
    frame.blit(pg.transform.smoothscale(small, size), (0, 0), special_flags=pg.BLEND_RGB_ADD)
    return frame


def render(path, width, samples):
    image = np.empty((width * 9 // 16, width, 3))
    total = np.zeros_like(image)
    for i in range(samples):
        args = sample((0.0, 1.71, 6.35), 0.0, i)
        rays.trace(image, SCENE, *args, float(len(image)), 0.0)
        total += image
    pg.image.save(surface(total / samples), str(path))
    print(f"{path} | {width}x{len(image)} | {samples} samples per pixel")


def overlay(window, fonts, native, width, count, ms, paused):
    title, text = fonts
    panel = pg.Surface((342, 82), pg.SRCALPHA)
    pg.draw.rect(panel, (9, 14, 30, 207), panel.get_rect(), border_radius=12)
    accent = (112, 232, 227) if native else (255, 196, 113)
    pg.draw.circle(panel, accent, (21, 24), 5)
    panel.blit(title.render("AFTERGLOW", True, "white"), (35, 11))
    panel.blit(text.render("PyToPyx" if native else "Python", True, accent), (248, 14))
    detail = f"{width}x{width * 9 // 16}    {ms:.1f} ms    {count} spp" if paused else (
        f"{width}x{width * 9 // 16}    {ms:.1f} ms    CPU trace")
    panel.blit(text.render(detail, True, (212, 222, 241)), (16, 49))
    window.blit(panel, (20, 20))
    help_text = "Drag  orbit      Wheel  zoom      Space  play / refine      B  backend      +/-  quality      R  reset      H  hide"
    help_line = text.render(help_text, True, (230, 234, 249))
    box = pg.Surface((help_line.get_width() + 36, 40), pg.SRCALPHA)
    pg.draw.rect(box, (9, 14, 30, 210), box.get_rect(), border_radius=10)
    box.blit(help_line, (18, 10))
    window.blit(box, ((WINDOW[0] - box.get_width()) // 2, WINDOW[1] - 56))


def play():
    pg.display.init()
    pg.font.init()
    window = pg.display.set_mode(WINDOW)
    pg.display.set_caption("Afterglow   /   CPU ray tracing   /   PyToPyx")
    fonts = (pg.font.SysFont("segoeui", 19, bold=True), pg.font.SysFont("consolas", 15))
    timer = pg.time.Clock()
    source = reference()
    engine = rays if NATIVE else source
    yaw, height, distance = 0.0, 1.71, 6.35
    clock = 0.0
    level = 1 if NATIVE else 0
    paused = False
    hud = True
    dirty = True
    frame = None
    ms = 0.0
    while True:
        dt = min(0.05, timer.tick(90) / 1000)
        for event in pg.event.get():
            if event.type == pg.QUIT:
                return
            if event.type == pg.KEYDOWN:
                if event.key == pg.K_ESCAPE:
                    return
                if event.key == pg.K_h:
                    hud = not hud
                    continue
                if event.key == pg.K_b and NATIVE:
                    engine = source if engine is rays else rays
                elif event.key == pg.K_SPACE:
                    paused = not paused
                elif event.key == pg.K_r:
                    yaw, height, distance, clock = 0.0, 1.71, 6.35, 0.0
                elif event.key in (pg.K_EQUALS, pg.K_PLUS, pg.K_KP_PLUS):
                    level = min(len(WIDTHS) - 1, level + 1)
                elif event.key in (pg.K_MINUS, pg.K_KP_MINUS):
                    level = max(0, level - 1)
                dirty = True
            if event.type == pg.MOUSEMOTION and event.buttons[0]:
                yaw -= event.rel[0] * 0.005
                height = max(0.35, min(6.0, height + event.rel[1] * 0.016))
                dirty = True
            if event.type == pg.MOUSEWHEEL:
                distance = min(11.0, max(4.6, distance - 0.4 * event.y))
                dirty = True

        if dirty:
            width = WIDTHS[level]
            image = np.empty((width * 9 // 16, width, 3))
            average = np.zeros_like(image)
            count = row = 0
            dirty = False
        if not paused:
            clock += dt
        if not paused or count < 48:
            if row == 0:
                angle = yaw + 0.22 * math.sin(clock * 0.37)
                args = sample((angle, height, distance), clock, count if paused else 0)
                trace_time = 0.0
            # Short strips keep the controls responsive even with the Python loop.
            end = len(image) if engine is rays and NATIVE else min(len(image), row + 4)
            start = time.perf_counter()
            engine.trace(image[row:end], SCENE, *args, float(len(image)), float(row))
            trace_time += time.perf_counter() - start
            row = end
            if row == len(image):
                row = 0
                ms = trace_time * 1000
                if paused:
                    count += 1
                    average += (image - average) / count
                frame = pg.transform.smoothscale(surface(average if paused else image), WINDOW)
        if frame:
            window.blit(frame, (0, 0))
        else:
            window.fill((14, 21, 39))
        if hud:
            overlay(window, fonts, engine is rays and NATIVE, width, count, ms, paused)
        pg.display.flip()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--bench", action="store_true")
    parser.add_argument("--render", type=Path, metavar="OUTPUT.png")
    parser.add_argument("--width", type=int, default=1280)
    parser.add_argument("--samples", type=int, default=16)
    args = parser.parse_args()
    if args.bench:
        benchmark()
    elif args.render:
        if args.width < 64 or args.samples < 1:
            parser.error("Use width >= 64 and at least one sample")
        render(args.render, args.width, args.samples)
    else:
        try:
            play()
        finally:
            pg.quit()
