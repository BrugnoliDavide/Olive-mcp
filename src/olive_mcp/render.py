"""Preview and export of a sequence without Olive's window.

Olive 0.2 has no working command line export, so this module walks the same node
graph and reproduces its result with ffmpeg (decode, encode) and PIL / numpy
(compositing). Blending happens in linear light, as in Olive. Nodes it does not
know are passed through and reported.
"""

from __future__ import annotations

import io
import os
import queue
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from fractions import Fraction
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageOps

from . import catalog as C
from . import text as T
from .media import NO_WINDOW, MediaInfo, last_error, probe, tool
from .model import Node, color_from_node
from .timeline import Sequence, chain, length, media_time, speed
from .util import OliveError, resolve_path, seconds, to_linear

F0 = Fraction(0)
TO_LIN = np.array([to_linear(i / 255) for i in range(256)], np.float32)
_g = np.linspace(0, 1, 65536)
TO_BYTE = np.round(255 * np.where(_g < 0.018, _g * 4.5, 1.099 * _g ** 0.45 - 0.099)).astype(np.uint8)


def to_byte(lin: np.ndarray) -> np.ndarray:
    # addWeighted is used as a fast "scale, round and clamp to 16 bit"
    return TO_BYTE[cv2.addWeighted(lin, 65535, lin, 0, 0, dtype=cv2.CV_16U)]


# --- parameters over time ------------------------------------------------------------

def _solve_bezier(t, p0, p1, p2, p3) -> float:
    lo, hi = 0.0, 1.0
    for _ in range(40):
        u = (lo + hi) / 2
        v = 1 - u
        x = v**3 * p0[0] + 3 * v * v * u * p1[0] + 3 * v * u * u * p2[0] + u**3 * p3[0]
        lo, hi = (u, hi) if x < t else (lo, u)
    v = 1 - u
    return v**3 * p0[1] + 3 * v * v * u * p1[1] + 3 * v * u * u * p2[1] + u**3 * p3[1]


def key_value(keys: list[tuple], t: float) -> float:
    if t <= keys[0][0]:
        return keys[0][1]
    for a, b in zip(keys, keys[1:]):
        t0, t1 = float(a[0]), float(b[0])
        if t < t1:
            if a[2] == 1 or t1 == t0:
                return a[1]
            if a[2] == 2 or b[2] == 2:
                p0, p3 = (t0, a[1]), (t1, b[1])
                p1 = (t0 + a[4][0], a[1] + a[4][1]) if a[2] == 2 else p0
                p2 = (t1 + b[3][0], b[1] + b[3][1]) if b[2] == 2 else p3
                return _solve_bezier(t, p0, p1, p2, p3)
            return a[1] + (b[1] - a[1]) * (t - t0) / (t1 - t0)
    return keys[-1][1]


class Values:
    """Evaluates node inputs, caching the parsed XML."""

    def __init__(self):
        self.cache: dict = {}

    def entry(self, n: Node, inp: str):
        k = (n.ptr, inp)
        if k not in self.cache:
            static = n.get(inp)
            keys = n.keyframes(inp) if n.is_keyframed(inp) else None
            if keys and all(keys):
                self.cache[k] = (static, keys)
            else:
                self.cache[k] = (static, None)
        return self.cache[k]

    def animated(self, n: Node, inp: str) -> bool:
        return self.entry(n, inp)[1] is not None

    def __call__(self, n: Node, inp: str, t: Fraction):
        static, keys = self.entry(n, inp)
        if keys is None:
            return static
        v = [key_value(k, float(t)) for k in keys]
        if isinstance(static, tuple):
            return tuple(v)
        if isinstance(static, bool):
            return v[0] >= 0.5
        return int(v[0]) if isinstance(static, int) else v[0]

    def peak(self, n: Node, inp: str) -> tuple:
        static, keys = self.entry(n, inp)
        if keys is None:
            return static if isinstance(static, tuple) else (static,)
        return tuple(max(abs(k[1]) for k in track) for track in keys)


# --- decoding ----------------------------------------------------------------------------

class Decoder:
    """Frames of one file at media times m0, m0+step, m0+2*step..."""

    def __init__(self, info: MediaInfo, size: tuple[int, int], fps: Fraction, sp: Fraction):
        self.info, self.size, self.fps, self.sp = info, size, fps, sp
        self.mode = "RGBA" if info.has_alpha else "RGB"
        self.nbytes = size[0] * size[1] * len(self.mode)
        self.proc: subprocess.Popen | None = None

    def open(self, m0: Fraction, count: int | None = None) -> None:
        self.close()
        info = self.info
        args = [tool("ffmpeg"), "-v", "error", "-nostdin", "-noautorotate"]
        flt = []
        if not info.still:
            # start a little early so the frame on screen at m0 is included
            pad = min(m0, 2 / (info.fps or Fraction(25)))
            args += ["-ss", f"{float(m0 - pad):.6f}"]
            shift = float(pad) + 0.002
            flt.append(f"setpts=(PTS*TB-{shift:.6f})/{float(self.sp or 1):.6f}/TB")
            flt.append(f"fps=fps={self.fps}:start_time=0:round=up")
        flt.append(f"scale={self.size[0]}:{self.size[1]}:flags=bicubic")
        args += ["-i", info.path, "-map", "0:v:0", "-an", "-sn", "-vf", ",".join(flt)]
        if info.still or count:
            args += ["-frames:v", str(1 if info.still else count)]
        args += ["-f", "rawvideo", "-pix_fmt", "rgb24" if self.mode == "RGB" else "rgba", "-"]
        self.err = tempfile.TemporaryFile()
        self.proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=self.err,
                                     stdin=subprocess.DEVNULL, creationflags=NO_WINDOW,
                                     bufsize=1024 * 1024)

    def read(self) -> Image.Image | None:
        data = self.proc.stdout.read(self.nbytes) if self.proc else b""
        if len(data) < self.nbytes:
            return None
        return Image.frombuffer(self.mode, self.size, data, "raw", self.mode, 0, 1)

    def error(self) -> str:
        self.err.seek(0)
        return last_error(self.err.read())

    def close(self) -> None:
        if self.proc:
            self.proc.stdout.close()
            self.proc.kill()
            self.proc.wait()
            self.err.close()
            self.proc = None


