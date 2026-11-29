"""OpenGL rendering of the desktop glass and synchronized lyric text."""

import ctypes as C
from ctypes import wintypes as W
import math
import struct

from PyQt6.QtCore import QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QPainter, QVector2D, QVector4D
from PyQt6.QtOpenGL import (
    QOpenGLBuffer, QOpenGLFramebufferObject, QOpenGLShader, QOpenGLShaderProgram,
    QOpenGLTimerQuery, QOpenGLVertexArrayObject,
)
from PyQt6.QtOpenGLWidgets import QOpenGLWidget
from PyQt6.QtWidgets import QApplication

from .. import windows
from ..glass_material import GLASS, LENS, background_tone, sample_background
from ..lyric_paint import lyric_font, lyric_layer, lyric_pan, lyric_pan_window, word_sweep_x


VERTEX = """#version 330 core
layout(location=0) in vec2 aPosition;
layout(location=1) in vec2 aUv;
out vec2 uv;
void main() { uv = aUv; gl_Position = vec4(aPosition,0.0,1.0); }
"""
BLUR = """#version 330 core
in vec2 uv; out vec4 outputColor;
uniform sampler2D uSource;
uniform vec2 uAxis;
uniform float uSigma;
uniform int uRadius;
uniform vec4 uBounds;
uniform float uFlipY;
void main() {
    vec3 sum=vec3(0); float total=0;
    for(int i=-uRadius;i<=uRadius;i++) {
        float x=float(i)/uSigma, weight=exp(-0.5*x*x);
        vec2 center=vec2(uv.x,mix(uv.y,1.-uv.y,uFlipY));
        vec2 p=clamp(center+uAxis*float(i),uBounds.xy,uBounds.zw);
        sum+=texture(uSource,p).rgb*weight; total+=weight;
    }
    outputColor=vec4(sum/total,1);
}
"""


