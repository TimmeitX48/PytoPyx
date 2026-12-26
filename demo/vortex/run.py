"""Vortex • PyToPyx physics and an OpenGL particle renderer."""
import argparse
import importlib.util
import math
from pathlib import Path
import subprocess
import time

import moderngl as gl
import numpy as np

import flow

ROOT = Path(__file__).resolve().parent
SIZE = (1280, 720)
STEP = 1 / 90
TRIANGLE = """#version 330
void main() {
    vec2 v = vec2((gl_VertexID << 1) & 2, gl_VertexID & 2);
    gl_Position = vec4(v * 2.0 - 1.0, 0.0, 1.0);
}
"""


def source_module():
    spec = importlib.util.spec_from_file_location("reference", ROOT / "flow.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def seed(n):
    rng = np.random.default_rng(937)
    p = np.zeros((n, 9))
    strand = rng.integers(0, 2, n)
    spread = 0.006 + 0.12 * rng.random(n) ** 5
    p[:, 4] = rng.uniform(0, math.tau, n)
    p[:, 5] = 0.81 + 0.22 * strand + rng.normal(size=n) * spread
    p[:, 6] = strand * math.pi + rng.normal(size=n) * 0.21
    p[:, 7:9] = rng.normal(size=(n, 2)) * spread[:, None]
    styles = np.column_stack((strand, 1.4 + 3.4 * rng.random(n) ** 7, rng.random(n)))
    return p, styles.astype("f4")


def benchmark():
    reference = source_module()
    p, _ = seed(100_000)
    q = p.copy()
    for module, state in [(reference, p), (flow, q)]:
        timings = []
        for i in range(7):
            start = time.perf_counter()
            module.step(state, STEP, i * STEP, 0.12, 0.25, 2.0)
            timings.append(1000 * (time.perf_counter() - start))
        print(Path(module.__file__).name, f"{np.median(timings):.3f} ms / step")
    np.testing.assert_allclose(p, q, rtol=1e-12, atol=1e-12)
    print("Physics comparison passed")


class Scene:
    def __init__(self, ctx, n):
        self.ctx = ctx
        self.p, styles = seed(n)
        self.positions = np.empty((n, 2), dtype="f4")
        self.buffer = ctx.buffer(reserve=self.positions.nbytes, dynamic=True)
        self.dots = ctx.program(
            vertex_shader=(ROOT / "particles.vert").read_text("utf8"),
            fragment_shader=(ROOT / "particles.frag").read_text("utf8"))
        self.points = ctx.vertex_array(self.dots, [
            (self.buffer, "2f", "position"), (ctx.buffer(styles), "3f", "style")])
        post = ctx.program(vertex_shader=TRIANGLE,
                           fragment_shader=(ROOT / "bloom.frag").read_text("utf8"))
        self.screen = ctx.vertex_array(post, [])
        post["size"] = self.dots["size"] = SIZE
        self.light = ctx.texture(SIZE, 4, dtype="f2")
        self.light.repeat_x = self.light.repeat_y = False
        self.hdr = ctx.framebuffer([self.light])
        self.time = 0.0
        self.native = flow
        self.reference = source_module()
        self.reset()

    def reset(self):
        angle = self.p[:, 4]
        self.p[:, 0] = 0.55 * np.cos(angle)
        self.p[:, 1] = 0.30 * np.sin(angle)
        self.p[:, 2:4] = 0.0
        if Path(flow.__file__).suffix != ".py":
            for _ in range(80):
                self.advance(0.0, 0.0, 0.0)

    def advance(self, x, y, force):
        self.time += STEP
        self.native.step(self.p, STEP, self.time, x, y, force)

    def draw(self, target):
        self.positions[:] = self.p[:, :2]
        self.buffer.write(self.positions)
        self.hdr.use()
        self.hdr.clear()
        self.ctx.enable_only(gl.PROGRAM_POINT_SIZE | gl.BLEND)
        self.ctx.blend_func = gl.ONE, gl.ONE
        self.dots["clock"] = self.time
        self.points.render(gl.POINTS)
        self.ctx.disable(gl.BLEND)
        self.light.build_mipmaps(max_level=7)
        target.use()
        self.light.use(0)
        self.screen.render(vertices=3)


def record(path, n, seconds):
    ctx = gl.create_standalone_context(require=330)
    scene = Scene(ctx, n)
    target = ctx.simple_framebuffer(SIZE)
    cmd = ["ffmpeg", "-loglevel", "error", "-f", "rawvideo", "-s", "1280x720",
           "-pix_fmt", "rgb24", "-r", "30", "-i", "-", "-vf", "vflip",
           "-an", "-c:v", "libx264", "-crf", "16", "-pix_fmt", "yuv420p",
           "-movflags", "+faststart", "-n", str(path)]
    with subprocess.Popen(cmd, stdin=subprocess.PIPE) as encoder:
        for _ in range(round(seconds * 30)):
            for _ in range(3):
                t = scene.time
                force = 3.5 * math.sin(1.7 * t) * max(0.0, math.sin(t - 2.1))
                scene.advance(0.37 * math.cos(t), 0.2 * math.sin(t), force)
            scene.draw(target)
            encoder.stdin.write(target.read(components=3))
        encoder.stdin.close()
        if encoder.wait():
            raise RuntimeError("FFmpeg failed")


def play(n):
    import pygame as pg
    pg.display.init()
    pg.display.gl_set_attribute(pg.GL_CONTEXT_MAJOR_VERSION, 3)
    pg.display.gl_set_attribute(pg.GL_CONTEXT_MINOR_VERSION, 3)
    pg.display.gl_set_attribute(pg.GL_CONTEXT_PROFILE_MASK, pg.GL_CONTEXT_PROFILE_CORE)
    pg.display.set_mode(SIZE, pg.OPENGL | pg.DOUBLEBUF)
    ctx = gl.create_context(require=330)
    scene = Scene(ctx, n)
    timer = pg.time.Clock()
    paused = False
    elapsed = 0.0
    running = True
    while running:
        dt = timer.tick(120) / 1000
        for event in pg.event.get():
            if event.type == pg.QUIT:
                running = False
            elif event.type == pg.KEYDOWN:
                if event.key == pg.K_ESCAPE:
                    running = False
                elif event.key == pg.K_SPACE:
                    paused = not paused
                elif event.key == pg.K_r:
                    scene.reset()
                elif event.key == pg.K_b:
                    scene.native = scene.reference if scene.native is flow else flow
        x, y = pg.mouse.get_pos()
        left, _, right = pg.mouse.get_pressed()
        if not paused:
            slow = scene.native is not flow or Path(flow.__file__).suffix == ".py"
            elapsed += min(dt, STEP if slow else 0.05)
            while elapsed >= STEP:
                scene.advance((x - SIZE[0] / 2) / SIZE[1], 0.5 - y / SIZE[1], 5.0 * (left - right))
                elapsed -= STEP
        scene.draw(ctx.screen)
        pg.display.flip()
        backend = "Python" if Path(scene.native.__file__).suffix == ".py" else "PyToPyx"
        pg.display.set_caption(f"Vortex  /  {backend}  /  {n:,} particles  /  {timer.get_fps():.0f} FPS"
                               "     LMB attract    RMB repel    B backend    Space pause    R reset")
    pg.quit()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--bench", action="store_true")
    parser.add_argument("--video", type=Path)
    parser.add_argument("--seconds", type=float, default=10)
    parser.add_argument("--count", type=int)
    args = parser.parse_args()
    count = args.count or (3000 if Path(flow.__file__).suffix == ".py" else 100_000)
    if args.bench:
        benchmark()
    elif args.video:
        record(args.video, count, args.seconds)
    else:
        play(count)