class ClipFrames:
    """Source frames of a clip addressed by frame number relative to the clip start."""

    REVERSE_CHUNK = 24

    def __init__(self, clip: Node, info: MediaInfo, size, fps: Fraction, single: bool):
        self.clip, self.info, self.fps, self.single = clip, info, fps, single
        self.sp = speed(clip)
        self.dec = Decoder(info, size, fps, self.sp)
        self.reverse = clip.get("reverse_in")
        self.loop = clip.get("loop_in")
        self.next: int | None = None
        self.last: Image.Image | None = None
        self.held = 0
        self.chunk: dict[int, Image.Image | None] = {}

    def _at(self, k: int) -> Fraction:
        return media_time(self.clip, k / self.fps)

    def _still(self, m: Fraction) -> Image.Image | None:
        if self.last is None:
            self.dec.open(m, 1)
            self.last = self.dec.read()
            if self.last is None:
                raise OliveError(f"Cannot decode {self.info.path}: {self.dec.error()}")
            self.dec.close()
        return self.last

    def get(self, k: int) -> Image.Image | None:
        info = self.info
        if info.still or not self.sp:
            return self._still(self._at(k))
        frame = 1 / (info.fps or self.fps)
        m = self._at(k)
        if self.reverse:
            m = min(m, max(F0, info.duration - frame)) if m <= info.duration else m
        if m < 0 or m >= info.duration:
            if self.loop == 1:
                m %= info.duration
                if self.reverse or self.next != k or m < self.sp / self.fps:
                    self.next = None
            elif self.loop == 2:
                m = min(max(m, F0), max(F0, info.duration - frame))
                self.next = None
            else:
                return None
        if self.reverse:
            return self._reversed(k, m)
        if self.next != k:
            self.dec.open(m, 1 if self.single else None)
            self.last, self.held = None, 0
        img = self.dec.read()
        if img is None:
            # tolerate a container that claims to be slightly longer than its video
            self.held += 1
            if self.last is None and self.held == 1 and m > frame * 3:
                self.dec.open(m - 3 * frame)
                while (f := self.dec.read()) is not None:
                    self.last = f
            if self.last is None and self.held == 1:
                raise OliveError(f"Cannot decode {info.path}: {self.dec.error()}")
            img = self.last if self.held <= 3 or self.loop else None
        else:
            self.last, self.held = img, 0
        self.next = k + 1
        return img

    def _reversed(self, k: int, m: Fraction) -> Image.Image | None:
        if k not in self.chunk:
            n = 1 if self.single else self.REVERSE_CHUNK
            step = self.sp / self.fps
            n = max(1, min(n, int(m / step) + 1))
            self.dec.open(m - (n - 1) * step, n)
            frames = [self.dec.read() for _ in range(n)]
            self.dec.close()
            self.chunk = {k + n - 1 - i: f for i, f in enumerate(frames)}
        return self.chunk[k]

    def close(self) -> None:
        self.dec.close()


# --- compositing ----------------------------------------------------------------------------

@dataclass
class Tex:
    """An image plus the size it stands for in sequence pixels and a pending opacity."""

    img: Image.Image
    w: float
    h: float
    alpha: float = 1.0


def opaque(img: Image.Image) -> bool:
    return img.mode == "RGB" or img.getextrema()[3][0] == 255


# Pixels are processed a few rows at a time: strips fit in the CPU cache, which is several
# times faster than working on whole float frames and needs far less memory.
STRIP = 32
cv2.setNumThreads(1)  # exports already run one compositor per thread


def _lut(alpha: float) -> np.ndarray:
    lut = np.empty((256, 1, 4), np.float32)
    lut[..., :3] = TO_LIN[:, None, None] * alpha
    lut[:, 0, 3] = np.arange(256) * (alpha / 255)
    return lut


def _linear(a: np.ndarray, lut: np.ndarray) -> np.ndarray:
    """8 bit RGB(A) rows -> linear premultiplied float RGBA."""
    if a.shape[2] == 3:
        return cv2.LUT(cv2.cvtColor(a, cv2.COLOR_RGB2RGBA), lut)
    m = a[..., 3]
    return cv2.multiply(cv2.LUT(a, lut), cv2.merge((m, m, m, np.full_like(m, 255))),
                        scale=1 / 255, dtype=cv2.CV_32F)


def _pixels(tex: Tex, size) -> np.ndarray:
    return np.asarray(tex.img if tex.img.size == size else tex.img.resize(size, Image.BILINEAR))


def premultiplied(tex: Tex, size) -> np.ndarray:
    """Canvas-sized linear premultiplied float RGBA."""
    return _linear(_pixels(tex, size), _lut(tex.alpha))


def blend(canvas: np.ndarray, layers: list[tuple[Tex, float]], color=None) -> None:
    """Add up the weighted layers (and a linear premultiplied colour) in linear light and
    composite the sum over the canvas, in place."""
    h, w = canvas.shape[:2]
    src = [(_pixels(t, (w, h)), _lut(t.alpha * k)) for t, k in layers if t.alpha * k > 0]
    if not src and color is None:
        return
    for y in range(0, h, STRIP):
        rows = canvas[y:y + STRIP]
        parts = [_linear(a[y:y + STRIP], lut) for a, lut in src]
        if color is not None:
            parts.append(np.broadcast_to(color, (*rows.shape[:2], 4)).astype(np.float32))
        top = parts[0]
        for q in parts[1:]:
            top = cv2.add(top, q)
        keep = 1 - top[..., 3]
        base = cv2.multiply(cv2.LUT(rows, TO_LIN), cv2.merge((keep, keep, keep)))
        rows[:] = to_byte(cv2.add(base, cv2.cvtColor(top, cv2.COLOR_RGBA2RGB)))


