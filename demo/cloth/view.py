"""OpenGL 3.3 rendering for the moving mesh and its support points."""
from pathlib import Path

import moderngl as gl
import numpy as np
import pygame as pg

from cloth import RADIUS

SIZE = (1280, 720)
ROOT = Path(__file__).resolve().parent
TRIANGLE = """#version 330
out vec2 uv;
void main(){
    vec2 p=vec2((gl_VertexID<<1)&2,gl_VertexID&2);
    uv=vec2(p.x,1.-p.y);
    gl_Position=vec4(2.*p-1.,0.,1.);
}
"""
LABEL = """#version 330
uniform sampler2D panel;
in vec2 uv;
out vec4 color;
void main(){color=texture(panel,uv);}
"""


def faces(rows, cols):
    a = np.arange(rows*cols).reshape(rows, cols)[:-1, :-1].ravel()
    return np.column_stack((a, a+1, a+cols, a+1, a+cols+1, a+cols)).astype("i4")


def sphere():
    phi, theta = np.mgrid[0:np.pi:41j, 0:2*np.pi:81j]
    xyz = np.column_stack(((np.sin(phi)*np.cos(theta)).ravel(),
                           np.cos(phi).ravel(), (np.sin(phi)*np.sin(theta)).ravel()))
    return np.column_stack((xyz, xyz, xyz[:, :2])).astype("f4"), faces(*phi.shape)


class Renderer:
    def __init__(self, ctx, cloth):
        self.ctx = ctx
        shader = lambda name: (ROOT / name).read_text("utf8")
        self.stage = ctx.vertex_array(ctx.program(vertex_shader=TRIANGLE,
                                      fragment_shader=shader("stage.frag")), [])
        self.program = ctx.program(vertex_shader=shader("silk.vert"), fragment_shader=shader("silk.frag"))
        self.vertices = np.empty((len(cloth.points), 8), dtype="f4")
        self.vertices[:, 6:] = cloth.uv
        self.buf = ctx.buffer(reserve=self.vertices.nbytes, dynamic=True)
        self.indices = ctx.buffer(reserve=cloth.faces.nbytes, dynamic=True)
        self.mesh = self.geometry(self.buf, self.indices)
        points, indices = sphere()
        self.orb = self.geometry(ctx.buffer(points), ctx.buffer(indices))
        self.current = None
        self.hud = ctx.vertex_array(ctx.program(vertex_shader=TRIANGLE, fragment_shader=LABEL), [])
        self.texture = ctx.texture(SIZE, 4)
        pg.font.init()
        self.font = pg.font.SysFont("segoeui", 17)
        self.title = pg.font.SysFont("segoeui", 26, bold=True)
        self.last = None

    def geometry(self, buf, index):
        return self.ctx.vertex_array(self.program, [(buf, "3f 3f 2f", "point", "normal", "tex")], index)

    def draw(self, target, cloth, status=None):
        ctx = self.ctx
        target.use()
        target.clear(depth=1.0)
        ctx.enable_only(0)
        self.stage.render(vertices=3)
        if self.current != (cloth, cloth.revision):
            if len(cloth.faces):
                self.indices.write(cloth.faces)
            self.current = cloth, cloth.revision
        positions = cloth.points[:, :3].reshape(cloth.rows, cloth.cols, 3)
        vertical, horizontal = np.gradient(positions, axis=(0, 1))
        self.vertices[:, :3] = cloth.points[:, :3]
        self.vertices[:, 3:6] = np.cross(vertical, horizontal).reshape(-1, 3)
        self.buf.write(self.vertices)
        self.program["center"] = tuple(cloth.ball)
        self.program["radius"] = RADIUS
        for mode in (3, 4, 0, 1):
            if mode == 0:
                ctx.enable(gl.DEPTH_TEST)
            self.program["mode"] = mode
            if mode in (1, 4):
                self.orb.render()
            elif len(cloth.faces):
                self.mesh.render(vertices=cloth.faces.size)
        self.program["mode"] = 2
        self.program["radius"] = 0.046
        for i in cloth.pins:
            self.program["center"] = tuple(cloth.points[i, :3] + [0, 0, 0.015])
            self.orb.render()
        if status:
            self.labels(cloth, status)

    def labels(self, cloth, status):
        ctx = self.ctx
        if self.last != status:
            self.last = status
            backend, ms, fps, wind, cuts, paused = status
            layer = pg.Surface(SIZE, pg.SRCALPHA)
            ivory = (241, 232, 207)
            mint = (85, 226, 208)
            layer.blit(self.title.render("LUNAR SILK", True, ivory), (34, 26))
            values = [backend, f"{len(cloth.points):,} nodes", f"{ms:.2f} ms / step",
                      f"{fps} FPS", f"Wind   {'ON' if wind else 'OFF'}", f"{cuts} cuts"]
            if paused:
                values.append("PAUSED")
            for i, line in enumerate(values):
                layer.blit(self.font.render(line, True, mint if i == 0 else ivory), (36, 74+i*26))
            hints = "LMB  Pull      RMB  Cut      Shift + drag  Move sphere      W  Wind      D  Drop      B  Backend      Space  Pause      R  Reset      H  Hide"
            text = self.font.render(hints, True, ivory)
            rect = text.get_rect(center=(640, 682))
            pg.draw.rect(layer, (4, 10, 20, 218), rect.inflate(44, 23), border_radius=15)
            layer.blit(text, rect)
            self.texture.write(pg.image.tostring(layer, "RGBA"))
        ctx.enable_only(gl.BLEND)
        ctx.blend_func = gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA
        self.texture.use(0)
        self.hud.render(vertices=3)
