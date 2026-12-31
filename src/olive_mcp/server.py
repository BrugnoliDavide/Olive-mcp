"""MCP tools for editing Olive projects."""

from __future__ import annotations

import atexit
import functools
import math
import re
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Callable
from fractions import Fraction
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field

from . import __version__, app, media, render
from . import catalog as C
from . import text as T
from . import timeline as TL
from .model import EDIT_LOCK, Node, Project, color_from_node, color_to_node, step_history
from .timeline import Editor, Sequence, get_sequence
from .util import (OliveError, get_roots, hex_color, parse_color, parse_time, rat, rat_str,
                   resolve_path, seconds)

INSTRUCTIONS = """\
Edit videos in Olive (olive-editor 0.2) by changing its .ove project files.

Workflow: list_media / probe_media / view_media to know the footage -> create_project ->
assemble (rough cut in one call) or add_clip -> add_text, add_transition, set_clip, add_effect ->
view_timeline to CHECK the result with your own eyes -> open_in_olive for the user, or export_video.

Rules:
- Paths are absolute. Times are seconds (12.5) or "MM:SS.mmm"; they snap to frames.
- Tracks: V1 is the bottom video track, V2 is above it. A1.. audio. S1.. subtitles.
- Clip ids come from get_timeline and from edit results. They change after the project is saved in
  Olive, so call get_timeline again if an id is not found.
- Video and its own audio are linked; edits apply to both unless linked=false.
- Every edit saves the file and can be reverted with undo.
- Olive does not reload a file changed on disk: after editing, call open_in_olive with reload=true.
  If the user is editing by hand, ask them to save in Olive BEFORE you edit.
"""

mcp = MCPServer("olive", title="Olive Video Editor", version=__version__, instructions=INSTRUCTIONS)

READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
EDIT = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
DESTROY = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)

ProjectPath = Annotated[str, Field(description="Absolute path of the .ove project")]
Time = Annotated[float | str, Field(description="Seconds or 'MM:SS.mmm'")]
SeqName = Annotated[str | None, Field(description="Sequence name; default: the one open in Olive")]
ClipId = Annotated[str, Field(description="Clip id from get_timeline")]
Linked = Annotated[bool, Field(description="Also apply to the linked audio/video half")]
Mode = Annotated[Literal["overwrite", "insert", "strict"], Field(
    description="overwrite replaces what is there, insert pushes later clips right, "
                "strict fails if the space is taken")]


class Strict(BaseModel):
    """Misspelt fields are errors: ignoring them would silently do something else."""
    model_config = ConfigDict(extra="forbid")


def tool(ann: ToolAnnotations) -> Callable:
    """Register a tool and turn expected failures into readable errors."""
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*a, **k):
            try:
                return fn(*a, **k)
            except OliveError as e:
                raise ToolError(str(e)) from e
            except OSError as e:
                raise ToolError(f"File error: {e}") from e

        mcp.tool(annotations=ann, structured_output=False)(wrapper)
        # the SDK has no option for this and drops unknown arguments without a word
        t = mcp._tool_manager.get_tool(fn.__name__)
        args = t.fn_metadata.arg_model
        args.model_config["extra"] = "forbid"
        args.model_rebuild(force=True)
        t.parameters["additionalProperties"] = False
        return fn
    return deco


# --- helpers -------------------------------------------------------------------------------

def project_path(p: str, must_exist=True) -> Path:
    path = resolve_path(p, what="project")
    if path.suffix.lower() not in (".ove", ".ovexml"):
        raise OliveError("project must be a .ove or .ovexml file")
    if must_exist and not path.is_file():
        raise OliveError(f"Project {path} does not exist; use create_project")
    return path


def load(p: str) -> Project:
    return Project.load(project_path(p))


class edit:
    """with edit(path, sequence) as e: ... saves on success, writes nothing on error."""

    def __init__(self, path: str, sequence: str | None = None, need_sequence=True):
        self.path, self.sequence, self.need = path, sequence, need_sequence

    def __enter__(self) -> Editor:
        EDIT_LOCK.acquire()
        try:
            p = load(self.path)
            self.ed = Editor(get_sequence(p, self.sequence)) if self.need else None
            self.project = p
        except BaseException:
            EDIT_LOCK.release()
            raise
        return self.ed if self.need else self

    def __exit__(self, et, ev, tb):
        try:
            if et is None:
                self.project.save()
                if self.ed and app.showing(self.project.path):
                    self.ed.note("Olive has this project open and still shows the old version: "
                                 "call open_in_olive with reload=true.")
        finally:
            EDIT_LOCK.release()


def result(ed: Editor, **extra) -> dict:
    # notes is the live list, so remarks added while saving show up too
    return {**extra, "sequence_length": seconds(ed.seq.length), "notes": ed.notes}


def describe_value(p: C.Param, v) -> Any:
    if p.type == "color":
        c = color_from_node(v)
        return hex_color(c) + ("" if c[3] >= 0.999 else f"{round(c[3] * 255):02x}")
    if p.type == "combo":
        return p.options[v] if 0 <= v < len(p.options) else v
    if p.type == "rational":
        return seconds(v)
    if isinstance(v, tuple):
        return [round(x, 4) for x in v]
    return round(v, 4) if isinstance(v, float) else v


def describe_effect(clip: Node, n: Node) -> dict:
    d: dict = {"id": n.ptr, "type": n.short}
    if not n.get("enabled_in"):
        d["enabled"] = False
    for p in n.spec.params if n.spec else ():
        if n.is_keyframed(p.id):
            tracks = n.keyframes(p.id)
            kinds = ("linear", "hold", "ease")
            d[p.name] = {"keyframes": [
                {"time": seconds(TL.clip_time(clip, ks[0][0])),
                 "value": round(ks[0][1], 4) if len(ks) == 1 else [round(k[1], 4) for k in ks],
                 "interpolation": kinds[ks[0][2]] if 0 <= ks[0][2] < 3 else "linear"}
                for ks in zip(*tracks)]}
            continue
        v = n.get(p.id)
        default = p.default
        if p.type == "color" or v != (tuple(default) if isinstance(default, tuple) else default):
            if n.type == C.TEXT and p.id == "text_in":
                d["text"] = "\n".join("".join(r[0] for r in runs) for _, _, runs in T.parse_html(v))
            else:
                d[p.name] = describe_value(p, v)
    return d