def warp(img: Image.Image, size, m) -> Image.Image:
    """Affine transform with clean edges; m maps output to input as in Image.transform."""
    a, b, c, d, e, f = m
    # PIL measures from pixel corners, OpenCV from pixel centres
    mat = np.array([[a, b, c + (a + b - 1) / 2], [d, e, f + (d + e - 1) / 2]])
    w, h = size
    flags = cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP
    if opaque(img):
        src = np.asarray(img.convert("RGB"))
        rgb = cv2.warpAffine(src, mat, size, flags=flags, borderMode=cv2.BORDER_REPLICATE)
        corners = mat @ np.array([[0, w - 1, 0, w - 1], [0, 0, h - 1, h - 1], [1, 1, 1, 1]])
        if (corners >= -0.01).all() and (corners[0] <= img.width - 0.99).all() \
                and (corners[1] <= img.height - 0.99).all():
            return Image.fromarray(rgb)  # covers the whole canvas
        alpha = cv2.warpAffine(np.full(src.shape[:2], 255, np.uint8), mat, size, flags=flags)
        return Image.fromarray(cv2.merge((*cv2.split(rgb), alpha)), "RGBA")
    out = cv2.warpAffine(np.asarray(img.convert("RGBa")), mat, size, flags=flags)
    return Image.frombytes("RGBa", size, out.tobytes()).convert("RGBA")


