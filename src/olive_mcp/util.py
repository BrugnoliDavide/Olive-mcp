"""Shared helpers: errors, rational time, colours, path sandbox."""

from __future__ import annotations

import os
import re
from fractions import Fraction
from pathlib import Path

INT32 = 2**31 - 1


class OliveError(Exception):
    """An error whose message is meant to be read by the model."""


# --- time -----------------------------------------------------------------

def rat(value) -> Fraction:
    """Parse Olive's "num/den" text (or a number) into a Fraction."""
    if isinstance(value, Fraction):
        return value
    if isinstance(value, float):
        return Fraction(value).limit_denominator(1_000_000)
    s = str(value).strip()
    if not s:
        return Fraction(0)
    num, _, den = s.partition("/")
    if den and int(den) == 0:
        return Fraction(0)
    return Fraction(int(num), int(den or 1))


def rat_str(value: Fraction) -> str:
    """Format for Olive, whose rationals are a pair of int32."""
    v = Fraction(value)
    if abs(v.numerator) > INT32 or v.denominator > INT32:
        limit = 1_000_000
        while limit > 1:
            w = v.limit_denominator(limit)
            if abs(w.numerator) <= INT32:
                v = w
                break
            limit //= 10
        else:
            raise OliveError(f"Time value out of range: {float(value)}")
    return f"{v.numerator}/{v.denominator}"


def parse_time(value, what: str = "time") -> Fraction:
    """Seconds as a number, "12.5", "MM:SS.mmm" or "HH:MM:SS.mmm"."""
    if isinstance(value, bool) or value is None:
        raise OliveError(f"{what}: expected seconds or HH:MM:SS.mmm")
    if isinstance(value, Fraction):
        return value
    if isinstance(value, (int, float)):
        if value != value or value in (float("inf"), float("-inf")):
            raise OliveError(f"{what}: not a finite number")
        return Fraction(repr(value)) if isinstance(value, float) else Fraction(value)
    s = str(value).strip().replace(",", ".")
    m = re.fullmatch(r"(-)?(?:(?:(\d+):)?(\d+):)?(\d+(?:\.\d+)?)s?", s)
    if not m:
        raise OliveError(f"{what}: cannot parse {value!r}; use seconds or HH:MM:SS.mmm")
    sign, h, mi, sec = m.groups()
    total = Fraction(sec) + 60 * int(mi or 0) + 3600 * int(h or 0)
    return -total if sign else total


def seconds(value: Fraction) -> float:
    return round(float(value), 4)


# --- colour ---------------------------------------------------------------

NAMED = {
    "black": "#000000", "white": "#ffffff", "red": "#ff0000", "green": "#00ff00",
    "blue": "#0000ff", "yellow": "#ffff00", "cyan": "#00ffff", "magenta": "#ff00ff",
    "orange": "#ffa500", "gray": "#808080", "grey": "#808080", "purple": "#800080",
    "pink": "#ffc0cb", "navy": "#000080", "gold": "#ffd700",
}


def parse_color(value) -> tuple[float, float, float, float]:
    """"#rgb", "#rrggbb", "#rrggbbaa" or a name -> components in 0..1."""
    s = NAMED.get(str(value).strip().lower(), str(value).strip()).lstrip("#")
    if len(s) in (3, 4):
        s = "".join(c * 2 for c in s)
    if not re.fullmatch(r"[0-9a-fA-F]{6}([0-9a-fA-F]{2})?", s):
        raise OliveError(f"Unknown colour {value!r}; use #rrggbb, #rrggbbaa or a basic name")
    v = [int(s[i:i + 2], 16) / 255 for i in range(0, len(s), 2)]
    return (v[0], v[1], v[2], v[3] if len(v) == 4 else 1.0)


# Olive's default colour space for footage, colours and exports is "Rec.709 OETF", not sRGB
def to_linear(c: float) -> float:
    return c / 4.5 if c < 0.081 else ((c + 0.099) / 1.099) ** (1 / 0.45)


def from_linear(c: float) -> float:
    c = max(c, 0.0)
    return c * 4.5 if c < 0.018 else 1.099 * c ** 0.45 - 0.099


def hex_color(rgb) -> str:
    return "#" + "".join(f"{round(min(max(c, 0), 1) * 255):02x}" for c in rgb[:3])


# --- paths ----------------------------------------------------------------

_roots: list[Path] = [
    Path(p).expanduser().resolve()
    for p in os.environ.get("OLIVE_MCP_ROOTS", "").split(os.pathsep) if p.strip()
]


def set_roots(paths) -> None:
    _roots[:] = [Path(p).expanduser().resolve() for p in paths]


def get_roots() -> list[Path]:
    return list(_roots)


def resolve_path(value, *, must_exist: bool = False, what: str = "path") -> Path:
    """Absolute path, refused when outside the allowed folders (if any are set)."""
    if not str(value).strip():
        raise OliveError(f"{what}: empty path")
    p = Path(str(value)).expanduser()
    if not p.is_absolute():
        if len(_roots) != 1:
            raise OliveError(f"{what}: give an absolute path, got {str(value)!r}")
        p = _roots[0] / p
    p = p.resolve()
    if _roots and not any(p == r or r in p.parents for r in _roots):
        allowed = ", ".join(str(r) for r in _roots)
        raise OliveError(f"{what}: {p} is outside the allowed folders ({allowed})")
    if must_exist and not p.exists():
        raise OliveError(f"{what}: {p} does not exist")
    return p
