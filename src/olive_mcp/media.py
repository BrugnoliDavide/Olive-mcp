"""Inspect source media with ffprobe / ffmpeg."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from .util import OliveError, seconds

VIDEO = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v", ".mts", ".m2ts", ".mpg", ".mpeg",
         ".wmv", ".flv", ".mxf", ".3gp", ".ogv", ".ts", ".gif"}
AUDIO = {".mp3", ".wav", ".aac", ".m4a", ".flac", ".ogg", ".opus", ".wma", ".aif", ".aiff"}
IMAGE = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp", ".exr", ".tga"}
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def tool(name: str) -> str:
    exe = os.environ.get(f"OLIVE_MCP_{name.upper()}") or shutil.which(name)
    if not exe:
        raise OliveError(f"{name} not found. Install FFmpeg and add it to PATH, or set "
                         f"OLIVE_MCP_{name.upper()} to its full path.")
    return exe


def run(args: list[str], timeout: float = 600) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(args, capture_output=True, stdin=subprocess.DEVNULL,
                              timeout=timeout, creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired as e:
        raise OliveError(f"{Path(args[0]).stem} took longer than {timeout:.0f}s") from e


def last_error(stderr: bytes) -> str:
    lines = [x for x in stderr.decode("utf-8", "replace").splitlines() if x.strip()]
    return " | ".join(lines[-3:]) or "unknown error"


@dataclass(frozen=True)
class MediaInfo:
    path: str
    duration: Fraction
    width: int = 0
    height: int = 0
    fps: Fraction = Fraction(0)
    rotation: int = 0  # clockwise degrees needed to show it upright
    has_video: bool = False
    has_audio: bool = False
    still: bool = False
    has_alpha: bool = False
    video_codec: str = ""
    audio_codec: str = ""
    sample_rate: int = 0
    channels: int = 0
    audio_streams: int = 0

    def as_dict(self) -> dict:
        d: dict = {"path": self.path, "kind": "image" if self.still else
                   "video" if self.has_video else "audio"}
        if not self.still:
            d["duration"] = seconds(self.duration)
        if self.has_video:
            w, h = self.display_size
            d |= {"width": w, "height": h, "video_codec": self.video_codec}
            if not self.still:
                d["fps"] = round(float(self.fps), 3)
            if self.rotation:
                d["rotated"] = self.rotation
        if self.has_audio:
            d |= {"audio_codec": self.audio_codec, "sample_rate": self.sample_rate,
                  "channels": self.channels}
        return d

    @property
    def display_size(self) -> tuple[int, int]:
        return (self.height, self.width) if self.rotation in (90, 270) else (self.width, self.height)


_cache: dict[tuple, MediaInfo] = {}


def probe(path: Path) -> MediaInfo:
    st = path.stat()
    key = (str(path), st.st_mtime_ns, st.st_size)
    if key not in _cache:
        _cache[key] = _probe(path)
    return _cache[key]


def _rate(s: str | None) -> Fraction:
    try:
        return Fraction(s or "0")
    except (ValueError, ZeroDivisionError):
        return Fraction(0)


def _probe(path: Path) -> MediaInfo:
    r = run([tool("ffprobe"), "-v", "error", "-show_streams", "-show_format", "-of", "json",
             str(path)], 60)
    try:
        data = json.loads(r.stdout or b"{}")
    except json.JSONDecodeError:
        data = {}
    streams = data.get("streams") or []
    v = next((s for s in streams if s.get("codec_type") == "video"
              and not s.get("disposition", {}).get("attached_pic")), None)
    a = [s for s in streams if s.get("codec_type") == "audio"]
    if not v and not a:
        raise OliveError(f"{path.name}: no audio or video found ({last_error(r.stderr)})")
    dur = max((Fraction(x) for x in
               [data.get("format", {}).get("duration")] + [s.get("duration") for s in streams]
               if x and re.fullmatch(r"\d+(\.\d+)?", x)), default=Fraction(0))
    kw: dict = {}
    if v:
        vdur = v.get("duration")
        if vdur and re.fullmatch(r"\d+(\.\d+)?", vdur) and float(vdur) > 0:
            dur = Fraction(vdur)
        rot = next((float(d["rotation"]) for d in v.get("side_data_list", [])
                    if "rotation" in d), 0.0)
        still = path.suffix.lower() in IMAGE
        pix = v.get("pix_fmt", "")
        kw = dict(width=v["width"], height=v["height"], rotation=int(round(-rot)) % 360,
                  fps=_rate(v.get("avg_frame_rate")) or _rate(v.get("r_frame_rate")),
                  has_video=True, still=still, video_codec=v.get("codec_name", ""),
                  has_alpha=bool(re.search(r"rgba|bgra|argb|abgr|yuva|ya8|ya16|gbrap|pal8", pix))
                  or v.get("tags", {}).get("alpha_mode") == "1")
    if a:
        kw |= dict(has_audio=True, audio_codec=a[0].get("codec_name", ""),
                   sample_rate=int(a[0].get("sample_rate") or 0),
                   channels=int(a[0].get("channels") or 0), audio_streams=len(a))
    return MediaInfo(path=str(path), duration=dur, **kw)


def list_media(folder: Path, recursive: bool, limit: int = 200) -> tuple[list[Path], bool]:
    exts = VIDEO | AUDIO | IMAGE | {".ove", ".ovexml", ".srt"}
    out: list[Path] = []
    for base, dirs, files in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".")) if recursive else []
        for f in sorted(files):
            if Path(f).suffix.lower() in exts and not f.startswith("."):
                if len(out) == limit:
                    return out, True
                out.append(Path(base) / f)
    return out, False


def _span(info: MediaInfo, start: Fraction, end: Fraction | None) -> tuple[list[str], Fraction]:
    end = min(end, info.duration) if end is not None else info.duration
    if end <= start:
        raise OliveError("end must be after start")
    return ["-ss", str(float(start)), "-t", str(float(end - start)), "-i", info.path], end


def detect_scenes(info: MediaInfo, threshold: float, start: Fraction, end: Fraction | None):
    if not info.has_video or info.still:
        raise OliveError("Scene detection needs a video file")
    src, end = _span(info, start, end)
    r = run([tool("ffmpeg"), "-hide_banner", "-nostats", *src, "-an", "-sn", "-vf",
             f"scale=320:-2,select='gt(scene,{threshold})',showinfo", "-f", "null", "-"], 1800)
    if r.returncode:
        raise OliveError(f"Scene detection failed: {last_error(r.stderr)}")
    cuts = [start + Fraction(m) for m in
            re.findall(r"pts_time:\s*(\d+(?:\.\d+)?)", r.stderr.decode("utf-8", "replace"))]
    edges = [start, *[c for c in cuts if start < c < end], end]
    return [(a, b) for a, b in zip(edges, edges[1:])]


def detect_silence(info: MediaInfo, noise_db: float, min_len: float, start: Fraction,
                   end: Fraction | None):
    if not info.has_audio:
        raise OliveError("This file has no audio")
    src, end = _span(info, start, end)
    r = run([tool("ffmpeg"), "-hide_banner", "-nostats", *src, "-vn", "-sn", "-af",
             f"silencedetect=noise={noise_db}dB:d={min_len}", "-f", "null", "-"], 1800)
    if r.returncode:
        raise OliveError(f"Silence detection failed: {last_error(r.stderr)}")
    log = r.stderr.decode("utf-8", "replace")
    silences, cur = [], None
    for kind, t in re.findall(r"silence_(start|end):\s*(-?\d+(?:\.\d+)?)", log):
        at = start + max(Fraction(0), Fraction(t))
        if kind == "start":
            cur = at
        elif cur is not None:
            silences.append((cur, min(at, end)))
            cur = None
    if cur is not None and cur < end:
        silences.append((cur, end))
    loud, pos = [], start
    for a, b in silences:
        if a > pos:
            loud.append((pos, a))
        pos = b
    if pos < end:
        loud.append((pos, end))
    return silences, loud