def describe_clip(n: Node, a: Fraction, b: Fraction, detail: bool) -> dict:
    d: dict = {"id": n.ptr, "start": seconds(a), "end": seconds(b)}
    if n.type == C.SUBTITLE:
        return {**d, "subtitle": n.get("text_in")}
    f = TL.footage_of(n)
    if f:
        d["media"] = f.label or Path(f.get("file_in")).name
        x, y = n.get("media_in_in"), n.get("media_in_in") + TL.media_span(n)
        info = TL.footage_info(f)
        if not info:
            d["missing_file"] = f.get("file_in")
        if not info or not info.still:
            d["source"] = [seconds(x), seconds(y)]
    if n.label:
        d["label"] = n.label
    sp = float(TL.speed(n))
    if sp != 1:
        d["speed"] = sp
    if n.get("reverse_in"):
        d["reverse"] = True
    if not n.get("enabled_in"):
        d["enabled"] = False
    if links := [x.ptr for x in n.links()]:
        d["linked"] = links
    fx = [describe_effect(n, x) for x in TL.chain(n) if x.type != C.FOOTAGE]
    d["effects"] = [x for x in fx if detail or len(x) > 2]
    if not d["effects"]:
        del d["effects"]
    return d


def describe_block(n: Node, a: Fraction, b: Fraction, detail: bool) -> dict:
    if n.type in C.TRANSITIONS:
        s, e = n.source("out_block_in"), n.source("in_block_in")
        return {"transition": "dip_to_color" if n.type == C.DIPTOCOLOR else "dissolve",
                "start": seconds(a), "end": seconds(b),
                "from": s.ptr if s else None, "to": e.ptr if e else None}
    return describe_clip(n, a, b, detail)


def clip_out(ed: Editor, clips: list[Node]) -> list[dict]:
    out = []
    for c in clips:
        t, _ = ed.seq.find(c.ptr)
        a, b = t.span(c)
        out.append({"id": c.ptr, "track": t.name, "start": seconds(a), "end": seconds(b)})
    return out


def param_value(p: C.Param, v) -> Any:
    try:
        if p.type == "color":
            return color_to_node(parse_color(v))
        if p.type == "combo":
            if isinstance(v, str) and not v.isdigit():
                return p.options.index(v.lower())
            if not 0 <= int(v) < max(1, len(p.options)):
                raise ValueError
            return int(v)
        if p.type == "bool":
            return v if isinstance(v, bool) else str(v).lower() in ("true", "1", "yes")
        if p.tracks > 1:
            if isinstance(v, (int, float)):
                v = [v] * p.tracks if p.name == "scale" else [v] + [p.default[0]] * (p.tracks - 1)
            v = tuple(float(x) for x in v)
            if len(v) != p.tracks or not all(map(math.isfinite, v)):
                raise ValueError
            return v
        if p.type == "float":
            v = float(v)
            if not math.isfinite(v):
                raise ValueError
            return v
        return str(v)
    except (ValueError, TypeError) as e:
        want = f"one of {list(p.options)}" if p.options else \
            f"a list of {p.tracks} numbers" if p.tracks > 1 and p.type != "color" else f"a {p.type}"
        raise OliveError(f"{p.name}: expected {want}, got {v!r}") from e


def set_params(n: Node, params: dict[str, Any]) -> None:
    for k, v in params.items():
        p = C.ENABLED if k == "enabled" else n.spec.param(k)
        if not p:
            raise OliveError(f"{n.short} has no parameter {k!r}; it has "
                             f"{', '.join(x.name for x in n.spec.params)}")
        n.set(p.id, param_value(p, v))


def video_clip(ed: Editor, clip_id: str) -> Node:
    """The clip, or its linked video half when an audio clip was given."""
    t, n = ed.seq.find(clip_id)
    for t2, n2 in [(t, n), *ed.seq.group(n, True)]:
        if t2.kind == "V" and n2.type == C.CLIP:
            return n2
    raise OliveError(f"Clip {clip_id} has no video")


def audio_clip(ed: Editor, clip_id: str) -> Node:
    t, n = ed.seq.find(clip_id)
    for t2, n2 in [(t, n), *ed.seq.group(n, True)]:
        if t2.kind == "A":
            return n2
    raise OliveError(f"Clip {clip_id} has no audio")


def frame_rate(fps: float | str) -> Fraction:
    s = str(fps)
    try:
        f = Fraction(s)
    except (ValueError, ZeroDivisionError) as e:
        raise OliveError(f"fps: cannot parse {fps!r}") from e
    for n in (24, 30, 48, 60, 120):
        ntsc = Fraction(n * 1000, 1001)
        if abs(f - ntsc) < Fraction(1, 100):
            return ntsc
    return f.limit_denominator(1001)


# --- looking at things ------------------------------------------------------------------------

@tool(READ)
def get_status() -> dict:
    """Check the setup: is Olive installed and running, is FFmpeg available, which folders can be used."""
    d: dict = {"server_version": __version__, "olive": app.find_olive() or "not found (editing and "
               "exporting still work; install Olive 0.2 nightly or set OLIVE_PATH to open projects)",
               "olive_command_line_export": bool(app.exporter()),
               "olive_running": len(app.running()),
               "allowed_folders": [str(r) for r in get_roots()] or "any"}
    for t in ("ffmpeg", "ffprobe"):
        try:
            d[t] = media.tool(t)
        except OliveError as e:
            d[t] = str(e)
    return d


@tool(READ)
def list_media(folder: Annotated[str, Field(description="Absolute folder path")],
               recursive: bool = False) -> dict:
    """List video, audio, image, subtitle and Olive project files in a folder, with duration and size."""
    base = resolve_path(folder, must_exist=True, what="folder")
    if not base.is_dir():
        raise OliveError(f"{base} is not a folder")
    files, more = media.list_media(base, recursive)

    def info(f: Path) -> dict:
        if f.suffix.lower() in (".ove", ".ovexml"):
            return {"path": str(f), "kind": "olive project"}
        if f.suffix.lower() == ".srt":
            return {"path": str(f), "kind": "subtitles"}
        try:
            return media.probe(f).as_dict()
        except (OliveError, OSError) as e:
            return {"path": str(f), "error": str(e)}

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(6) as ex:
        out = {"files": list(ex.map(info, files))}
    if more:
        out["truncated"] = "Only the first 200 files are listed"
    return out


@tool(READ)
def probe_media(path: str) -> dict:
    """Duration, resolution, frame rate, codecs and rotation of one media file."""
    return media.probe(resolve_path(path, must_exist=True)).as_dict()


@tool(READ)
def view_media(path: str,
               times: Annotated[list[Time] | None, Field(description="Moments to look at (max 16)")] = None,
               count: Annotated[int, Field(ge=1, le=16, description="Evenly spaced frames when times "
                                           "is not given")] = 9,
               start: Time = 0, end: Time | None = None) -> Image:
    """See frames of a source video or image as one labelled picture. Use it to choose good moments."""
    info = media.probe(resolve_path(path, must_exist=True))
    if info.still:
        ts = [Fraction(0)]
    elif times:
        ts = [parse_time(t) for t in times[:16]]
    else:
        a = parse_time(start)
        b = min(info.duration, parse_time(end)) if end is not None else info.duration
        if b <= a:
            raise OliveError("end must be after start")
        ts = [a + (b - a) * Fraction(2 * i + 1, 2 * count) for i in range(count)]
    return Image(data=render.media_frames(info, ts, 960 if len(ts) == 1 else 512), format="jpeg")


