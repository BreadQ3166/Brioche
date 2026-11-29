"""GPU-accelerated OpenGL YUV420p/YUV444p + CAS sharpening surface for PySide6.

Eliminates CPU YUV->BGRA color conversion (`frame.reformat("bgra")`), eliminates
33 MB/frame 4K QImage deep copies, and runs BT.709 YUV->RGB + Contrast-Adaptive
Sharpening directly on the host GPU (Vulkan/Metal/DX-backed OpenGL).
"""

import array
from dataclasses import dataclass
import os
import time

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QImage, QOpenGLFunctions, QSurfaceFormat
from PySide6.QtOpenGL import (
    QOpenGLBuffer,
    QOpenGLPixelTransferOptions,
    QOpenGLShader,
    QOpenGLShaderProgram,
    QOpenGLTexture,
    QOpenGLVertexArrayObject,
)
from PySide6.QtOpenGLWidgets import QOpenGLWidget


def _extract_plane(plane, row_bytes, height):
    """Copy a planar buffer, tightly packing rows when stride > row_bytes for GL ES / ANGLE safety."""
    raw = bytes(plane)
    stride = int(plane.line_size)
    if stride == row_bytes:
        return raw, row_bytes
    mv = memoryview(raw)
    packed = b"".join(mv[r * stride : r * stride + row_bytes] for r in range(height))
    return packed, row_bytes


@dataclass
class YuvFrame:
    """Planar YUV frame owned by the mailbox (12 MB @ 4K 4:2:0 vs 33 MB BGRA)."""

    width: int
    height: int
    chroma: str  # "yuv420p" or "yuv444p"
    y: bytes
    u: bytes
    v: bytes
    y_stride: int
    uv_stride: int
    full_range: bool = False
    frame_id: int = 0

    @classmethod
    def from_av_frame(cls, frame, frame_id=0):
        fmt = frame.format.name
        full_range = fmt in ("yuvj420p", "yuvj444p")
        if fmt in ("yuv420p", "yuvj420p"):
            chroma = "yuv420p"
            src = frame
        elif fmt in ("yuv444p", "yuvj444p"):
            chroma = "yuv444p"
            src = frame
        else:
            chroma = "yuv420p"
            src = frame.reformat(format="yuv420p")
        w, h = src.width, src.height
        uv_w = w if chroma == "yuv444p" else (w + 1) // 2
        uv_h = h if chroma == "yuv444p" else (h + 1) // 2
        y_bytes, y_stride = _extract_plane(src.planes[0], w, h)
        u_bytes, uv_stride = _extract_plane(src.planes[1], uv_w, uv_h)
        v_bytes, _ = _extract_plane(src.planes[2], uv_w, uv_h)
        return cls(
            width=w,
            height=h,
            chroma=chroma,
            y=y_bytes,
            u=u_bytes,
            v=v_bytes,
            y_stride=y_stride,
            uv_stride=uv_stride,
            full_range=full_range,
            frame_id=frame_id,
        )

    def to_qimage(self):
        """Software fallback conversion to QImage if OpenGL surface fails."""
        import av

        av_fmt = (
            ("yuvj444p" if self.full_range else "yuv444p")
            if self.chroma == "yuv444p"
            else ("yuvj420p" if self.full_range else "yuv420p")
        )
        frame = av.VideoFrame(self.width, self.height, av_fmt)
        uv_w = self.width if self.chroma == "yuv444p" else (self.width + 1) // 2
        uv_h = self.height if self.chroma == "yuv444p" else (self.height + 1) // 2

        def _put_plane(plane, data, row_bytes, height):
            stride = int(plane.line_size)
            if stride == row_bytes:
                plane.update(data)
                return
            pad = b"\x00" * (stride - row_bytes)
            mv = memoryview(data)
            plane.update(b"".join(bytes(mv[r * row_bytes : (r + 1) * row_bytes]) + pad for r in range(height)))

        _put_plane(frame.planes[0], self.y, self.width, self.height)
        _put_plane(frame.planes[1], self.u, uv_w, uv_h)
        _put_plane(frame.planes[2], self.v, uv_w, uv_h)
        rgb = frame.reformat(format="rgb24")
        plane = rgb.planes[0]
        return QImage(
            memoryview(plane),
            rgb.width,
            rgb.height,
            plane.line_size,
            QImage.Format.Format_RGB888,
        ).copy()


