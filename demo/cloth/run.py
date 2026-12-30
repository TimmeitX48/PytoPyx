"""Lunar Silk • cloth simulation on the CPU with OpenGL drawing."""
import argparse
import math
import os
from pathlib import Path
from statistics import median
import subprocess
import time

os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
import numpy as np

from cloth import Cloth, DT, NATIVE, RADIUS, SKEW, fabric, project, reference


def benchmark():
    if not NATIVE:
        raise SystemExit("Build fabric.py with PyToPyx first.")
    timings = []
    scenes = []
    for engine in (reference(), fabric):
        c = Cloth(engine)
        c.ball[:] = (0.6, -0.2, -0.2)
        samples = []
        for i in range(5):
            if i == 2:
                c.cut(np.array([-0.8, -0.4]), np.array([0.1, -0.4]))
            start = time.perf_counter()
            c.step()
            samples.append(1000 * (time.perf_counter() - start))
        assert c.cuts and len(c.faces) < 2 * (c.rows-1) * (c.cols-1)
        assert np.all(np.linalg.norm(c.points[:, :3] - c.ball, axis=1) >= RADIUS)
        np.testing.assert_array_equal(c.points[c.pins, :3], c.points[c.pins, 3:6])
        timings.append(median(samples))
        scenes.append(c)
        print(f"{Path(engine.__file__).name}   {timings[-1]:.3f} ms / step")
    np.testing.assert_allclose(scenes[0].points, scenes[1].points, rtol=1e-10, atol=1e-10)
    np.testing.assert_array_equal(scenes[0].faces, scenes[1].faces)
    print(f"{len(c.points)} nodes | {timings[0]/timings[1]:.1f}x | matching positions and topology")


def play():
    import moderngl as gl
    import pygame as pg
    from view import Renderer, SIZE

    pg.display.init()
    pg.display.gl_set_attribute(pg.GL_CONTEXT_MAJOR_VERSION, 3)
    pg.display.gl_set_attribute(pg.GL_CONTEXT_MINOR_VERSION, 3)
    pg.display.gl_set_attribute(pg.GL_CONTEXT_PROFILE_MASK, pg.GL_CONTEXT_PROFILE_CORE)
    pg.display.gl_set_attribute(pg.GL_DEPTH_SIZE, 24)
    pg.display.set_mode(SIZE, pg.OPENGL | pg.DOUBLEBUF)
    pg.display.set_caption("Lunar Silk   /   PyToPyx cloth physics")
    ctx = gl.create_context(require=330)
    source = reference()
    engine = fabric if NATIVE else source
    shape = (81, 53) if NATIVE else (25, 17)
    c = Cloth(engine, *shape)
    renderer = Renderer(ctx, c)
    timer = pg.time.Clock()
    paused = False
    hud = True
    action = None
    debt = 0.0
    ms = 0.0
    last_stats = 0
    status = None
    target = c.ball.copy()
    while True:
        elapsed = timer.tick(120) / 1000
        for event in pg.event.get():
            if event.type == pg.QUIT:
                return
            if event.type == pg.KEYDOWN:
                if event.key == pg.K_ESCAPE:
                    return
                if event.key == pg.K_w:
                    c.wind = not c.wind
                if event.key == pg.K_SPACE:
                    paused = not paused
                if event.key == pg.K_d:
                    c.drop()
                if event.key == pg.K_h:
                    hud = not hud
                if event.key == pg.K_b and NATIVE:
                    engine = source if engine is fabric else fabric
                    c.engine = engine
                if event.key == pg.K_r:
                    c = Cloth(engine, *shape)
                    target = c.ball.copy()
                    action = None
                    paused = False
                last_stats = 0
            if event.type == pg.MOUSEWHEEL:
                target[2] = np.clip(target[2] + 0.14 * event.y, -1.4, 1.7)
            if event.type in (pg.MOUSEMOTION, pg.MOUSEBUTTONDOWN):
                cursor = (np.array(event.pos) - [640, 360]) / [151.2, -151.2]
                if event.type == pg.MOUSEBUTTONDOWN:
                    if event.button == 3:
                        action, last = "cut", cursor
                    elif event.button == 2 or (event.button == 1 and pg.key.get_mods() & pg.KMOD_SHIFT):
                        action = "sphere"
                    elif event.button == 1:
                        c.pick(cursor)
                        action = "pull"
                if action == "pull":
                    c.drag(cursor)
                elif action == "sphere":
                    target[:2] = np.clip(cursor - SKEW * target[2], [-3.4, -1.65+RADIUS], [3.4, 0.78])
                elif action == "cut":
                    c.cut(last, cursor)
                    last = cursor
            if event.type == pg.WINDOWFOCUSLOST or (event.type == pg.MOUSEBUTTONUP and event.button <= 3):
                action = None
                c.release()

        if not paused:
            debt += min(elapsed, DT if engine is source else 0.05)
            while debt >= DT:
                c.ball += np.clip(target - c.ball, -0.055, 0.055)
                start = time.perf_counter()
                c.step()
                ms = 1000 * (time.perf_counter() - start)
                debt -= DT
        if time.perf_counter() - last_stats > 0.25:
            status = ("Python" if engine is source else "PyToPyx", ms, round(timer.get_fps()),
                      c.wind, c.cuts, paused)
            last_stats = time.perf_counter()
        renderer.draw(ctx.screen, c, status if hud else None)
        pg.display.flip()


def record(path):
    import moderngl as gl
    from view import Renderer, SIZE

    ctx = gl.create_standalone_context(require=330)
    c = Cloth()
    renderer = Renderer(ctx, c)
    target = ctx.simple_framebuffer(SIZE)
    cmd = ["ffmpeg", "-loglevel", "error", "-f", "rawvideo", "-s", "1280x720",
           "-pix_fmt", "rgb24", "-r", "30", "-i", "-", "-vf", "vflip", "-an",
           "-c:v", "libx264", "-crf", "17", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
           "-n", str(path)]
    with subprocess.Popen(cmd, stdin=subprocess.PIPE) as encoder:
        for frame in range(300):
            while c.time < (frame + 1) / 30:
                t = c.time
                c.ball[:] = (1.88 * math.cos(t * 1.36), -0.36 - 0.38 * math.cos(t * 2.7), 0.35)
                if 4.0 <= t < 4.8:
                    blade = np.array([0.32, -1.9 + 2.8 * (t - 4.)])
                    c.cut(blade - [0, 0.03], blade)
                if t > 7.7 and len(c.pins):
                    c.wind = False
                    c.drop()
                c.step()
            renderer.draw(target, c)
            encoder.stdin.write(target.read(components=3))
        encoder.stdin.close()
        if encoder.wait():
            raise RuntimeError("FFmpeg failed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--bench", action="store_true")
    parser.add_argument("--video", type=Path)
    options = parser.parse_args()
    if options.bench:
        benchmark()
    elif options.video:
        record(options.video)
    else:
        import pygame
        try:
            play()
        finally:
            pygame.quit()