@tool(READ)
def detect_scenes(path: str,
                  threshold: Annotated[float, Field(gt=0, lt=1, description="Lower finds more cuts")] = 0.3,
                  start: Time = 0, end: Time | None = None) -> dict:
    """Find the shot changes in a video. Returns the shots as [start, end] in seconds."""
    info = media.probe(resolve_path(path, must_exist=True))
    shots = media.detect_scenes(info, threshold, parse_time(start),
                                parse_time(end) if end is not None else None)
    return {"count": len(shots), "shots": [[seconds(a), seconds(b)] for a, b in shots]}


@tool(READ)
def detect_silence(path: str,
                   noise_db: Annotated[float, Field(ge=-90, le=0, description="Quieter than this is "
                                                    "silence")] = -35,
                   min_silence: Annotated[float, Field(gt=0, description="Seconds")] = 0.5,
                   padding: Annotated[float, Field(ge=0, description="Seconds of silence kept around "
                                                   "speech")] = 0.1,
                   start: Time = 0, end: Time | None = None) -> dict:
    """Find silences and spoken parts. Pass the 'keep' ranges to assemble to cut out the pauses."""
    info = media.probe(resolve_path(path, must_exist=True))
    lo = parse_time(start)
    hi = parse_time(end) if end is not None else info.duration
    silent, loud = media.detect_silence(info, noise_db, min_silence, lo, hi)
    pad, keep = Fraction(str(padding)), []
    for a, b in loud:
        a, b = max(lo, a - pad), min(hi, info.duration, b + pad)
        if keep and a <= keep[-1][1]:
            keep[-1][1] = b
        else:
            keep.append([a, b])
    return {"silences": [[seconds(a), seconds(b)] for a, b in silent],
            "keep": [[seconds(a), seconds(b)] for a, b in keep],
            "kept_seconds": seconds(sum((b - a for a, b in keep), Fraction(0)))}


# --- project -------------------------------------------------------------------------------------

@tool(EDIT)
def create_project(project: Annotated[str, Field(description="Absolute path of the new .ove file")],
                   width: int = 1920, height: int = 1080,
                   fps: Annotated[float | str, Field(description="e.g. 25, 29.97 or '30000/1001'")] = 30,
                   match_media: Annotated[str | None, Field(
                       description="Take size and fps from this video instead")] = None,
                   sequence: str = "Sequence 1",
                   overwrite: Annotated[bool, Field(description="Replace an existing file")] = False) -> dict:
    """Create an Olive project with one empty sequence (tracks V1 and A1).
    Vertical video for phones: width 1080, height 1920."""
    path = project_path(project, must_exist=False)
    if path.exists() and not overwrite:
        raise OliveError(f"{path} already exists; pass overwrite=true to replace it")
    rate = frame_rate(fps)
    if match_media:
        info = media.probe(resolve_path(match_media, must_exist=True))
        if not info.has_video:
            raise OliveError("match_media must be a video or image")
        width, height = info.display_size
        if not info.still and 1 <= info.fps <= 240:
            rate = frame_rate(str(info.fps))
    with EDIT_LOCK:
        p = Project.new()
        seq = Sequence.create(p, sequence, width, height, rate)
        if path.exists():
            p.path, p._stat = path, Project._stamp(path)  # keep the old file in the undo history
        p.save(path)
    return {"project": str(path), "sequence": seq.name, "width": width, "height": height,
            "fps": round(float(rate), 3)}


@tool(READ)
def get_project(project: ProjectPath) -> dict:
    """Overview of a project: its media and its sequences."""
    p = load(project)
    items = []
    for n in p.nodes(C.FOOTAGE):
        info = TL.footage_info(n)
        items.append({"id": n.ptr, "name": n.label,
                      **(info.as_dict() if info else {"missing_file": n.get("file_in")})})
    seqs = [{"name": s.name, "width": s.size[0], "height": s.size[1],
             "fps": round(float(s.fps), 3), "length": seconds(s.length),
             "tracks": {t.name: sum(TL.is_clip(b) for b in t.nodes()) for t in s.all_tracks()}}
            for s in TL.sequences(p)]
    return {"project": str(p.path), "media": items, "sequences": seqs,
            "open_in_olive": bool(app.showing(p.path))}


@tool(READ)
def get_timeline(project: ProjectPath, sequence: SeqName = None,
                 start: Time | None = None, end: Time | None = None,
                 detail: Annotated[bool, Field(description="Include effects left at their defaults")] = False
                 ) -> dict:
    """Everything on the timeline: clips with ids, transitions, effects, markers, per track."""
    seq = get_sequence(load(project), sequence)
    a = parse_time(start) if start is not None else Fraction(0)
    b = parse_time(end) if end is not None else TL.FOREVER
    tracks = []
    for t in seq.all_tracks():
        d: dict = {"track": t.name, "clips": [
            describe_block(n, i, o, detail) for n, i, o in t.blocks()
            if n.type != C.GAP and i < b and o > a]}
        if t.node.get("muted_in"):
            d["muted"] = True
        tracks.append(d)
    out = {"sequence": seq.name, "width": seq.size[0], "height": seq.size[1],
           "fps": round(float(seq.fps), 3), "length": seconds(seq.length), "tracks": tracks}
    if marks := [{"time": seconds(rat(m.get("in", "0"))), "name": m.get("name", "")}
                 for m in seq.custom("markers").findall("marker")]:
        out["markers"] = marks
    return out


@tool(EDIT)
def import_media(project: ProjectPath, files: Annotated[list[str], Field(min_length=1)]) -> dict:
    """Add media files to the project without placing them on the timeline (add_clip imports by itself)."""
    paths = [resolve_path(f, must_exist=True, what="file") for f in files]
    with edit(project, need_sequence=False) as e:
        have = {str(Path(n.get("file_in"))).lower() for n in e.project.nodes(C.FOOTAGE)}
        out = []
        for f in paths:
            if str(f).lower() in have:
                out.append({"file": str(f), "already_imported": True})
            else:
                out.append({"file": str(f), "id": TL.import_footage(e.project, f).ptr})
                have.add(str(f).lower())
    return {"imported": out}


@tool(EDIT)
def add_sequence(project: ProjectPath, name: str, width: int = 1920, height: int = 1080,
                 fps: float | str = 30) -> dict:
    """Add another empty sequence to the project, for example a vertical version."""
    with edit(project, need_sequence=False) as e:
        if any(s.name == name for s in TL.sequences(e.project)):
            raise OliveError(f"There is already a sequence named {name!r}")
        s = Sequence.create(e.project, name, width, height, frame_rate(fps))
    return {"sequence": s.name}