VERTEX_SHADER_COMPAT = """
#ifdef GL_ES
precision mediump float;
#endif
attribute vec2 a_pos;
attribute vec2 a_uv;
varying vec2 v_uv;
void main() {
    v_uv = a_uv;
    gl_Position = vec4(a_pos, 0.0, 1.0);
}
"""

FRAGMENT_SHADER_COMPAT = """
#ifdef GL_ES
precision mediump float;
#endif
uniform sampler2D u_tex_y;
uniform sampler2D u_tex_u;
uniform sampler2D u_tex_v;
uniform vec2 u_texel;
uniform float u_sharpness;
uniform float u_full_range;
varying vec2 v_uv;

vec3 sample_yuv(vec2 uv) {
    float y = texture2D(u_tex_y, uv).r;
    float u = texture2D(u_tex_u, uv).r - 0.5;
    float v = texture2D(u_tex_v, uv).r - 0.5;
    if (u_full_range < 0.5) {
        y = (y - 0.0627451) * 1.16438356;
        u = u * 1.13839286;
        v = v * 1.13839286;
    }
    // BT.709 matrix
    float r = y + 1.5748 * v;
    float g = y - 0.1873 * u - 0.4681 * v;
    float b = y + 1.8556 * u;
    return clamp(vec3(r, g, b), 0.0, 1.0);
}

void main() {
    vec3 c = sample_yuv(v_uv);
    if (u_sharpness > 0.01) {
        vec3 n = sample_yuv(v_uv + vec2(0.0, -u_texel.y));
        vec3 s = sample_yuv(v_uv + vec2(0.0,  u_texel.y));
        vec3 w = sample_yuv(v_uv + vec2(-u_texel.x, 0.0));
        vec3 e = sample_yuv(v_uv + vec2( u_texel.x, 0.0));
        vec3 mn = min(c, min(min(n, s), min(w, e)));
        vec3 mx = max(c, max(max(n, s), max(w, e)));
        vec3 amp = clamp(min(mn, 1.0 - mx) / max(mx, vec3(0.0001)), 0.0, 1.0);
        vec3 weight = -u_sharpness * 0.22 * sqrt(amp);
        c = clamp((c + (n + s + w + e) * weight) / (1.0 + 4.0 * weight), 0.0, 1.0);
    }
    gl_FragColor = vec4(c, 1.0);
}
"""

VERTEX_SHADER_CORE = """#version 330 core
in vec2 a_pos;
in vec2 a_uv;
out vec2 v_uv;
void main() {
    v_uv = a_uv;
    gl_Position = vec4(a_pos, 0.0, 1.0);
}
"""

