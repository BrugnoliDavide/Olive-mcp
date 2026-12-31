"""Rich text for Olive's Text node: build its HTML and draw it for previews."""

from __future__ import annotations

import os
import re
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, replace
from functools import lru_cache
from html import escape
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .util import hex_color, parse_color

DOC_MARGIN = 4  # QTextDocument's default margin, pixels
ALIGNS = ("left", "center", "right")


def make_html(text: str, font: str, px: float, color, bold: bool, italic: bool, align: str) -> str:
    """Olive renders text at 96 dpi and stores weights as Qt5 weight * 8 (bold = 600)."""
    font = re.sub(r"['\";<>&]", "", font)
    style = (f"font-family: '{font}'; font-size: {px * 0.75:g}pt; "
             f"font-weight: {600 if bold else 400}; "
             f"font-style: {'italic' if italic else 'normal'}; color: {hex_color(color)};")
    lines = text.replace("\r\n", "\n").split("\n")
    return "".join(f'<p align="{align}" style="line-height: 100%;">'
                   f'<span style="{escape(style)}">{escape(line)}</span></p>' for line in lines)


@dataclass(frozen=True)
class Style:
    family: str = "Arial"
    px: float = 16.0
    bold: bool = False
    italic: bool = False
    underline: bool = False
    color: tuple = (1.0, 1.0, 1.0, 1.0)


def _css(s: str | None) -> dict[str, str]:
    pairs = (x.split(":", 1) for x in (s or "").split(";") if ":" in x)
    return {k.strip().lower(): v.strip() for k, v in pairs}


def _apply(st: Style, css: dict[str, str]) -> Style:
    if f := css.get("font-family"):
        st = replace(st, family=f.split(",")[0].strip(" '\""))
    if (s := css.get("font-size", "")).lower().endswith("pt"):
        st = replace(st, px=float(s[:-2]) * 96 / 72)
    if (w := css.get("font-weight", "")).isdigit():
        st = replace(st, bold=int(w) >= 600)
    if s := css.get("font-style"):
        st = replace(st, italic=s == "italic")
    if s := css.get("text-decoration"):
        st = replace(st, underline="underline" in s)
    if c := css.get("color"):
        try:
            if c.startswith("rgba"):
                st = replace(st, color=tuple(float(x) for x in c[5:].rstrip(")").split(",")))
            else:
                st = replace(st, color=parse_color(c))
        except Exception:  # noqa: BLE001 - unknown CSS colour: keep the inherited one
            pass
    return st


def parse_html(html: str) -> list[tuple[str, float, list[tuple[str, Style]]]]:
    """-> paragraphs of (align, line height factor, [(text, style)])."""
    try:
        root = ET.fromstring(f"<html>{html}</html>")
    except ET.ParseError:
        return [("left", 1.0, [(re.sub(r"<[^>]+>", "", html), Style())])]
    paras: list = []

    def add(text, st):
        if text:
            if not paras:
                paras.append(("left", 1.0, []))
            paras[-1][2].append((text, st))

    def walk(e, st):
        css = _css(e.get("style"))
        st2 = _apply(st, css)
        if e.tag in ("p", "div"):
            lh = css.get("line-height", "100%").rstrip("%")
            factor = float(lh) / 100 if re.fullmatch(r"\d+(\.\d+)?", lh) else 1.0
            paras.append((e.get("align", "left"), factor or 1.0, []))
        elif e.tag == "br" and paras:
            paras.append((paras[-1][0], paras[-1][1], []))
        add(e.text, st2)
        for c in e:
            walk(c, st2)
            add(c.tail, st2)

    walk(root, Style())
    return paras


# --- fonts ---------------------------------------------------------------------

def _font_dirs() -> list[Path]:
    home = Path.home()
    if sys.platform == "win32":
        return [Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts",
                home / "AppData/Local/Microsoft/Windows/Fonts"]
    if sys.platform == "darwin":
        return [Path("/System/Library/Fonts"), Path("/Library/Fonts"), home / "Library/Fonts"]
    return [Path("/usr/share/fonts"), Path("/usr/local/share/fonts"), home / ".local/share/fonts"]