class GlassView(QOpenGLWidget):
    failed = pyqtSignal(str)
    tone_changed = pyqtSignal()

    def __init__(self, settings, capture, parent, *, settings_surface=False):
        super().__init__(parent)
        self.settings, self.capture = settings, capture
        self.settings_surface = settings_surface
        self.corner_radius = 30. if settings_surface else 0.
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents,not settings_surface)
        self.ready = False
        self.new_frame = False
        self.frame_geometry = None
        self.texture_size = (0, 0)
        self.texture_rect = None
        self.texture_bounds = (0., 0., 1., 1.)
        self.texture_top_down = False
        self.scene_key = None
        self.pixel_key = None
        self.background_changed = False
        self.uploaded_revision = None
        self.blur_key = None
        self.fbos = []
        self.lens_fbo = None
        self.lens_size = (0, 0)
        self.texture = C.c_uint(0)
        self.frames = 0
        self.capture_ms = 0.
        self.gpu_ms = None
        self.gpu_pending = False
        self.show_text = not settings_surface
        self.primary_text = "等待 Apple Music"
        self.secondary_text = "播放音乐后显示歌曲与进度"
        self.lyrics = None
        self.scroll_position = -1.
        self.pan_position = (-1, 0.)
        self.lyric_time = 0.
        self.lyric_end_time = None
        self.control_space = 0
        self.lyric_index = -1
        self.lyric_image_key = None
        self.dark_text = True
        self.night = None
        self.background_colors = ()
        self.tint_alpha = background_tone((), False)
        self.renderer = "正在初始化显卡…"
        self.update_appearance()
        QApplication.styleHints().colorSchemeChanged.connect(self.update_appearance)
        self.frameSwapped.connect(self.swapped)

    def update_appearance(self):
        mode = self.settings["appearance_mode"]
        night = mode == "night" or (mode == "system" and windows.system_is_dark())
        self.set_night(night)

    def material_tone(self, colors, night):
        floor = (.40 if night else .56) if self.settings_surface else 0.
        return max(floor, background_tone(colors, night))

    def set_night(self, night):
        if self.night == night:
            return
        self.night = night
        self.dark_text = not night
        self.tint_alpha = self.material_tone(self.background_colors, night)
        self.lyric_image_key = None
        self.tone_changed.emit()
        self.update()

    def swapped(self):
        self.frames += 1

    def lyric_width(self):
        return max(1, self.width() - self.control_space)

    def set_lyrics(self, document, position=0.):
        self.lyrics = document
        if document is None:
            self.lyric_image = None
        self.lyric_time = position
        self.lyric_end_time = None
        self.lyric_index = document.index_at(position) if document else -1
        self.scroll_position = document.scroll_at(position) if document else -1.
        self.pan_position = lyric_pan(document, position, self.lyric_width(), self.settings["lyric_font"],
                                      font_size=self.settings["lyric_font_size"])
        self.word_sweep_key = self.word_progress()
        self.lyric_image_key = None
        self.update()

    def set_lyric_time(self, position, end_time=None):
        if self.lyrics is None:
            return
        self.lyric_index = self.lyrics.index_at(position)
        self.lyric_time = position
        self.lyric_end_time = end_time
        scroll = self.lyrics.scroll_at(position)
        pan = lyric_pan(self.lyrics, position, self.lyric_width(), self.settings["lyric_font"], end_time,
                        self.settings["lyric_font_size"])
        sweep = self.word_progress()
        if abs(scroll - self.scroll_position) > 1e-7 or pan != self.pan_position or sweep != self.word_sweep_key:
            self.scroll_position, self.pan_position = scroll, pan
            self.word_sweep_key = sweep
            self.update()

    def word_progress(self):
        if self.lyrics is None or self.lyric_index < 0:
            return None
        line = self.lyrics.lines[self.lyric_index]
        sweep = word_sweep_x(line, self.lyric_time, self.settings["lyric_font"], self.settings["lyric_font_size"])
        return None if sweep is None else round(sweep * self.devicePixelRatioF())

    def lyric_animation_delay(self):
        """Seconds until the next scroll or pan, with zero during motion."""
        document, index, position = self.lyrics, self.lyric_index, self.lyric_time
        if document is None or (self.lyric_end_time is not None and position >= self.lyric_end_time):
            return None
        starts = []
        span = document.scroll_span(index)
        if span > 0:
            starts.append(document.lines[index + 1].time - span)
        words = document.word_animation_delay(index, position)
        if words is not None:
            starts.append(position + words)
        pan = lyric_pan_window(document, index, self.lyric_width(), self.settings["lyric_font"], self.lyric_end_time,
                               self.settings["lyric_font_size"])
        if pan is not None and position < pan[1]:
            starts.append(pan[0])
        return max(0., min(starts) - position) if starts else None

    def initializeGL(self):
        try:
            self.gl = C.WinDLL("opengl32")
            signatures = {
                "glViewport": (None, C.c_int, C.c_int, C.c_int, C.c_int),
                "glClearColor": (None, C.c_float, C.c_float, C.c_float, C.c_float),
                "glClear": (None, C.c_uint), "glDisable": (None, C.c_uint),
                "glDrawArrays": (None, C.c_uint, C.c_int, C.c_int),
                "glGenTextures": (None, C.c_int, C.POINTER(C.c_uint)),
                "glDeleteTextures": (None, C.c_int, C.POINTER(C.c_uint)),
                "glBindTexture": (None, C.c_uint, C.c_uint),
                "glTexParameteri": (None, C.c_uint, C.c_uint, C.c_int),
                "glTexImage2D": (None, C.c_uint, C.c_int, C.c_int, C.c_int, C.c_int, C.c_int, C.c_uint, C.c_uint, C.c_void_p),
                "glTexSubImage2D": (None, C.c_uint, C.c_int, C.c_int, C.c_int, C.c_int, C.c_int, C.c_uint, C.c_uint, C.c_void_p),
                "glGetString": (C.c_char_p, C.c_uint),
            }
            for name, signature in signatures.items():
                windows.api(self.gl, name, *signature)
            get_proc = windows.api(self.gl, "wglGetProcAddress", C.c_void_p, C.c_char_p)
            self.bind_fbo = C.WINFUNCTYPE(None, C.c_uint, C.c_uint)(get_proc(b"glBindFramebuffer"))
            self.active_texture = C.WINFUNCTYPE(None, C.c_uint)(get_proc(b"glActiveTexture"))
            self.renderer = self.gl.glGetString(0x1F01).decode("utf-8", errors="replace")
            windows.LOG.info("Renderer: %s; OpenGL: %s", self.renderer, self.gl.glGetString(0x1F02))
            self.blur_program, self.glass_program, self.lens_program = (
                self.program(fragment) for fragment in (windows.BLUR, GLASS, LENS))
            self.vao, self.vbo = QOpenGLVertexArrayObject(self), QOpenGLBuffer()
            if not self.vao.create() or not self.vbo.create():
                raise RuntimeError("无法创建显卡绘制缓冲区")
            self.vao.bind(); self.vbo.bind()
            vertices = (-1., -1., 0., 0., 1., -1., 1., 0., -1., 1., 0., 1.,
                        -1., 1., 0., 1., 1., -1., 1., 0., 1., 1., 1., 1.)
            data = struct.pack("24f", *vertices)
            self.vbo.allocate(data, len(data))
            self.blur_program.bind()
            for slot, offset in ((0, 0), (1, 8)):
                self.blur_program.enableAttributeArray(slot)
                self.blur_program.setAttributeBuffer(slot, 0x1406, offset, 2, 16)
            self.vao.release(); self.vbo.release(); self.blur_program.release()
            self.gl.glGenTextures(1, C.byref(self.texture))
            self.gl.glBindTexture(0x0DE1, self.texture.value)
            for key, value in ((0x2801, 0x2601), (0x2800, 0x2601), (0x2802, 0x812F), (0x2803, 0x812F)):
                self.gl.glTexParameteri(0x0DE1, key, value)
            self.query = QOpenGLTimerQuery(self)
            self.query_enabled = self.query.create()
            self.ready = True
            self.context().aboutToBeDestroyed.connect(self.shutdown, Qt.ConnectionType.DirectConnection)
        except Exception as exc:
            windows.LOG.exception("OpenGL initialization failed")
            QTimer.singleShot(0, lambda message=str(exc): self.failed.emit(message))

    def program(self, fragment):
        program = QOpenGLShaderProgram(self)
        if not program.addShaderFromSourceCode(QOpenGLShader.ShaderTypeBit.Vertex, windows.VERTEX):
            raise RuntimeError(program.log())
        if not program.addShaderFromSourceCode(QOpenGLShader.ShaderTypeBit.Fragment, fragment) or not program.link():
            raise RuntimeError(program.log())
        return program

    def take_frame(self, refresh=True):
        started = windows.time.perf_counter()
        self.background_changed = False
        dpr = self.devicePixelRatioF()
        pad = math.ceil(12 * dpr)
        hwnd = int(self.window().winId())
        dragging = (getattr(self.window(), "drag_anchor", None) is not None
                    or getattr(self.window(), "backdrop_dragging", False))
        options = dict(margin=math.ceil(256*dpr)) if dragging else {}
        if not refresh:
            options["refresh"] = False
        geometry = self.capture.capture(hwnd, pad, **options)
        if geometry is None:
            return False
        self.frame_geometry = geometry
        fw, fh, _ = self.frame_geometry
        cw, ch = self.capture.size
        ox, oy = getattr(self.capture, "offset", (pad, pad))
        revision = getattr(self.capture, "revision", None)
        pixel_key = (revision, cw, ch)
        scene_key = (pixel_key, geometry, ox, oy)
        self.background_changed = revision is None or pixel_key != self.pixel_key
        self.capture_ms = self.capture.capture_ms + (windows.time.perf_counter() - started) * 1000
        if revision is not None and scene_key == self.scene_key:
            return True
        pixels = getattr(self.capture, "buffer", None)
        if pixels is None:
            pixels = (C.c_ubyte * (cw*ch*4)).from_address(self.capture.bits.value)
        colors = sample_background(pixels, (cw, ch), (fw, fh), (ox, oy), dpr,
                                   getattr(self.capture, "top_down", False))
        self.background_colors = colors
        self.tint_alpha = self.material_tone(colors, self.night)
        self.capture_ms = self.capture.capture_ms + (windows.time.perf_counter() - started) * 1000
        self.new_frame |= revision is None or revision != self.uploaded_revision
        self.scene_key, self.pixel_key = scene_key, pixel_key
        self.update()
        return True

    def draw(self, program, source, width, height):
        self.gl.glViewport(0, 0, width, height)
        if source is not None:
            self.active_texture(0x84C0)
            self.gl.glBindTexture(0x0DE1, source)
            program.setUniformValue("uSource", 0)
        self.gl.glDrawArrays(0x0004, 0, 6)

    def paintGL(self):
        if not self.ready:
            return
        try:
            self.paint_material()
        except Exception as exc:
            self.ready = False
            windows.LOG.exception("Material rendering failed")
            self.failed.emit(str(exc))

    def paint_material(self):
        self.gl.glDisable(0x0B71); self.gl.glDisable(0x0BE2); self.gl.glDisable(0x0C11)
        self.gl.glClearColor(0., 0., 0., 0.); self.gl.glClear(0x00004000)
        if not self.frame_geometry or (not self.new_frame and not all(self.texture_size)):
            return
        if self.query_enabled and self.gpu_pending and self.query.isResultAvailable():
            self.gpu_ms = self.query.waitForResult() / 1e6
            self.gpu_pending = False
        measure = self.query_enabled and not self.gpu_pending
        if measure:
            self.query.begin()
        self.vao.bind()
        # Keep the last uploaded texture usable while native capture resources are rebuilt.
        cw, ch = self.capture.size if self.new_frame else self.texture_size
        self.active_texture(0x84C0)
        self.gl.glBindTexture(0x0DE1, self.texture.value)
        if self.new_frame:
            if self.texture_size != (cw, ch):
                self.gl.glTexImage2D(0x0DE1, 0, 0x8058, cw, ch, 0, 0x80E1, 0x1401, self.capture.bits)
                self.texture_size = cw, ch
                self.fbos = [QOpenGLFramebufferObject(cw, ch) for _ in range(2)]
                if not all(f.isValid() for f in self.fbos):
                    raise RuntimeError("无法创建模糊缓冲区")
                # Qt's FBO textures default to nearest sampling. Keep both passes continuous.
                for fbo in self.fbos:
                    self.gl.glBindTexture(0x0DE1, fbo.texture())
                    for key, value in ((0x2801, 0x2601), (0x2800, 0x2601), (0x2802, 0x812F), (0x2803, 0x812F)):
                        self.gl.glTexParameteri(0x0DE1, key, value)
            else:
                self.gl.glTexSubImage2D(0x0DE1, 0, 0, 0, cw, ch, 0x80E1, 0x1401, self.capture.bits)
            self.texture_rect = getattr(self.capture, "source_rect", None)
            self.texture_top_down = getattr(self.capture, "top_down", False)
            self.texture_bounds = self.capture.bounds
            self.uploaded_revision = getattr(self.capture, "revision", None)
            self.blur_key = None
            self.new_frame = False
        source = self.texture.value
        bounds = QVector4D(*self.texture_bounds)
        sigma = 2.
        if sigma > .01:
            sigma *= self.devicePixelRatioF()
            if self.blur_key != sigma:
                program = self.blur_program
                program.bind(); program.setUniformValue("uBounds", bounds)
                spacing = max(1., 3 * sigma / 128)
                program.setUniformValue("uSigma", float(sigma / spacing))
                program.setUniformValue("uRadius", min(128, math.ceil(3 * sigma / spacing)))
                for index, fbo in enumerate(self.fbos):
                    fbo.bind()
                    program.setUniformValue("uFlipY", float(index == 0 and self.texture_top_down))
                    program.setUniformValue("uAxis", QVector2D(spacing / cw, 0) if index == 0 else QVector2D(0, spacing / ch))
                    self.draw(program, source, fbo.width(), fbo.height())
                    source = fbo.texture()
                program.release()
                self.blur_key = sigma
            source = self.fbos[-1].texture()
        fw, fh, pad = self.frame_geometry
        size = (max(1, round(fw / self.devicePixelRatioF())),
                max(1, round(fh / self.devicePixelRatioF())))
        rim = max(4, round(min(40., min(size) / 3.5)))
        if self.lens_size != size:
            self.lens_fbo = QOpenGLFramebufferObject(*size)
            if not self.lens_fbo.isValid():
                raise RuntimeError("无法创建显卡绘制缓冲区")
            self.lens_fbo.bind()
            program = self.lens_program
            program.bind()
            program.setUniformValue("uSize", QVector2D(*size))
            program.setUniformValue("uRim", float(rim))
            program.setUniformValue("uCornerRadius", self.corner_radius)
            self.draw(program, None, *size)
            program.release()
            self.active_texture(0x84C1)
            self.gl.glBindTexture(0x0DE1, self.lens_fbo.texture())
            for key, value in ((0x2801, 0x2601), (0x2800, 0x2601), (0x2802, 0x812F), (0x2803, 0x812F)):
                self.gl.glTexParameteri(0x0DE1, key, value)
            self.lens_size = size
        self.bind_fbo(0x8D40, self.defaultFramebufferObject())
        program = self.glass_program
        program.bind()
        program.setUniformValue("uFrameSize", QVector2D(fw, fh))
        program.setUniformValue("uCaptureSize", QVector2D(cw, ch))
        program.setUniformValue("uBounds", bounds)
        sample_origin = QVector2D(pad, pad)
        if self.texture_rect is not None:
            point = W.POINT()
            if not windows.client_origin(int(self.window().winId()), C.byref(point)):
                raise C.WinError(C.get_last_error())
            sample_origin = QVector2D(point.x-self.texture_rect[1], self.texture_rect[2]+ch-point.y-fh)
        program.setUniformValue("uOrigin", sample_origin)
        program.setUniformValue("uDpr", float(self.devicePixelRatioF()))
        program.setUniformValue("uNight", float(self.night))
        program.setUniformValue("uTintAlpha", float(self.tint_alpha))
        program.setUniformValue("uRim", float(rim))
        program.setUniformValue("uCornerRadius", self.corner_radius)
        self.active_texture(0x84C1)
        self.gl.glBindTexture(0x0DE1, self.lens_fbo.texture())
        program.setUniformValue("uLens", 1)
        self.draw(program, source, fw, fh)
        program.release(); self.vao.release()
        if measure:
            self.query.end(); self.gpu_pending = True
        if self.show_text and self.lyrics is not None:
            family = self.settings["lyric_font"]
            font_size = self.settings["lyric_font_size"]
            width = self.lyric_width()
            pan = lyric_pan(self.lyrics, self.lyric_time, width, family, self.lyric_end_time, font_size)
            key = (id(self.lyrics), self.scroll_position, pan, width, self.height(), self.devicePixelRatioF(),
                   self.dark_text, family, font_size, self.word_progress())
            if key != self.lyric_image_key:
                self.lyric_image = lyric_layer(self.lyrics, self.scroll_position, width, self.height(),
                                               self.devicePixelRatioF(), self.dark_text, family, pan, glass=True,
                                               target=getattr(self, "lyric_image", None), position=self.lyric_time,
                                               font_size=font_size)
                self.lyric_image_key = key
            painter = QPainter(self)
            if self.night:
                painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Plus)
            painter.drawImage(0, 0, self.lyric_image); painter.end()
        elif self.show_text:
            painter = QPainter(self)
            if self.night:
                painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Plus)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            font = lyric_font(self.settings["lyric_font"])
            painter.setFont(font)
            width = self.lyric_width()
            center = QRectF(16, self.height() / 2 - 28, width - 32, 36)
            title = painter.fontMetrics().elidedText(self.primary_text, Qt.TextElideMode.ElideRight,
                                                     max(1, width - 32))
            painter.setPen(QColor(0, 0, 0, 219) if self.dark_text else QColor(255, 255, 255, 240))
            painter.drawText(center, Qt.AlignmentFlag.AlignCenter, title)
            font.setPixelSize(13); painter.setFont(font)
            subtitle = painter.fontMetrics().elidedText(self.secondary_text, Qt.TextElideMode.ElideRight,
                                                        max(1, width - 32))
            painter.setPen(QColor(0, 0, 0, 153) if self.dark_text else QColor(255, 255, 255, 163))
            painter.drawText(QRectF(16, self.height() / 2 + 9, width - 32, 23),
                             Qt.AlignmentFlag.AlignCenter, subtitle)
            painter.end()

    def release_material_frame(self):
        """Drop hidden panel pixels while keeping its working GL composition intact."""
        if not self.ready:
            return
        self.makeCurrent()
        try:
            self.fbos = []; self.lens_fbo = None
            self.gl.glBindTexture(0x0DE1, self.texture.value)
            self.gl.glTexImage2D(0x0DE1,0,0x8058,1,1,0,0x80E1,0x1401,None)
            self.texture_size = self.lens_size = (0,0)
            self.frame_geometry = self.texture_rect = None
            self.scene_key = self.pixel_key = self.blur_key = self.uploaded_revision = None
            self.new_frame = False
        finally:
            self.doneCurrent()

    def shutdown(self):
        if not self.ready:
            return
        self.makeCurrent()
        self.query.destroy(); self.fbos = []; self.lens_fbo = None
        self.gl.glDeleteTextures(1, C.byref(self.texture))
        self.vbo.destroy(); self.vao.destroy()
        self.blur_program.removeAllShaders(); self.glass_program.removeAllShaders(); self.lens_program.removeAllShaders()
        self.ready = False
        self.doneCurrent()