FRAGMENT_SHADER_CORE = """#version 330 core
uniform sampler2D u_tex_y;
uniform sampler2D u_tex_u;
uniform sampler2D u_tex_v;
uniform vec2 u_texel;
uniform float u_sharpness;
uniform float u_full_range;
in vec2 v_uv;
out vec4 frag_color;

vec3 sample_yuv(vec2 uv) {
    float y = texture(u_tex_y, uv).r;
    float u = texture(u_tex_u, uv).r - 0.5;
    float v = texture(u_tex_v, uv).r - 0.5;
    if (u_full_range < 0.5) {
        y = (y - 0.0627451) * 1.16438356;
        u = u * 1.13839286;
        v = v * 1.13839286;
    }
    float r = y + 1.5748 * v;
    float g = y - 0.1873 * u - 0.4681 * v;
    float b = y + 1.8556 * u;
    return clamp(vec3(r, g, b), 0.0, 1.0);
}

void main() {
    vec3 c = sample_yuv(v_uv);
    if (u_sharpness > 0.01) {
        vec3 n = sample_yuv(v_uv + vec2(0.0, -u_texel.y));
        vec3 s = sample_yuv(v_uv + vec2(0.0,  u_texel.y));
        vec3 w = sample_yuv(v_uv + vec2(-u_texel.x, 0.0));
        vec3 e = sample_yuv(v_uv + vec2( u_texel.x, 0.0));
        vec3 mn = min(c, min(min(n, s), min(w, e)));
        vec3 mx = max(c, max(max(n, s), max(w, e)));
        vec3 amp = clamp(min(mn, 1.0 - mx) / max(mx, vec3(0.0001)), 0.0, 1.0);
        vec3 weight = -u_sharpness * 0.22 * sqrt(amp);
        c = clamp((c + (n + s + w + e) * weight) / (1.0 + 4.0 * weight), 0.0, 1.0);
    }
    frag_color = vec4(c, 1.0);
}
"""

# Backward-compatible aliases for tests
VERTEX_SHADER = VERTEX_SHADER_COMPAT
FRAGMENT_SHADER = FRAGMENT_SHADER_COMPAT


def gpu_opengl_allowed():
    """Skip QOpenGLWidget in offscreen/Xvfb test backends where hardware GL is unavailable."""
    if os.environ.get("BRIOCHE_DISABLE_GL") == "1" or os.environ.get("BRIOCHE_DESKTOP_TESTS") == "1":
        return False
    platform_name = os.environ.get("QT_QPA_PLATFORM", "").lower()
    if platform_name in ("offscreen", "minimal"):
        return False
    return True