@lru_cache(1)
def font_index() -> dict[str, dict[tuple[bool, bool], tuple[str, int]]]:
    out: dict = {}
    for d in _font_dirs():
        for f in sorted(d.rglob("*")) if d.is_dir() else []:
            if f.suffix.lower() not in (".ttf", ".otf", ".ttc"):
                continue
            for i in range(8 if f.suffix.lower() == ".ttc" else 1):
                try:
                    fam, style = ImageFont.truetype(str(f), 10, i).getname()
                except OSError:
                    break
                s = (style or "").lower()
                key = ("bold" in s and "semi" not in s, "italic" in s or "oblique" in s)
                faces = out.setdefault((fam or "").lower(), {})
                if key not in faces or s in ("regular", "bold", "italic", "bold italic"):
                    faces[key] = (str(f), i)
    return out


def font_families() -> list[str]:
    return sorted(font_index())


@lru_cache(64)
def load_font(family: str, px: float, bold: bool, italic: bool) -> ImageFont.FreeTypeFont:
    idx = font_index()
    faces = idx.get(family.lower()) or idx.get("arial") or idx.get("dejavu sans") \
        or next(iter(idx.values()), None)
    if not faces:
        return ImageFont.load_default(max(1, px))
    for key in ((bold, italic), (bold, False), (False, italic), (False, False)):
        if key in faces:
            break
    else:
        key = next(iter(faces))
    path, i = faces[key]
    return ImageFont.truetype(path, max(1, px), i)


# --- layout ----------------------------------------------------------------------

def _lines(html: str, width: float, scale: float):
    """Word-wrapped lines: (align, width, ascent, height, [(text, font, style, w)])."""
    out = []
    for align, factor, runs in parse_html(html):
        words = [(w, st) for text, st in runs for w in re.findall(r"\s+|\S+", text)]
        if not words:
            words = [("", runs[0][1] if runs else Style())]
        rows, row, used = [], [], 0.0
        for w, st in words:
            f = load_font(st.family, st.px * scale, st.bold, st.italic)
            ww = f.getlength(w)
            if row and used + ww > width and not w.isspace():
                rows.append(row)
                row, used = [], 0.0
            row.append((w, f, st, ww))
            used += ww
        rows.append(row)
        for r in rows:
            while len(r) > 1 and r[-1][0].isspace():
                r = r[:-1]
            asc = max(f.getmetrics()[0] for _, f, _, _ in r)
            desc = max(f.getmetrics()[1] for _, f, _, _ in r)
            out.append((align, sum(x[3] for x in r), asc, (asc + desc) * factor, r))
    return out


def measure(html: str, width: float) -> tuple[float, float]:
    """Size of the laid out text in sequence pixels, margins included."""
    ls = _lines(html, width - 2 * DOC_MARGIN, 1.0)
    return (max((x[1] for x in ls), default=0) + 2 * DOC_MARGIN,
            sum(x[3] for x in ls) + 2 * DOC_MARGIN)


def draw(canvas: tuple[int, int], html: str, pos, size, valign: int, scale: float) -> Image.Image:
    """Transparent canvas-sized image with the text box drawn like Olive does."""
    img = Image.new("RGBA", canvas, (0, 0, 0, 0))
    bw, bh = size[0] * scale, size[1] * scale
    if bw < 1 or bh < 1:
        return img
    m = DOC_MARGIN * scale
    ls = _lines(html, bw - 2 * m, scale)
    total = sum(x[3] for x in ls) + 2 * m
    y = {0: 0.0, 1: (bh - total) / 2, 2: bh - total}.get(valign, 0.0) + m
    box = Image.new("RGBA", (max(1, round(bw)), max(1, round(bh))), (0, 0, 0, 0))
    d = ImageDraw.Draw(box)
    for align, w, asc, h, runs in ls:
        x = {"center": (bw - w) / 2, "right": bw - m - w}.get(align, m)
        for text, font, st, ww in runs:
            fill = tuple(round(min(max(c, 0), 1) * 255) for c in st.color)
            d.text((x, y + asc), text, font=font, fill=fill, anchor="ls")
            if st.underline:
                d.line((x, y + asc + 2 * scale, x + ww, y + asc + 2 * scale), fill=fill,
                       width=max(1, round(st.px * scale / 14)))
            x += ww
        y += h
    left = canvas[0] / 2 + pos[0] * scale - bw / 2
    top = canvas[1] / 2 + pos[1] * scale - bh / 2
    x, y = round(left), round(top)
    if x < canvas[0] and y < canvas[1] and -x < box.width and -y < box.height:
        img.alpha_composite(box, (max(0, x), max(0, y)), (max(0, -x), max(0, -y)))
    return img