@tool(EDIT)
def set_track(project: ProjectPath, track: Annotated[str, Field(description="V1, A2...; created if "
              "missing")], muted: bool | None = None, sequence: SeqName = None) -> dict:
    """Create a track or mute / unmute it (a muted video track is hidden)."""
    with edit(project, sequence) as ed:
        t = ed.seq.track(track, create=True)
        if muted is not None:
            t.node.set("muted_in", muted)
        r = result(ed, tracks=[x.name for x in ed.seq.all_tracks()])
    return r


# --- clips ------------------------------------------------------------------------------------------

def get_media(ed: Editor, ref: str) -> Node:
    """Media by path, or by id / name of an item already in the project."""
    for n in ed.p.nodes(C.FOOTAGE):
        if ref in (n.ptr, n.label):
            resolve_path(n.get("file_in"), must_exist=True, what="media")
            return n
    return ed.footage(resolve_path(ref, must_exist=True, what="media"))


@tool(EDIT)
def add_clip(project: ProjectPath,
             media: Annotated[str, Field(description="File path, or media name / id from get_project")],
             start: Annotated[float | str | None, Field(
                 description="Timeline position; omit to append at the end")] = None,
             source_in: Annotated[float | str, Field(description="Start inside the media")] = 0,
             source_out: Annotated[float | str | None, Field(
                 description="End inside the media; omit for all of it")] = None,
             duration: Annotated[float | str | None, Field(
                 description="Length on the timeline; for images the default is 5s")] = None,
             video_track: str = "V1", audio_track: str = "A1",
             use_video: bool = True, use_audio: bool = True,
             speed: Annotated[float, Field(gt=0, le=100)] = 1.0,
             fit: Annotated[Literal["fit", "fill", "stretch", "none"], Field(
                 description="How to adapt to the frame: fit=bars, fill=crop")] = "fit",
             mode: Mode = "strict", sequence: SeqName = None) -> dict:
    """Place a video, audio file or image on the timeline. Music: audio_track 'A2', start 0."""
    with edit(project, sequence) as ed:
        clips = ed.add_media(
            get_media(ed, media), start=None if start is None else parse_time(start, "start"),
            src_in=parse_time(source_in, "source_in"),
            src_out=None if source_out is None else parse_time(source_out, "source_out"),
            duration=None if duration is None else parse_time(duration, "duration"),
            vtrack=video_track, atrack=audio_track, mode=mode, video=use_video, audio=use_audio,
            sp=Fraction(repr(speed)), fit=fit)
        r = result(ed, clips=clip_out(ed, clips))
    return r


class Shot(Strict):
    media: str = Field(description="File path, or media name / id")
    source_in: float | str = 0
    source_out: float | str | None = None
    duration: float | str | None = None
    speed: float = Field(1.0, gt=0, le=100)
    use_audio: bool = True
    transition: float = Field(0, ge=0, le=10, description="Seconds of dissolve from the previous shot")


@tool(EDIT)
def assemble(project: ProjectPath, shots: Annotated[list[Shot], Field(min_length=1, max_length=500)],
             video_track: str = "V1", audio_track: str = "A1",
             fit: Literal["fit", "fill", "stretch", "none"] = "fit", sequence: SeqName = None) -> dict:
    """Append many shots one after the other in a single call: the fastest way to make a rough cut."""
    with edit(project, sequence) as ed:
        made: list[list[Node]] = []
        for i, s in enumerate(shots):
            try:
                clips = ed.add_media(
                    get_media(ed, s.media), start=None, src_in=parse_time(s.source_in, "source_in"),
                    src_out=None if s.source_out is None else parse_time(s.source_out, "source_out"),
                    duration=None if s.duration is None else parse_time(s.duration, "duration"),
                    vtrack=video_track, atrack=audio_track, mode="strict", video=True,
                    audio=s.use_audio, sp=Fraction(repr(s.speed)), fit=fit)
                if s.transition and made:
                    ed.add_transition(made[-1][0], "to_next", C.CROSSDISSOLVE,
                                      Fraction(repr(s.transition)), linked=True)
            except OliveError as e:
                raise OliveError(f"Shot {i + 1}: {e}. Nothing was added.") from e
            made.append(clips)
        r = result(ed, shots=[clip_out(ed, c) for c in made])
    return r


@tool(EDIT)
def split_clip(project: ProjectPath, clip: ClipId,
               at: Annotated[list[Time], Field(min_length=1, description="Timeline positions to cut at")],
               linked: Linked = True, sequence: SeqName = None) -> dict:
    """Cut a clip into pieces at one or more timeline positions. Nothing moves."""
    with edit(project, sequence) as ed:
        _, n = ed.seq.find(clip)
        pieces = [n]
        for t in sorted({parse_time(x) for x in at}):
            pieces.append(ed.split(pieces[-1], t, linked)[0])
        r = result(ed, pieces=clip_out(ed, pieces))
    return r


@tool(EDIT)
def trim_clip(project: ProjectPath, clip: ClipId,
              start: Annotated[float | str | None, Field(
                  description="New timeline position of the clip's first frame")] = None,
              end: Annotated[float | str | None, Field(
                  description="New timeline position of the clip's end")] = None,
              ripple: Annotated[bool, Field(
                  description="Close or open the space by moving later clips")] = False,
              linked: Linked = True, sequence: SeqName = None) -> dict:
    """Shorten or extend a clip from either side. The picture stays in place in time: moving the start
    later hides the beginning of the media. With ripple the clip keeps its start and the rest follows."""
    with edit(project, sequence) as ed:
        t, n = ed.seq.find(clip)
        a, b = t.span(n)
        da = ed.seq.snap(parse_time(start, "start")) - a if start is not None else Fraction(0)
        db = ed.seq.snap(parse_time(end, "end")) - b if end is not None else Fraction(0)
        if not da and not db:
            raise OliveError("Give a new start or end")
        ed.trim(n, da, db, ripple, linked)
        r = result(ed, clips=clip_out(ed, [c for _, c in ed.seq.group(n, linked)]))
    return r


@tool(EDIT)
def move_clip(project: ProjectPath, clip: ClipId, start: Time | None = None,
              track: Annotated[str | None, Field(description="Destination track, e.g. V2")] = None,
              mode: Mode = "strict", linked: Linked = True, sequence: SeqName = None) -> dict:
    """Move a clip to another time and/or track. Leaves a gap behind."""
    with edit(project, sequence) as ed:
        _, n = ed.seq.find(clip)
        ed.move(n, None if start is None else parse_time(start, "start"), track, mode, linked)
        r = result(ed, clips=clip_out(ed, [c for _, c in ed.seq.group(n, linked)]))
    return r


@tool(DESTROY)
def delete_clips(project: ProjectPath, clips: Annotated[list[str], Field(min_length=1)],
                 ripple: Annotated[bool, Field(description="Close the hole left by the clips")] = False,
                 linked: Linked = True, sequence: SeqName = None) -> dict:
    """Remove clips from the timeline. The media files are not touched."""
    with edit(project, sequence) as ed:
        done = ed.delete([ed.seq.find(c)[1] for c in clips], ripple, linked)
        r = result(ed, deleted=done)
    return r