@dataclass
class Compositor:
    seq: Sequence
    scale: float = 1.0
    single: bool = False  # rendering isolated frames: do not decode ahead
    subtitles: bool = False
    warnings: list[str] = field(default_factory=list)

    def __post_init__(self):
        w, h = self.seq.size
        self.size = (max(2, round(w * self.scale / 2) * 2), max(2, round(h * self.scale / 2) * 2))
        self.fps = self.seq.fps
        self.values = Values()
        self.readers: dict[str, ClipFrames] = {}
        self.cache: dict = {}
        self.chains: dict[str, list[Node]] = {}
        self.layout = [(t, t.blocks()) for t in self.seq.tracks("V")
                       if not t.node.get("muted_in")]
        self.subs = [b for t in self.seq.tracks("S") if not t.node.get("muted_in")
                     for b in t.blocks() if b[0].type == C.SUBTITLE] if self.subtitles else []

    def warn(self, s: str) -> None:
        if s not in self.warnings:
            self.warnings.append(s)

    def close(self) -> None:
        for r in self.readers.values():
            r.close()
        self.readers.clear()

    def frame(self, n: int) -> Image.Image:
        t = n / self.fps
        canvas = np.zeros((self.size[1], self.size[0], 3), np.uint8)
        active = set()
        for _, blocks in self.layout:
            for b, i, o in blocks:
                if i <= t < o:
                    self._draw(canvas, b, i, t, blocks, active)
                    break
        for ptr in [p for p in self.readers if p not in active]:
            self.readers.pop(ptr).close()
        for b, i, o in self.subs:
            if i <= t < o:
                self._subtitle(canvas, b.get("text_in"))
        return Image.fromarray(canvas)

    def _draw(self, canvas, b: Node, start, t, blocks, active) -> None:
        if not b.get("enabled_in"):
            return
        if b.type == C.CLIP:
            tex = self.clip(b, t - start, active)
            if tex is None or tex.alpha <= 0:
                return
            if tex.alpha >= 1 and opaque(tex.img):
                img = tex.img.convert("RGB")
                canvas[:] = np.asarray(img if img.size == self.size else img.resize(self.size))
                return
            box = tex.img.getbbox() if tex.img.mode == "RGBA" else None
            if tex.img.size == self.size and tex.img.mode == "RGBA":
                if box:
                    x0, y0, x1, y1 = box
                    part = tex.img.crop(box)
                    if tex.alpha >= 1 and opaque(part):
                        canvas[y0:y1, x0:x1] = np.asarray(part)[..., :3]
                    else:
                        blend(canvas[y0:y1, x0:x1], [(replace(tex, img=part), 1.0)])
                return
            blend(canvas, [(tex, 1.0)])
        elif b.type in C.TRANSITIONS:
            blend(canvas, *self.transition(b, start, t, blocks, active))

    def transition(self, tr: Node, start, t, blocks, active) -> tuple[list, np.ndarray | None]:
        """Weighted layers and colour to add up."""
        d = length(tr)
        starts = {n: i for n, i, _ in blocks}
        a, b = tr.source("out_block_in"), tr.source("in_block_in")

        def layer(c, k):
            if c is None or not c.get("enabled_in"):
                return []
            tex = self.clip(c, t - starts[c], active)
            return [(tex, k)] if tex else []

        curve = lambda x: x * x if tr.get("curve_in") == 1 else (  # noqa: E731
            x**0.5 if tr.get("curve_in") == 2 else x)
        p = float((t - start) / d)
        if tr.type == C.CROSSDISSOLVE:
            return layer(a, curve(1 - p)) + layer(b, curve(p)), None
        col = np.array(self.values(tr, "color_in", t - start), np.float32)
        if a and b:
            out_len = d / 2 - tr.get("center_in")
            local = t - start
            if local < out_len:
                k = curve(1 - float(local / out_len))
                return layer(a, k), col * np.float32(1 - k)
            k = curve(float((local - out_len) / (d - out_len)))
            return layer(b, k), col * np.float32(1 - k)
        k = curve(1 - p if a else p)
        return layer(a or b, k), col * np.float32(1 - k)

    # clip graph

    def clip(self, clip: Node, local: Fraction, active: set) -> Tex | None:
        active.add(clip.ptr)
        nodes = self.chains.get(clip.ptr)
        if nodes is None:
            nodes = self.chains[clip.ptr] = chain(clip)
        t = media_time(clip, local)
        tex: Tex | None = None
        for i, n in enumerate(nodes):
            if n.type == C.FOOTAGE:
                tex = self.footage(clip, n, nodes, local)
                if tex is None:
                    return None
            elif not n.get("enabled_in"):
                continue
            else:
                fn = getattr(self, "fx_" + n.short, None)
                if fn:
                    tex = fn(n, tex, t)
                elif i == 0:
                    self.warn(f"'{n.short}' sources are not drawn in previews and exports made here")
                    return None
                else:
                    self.warn(f"Effect '{n.short}' is in the project but not shown in previews and "
                              "exports made here; Olive will render it")
        return tex

    def footage(self, clip: Node, n: Node, nodes, local: Fraction) -> Tex | None:
        r = self.readers.get(clip.ptr)
        if not r:
            try:
                info = probe(resolve_path(n.get("file_in"), must_exist=True))
            except OliveError as e:
                self.warn(str(e))
                return None
            if not info.has_video:
                return None
            k = self._needed(nodes, info)
            size = (max(1, round(info.width * k)), max(1, round(info.height * k)))
            r = self.readers[clip.ptr] = ClipFrames(clip, info, size, self.fps, self.single)
        img = r.get(round(local * self.fps))
        return Tex(img, r.info.width, r.info.height) if img else None

    def _needed(self, nodes, info: MediaInfo) -> float:
        """Largest decode scale that is useful: never above the original resolution."""
        tf = next((n for n in nodes if n.type == C.TRANSFORM), None)
        if not tf:
            k = max(self.size[0] / info.width, self.size[1] / info.height)
        else:
            sx, sy = self._autoscale(tf.get("autoscale_in"), info.width, info.height)
            peak = self.values.peak(tf, "scale_in")
            k = max(sx, sy) * (peak[0] if tf.get("uniform_scale_in") else max(peak)) * self.scale
        return min(1.0, max(k, 0.01))

    def _autoscale(self, mode: int, w: float, h: float) -> tuple[float, float]:
        sw, sh = self.seq.size
        if mode == 3:
            return sw / w, sh / h
        k = {1: min(sw / w, sh / h), 2: max(sw / w, sh / h)}.get(mode, 1.0)
        return k, k

    # effects: (node, texture or None, time) -> texture

    def fx_transform(self, n, tex, t):
        if tex is None:
            return None
        v = self.values
        px, py = v(n, "pos_in", t)
        ax, ay = v(n, "anchor_in", t)
        rot = v(n, "rot_in", t)
        sx, sy = v(n, "scale_in", t)
        if n.get("uniform_scale_in"):
            sy = sx
        kx, ky = self._autoscale(v(n, "autoscale_in", t), tex.w, tex.h)
        s, (cw, ch) = self.scale, self.size
        iw, ih = tex.img.size
        # texture pixel -> canvas pixel scale
        fx, fy = sx * kx * tex.w / iw * s, sy * ky * tex.h / ih * s
        if abs(fx) < 1e-6 or abs(fy) < 1e-6:
            return None
        seq_w, seq_h = self.seq.size
        if rot % 360 == 0:
            cx = cw / 2 + (px - ax * sx) * s
            cy = ch / 2 + (py - ay * sy) * s
            w, h = abs(iw * fx), abs(ih * fy)
            x0, y0 = cx - w / 2, cy - h / 2
            if abs(w - cw) < 1 and abs(h - ch) < 1 and abs(x0) < 0.75 and abs(y0) < 0.75:
                img = tex.img if (iw, ih) == (cw, ch) else tex.img.resize((cw, ch), Image.BICUBIC)
                return replace(tex, img=img, w=seq_w, h=seq_h)
            if abs(w - iw) < 1 and abs(h - ih) < 1 and not (
                    v.animated(n, "pos_in") or v.animated(n, "scale_in")):
                img = Image.new("RGBA", self.size, (0, 0, 0, 0))
                img.paste(tex.img.convert("RGBA"), (round(x0), round(y0)))
                return replace(tex, img=img, w=seq_w, h=seq_h)
        r = np.radians(rot)
        cos, sin = float(np.cos(r)), float(np.sin(r))
        # canvas = C + P + R * (S * (tex - texcentre)  - S*A); invert it for PIL
        ox, oy = cw / 2 + px * s, ch / 2 + py * s
        a, b = cos / fx, sin / fx
        d, e = -sin / fy, cos / fy
        tx = iw / 2 + ax * sx * s / fx
        ty = ih / 2 + ay * sy * s / fy
        img = warp(tex.img, self.size, (a, b, tx - a * ox - b * oy, d, e, ty - d * ox - e * oy))
        return replace(tex, img=img, w=seq_w, h=seq_h)

    def fx_opacity(self, n, tex, t):
        return tex and replace(tex, alpha=tex.alpha * min(max(self.values(n, "opacity_in", t), 0), 1))

    def fx_crop(self, n, tex, t):
        if tex is None:
            return None
        l, u, r, b = (min(max(self.values(n, f"{k}_in", t), 0), 1)
                      for k in ("left", "top", "right", "bottom"))
        if not any((l, u, r, b)):
            return tex
        w, h = tex.img.size
        feather = self.values(n, "feather_in", t) * w / tex.w
        mask = Image.new("L", (w, h))
        x0, y0, x1, y1 = round(l * w), round(u * h), round((1 - r) * w), round((1 - b) * h)
        if x1 > x0 and y1 > y0:
            mask.paste(255, (x0, y0, x1, y1))
        if feather > 0:
            mask = mask.filter(ImageFilter.BoxBlur(feather / 2))
        img = tex.img.convert("RGBA")
        img.putalpha(ImageChops.multiply(img.getchannel("A"), mask))
        return replace(tex, img=img)

    def fx_flip(self, n, tex, t):
        if tex is None:
            return None
        img = tex.img
        if self.values(n, "horiz_in", t):
            img = ImageOps.mirror(img)
        if self.values(n, "vert_in", t):
            img = ImageOps.flip(img)
        return replace(tex, img=img)

    def fx_blur(self, n, tex, t):
        if tex is None:
            return None
        method = n.get("method_in")
        if method > 1:
            self.warn("Directional and radial blur are shown as gaussian blur here")
        r = self.values(n, "radius_in", t) * tex.img.width / tex.w
        rad = (r if self.values(n, "horiz_in", t) else 0, r if self.values(n, "vert_in", t) else 0)
        f = ImageFilter.BoxBlur if method == 0 else ImageFilter.GaussianBlur
        if tex.img.mode == "RGB":
            return replace(tex, img=tex.img.filter(f(rad)))
        return replace(tex, img=tex.img.convert("RGBa").filter(f(rad)).convert("RGBA"))

    def fx_mosaic(self, n, tex, t):
        if tex is None:
            return None
        w, h = tex.img.size
        cells = tuple(min(max(1, round(self.values(n, k, t))), m)
                      for k, m in (("horiz_in", w), ("vert_in", h)))
        small = tex.img.resize(cells, Image.NEAREST)
        return replace(tex, img=small.resize((w, h), Image.NEAREST))

    def fx_dropshadow(self, n, tex, t):
        if tex is None or tex.img.mode != "RGBA":
            return tex
        v = self.values
        key = (n.ptr, id(tex.img), *(v(n, k, t) for k in (
            "color_in", "distance_in", "angle_in", "radius_in", "opacity_in")))
        if key not in self.cache:
            k = tex.img.width / tex.w
            _, color, dist, ang, rad, op = key[1:]
            a = np.radians(ang + 90)
            alpha = tex.img.getchannel("A")
            sh = Image.new("L", alpha.size)
            sh.paste(alpha, (-round(float(np.cos(a)) * dist * k), -round(float(np.sin(a)) * dist * k)))
            sh = sh.filter(ImageFilter.GaussianBlur(rad * k)).point(
                lambda x: round(x * min(max(op, 0), 1)))
            rgb = tuple(round(c * 255) for c in color_from_node((*color[:3], 1.0))[:3])
            out = Image.new("RGBA", alpha.size, (*rgb, 0))
            out.putalpha(sh)
            out.alpha_composite(tex.img)
            self.cache[key] = (tex.img, out)  # keep the input alive: its id is the key
        return replace(tex, img=self.cache[key][1])

    def fx_grading(self, n, tex, t):
        if tex is None:
            return None
        v = lambda k: self.values(n, "ocio_grading_primary_" + k, t)  # noqa: E731
        m = lambda q, f: np.array([f(q[0], c) for c in q[1:]], np.float32)  # noqa: E731
        off, gain = m(v("offset"), lambda a, b: a + b), m(v("exposure"), lambda a, b: 2.0 ** (a + b))
        luts = [(TO_LIN + off[i]) * gain[i] for i in range(3)]
        con = m(v("contrast"), lambda a, b: a * b)
        piv = np.float32(0.18 * 2.0 ** v("pivot"))
        sat = np.float32(v("saturation"))
        mix = np.eye(3, dtype=np.float32) * sat + np.array([0.2126, 0.7152, 0.0722], np.float32) * (1 - sat)
        lo = np.float32(v("clampBlack")) if n.get("clamp_black_enable_in") else None
        hi = np.float32(v("clampWhite")) if n.get("clamp_white_enable_in") else None
        src = np.asarray(tex.img.convert("RGB"))
        out = np.empty_like(src)
        for y in range(0, len(src), STRIP):
            x = cv2.merge([cv2.LUT(c, k) for c, k in zip(cv2.split(src[y:y + STRIP]), luts)])
            if (con != 1).any():
                x = np.sign(x) * (np.abs(x) / piv) ** con * piv
            if sat != 1:
                x = cv2.transform(x, mix)
            if lo is not None:
                x = np.maximum(x, lo)
            if hi is not None:
                x = np.minimum(x, hi)
            out[y:y + STRIP] = to_byte(x)
        img = Image.fromarray(out)
        if tex.img.mode == "RGBA":
            img.putalpha(tex.img.getchannel("A"))
        return replace(tex, img=img)

    # generators

    def _generated(self, n: Node, tex, key: tuple, make) -> Tex:
        """Draw once per distinct parameter set and merge over whatever feeds the node."""
        k = (n.ptr, tex and id(tex.img), *key)
        if k not in self.cache:
            if len(self.cache) > 200:
                self.cache.clear()
            img = make()
            if tex:
                base = tex.img.convert("RGBA")
                if base.size != self.size:
                    base = base.resize(self.size, Image.BILINEAR)
                out = Tex(base, 0, 0)
                flat = premultiplied(Tex(img, 0, 0), self.size)
                b = premultiplied(out, self.size) * (1 - flat[..., 3:]) + flat
                a = b[..., 3:]
                rgb = to_byte(b[..., :3] / np.maximum(a, 1e-6))
                img = Image.fromarray(np.dstack((rgb, np.round(np.clip(a, 0, 1) * 255)
                                                 .astype(np.uint8))), "RGBA")
            self.cache[k] = (tex and tex.img, img)
        w, h = self.seq.size
        return Tex(self.cache[k][1], w, h, tex.alpha if tex else 1.0)

    def fx_text(self, n, tex, t):
        v = self.values
        key = (v(n, "text_in", t), v(n, "pos_in", t), v(n, "size_in", t), n.get("valign_in"))
        if not key[0]:
            return tex
        return self._generated(n, tex, key, lambda: T.draw(self.size, *key, self.scale))

    def fx_solid(self, n, tex, t):
        col = self.values(n, "color_in", t)
        fill = tuple(round(min(max(c, 0), 1) * 255) for c in color_from_node(col))
        return self._generated(n, None, (col,), lambda: Image.new("RGBA", self.size, fill))

    def fx_shape(self, n, tex, t):
        v = self.values
        key = tuple(v(n, k, t) for k in ("type_in", "pos_in", "size_in", "color_in", "radius_in"))

        def make():
            kind, (px, py), (sw, sh), col, rad = key
            s, (cw, ch) = self.scale, self.size
            fill = tuple(round(min(max(c, 0), 1) * 255) for c in color_from_node(col))
            x, y = cw / 2 + (px - sw / 2) * s, ch / 2 + (py - sh / 2) * s
            box = [x, y, x + sw * s - 1, y + sh * s - 1]
            img = Image.new("RGBA", self.size, (*fill[:3], 0))
            if box[2] < box[0] or box[3] < box[1]:
                return img
            d = ImageDraw.Draw(img)
            if kind == 0:
                d.rectangle([round(c) for c in box], fill=fill)
            elif kind == 1:
                d.ellipse(box, fill=fill)
            else:
                d.rounded_rectangle(box, min(rad, sw / 2, sh / 2) * s, fill=fill)
            return img

        return self._generated(n, tex, key, make)

    def _subtitle(self, canvas: np.ndarray, text: str) -> None:
        w, h = self.seq.size
        k = ("sub", text)
        if k not in self.cache:
            html = T.make_html(text, "Arial", h / 18, (1, 1, 1), False, False, "center")
            img = T.draw(self.size, html, (0, h * 0.2), (w * 0.86, h * 0.5), 2, self.scale)
            edge = img.getchannel("A").filter(
                ImageFilter.MaxFilter(max(3, round(h / 360 * self.scale) * 2 + 1)))
            out = Image.new("RGBA", self.size, (0, 0, 0, 0))
            out.putalpha(edge)
            out.alpha_composite(img)
            self.cache[k] = (None, out)
        blend(canvas, [(Tex(self.cache[k][1], 0, 0), 1.0)])