class GpuYuvSurface(QOpenGLWidget):
    """Hardware-accelerated planar YUV420p/YUV444p + CAS sharpening renderer."""

    render_failed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.gl_ready = False
        self.gl_failed = False
        self.sharpness = 0.30
        self._program = None
        self._vbo = None
        self._vao = None
        self._loc_y = -1
        self._loc_u = -1
        self._loc_v = -1
        self._loc_texel = -1
        self._loc_sharpness = -1
        self._loc_full_range = -1
        self._textures = [None, None, None]
        self._tex_dims = (0, 0, "")
        self._frame = None
        self._pending_upload = False
        self._viewport_rect = None  # (x, y, w, h) in logical widget coords
        self.painted = 0
        self.paint_ms = 0.0
        self._last_frame_id = -1

    def _fail_gl(self):
        self.gl_ready = False
        if not self.gl_failed:
            self.gl_failed = True
            self.render_failed.emit()

    def set_sharpness(self, value):
        self.sharpness = max(0.0, min(1.0, float(value)))
        self.update()

    def set_target_rect(self, rect):
        self._viewport_rect = rect
        self.update()

    def set_frame(self, yuv_frame):
        self._frame = yuv_frame
        self._pending_upload = True
        self.update()

    def clear_frame(self):
        self._frame = None
        self._pending_upload = False
        self.update()

    def _release_textures(self):
        for idx, tex in enumerate(self._textures):
            if tex is not None:
                try:
                    tex.destroy()
                except Exception:
                    pass
                self._textures[idx] = None
        self._tex_dims = (0, 0, "")

    def initializeGL(self):
        try:
            ctx = self.context()
            if ctx is None:
                self._fail_gl()
                return
            try:
                ctx.aboutToBeDestroyed.connect(self.cleanup)
            except Exception:
                pass
            fmt = ctx.format()
            is_core = (
                not ctx.isOpenGLES()
                and fmt.profile() == QSurfaceFormat.OpenGLContextProfile.CoreProfile
                and (fmt.majorVersion() > 3 or (fmt.majorVersion() == 3 and fmt.minorVersion() >= 2))
            )
            vsrc = VERTEX_SHADER_CORE if is_core else VERTEX_SHADER_COMPAT
            fsrc = FRAGMENT_SHADER_CORE if is_core else FRAGMENT_SHADER_COMPAT

            program = QOpenGLShaderProgram(self)
            if not program.addShaderFromSourceCode(QOpenGLShader.ShaderTypeBit.Vertex, vsrc):
                self._fail_gl()
                return
            if not program.addShaderFromSourceCode(QOpenGLShader.ShaderTypeBit.Fragment, fsrc):
                self._fail_gl()
                return
            program.bindAttributeLocation("a_pos", 0)
            program.bindAttributeLocation("a_uv", 1)
            if not program.link():
                self._fail_gl()
                return

            self._loc_y = program.uniformLocation("u_tex_y")
            self._loc_u = program.uniformLocation("u_tex_u")
            self._loc_v = program.uniformLocation("u_tex_v")
            self._loc_texel = program.uniformLocation("u_texel")
            self._loc_sharpness = program.uniformLocation("u_sharpness")
            self._loc_full_range = program.uniformLocation("u_full_range")
            if min(self._loc_y, self._loc_u, self._loc_v) < 0:
                self._fail_gl()
                return

            verts = array.array(
                "f",
                [
                    -1.0, -1.0, 0.0, 1.0,
                     1.0, -1.0, 1.0, 1.0,
                    -1.0,  1.0, 0.0, 0.0,
                     1.0,  1.0, 1.0, 0.0,
                ],
            ).tobytes()

            vao = QOpenGLVertexArrayObject(self)
            if vao.create():
                vao.bind()
                self._vao = vao
            else:
                self._vao = None

            vbo = QOpenGLBuffer(QOpenGLBuffer.Type.VertexBuffer)
            if not vbo.create():
                self._fail_gl()
                return
            vbo.bind()
            vbo.setUsagePattern(QOpenGLBuffer.UsagePattern.StaticDraw)
            vbo.allocate(verts, len(verts))
            if self._vao is not None:
                program.bind()
                program.enableAttributeArray(0)
                program.enableAttributeArray(1)
                program.setAttributeBuffer(0, 0x1406, 0, 2, 16)
                program.setAttributeBuffer(1, 0x1406, 8, 2, 16)
                program.release()
                self._vao.release()
            vbo.release()

            self._vbo = vbo
            self._program = program
            self.gl_ready = True
        except Exception:
            self._fail_gl()

    def _ensure_textures(self, width, height, chroma):
        if self._tex_dims == (width, height, chroma) and all(t is not None for t in self._textures):
            return
        self._release_textures()
        uv_w = width if chroma == "yuv444p" else (width + 1) // 2
        uv_h = height if chroma == "yuv444p" else (height + 1) // 2
        sizes = ((width, height), (uv_w, uv_h), (uv_w, uv_h))
        for idx, (tw, th) in enumerate(sizes):
            tex = QOpenGLTexture(QOpenGLTexture.Target.Target2D)
            tex.setFormat(QOpenGLTexture.TextureFormat.R8_UNorm)
            tex.setSize(tw, th)
            tex.setMinMagFilters(
                QOpenGLTexture.Filter.Linear, QOpenGLTexture.Filter.Linear
            )
            tex.setWrapMode(QOpenGLTexture.WrapMode.ClampToEdge)
            tex.allocateStorage()
            if not tex.isCreated() or tex.textureId() == 0:
                raise RuntimeError("OpenGL YUV texture allocation failed")
            self._textures[idx] = tex
        self._tex_dims = (width, height, chroma)

    def _upload_frame(self, frame):
        self._ensure_textures(frame.width, frame.height, frame.chroma)
        opts_y = QOpenGLPixelTransferOptions()
        opts_y.setAlignment(1)
        if frame.y_stride != frame.width:
            opts_y.setRowLength(frame.y_stride)
        self._textures[0].setData(
            QOpenGLTexture.PixelFormat.Red,
            QOpenGLTexture.PixelType.UInt8,
            frame.y,
            opts_y,
        )
        uv_w = frame.width if frame.chroma == "yuv444p" else (frame.width + 1) // 2
        opts_uv = QOpenGLPixelTransferOptions()
        opts_uv.setAlignment(1)
        if frame.uv_stride != uv_w:
            opts_uv.setRowLength(frame.uv_stride)
        self._textures[1].setData(
            QOpenGLTexture.PixelFormat.Red,
            QOpenGLTexture.PixelType.UInt8,
            frame.u,
            opts_uv,
        )
        self._textures[2].setData(
            QOpenGLTexture.PixelFormat.Red,
            QOpenGLTexture.PixelType.UInt8,
            frame.v,
            opts_uv,
        )

    def paintGL(self):
        started = time.perf_counter()
        ctx = self.context()
        if not self.gl_ready or ctx is None or self._program is None or self._vbo is None:
            return
        fn = QOpenGLFunctions(ctx)
        fn.initializeOpenGLFunctions()
        dpr = max(1.0, float(self.devicePixelRatioF()))
        full_w = max(1, int(round(self.width() * dpr)))
        full_h = max(1, int(round(self.height() * dpr)))
        fn.glViewport(0, 0, full_w, full_h)
        fn.glClearColor(0.0706, 0.0667, 0.0588, 1.0)  # #12110F
        fn.glClear(0x00004000)  # GL_COLOR_BUFFER_BIT

        frame = self._frame
        if frame is None:
            return
        try:
            if self._pending_upload:
                self._upload_frame(frame)
                self._pending_upload = False
            if self._viewport_rect is not None and not self._viewport_rect.isEmpty():
                r = self._viewport_rect
                vx = int(round(r.x() * dpr))
                vw = max(1, int(round(r.width() * dpr)))
                vh = max(1, int(round(r.height() * dpr)))
                vy = max(0, full_h - int(round((r.y() + r.height()) * dpr)))
                fn.glViewport(vx, vy, vw, vh)

            prog = self._program
            prog.bind()
            self._textures[0].bind(0)
            self._textures[1].bind(1)
            self._textures[2].bind(2)
            prog.setUniformValue(self._loc_y, 0)
            prog.setUniformValue(self._loc_u, 1)
            prog.setUniformValue(self._loc_v, 2)
            if self._loc_texel >= 0:
                prog.setUniformValue(
                    self._loc_texel,
                    1.0 / max(1, frame.width),
                    1.0 / max(1, frame.height),
                )
            if self._loc_sharpness >= 0:
                prog.setUniformValue(self._loc_sharpness, float(self.sharpness))
            if self._loc_full_range >= 0:
                prog.setUniformValue(self._loc_full_range, 1.0 if frame.full_range else 0.0)

            if self._vao is not None:
                self._vao.bind()
                fn.glDrawArrays(0x0005, 0, 4)  # GL_TRIANGLE_STRIP
                self._vao.release()
            else:
                self._vbo.bind()
                prog.enableAttributeArray(0)
                prog.enableAttributeArray(1)
                prog.setAttributeBuffer(0, 0x1406, 0, 2, 16)  # GL_FLOAT
                prog.setAttributeBuffer(1, 0x1406, 8, 2, 16)
                fn.glDrawArrays(0x0005, 0, 4)  # GL_TRIANGLE_STRIP
                prog.disableAttributeArray(0)
                prog.disableAttributeArray(1)
                self._vbo.release()
            prog.release()

            if frame.frame_id != self._last_frame_id:
                self._last_frame_id = frame.frame_id
                self.painted += 1
                self.paint_ms += (time.perf_counter() - started) * 1000
        except Exception:
            self._fail_gl()

    def cleanup(self):
        if self.context() is not None:
            try:
                self.makeCurrent()
                self._release_textures()
                if self._vbo is not None:
                    self._vbo.destroy()
                    self._vbo = None
                if self._vao is not None:
                    self._vao.destroy()
                    self._vao = None
                self._program = None
                self.doneCurrent()
            except Exception:
                pass