@tool(DESTROY)
def delete_range(project: ProjectPath, start: Time, end: Time,
                 ripple: Annotated[bool, Field(description="Close the hole")] = True,
                 tracks: Annotated[list[str] | None, Field(
                     description="Default: V1 and A1 only. Other tracks shift to stay in sync")] = None,
                 sequence: SeqName = None) -> dict:
    """Cut a span of time out of the timeline, for example a mistake in the middle of a take."""
    with edit(project, sequence) as ed:
        names = tracks or [t.name for k in "VA" for t in ed.seq.tracks(k)[:1]]
        ed.delete_range(parse_time(start), parse_time(end), [ed.seq.track(t) for t in names], ripple)
        r = result(ed)
    return r


@tool(EDIT)
def set_clip(project: ProjectPath, clip: ClipId,
             speed: Annotated[float | None, Field(description="1 = normal, 2 = double speed, 0.5 = "
                                                  "slow motion; changes the length")] = None,
             ripple: Annotated[bool, Field(description="When the speed changes the length, move later "
                                           "clips")] = True,
             reverse: bool | None = None, keep_pitch: bool | None = None,
             enabled: bool | None = None, label: str | None = None,
             position: Annotated[list[float] | None, Field(
                 description="[x, y] pixels from the frame centre, y down")] = None,
             scale: Annotated[float | None, Field(description="1 = 100%", gt=0, le=100)] = None,
             rotation: Annotated[float | None, Field(description="Degrees clockwise")] = None,
             fit: Literal["fit", "fill", "stretch", "none"] | None = None,
             opacity: Annotated[float | None, Field(ge=0, le=1)] = None,
             volume_db: Annotated[float | None, Field(ge=-100, le=24, description="0 = unchanged, -100 "
                                                      "= silent")] = None,
             pan: Annotated[float | None, Field(ge=-1, le=1)] = None,
             linked: Linked = True, sequence: SeqName = None) -> dict:
    """Change properties of a clip: speed, reverse, position, scale, rotation, opacity, volume, pan.
    Picture-in-picture: put the clip on V2, then set scale and position. Replaces existing keyframes."""
    with edit(project, sequence) as ed:
        _, n = ed.seq.find(clip)
        both = [c for _, c in ed.seq.group(n, linked)]
        if n.type != C.CLIP:
            raise OliveError("Subtitles do not have these properties")
        for c in both:
            if reverse is not None:
                c.set("reverse_in", reverse)
            if keep_pitch is not None:
                c.set("maintain_audio_pitch_in", keep_pitch)
            if enabled is not None:
                c.set("enabled_in", enabled)
        if label is not None:
            n.label = label
        if speed is not None:
            ed.set_speed(n, Fraction(repr(float(speed))), ripple, linked)
        if any(x is not None for x in (position, scale, rotation, fit)):
            v = video_clip(ed, clip)
            tf = TL.ensure_effect(v, C.TRANSFORM)
            f = TL.footage_of(v)
            info = TL.footage_info(f) if f else None
            if fit is not None:
                if info:
                    TL.set_fit(tf, info, ed.seq.size, fit)
                else:
                    tf.set("autoscale_in", TL.FITS.index(fit))
            if position is not None:
                tf.set("pos_in", param_value(tf.spec.param("pos"), position))
            turned = info.rotation if info else 0
            if scale is not None:
                base = 1.0
                if turned:  # phone footage: its upright scale lives in the same parameter
                    w, h = info.display_size
                    base = min(ed.seq.size[0] / w, ed.seq.size[1] / h)
                tf.set("uniform_scale_in", True)
                tf.set("scale_in", (scale * base, scale * base))
            if rotation is not None:
                tf.set("rot_in", rotation + turned)
        if opacity is not None:
            TL.ensure_effect(video_clip(ed, clip), C.OPACITY).set("opacity_in", opacity)
        if volume_db is not None:
            TL.ensure_effect(audio_clip(ed, clip), C.VOLUME).set(
                "volume_in", 0.0 if volume_db <= -100 else 10 ** (volume_db / 20))
        if pan is not None:
            TL.ensure_effect(audio_clip(ed, clip), C.PAN).set("panning_in", pan)
        r = result(ed, clips=clip_out(ed, both))
    return r


# --- transitions ---------------------------------------------------------------------------------------

@tool(EDIT)
def add_transition(project: ProjectPath, clip: ClipId,
                   where: Annotated[Literal["to_next", "fade_in", "fade_out"], Field(
                       description="to_next joins this clip to the following one")],
                   duration: Annotated[float, Field(gt=0, le=60)] = 1.0,
                   type: Literal["dissolve", "dip_to_color"] = "dissolve",
                   color: Annotated[str, Field(description="For dip_to_color")] = "#000000",
                   curve: Literal["linear", "exponential", "logarithmic"] = "linear",
                   linked: Linked = True, sequence: SeqName = None) -> dict:
    """Add a dissolve or fade; the linked audio is faded too. If two clips have no spare media to
    overlap they are trimmed slightly and later clips move left (reported in notes)."""
    with edit(project, sequence) as ed:
        _, n = ed.seq.find(clip)
        ed.add_transition(n, where, C.DIPTOCOLOR if type == "dip_to_color" else C.CROSSDISSOLVE,
                          Fraction(repr(float(duration))), linked, color_to_node(parse_color(color)),
                          ("linear", "exponential", "logarithmic").index(curve))
        r = result(ed)
    return r


@tool(EDIT)
def remove_transition(project: ProjectPath, clip: ClipId,
                      side: Literal["in", "out", "both"] = "both",
                      linked: Linked = True, sequence: SeqName = None) -> dict:
    """Remove the transitions at the start and/or end of a clip."""
    with edit(project, sequence) as ed:
        n = ed.remove_transitions(ed.seq.find(clip)[1], side, linked)
        if not n:
            raise OliveError("No transition there")
        r = result(ed, removed=n)
    return r


# --- titles and graphics ----------------------------------------------------------------------------------

PLACES = {"center": (0.5, 1), "top": (0.12, 0), "bottom": (0.88, 2), "lower_third": (0.75, 1)}


def text_graph(ed: Editor, text: str, font: str, size: float, color: str, bold: bool, italic: bool,
               align: str, place: str, offset, background: str | None, shadow: bool) -> Node:
    """Build [shape ->] text [-> shadow] and return the last node."""
    w, h = ed.seq.size
    bw = w * 0.9
    html = T.make_html(text, font, size, parse_color(color), bold, italic, align)
    tw, th = T.measure(html, bw)
    y_frac, valign = PLACES[place]
    pad = size * 0.3
    bh = th + pad
    # keep the box edge on the anchor line
    cy = y_frac * h - h / 2 + (bh / 2 if valign == 0 else -bh / 2 if valign == 2 else 0)
    x, y = offset
    p = ed.p
    n = p.add_node(C.TEXT, text_in=html, pos_in=(x, cy + y), size_in=(bw, bh), valign_in=1)
    if background:
        sx = {"left": -(bw - tw) / 2, "right": (bw - tw) / 2}.get(align, 0)
        s = p.add_node(C.SHAPE, type_in=2, radius_in=size * 0.2, pos_in=(x + sx, cy + y),
                       size_in=(tw + 2 * pad, bh), color_in=color_to_node(parse_color(background)))
        n.connect("base_in", s)
    if shadow:
        d = p.add_node(C.DROPSHADOW, distance_in=size * 0.06, radius_in=size * 0.05, opacity_in=0.8)
        d.connect("tex_in", n)
        n = d
    return n