# --- audio ---------------------------------------------------------------------------------------

BLOCK = 48000 * 5


def _envelope(values: Values, clip: Node, n: Node, inp: str, local: np.ndarray):
    static, keys = values.entry(n, inp)
    if keys is None:
        return static
    grid = np.arange(0, len(local), 256)
    pts = [key_value(keys[0], float(media_time(clip, Fraction(float(local[i])).limit_denominator(
        10**6)))) for i in grid]
    return np.interp(np.arange(len(local)), grid, pts).astype(np.float32)


def _clip_audio(info: MediaInfo, clip: Node, a: Fraction, b: Fraction, sr: int) -> Iterator[np.ndarray]:
    """Stereo samples for clip-relative time [a, b), in blocks."""
    sp, rev = speed(clip), clip.get("reverse_in")
    if not sp:
        return
    keep_pitch = clip.get("maintain_audio_pitch_in")

    def decode(m0: Fraction, count: int) -> Iterator[np.ndarray]:
        lead = max(0, round(float(-m0 / sp) * sr))
        lead = min(lead, count)
        if lead:
            yield np.zeros((lead, 2), np.float32)
        left = count - lead
        m0 = max(F0, m0)
        if not left or m0 >= info.duration:
            return
        flt = [f"aresample={sr}:async=1:first_pts=0"]
        if sp != 1 and not keep_pitch:
            flt.append(f"asetrate={round(sr * float(sp))},aresample={sr}")
        elif sp != 1:
            f = float(sp)
            while f < 0.5:
                flt.append("atempo=0.5")
                f /= 0.5
            while f > 100:
                flt.append("atempo=100")
                f /= 100
            flt.append(f"atempo={f:.6f}")
        args = [tool("ffmpeg"), "-v", "error", "-nostdin", "-ss", f"{float(m0):.6f}", "-t",
                f"{float(left / sr * sp) + 0.1:.6f}", "-i", info.path, "-map", "0:a:0", "-vn",
                "-af", ",".join(flt), "-ac", "2", "-ar", str(sr), "-f", "f32le", "-"]
        with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              stdin=subprocess.DEVNULL, creationflags=NO_WINDOW) as p:
            try:
                while left > 0:
                    data = p.stdout.read(min(left, BLOCK) * 8)
                    if len(data) < 8:
                        break
                    x = np.frombuffer(data[:len(data) // 8 * 8], np.float32).reshape(-1, 2)
                    left -= len(x)
                    yield x
            finally:
                p.kill()

    total = round(float(b - a) * sr)
    if not rev:
        yield from decode(media_time(clip, a), total)
        return
    done = 0
    while done < total:
        n = min(BLOCK * 6, total - done)
        m_end = media_time(clip, a + Fraction(done + n, sr))
        got = list(decode(m_end, n))
        x = np.concatenate(got) if got else np.zeros((0, 2), np.float32)
        out = np.zeros((n, 2), np.float32)
        out[:len(x)] = x
        yield out[::-1]
        done += n


def mix_audio(seq: Sequence, start: Fraction, end: Fraction, path: Path, warnings: list[str],
              cancelled=lambda: False) -> bool:
    """Write the mix of [start, end) as raw f32 stereo. False if the sequence is silent."""
    sr = seq.sample_rate
    total = round(float(end - start) * sr)
    jobs = []
    for t in seq.tracks("A"):
        if t.node.get("muted_in"):
            continue
        blocks = t.blocks()
        spans = {n: (i, o) for n, i, o in blocks}
        for n, i, o in blocks:
            if n.type != C.CLIP or not n.get("enabled_in"):
                continue
            before = next((b for b, _, _ in blocks if b.type in C.TRANSITIONS
                           and b.source("in_block_in") == n), None)
            after = next((b for b, _, _ in blocks if b.type in C.TRANSITIONS
                          and b.source("out_block_in") == n), None)
            a = spans[before][0] if before else i
            z = spans[after][1] if after else o
            a, z = max(a, start), min(z, end)
            if a < z:
                jobs.append((n, i, a, z, before and (before, spans[before]),
                             after and (after, spans[after])))
    if not jobs or not total:
        return False
    mix = np.memmap(path, np.float32, "w+", shape=(total, 2))
    values = Values()
    for clip, clip_in, a, z, before, after in jobs:
        nodes = chain(clip)
        if not nodes or nodes[0].type != C.FOOTAGE:
            continue
        try:
            info = probe(resolve_path(nodes[0].get("file_in"), must_exist=True))
        except OliveError as e:
            if str(e) not in warnings:
                warnings.append(str(e))
            continue
        if not info.has_audio:
            continue
        pos = round(float(a - start) * sr)
        stop = min(total, round(float(z - start) * sr))
        for x in _clip_audio(info, clip, a - clip_in, z - clip_in, sr):
            if cancelled():
                return False
            x = x[:stop - pos].copy()
            if not len(x):
                break
            at = pos / sr + float(start) + np.arange(len(x)) / sr
            local = at - float(clip_in)
            for n in nodes[1:]:
                if not n.get("enabled_in"):
                    continue
                if n.type == C.VOLUME:
                    g = _envelope(values, clip, n, "volume_in", local)
                    x *= g[:, None] if isinstance(g, np.ndarray) else np.float32(g)
                elif n.type == C.PAN:
                    g = _envelope(values, clip, n, "panning_in", local)
                    x[:, 0] *= 1 - np.maximum(g, 0)
                    x[:, 1] *= 1 + np.minimum(g, 0)
            for side, rising in ((before, True), (after, False)):
                if side:
                    tr, (ti, to) = side
                    p = np.clip((at - float(ti)) / float(to - ti), 0, 1)
                    p = p if rising else 1 - p
                    c = tr.get("curve_in")
                    x *= (p * p if c == 1 else np.sqrt(p) if c == 2 else p)[:, None].astype(np.float32)
            mix[pos:pos + len(x)] += x
            pos += len(x)
    mix.flush()
    return True


# --- images ------------------------------------------------------------------------------------------

def contact_sheet(frames: list[tuple[str, Image.Image]], max_width: int = 1536) -> bytes:
    """One JPEG: a single frame, or a labelled grid."""
    if len(frames) == 1:
        img = frames[0][1]
    else:
        cols = min(len(frames), 2 if len(frames) <= 4 else 3 if len(frames) <= 9 else 4)
        tw = max_width // cols
        w, h = frames[0][1].size
        th = round(tw * h / w)
        if th > tw:
            tw, th = round(tw * w / h * 1.0), tw
        rows = -(-len(frames) // cols)
        img = Image.new("RGB", (cols * tw, rows * (th + 22)), (24, 24, 24))
        d = ImageDraw.Draw(img)
        font = T.load_font("Arial", 15, False, False)
        for i, (label, f) in enumerate(frames):
            x, y = i % cols * tw, i // cols * (th + 22)
            img.paste(f.convert("RGB").resize((tw, th), Image.LANCZOS), (x, y + 22))
            d.text((x + 6, y + 2), label, fill=(255, 255, 255), font=font)
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "JPEG", quality=85)
    return buf.getvalue()


def label(t: Fraction) -> str:
    s = float(t)
    return f"{int(s // 60):02d}:{s % 60:05.2f}"


def preview(seq: Sequence, times: list[Fraction], width: int, subtitles: bool) -> tuple[bytes, list[str]]:
    comp = Compositor(seq, min(1.0, width / seq.size[0]), single=True, subtitles=subtitles)
    try:
        out = [(label(t), comp.frame(round(t * seq.fps))) for t in times]
    finally:
        comp.close()
    return contact_sheet(out), comp.warnings


def media_frames(info: MediaInfo, times: list[Fraction], width: int) -> bytes:
    if not info.has_video:
        raise OliveError("This file has no video")
    w, h = info.display_size
    k = min(1.0, width / w)
    raw = (max(1, round(info.width * k)), max(1, round(info.height * k)))
    out = []
    for t in times:
        dec = Decoder(info, raw, info.fps or Fraction(25), Fraction(1))
        try:
            dec.open(min(t, max(F0, info.duration - 1 / (info.fps or 25))) if not info.still else F0, 1)
            img = dec.read()
            if img is None:
                raise OliveError(f"Cannot decode {info.path} at {seconds(t)}s: {dec.error()}")
        finally:
            dec.close()
        if info.rotation:
            img = img.rotate(-info.rotation, expand=True)
        out.append((label(t), img))
    return contact_sheet(out)


# --- export -------------------------------------------------------------------------------------------

BT709 = ["-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
         "-color_range", "tv"]
FORMATS: dict[str, dict] = {
    "mp4": {"ext": ".mp4", "v": ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart"],
            "a": ["-c:a", "aac", "-b:a", "192k"], "crf": (28, 20, 16)},
    "mp4-h265": {"ext": ".mp4", "v": ["-c:v", "libx265", "-tag:v", "hvc1", "-pix_fmt", "yuv420p",
                                      "-movflags", "+faststart", "-x265-params", "log-level=error"],
                 "a": ["-c:a", "aac", "-b:a", "192k"], "crf": (31, 24, 19)},
    "mov-prores": {"ext": ".mov", "v": ["-c:v", "prores_ks", "-profile:v", "3",
                                        "-pix_fmt", "yuv422p10le"], "a": ["-c:a", "pcm_s16le"]},
    "webm": {"ext": ".webm", "v": ["-c:v", "libvpx-vp9", "-row-mt", "1", "-b:v", "0",
                                   "-pix_fmt", "yuv420p"],
             "a": ["-c:a", "libopus", "-b:a", "160k"], "crf": (40, 32, 24)},
    "wav": {"ext": ".wav", "a": ["-c:a", "pcm_s16le"]},
    "mp3": {"ext": ".mp3", "a": ["-c:a", "libmp3lame", "-q:a", "2"]},
}
QUALITY = ("draft", "standard", "high")


class Frames:
    """Compose a range of frames on several threads and hand them out in order.

    Each worker has its own compositor and takes one chunk of consecutive frames at a
    time, so clips are still decoded sequentially.
    """

    MEMORY = 400_000_000

    WORKERS = max(1, min(4, (os.cpu_count() or 2) // 2))

    def __init__(self, make, first: int, count: int, frame_bytes: int):
        workers = self.WORKERS
        size = min(90, max(4, self.MEMORY // (workers * frame_bytes)))
        self.stop = threading.Event()
        self.slots = threading.Semaphore(workers + 1)  # chunks in memory
        self.todo: queue.SimpleQueue = queue.SimpleQueue()
        self.chunks = []
        for i in range(0, count, size):
            c = (range(first + i, first + min(count, i + size)), queue.SimpleQueue())
            self.chunks.append(c)
            self.todo.put(c)
        self.threads = [threading.Thread(target=self._work, args=(make,), daemon=True)
                        for _ in range(min(workers, len(self.chunks)))]
        for t in self.threads:
            t.start()

    def _work(self, make) -> None:
        comp = make()
        try:
            while True:
                self.slots.acquire()
                try:
                    frames, out = self.todo.get_nowait()
                except queue.Empty:
                    self.slots.release()
                    return
                try:
                    for n in frames:
                        if self.stop.is_set():
                            return
                        out.put(comp.frame(n).tobytes())
                except Exception as e:  # noqa: BLE001 - raised again by the consumer
                    out.put(e)
                    return
        finally:
            comp.close()

    def __iter__(self) -> Iterator[bytes]:
        for frames, out in self.chunks:
            for _ in frames:
                x = out.get()
                if isinstance(x, Exception):
                    raise x
                yield x
            self.slots.release()

    def close(self) -> None:
        self.stop.set()
        for _ in self.threads:
            self.slots.release()
        for t in self.threads:
            t.join()


class Export(threading.Thread):
    def __init__(self, job_id: str, seq: Sequence, out: Path, fmt: str, quality: str,
                 start: Fraction, end: Fraction, scale: float, subtitles: bool):
        super().__init__(daemon=True, name=f"export-{job_id}")
        self.id, self.seq, self.out, self.fmt, self.quality = job_id, seq, out, fmt, quality
        self.start_t, self.end_t, self.scale, self.subtitles = start, end, scale, subtitles
        self.state, self.error = "running", ""
        self.warnings: list[str] = []
        self.frames = max(1, round((end - start) * seq.fps))
        self.done_frames = 0
        self.began = time.monotonic()
        self.took = 0.0
        self.cancel = threading.Event()

    def status(self) -> dict:
        d: dict = {"job": self.id, "state": self.state, "output": str(self.out)}
        if self.state == "running":
            d["progress"] = round(self.done_frames / self.frames, 3)
            if self.done_frames > 20:
                el = time.monotonic() - self.began
                d["seconds_left"] = round(el * (self.frames / self.done_frames - 1))
        else:
            d["seconds_taken"] = round(self.took, 1)
        if self.state == "done":
            d["size_mb"] = round(self.out.stat().st_size / 1e6, 2) if self.out.exists() else None
        if self.error:
            d["error"] = self.error
        if self.warnings:
            d["warnings"] = self.warnings
        return d

    def run(self) -> None:
        part = self.output_file()
        try:
            self.out.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix="olive-mcp-", ignore_cleanup_errors=True) as tmp:
                self._render(part, Path(tmp))
            if self.cancel.is_set():
                self.state = "cancelled"
            else:
                os.replace(part, self.out)
                self.state = "done"
        except Exception as e:  # noqa: BLE001 - reported through status()
            self.state, self.error = "failed", str(e) or type(e).__name__
        finally:
            self.took = time.monotonic() - self.began
            part.unlink(missing_ok=True)

    def output_file(self) -> Path:
        return self.out.with_name(f".{self.out.stem}.{self.id}.part{self.out.suffix}")

    def _render(self, part: Path, tmp: Path) -> None:
        f, seq = FORMATS[self.fmt], self.seq
        raw = tmp / "mix.f32"
        has_audio = mix_audio(seq, self.start_t, self.end_t, raw, self.warnings, self.cancel.is_set)
        if self.cancel.is_set():
            return
        audio_in = ["-f", "f32le", "-ar", str(seq.sample_rate), "-ac", "2", "-i", str(raw)] \
            if has_audio else []
        base = [tool("ffmpeg"), "-v", "error", "-y"]
        if "v" not in f:
            if not has_audio:
                raise OliveError("The sequence has no audio to export")
            r = subprocess.run([*base, "-nostdin", *audio_in, *f["a"], str(part)],
                               capture_output=True, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
            if r.returncode:
                raise OliveError(f"Encoding failed: {last_error(r.stderr)}")
            return
        def make() -> Compositor:
            return Compositor(seq, self.scale, subtitles=self.subtitles, warnings=self.warnings)

        w, h = make().size
        args = [*base, "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}", "-r", str(seq.fps),
                "-i", "-", *audio_in, "-map", "0:v", *(["-map", "1:a"] if has_audio else []),
                "-vf", "scale=out_color_matrix=bt709:out_range=tv", *f["v"], *BT709]
        q = QUALITY.index(self.quality)
        if "crf" in f:
            args += ["-crf", str(f["crf"][q])]
        if self.fmt.startswith("mp4"):
            args += ["-preset", ("veryfast", "medium", "slow")[q]]
        args += [*(f["a"] if has_audio else []), str(part)]
        first = round(self.start_t * seq.fps)
        with tempfile.TemporaryFile() as err:
            enc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                   stderr=err, creationflags=NO_WINDOW)
            broken = False
            frames = Frames(make, first, self.frames, w * h * 3)
            try:
                for data in frames:
                    if self.cancel.is_set():
                        enc.kill()
                        enc.wait()
                        return
                    try:
                        enc.stdin.write(data)
                    except OSError:
                        broken = True
                        break
                    self.done_frames += 1
                try:
                    enc.stdin.close()
                except OSError:
                    broken = True
                code = enc.wait()
            except BaseException:
                enc.kill()
                enc.wait()
                raise
            finally:
                frames.close()
            if code or broken:
                err.seek(0)
                raise OliveError(f"Encoding failed: {last_error(err.read())}")


class OliveExport(Export):
    """Export with Olive itself, for builds that have the command line export."""

    CODECS = {"mp4-h265": "h265", "mov-prores": "prores", "webm": "vp9"}

    def __init__(self, exe: str, *args):
        super().__init__(*args)
        self.exe = exe

    def _render(self, part: Path, tmp: Path) -> None:
        seq = self.seq
        q = QUALITY.index(self.quality)
        args = [self.exe, "--export", str(seq.project.path), "--output", str(part), "--overwrite",
                "--sequence", seq.name, "--range-in", str(float(self.start_t)),
                "--range-out", str(float(self.end_t))]
        if "v" in FORMATS[self.fmt]:
            if c := self.CODECS.get(self.fmt):
                args += ["--vcodec", c]
            if crf := FORMATS[self.fmt].get("crf"):
                args += ["--crf", str(crf[q])]
            if self.scale != 1:
                args += ["--size", "x".join(str(max(2, round(x * self.scale / 2) * 2)) for x in seq.size)]
        with tempfile.TemporaryFile() as err:
            p = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=err,
                                 creationflags=NO_WINDOW)
            threading.Thread(target=self._watch, args=(p,), daemon=True).start()
            for line in p.stdout:
                if line.startswith(b"progress ") and (n := line[9:].strip().rstrip(b"%")).isdigit():
                    self.done_frames = self.frames * int(n) // 100
            code = p.wait()
            if self.cancel.is_set():
                part.with_suffix(".srt").unlink(missing_ok=True)
                return
            err.seek(0)
            log = err.read().decode("utf-8", "replace").splitlines()
        srt = part.with_suffix(".srt")  # Olive writes the subtitle track next to the video
        if srt.exists():
            to = self.out.with_suffix(".srt")
            if code or not part.exists():
                srt.unlink()
            elif to.exists():
                srt.unlink()
                self.warnings.append(f"The subtitle track was not saved: {to} already exists")
            else:
                srt.rename(to)
                self.warnings.append(f"The subtitle track was saved to {to}")
        if code or not part.exists():
            errors = [x.removeprefix("[ERROR] ") for x in log if x.startswith("[ERROR]")]
            raise OliveError("Olive could not export: " + ("; ".join(errors[-4:]) or f"exit code {code}"))

    def _watch(self, p: subprocess.Popen) -> None:
        while p.poll() is None:
            if self.cancel.wait(0.2):
                p.kill()
                return
