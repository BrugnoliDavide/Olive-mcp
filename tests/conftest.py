import math
import subprocess
from pathlib import Path

import pytest

from olive_mcp import media, render, server
from olive_mcp.model import Project
from olive_mcp.timeline import get_sequence


def ff(*args):
    subprocess.run([media.tool("ffmpeg"), "-v", "error", "-y", *map(str, args)], check=True,
                   stdin=subprocess.DEVNULL)


@pytest.fixture(scope="session")
def clips(tmp_path_factory) -> Path:
    """count.mp4: 4 s at 30 fps whose grey level tells the frame number, beeping in second 1."""
    d = tmp_path_factory.mktemp("media")
    ff("-f", "lavfi", "-i", "nullsrc=s=320x180:r=30:d=4,geq=lum='16+N':cb=128:cr=128",
       "-f", "lavfi", "-i", "aevalsrc='if(between(t,1,2),0.5*sin(2*PI*1000*t),0)':s=48000:d=4",
       "-c:v", "libx264", "-qp", "0", "-g", "25", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
       d / "count.mp4")
    ff("-f", "lavfi", "-i", "color=red:s=320x180:r=30:d=3", "-c:v", "libx264", "-qp", "0",
       "-pix_fmt", "yuv420p", d / "red.mp4")
    ff("-f", "lavfi", "-i", "sine=440:d=10:r=48000", "-ac", "2", d / "tone.wav")
    ff("-f", "lavfi", "-i", "color=0x00ff00:s=100x100", "-frames:v", "1", d / "green.png")
    # left half white, right half black; stored lying down like phone footage
    ff("-f", "lavfi", "-i", "color=white:s=180x320:r=30:d=1", "-f", "lavfi", "-i",
       "color=black:s=180x160:r=30:d=1", "-filter_complex", "overlay=0:160,transpose=2", "-c:v",
       "libx264", "-qp", "0", "-pix_fmt", "yuv420p", d / "raw.mp4")
    ff("-display_rotation", "-90", "-i", d / "raw.mp4", "-c", "copy", d / "phone.mp4")
    return d


class Env:
    """A project plus shortcuts to look at the result."""

    def __init__(self, path: Path, clips: Path):
        self.path, self.clips = str(path), clips
        server.create_project(self.path, 320, 180, 30)

    def media(self, name):
        return str(self.clips / name)

    def add(self, name="count.mp4", **k):
        return [c["id"] for c in server.add_clip(self.path, self.media(name), **k)["clips"]]

    def seq(self):
        return get_sequence(Project.load(Path(self.path)), None)

    def spans(self, track="V1"):
        return [(c["start"], c["end"]) for t in server.get_timeline(self.path)["tracks"]
                if t["track"] == track for c in t["clips"]]

    def clip(self, cid):
        return next(c for t in server.get_timeline(self.path, detail=True)["tracks"]
                    for c in t["clips"] if c.get("id") == cid)

    def frame(self, t, **k):
        comp = render.Compositor(self.seq(), single=True, **k)
        try:
            return comp.frame(round(t * 30))
        finally:
            comp.close()
            self.warnings = comp.warnings

    def pixel(self, t, xy=(160, 90)):
        return self.frame(t).getpixel(xy)

    def number(self, t):
        """Which frame of count.mp4 is visible at this moment."""
        return math.ceil(self.pixel(t)[0] * 219 / 255 - 1e-6)  # ffmpeg truncates to 8 bit


@pytest.fixture
def env(tmp_path, clips):
    return Env(tmp_path / "p.ove", clips)