@tool(EDIT)
def add_text(project: ProjectPath, text: Annotated[str, Field(min_length=1, description="Use \\n for "
             "new lines")], start: Time, duration: Time = 4,
             place: Literal["center", "top", "bottom", "lower_third"] = "center",
             offset: Annotated[list[float], Field(min_length=2, max_length=2,
                                                  description="[x, y] pixels added to the place")] = [0, 0],
             size: Annotated[float | None, Field(gt=0, description="Text height in pixels; default 1/12 "
                                                 "of the frame height")] = None,
             color: str = "#ffffff", font: str = "Arial", bold: bool = True, italic: bool = False,
             align: Literal["left", "center", "right"] = "center",
             background: Annotated[str | None, Field(
                 description="Box colour, e.g. '#000000a0' for see-through black")] = None,
             shadow: bool = False,
             fade: Annotated[float, Field(ge=0, le=10, description="Seconds of fade in and out")] = 0,
             track: Annotated[str | None, Field(description="Default: first free track above V1")] = None,
             mode: Mode = "strict", sequence: SeqName = None) -> dict:
    """Add a title that stays editable in Olive."""
    with edit(project, sequence) as ed:
        if font.lower() not in T.font_index():
            ed.note(f"Font {font!r} is not installed here; Olive will substitute it.")
        node = text_graph(ed, text, font, size or min(ed.seq.size) / 12, color, bold, italic, align,
                          place, offset, background, shadow)
        c = ed.add_generated(node, start=parse_time(start, "start"),
                             duration=parse_time(duration, "duration"), track=track, mode=mode,
                             label=text.replace("\n", " ")[:40])
        if fade:
            for where in ("fade_in", "fade_out"):
                ed.add_transition(c, where, C.CROSSDISSOLVE, Fraction(repr(float(fade))), False)
        r = result(ed, clips=clip_out(ed, [c]))
    return r


@tool(EDIT)
def edit_text(project: ProjectPath, clip: ClipId, text: str, sequence: SeqName = None) -> dict:
    """Change the words of a title or subtitle, keeping the look of its first characters."""
    with edit(project, sequence) as ed:
        _, c = ed.seq.find(clip)
        if c.type == C.SUBTITLE:
            c.set("text_in", text)
        else:
            n = TL.find_in_chain(c, C.TEXT)
            if not n:
                raise OliveError(f"Clip {clip} is not a title")
            paras = T.parse_html(n.get("text_in"))
            st = next((s for _, _, runs in paras for _, s in runs), T.Style())
            n.set("text_in", T.make_html(text, st.family, st.px, st.color, st.bold, st.italic,
                                         paras[0][0] if paras else "center"))
            w, h = n.get("size_in")
            need = T.measure(n.get("text_in"), w)[1]
            if need > h:
                n.set("size_in", (w, need + st.px * 0.3))
            if any(x.type == C.SHAPE for x in TL.chain(c)):
                ed.note("The background box was not resized; adjust it with set_effect if needed.")
            c.label = text.replace("\n", " ")[:40]
        r = result(ed)
    return r


@tool(EDIT)
def add_shape(project: ProjectPath, start: Time, duration: Time = 4,
              shape: Literal["solid", "rectangle", "ellipse", "rounded_rectangle"] = "solid",
              color: str = "#000000",
              position: Annotated[list[float], Field(min_length=2, max_length=2,
                                                     description="[x, y] from the frame centre")] = [0, 0],
              size: Annotated[list[float], Field(min_length=2, max_length=2)] = [400, 200],
              radius: float = 20, track: str | None = None, mode: Mode = "strict",
              sequence: SeqName = None) -> dict:
    """Add a full-frame colour (shape 'solid') or a coloured shape."""
    with edit(project, sequence) as ed:
        col = color_to_node(parse_color(color))
        if shape == "solid":
            n = ed.p.add_node(C.SOLID, color_in=col)
        else:
            n = ed.p.add_node(C.SHAPE, color_in=col, pos_in=tuple(position), size_in=tuple(size),
                              radius_in=radius,
                              type_in=("rectangle", "ellipse", "rounded_rectangle").index(shape))
        c = ed.add_generated(n, start=parse_time(start), duration=parse_time(duration), track=track,
                             mode=mode, label=shape)
        r = result(ed, clips=clip_out(ed, [c]))
    return r


class Cue(Strict):
    start: float | str
    end: float | str
    text: str


def parse_srt(path: Path) -> list[Cue]:
    raw = path.read_bytes()
    try:
        s = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        s = raw.decode("cp1252", "replace")
    pat = re.compile(r"(\d+:\d+:\d+[,.]\d+)\s*-->\s*(\d+:\d+:\d+[,.]\d+)[^\n]*\n(.*?)(?=\n\s*\n|\Z)", re.S)
    cues = [Cue(start=a, end=b, text=re.sub(r"<[^>]+>|\{\\[^}]*\}", "", t).strip())
            for a, b, t in pat.findall(s.replace("\r\n", "\n"))]
    if not cues:
        raise OliveError(f"No subtitles found in {path.name}")
    return cues


@tool(EDIT)
def add_subtitles(project: ProjectPath,
                  cues: Annotated[list[Cue] | None, Field(description="Subtitles with timeline times")] = None,
                  srt_file: Annotated[str | None, Field(description="Or an .srt file")] = None,
                  style: Annotated[Literal["titles", "track"], Field(
                      description="titles = always visible in the picture; track = Olive subtitle track")]
                  = "titles",
                  size: float | None = None, color: str = "#ffffff", font: str = "Arial",
                  background: str | None = "#000000a0", track: str | None = None,
                  offset: Annotated[float | str, Field(description="Shift all cues by this time")] = 0,
                  sequence: SeqName = None) -> dict:
    """Add many subtitles at once, from a list or an .srt file."""
    if bool(cues) == bool(srt_file):
        raise OliveError("Give either cues or srt_file")
    items = cues or parse_srt(resolve_path(srt_file, must_exist=True))
    shift = parse_time(offset, "offset")
    with edit(project, sequence) as ed:
        seq = ed.seq
        px = size or min(seq.size) / 18
        if style == "titles":
            name = track or f"V{max(2, len(seq.tracks('V')) + 1)}"
        else:
            name = track or "S1"
        t = seq.track(name, create=True)
        if t.kind != ("V" if style == "titles" else "S"):
            raise OliveError(f"{t.name} is the wrong kind of track for style {style!r}")
        pos = Fraction(0)
        for c in sorted(items, key=lambda c: parse_time(c.start)):
            a = max(seq.snap(parse_time(c.start) + shift), pos)
            b = seq.snap(parse_time(c.end) + shift)
            if b <= a or not c.text.strip():
                continue
            pos = b
            if style == "titles":
                n = text_graph(ed, c.text, font, px, color, True, False, "center", "bottom", (0, 0),
                               background, background is None)
                ed.add_generated(n, start=a, duration=b - a, track=t.name, mode="strict",
                                 label=c.text.replace("\n", " ")[:40])
            else:
                if not t.is_free(a, b):
                    raise OliveError(f"{t.name} is occupied at {seconds(a)}s")
                n = ed.p.add_node(C.SUBTITLE, length_in=b - a, text_in=c.text)
                n.place_in_context(n, 0, 0)
                t.put(n, a)
        r = result(ed, track=t.name, count=sum(TL.is_clip(b) for b in t.nodes()))
    return r


# --- effects --------------------------------------------------------------------------------------------------

@tool(READ)
def list_effects() -> dict:
    """The effects available for add_effect with their parameters, defaults and options."""
    out = {}
    for n in C.effect_types():
        out[n.name] = {"for": n.kind, "about": n.doc, "params": {
            p.name: " ".join(x for x in (
                p.type, f"default {describe_value(p, color_to_node(p.default) if p.type == 'color' else p.default)}",
                f"options {'/'.join(p.options)}" if p.options else "", f"({p.doc})" if p.doc else "") if x)
            for p in n.params}}
        if not n.rendered:
            out[n.name]["preview"] = "not visible in view_timeline / export_video, only inside Olive"
    return out


def effect_of(ed: Editor, clip: Node, ref: str) -> Node:
    nodes = [n for n in TL.chain(clip) if n.type != C.FOOTAGE]
    for n in reversed(nodes):
        if ref in (n.ptr, n.short, n.type):
            return n
    raise OliveError(f"Clip {clip.ptr} has no effect {ref!r}; it has "
                     f"{', '.join(f'{n.short} ({n.ptr})' for n in nodes) or 'none'}")


@tool(EDIT)
def add_effect(project: ProjectPath, clip: ClipId,
               effect: Annotated[str, Field(description="Name from list_effects, e.g. blur, crop, grading")],
               params: dict[str, Any] | None = None, sequence: SeqName = None) -> dict:
    """Add an effect to a clip. Colour correction example: effect 'grading',
    params {"exposure": [0.3,0,0,0], "saturation": 1.2, "contrast": [1.1,1,1,1]}."""
    kind = C.find_effect(effect)
    if not kind:
        raise OliveError(f"Unknown effect {effect!r}; see list_effects")
    with edit(project, sequence) as ed:
        c = audio_clip(ed, clip) if kind.kind == "audio" else video_clip(ed, clip)
        n = ed.p.add_node(kind.id)
        set_params(n, params or {})
        before = TL.find_in_chain(c, C.TRANSFORM) if kind.before_transform else None
        TL.insert_node(c, n, before)
        r = result(ed, effect=describe_effect(c, n), clip=c.ptr)
    return r


@tool(EDIT)
def set_effect(project: ProjectPath, clip: ClipId,
               effect: Annotated[str, Field(description="Effect id or name on that clip, also text, shape, "
                                            "solid, transform, volume")],
               params: Annotated[dict[str, Any], Field(description="Values to change; 'enabled' turns the "
                                                       "effect on or off")],
               sequence: SeqName = None) -> dict:
    """Change the parameters of an effect already on a clip."""
    with edit(project, sequence) as ed:
        _, c = ed.seq.find(clip)
        n = effect_of(ed, c, effect)
        if n.type == C.TEXT and ("text" in params or "text_in" in params):
            raise OliveError("Use edit_text to change the words")
        set_params(n, params)
        r = result(ed, effect=describe_effect(c, n))
    return r


@tool(DESTROY)
def remove_effect(project: ProjectPath, clip: ClipId, effect: str, sequence: SeqName = None) -> dict:
    """Remove an effect from a clip."""
    with edit(project, sequence) as ed:
        _, c = ed.seq.find(clip)
        TL.remove_effect(c, effect_of(ed, c, effect))
        r = result(ed)
    return r


class Key(Strict):
    time: float | str = Field(description="Seconds from the start of the clip")
    value: Any = Field(description="Number, list or colour, like the parameter")
    interpolation: Literal["linear", "hold", "ease"] = "linear"


@tool(EDIT)
def animate(project: ProjectPath, clip: ClipId,
            effect: Annotated[str, Field(description="Effect id or name: transform, opacity, volume, blur...; "
                                         "added if missing")],
            param: Annotated[str, Field(description="e.g. pos, scale, rot, opacity, volume")],
            keyframes: Annotated[list[Key], Field(min_length=1)], sequence: SeqName = None) -> dict:
    """Animate a parameter with keyframes. Slow zoom: effect transform, param scale, values 1 -> 1.15.
    Volume values are linear gain (0.2 is about -14 dB), useful to duck music under speech."""
    with edit(project, sequence) as ed:
        _, c = ed.seq.find(clip)
        try:
            n = effect_of(ed, c, effect)
        except OliveError:
            kind = C.TRANSFORM if effect == "transform" else getattr(C.find_effect(effect), "id", None)
            if not kind:
                raise
            c = audio_clip(ed, clip) if C.NODES[kind].kind == "audio" else video_clip(ed, clip)
            n = TL.ensure_effect(c, kind)
        p = n.spec.param(param) or next(
            (q for q in n.spec.params if q.name.startswith(param[:3].lower())), None)
        if not p:
            raise OliveError(f"{n.short} has no parameter {param!r}")
        keys = []
        for k in keyframes:
            t = parse_time(k.time)
            keys.append((TL.media_time(c, t), param_value(p, k.value), k.interpolation))
        if len({k[0] for k in keys}) != len(keys):
            raise OliveError("Two keyframes share the same time")
        n.set_keyframes(p.id, keys)
        r = result(ed, effect=describe_effect(c, n))
    return r


# --- markers ------------------------------------------------------------------------------------------------------

@tool(EDIT)
def add_marker(project: ProjectPath, time: Time, name: str = "", sequence: SeqName = None) -> dict:
    """Add a named marker on the timeline ruler."""
    with edit(project, sequence) as ed:
        t = rat_str(ed.seq.snap(parse_time(time)))
        ET.SubElement(ed.seq.custom("markers"), "marker",
                      {"name": name, "in": t, "out": t, "color": "6"})
        r = result(ed)
    return r


@tool(EDIT)
def set_work_area(project: ProjectPath, start: Time | None = None, end: Time | None = None,
                  sequence: SeqName = None) -> dict:
    """Set the in/out range Olive uses for export. Omit both to clear it."""
    with edit(project, sequence) as ed:
        a = ed.seq.snap(parse_time(start)) if start is not None else Fraction(0)
        b = ed.seq.snap(parse_time(end)) if end is not None else ed.seq.length
        on = start is not None or end is not None
        if on and b <= a:
            raise OliveError("end must be after start")
        wa = ed.seq.custom("workarea")
        for c in list(wa):
            wa.remove(c)
        for k, v in (("enabled", "1" if on else "0"), ("in", rat_str(a)), ("out", rat_str(b))):
            ET.SubElement(wa, k).text = v
        r = result(ed)
    return r


# --- seeing and exporting --------------------------------------------------------------------------------------------

@tool(READ)
def view_timeline(project: ProjectPath,
                  times: Annotated[list[Time] | None, Field(description="Moments to look at (max 16)")] = None,
                  count: Annotated[int, Field(ge=1, le=16, description="Evenly spaced frames when times is "
                                              "not given")] = 9,
                  show_subtitle_track: bool = False, sequence: SeqName = None) -> list:
    """See the edited result as one labelled picture. Always check titles, framing and transitions this
    way before saying the edit is finished."""
    seq = get_sequence(load(project), sequence)
    size = seq.length
    if not size:
        raise OliveError("The sequence is empty")
    if times:
        ts = [min(seq.snap(parse_time(t)), size - 1 / seq.fps) for t in times[:16]]
    else:
        ts = [seq.floor(size * Fraction(2 * i + 1, 2 * count)) for i in range(count)]
    data, warnings = render.preview(seq, ts, 1280 if len(ts) == 1 else 640, show_subtitle_track)
    out: list = [Image(data=data, format="jpeg")]
    if warnings:
        out.append("Warnings: " + "; ".join(warnings))
    return out


_jobs: dict[str, render.Export] = {}


def stop_exports() -> None:
    """Cancel running exports so that no half-written file is left when the server closes."""
    for j in _jobs.values():
        j.cancel.set()
    for j in _jobs.values():
        j.join(5)


atexit.register(stop_exports)


@tool(EDIT)
def export_video(project: ProjectPath,
                 output: Annotated[str, Field(description="Absolute path of the file to write")],
                 format: Literal["mp4", "mp4-h265", "mov-prores", "webm", "wav", "mp3"] = "mp4",
                 quality: Literal["draft", "standard", "high"] = "standard",
                 scale: Annotated[float, Field(gt=0, le=1, description="0.5 = half resolution")] = 1.0,
                 start: Time | None = None, end: Time | None = None,
                 burn_subtitle_track: bool = False, overwrite: bool = False,
                 renderer: Annotated[Literal["auto", "olive", "builtin"], Field(
                     description="olive needs an Olive build with command line export and renders every "
                                 "effect exactly; auto uses it when available")] = "auto",
                 wait: Annotated[float, Field(ge=0, le=50, description="Seconds to wait before "
                                              "returning")] = 20,
                 sequence: SeqName = None) -> dict:
    """Render the sequence to a file in the background. Follow it with export_status."""
    seq = get_sequence(load(project), sequence)
    out = resolve_path(output, what="output")
    ext = render.FORMATS[format]["ext"]
    if out.suffix.lower() != ext:
        out = out.with_name(out.name + ext) if out.suffix.lower() not in media.VIDEO | media.AUDIO \
            else out.with_suffix(ext)
    if out.exists() and not overwrite:
        raise OliveError(f"{out} already exists; pass overwrite=true or another name")
    used = {Path(n.get("file_in")).resolve() for n in seq.project.nodes(C.FOOTAGE)}
    if out in used:
        raise OliveError("The output would overwrite a source file of the project")
    a = seq.snap(parse_time(start)) if start is not None else Fraction(0)
    b = min(seq.length, seq.snap(parse_time(end))) if end is not None else seq.length
    if a < 0 or b <= a:
        raise OliveError("Nothing to export in that range")
    if any(j.is_alive() for j in _jobs.values()):
        raise OliveError("Another export is running; wait for it or cancel it with export_status")
    args = (uuid.uuid4().hex[:8], seq, out, format, quality, a, b, scale, burn_subtitle_track)
    exe = app.exporter() if renderer != "builtin" else None
    if renderer == "olive" and not exe:
        raise OliveError("The installed Olive has no command line export; use renderer='builtin'")
    if exe and burn_subtitle_track:
        if renderer == "olive":
            raise OliveError("Olive cannot burn the subtitle track; use renderer='builtin'")
        exe = None
    job = render.OliveExport(exe, *args) if exe else render.Export(*args)
    _jobs[job.id] = job
    job.start()
    job.join(wait)
    return {**job.status(), "renderer": "olive" if exe else "builtin"}


@tool(EDIT)
def export_status(job: str, wait: Annotated[float, Field(ge=0, le=50)] = 20, cancel: bool = False) -> dict:
    """Progress of an export; waits up to 'wait' seconds for it to finish. cancel=true stops it."""
    j = _jobs.get(job)
    if not j:
        raise OliveError(f"No export {job!r} (exports are forgotten when the server restarts)")
    if cancel:
        j.cancel.set()
    j.join(wait)
    return j.status()


@tool(EDIT)
def open_in_olive(project: ProjectPath,
                  reload: Annotated[bool, Field(description="If Olive already shows this project, close that "
                                                "window and open the new version. Olive asks the user about "
                                                "unsaved changes")] = False) -> dict:
    """Open the project in the Olive application so the user can see and refine the edit."""
    path = project_path(project)
    Project.load(path)
    old = app.showing(path)
    if old and not reload:
        return {"status": "already open", "hint": "Olive does not notice changes on disk; use reload=true"}
    for p in old:
        if not close_window(p):
            raise OliveError("Olive did not close: it is probably asking the user to save. Ask them to "
                             "answer, then call this again.")
    return {"status": "opened", "pid": app.launch(path)}


def close_window(p) -> bool:
    """Ask politely (never kill: the user may have unsaved work)."""
    import subprocess
    import sys

    import psutil
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/PID", str(p.pid)], capture_output=True,
                       creationflags=media.NO_WINDOW)
    else:
        p.terminate()
    try:
        p.wait(8)
        return True
    except psutil.TimeoutExpired:
        return False


# --- history --------------------------------------------------------------------------------------------------------------

@tool(EDIT)
def undo(project: ProjectPath, steps: Annotated[int, Field(ge=1, le=50)] = 1) -> dict:
    """Revert the last edits made through this server."""
    with EDIT_LOCK:
        return step_history(project_path(project), True, steps)


@tool(EDIT)
def redo(project: ProjectPath, steps: Annotated[int, Field(ge=1, le=50)] = 1) -> dict:
    """Bring back edits reverted with undo."""
    with EDIT_LOCK:
        return step_history(project_path(project), False, steps)
