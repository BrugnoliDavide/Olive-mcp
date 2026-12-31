"""Timeline editing on top of the project file model.

A track is an ordered run of blocks (clips, gaps, transitions, subtitles) that
butt against each other, exactly as Olive stores it. A transition is a block of
its own: the clips around it are shortened and their hidden media ("handles")
plays inside the transition.
"""

from __future__ import annotations

import base64
import re
import struct
import xml.etree.ElementTree as ET
from fractions import Fraction
from pathlib import Path

from . import catalog as C
from .media import MediaInfo, probe
from .model import Node, Project
from .util import OliveError, rat, rat_str, resolve_path, seconds

F0 = Fraction(0)
KINDS = {"V": 0, "A": 1, "S": 2}
FOREVER = Fraction(10**9)


# --- sequence ---------------------------------------------------------------

def _params_element(node: Node, input_id: str, tag_values: dict[str, object]) -> None:
    e = node.input_el(input_id, create=True)
    for c in list(e):
        e.remove(c)
    sub = ET.SubElement(e, "subelements", count="1")
    track = ET.SubElement(ET.SubElement(ET.SubElement(sub, "element"), "standard"), "track")
    for k, v in tag_values.items():
        ET.SubElement(track, k).text = str(v)


def preview_divider(w: int, h: int) -> int:
    want = (w * h / (1280 * 720)) ** 0.5
    return next((d for d in (1, 2, 3, 4, 6, 8, 12, 16) if d >= want - 0.01), 16)


class Sequence:
    def __init__(self, node: Node):
        self.node, self.project = node, node.project

    @classmethod
    def create(cls, p: Project, name: str, w: int, h: int, fps: Fraction,
               sample_rate: int = 48000) -> "Sequence":
        n = p.add_node(C.SEQUENCE, label=name)
        s = cls(n)
        s.set_params(w, h, fps, sample_rate)
        custom = ET.SubElement(n.el, "custom")
        wa = ET.SubElement(custom, "workarea", version="1")
        for k, v in (("enabled", "0"), ("in", "0/1"), ("out", "0/1")):
            ET.SubElement(wa, k).text = v
        ET.SubElement(custom, "markers")
        n.place_in_context(n, 0, 0)
        p.add_to_folder(p.root_folder, n)
        s.add_track("V")
        s.add_track("A")
        p.open_in_layout(n)
        return s

    def set_params(self, w: int, h: int, fps: Fraction, sample_rate: int = 48000) -> None:
        if not (16 <= w <= 16384 and 16 <= h <= 16384):
            raise OliveError("Width and height must be between 16 and 16384")
        if not (1 <= fps <= 240):
            raise OliveError("fps must be between 1 and 240")
        _params_element(self.node, "video_param_in", {
            "width": w, "height": h, "depth": 1, "timebase": rat_str(1 / fps), "format": 2,
            "channelcount": 4, "pixelaspectratio": "1/1", "interlacing": 0,
            "divider": preview_divider(w, h), "enabled": 1, "x": 0, "y": 0, "streamindex": 0,
            "videotype": 0, "framerate": rat_str(fps), "starttime": 0, "duration": 0,
            "premultipliedalpha": 0, "colorspace": "", "colorrange": 0})
        _params_element(self.node, "audio_param_in", {
            "samplerate": sample_rate, "channellayout": 3, "format": "f32p", "enabled": 1,
            "streamindex": 0, "duration": 0, "timebase": f"1/{sample_rate}"})

    def _param(self, group: str, tag: str, default: str) -> str:
        e = self.node.input_el(group)
        v = e.find(f"subelements/element/standard/track/{tag}") if e is not None else None
        return v.text if v is not None and v.text else default

    @property
    def name(self) -> str:
        return self.node.label or f"Sequence {self.node.ptr}"

    @property
    def size(self) -> tuple[int, int]:
        return (int(self._param("video_param_in", "width", "1920")),
                int(self._param("video_param_in", "height", "1080")))

    @property
    def fps(self) -> Fraction:
        tb = rat(self._param("video_param_in", "timebase", "1/30"))
        return 1 / tb if tb else Fraction(30)

    @property
    def sample_rate(self) -> int:
        return int(self._param("audio_param_in", "samplerate", "48000"))

    def snap(self, t: Fraction) -> Fraction:
        return Fraction(round(t * self.fps)) / self.fps

    def floor(self, t: Fraction) -> Fraction:
        return Fraction(int(t * self.fps)) / self.fps

    # tracks

    def tracks(self, kind: str) -> list["Track"]:
        inp = f"track_in_{KINDS[kind]}"
        found = sorted(((e, n) for i, e, n in self.node.sources() if i == inp and e >= 0),
                       key=lambda x: x[0])
        return [Track(self, n, kind, i) for i, (_, n) in enumerate(found)]

    def all_tracks(self) -> list["Track"]:
        return [t for k in KINDS for t in self.tracks(k)]

    def track(self, ref: str, create: bool = False) -> "Track":
        m = re.fullmatch(r"([VASvas])(\d{1,2})", str(ref).strip())
        if not m or int(m[2]) < 1:
            raise OliveError(f"Unknown track {ref!r}; use V1, V2.. (video), A1.. (audio), S1..")
        kind, i = m[1].upper(), int(m[2])
        have = self.tracks(kind)
        if i > len(have):
            if not create:
                names = ", ".join(t.name for t in self.all_tracks())
                raise OliveError(f"Track {kind}{i} does not exist (tracks: {names})")
            while len(have) < i:
                self.add_track(kind)
                have = self.tracks(kind)
        return have[i - 1]

    def add_track(self, kind: str) -> "Track":
        p, seq, n = self.project, self.node, len(self.tracks(kind))
        t = p.add_node(C.TRACK)
        ET.SubElement(ET.SubElement(t.el, "custom"), "height").text = "3"
        inp = f"track_in_{KINDS[kind]}"
        size = seq.array_size(inp)
        seq.set_array_size(inp, size + 1)
        seq.connect(inp, t, size)
        if kind != "S":
            out = "tex_in" if kind == "V" else "samples_in"
            below = seq.source(out)
            y = (-0.5 if kind == "V" else 0.5) * (2 * n + 1)
            if below:
                m = p.add_node(C.MERGE if kind == "V" else C.MATH)
                base, blend = ("base_in", "blend_in") if kind == "V" else ("param_a_in", "param_b_in")
                m.connect(base, below)
                m.connect(blend, t)
                seq.connect(out, m)
                seq.place_in_context(m, -1 - n, y)
            else:
                seq.connect(out, t)
            seq.place_in_context(t, -2 - n, y)
        return self.tracks(kind)[-1]

    @property
    def length(self) -> Fraction:
        return max((t.length for t in self.all_tracks()), default=F0)

    # lookup

    def find(self, clip_id) -> tuple["Track", Node]:
        n = self.project.by_ptr(clip_id)
        if n:
            for t in self.all_tracks():
                if n in t.nodes():
                    return t, n
        raise OliveError(f"No clip {clip_id!r} in sequence {self.name!r}. Ids change when the "
                         "project is saved from Olive: call get_timeline for the current ones.")

    def group(self, clip: Node, linked: bool) -> list[tuple["Track", Node]]:
        """The clip and, if asked, the clips linked to it (its audio or video half)."""
        out = [self.find(clip.ptr)]
        for n in clip.links() if linked else []:
            for t in self.all_tracks():
                if n in t.nodes():
                    out.append((t, n))
        return out

    # custom data

    def custom(self, tag: str) -> ET.Element:
        c = self.node.el.find("custom")
        if c is None:
            c = ET.SubElement(self.node.el, "custom")
        e = c.find(tag)
        return e if e is not None else ET.SubElement(c, tag)


def sequences(p: Project) -> list[Sequence]:
    return [Sequence(n) for n in p.nodes(C.SEQUENCE)]


def get_sequence(p: Project, name: str | None) -> Sequence:
    seqs = sequences(p)
    if not seqs:
        raise OliveError("The project has no sequence; use add_sequence")
    if name:
        for s in seqs:
            if name in (s.name, s.node.ptr):
                return s
        raise OliveError(f"No sequence {name!r} (have: {', '.join(s.name for s in seqs)})")
    shown = p.root.findtext("project/layout/timeline/sequence")
    return next((s for s in seqs if s.node.ptr == (shown or "").strip()), seqs[0])


# --- blocks -------------------------------------------------------------------

def length(b: Node) -> Fraction:
    return b.get("length_in")


def is_clip(b: Node) -> bool:
    return b.type in (C.CLIP, C.SUBTITLE)


def speed(clip: Node) -> Fraction:
    return Fraction(repr(clip.get("speed_in"))) if clip.type == C.CLIP else Fraction(1)


def media_span(clip: Node) -> Fraction:
    """How much media time the clip covers."""
    return length(clip) * speed(clip)


def media_time(clip: Node, local: Fraction) -> Fraction:
    """Clip-relative time -> time of the nodes feeding the clip (Olive's SequenceToMediaTime)."""
    if clip.type != C.CLIP:
        return local
    if clip.get("reverse_in"):
        local = length(clip) - local
    return clip.get("media_in_in") + local * speed(clip)


def clip_time(clip: Node, media: Fraction) -> Fraction:
    sp = speed(clip)
    if clip.type != C.CLIP or not sp:
        return media
    t = (media - clip.get("media_in_in")) / sp
    return length(clip) - t if clip.get("reverse_in") else t


def cut_head(clip: Node, d: Fraction) -> None:
    """Move the start by d (negative reveals more media)."""
    if clip.type == C.CLIP and not clip.get("reverse_in"):
        clip.set("media_in_in", clip.get("media_in_in") + d * speed(clip))
    clip.set("length_in", length(clip) - d)


def cut_tail(clip: Node, d: Fraction) -> None:
    if clip.type == C.CLIP and clip.get("reverse_in"):
        clip.set("media_in_in", clip.get("media_in_in") + d * speed(clip))
    clip.set("length_in", length(clip) - d)


def chain(clip: Node) -> list[Node]:
    """Nodes feeding the clip, source first."""
    out: list[Node] = []
    n = clip.source("buffer_in")
    while n and n not in out:
        out.append(n)
        eff = n.spec.effect_input if n.spec else None
        if n.type in (C.FOOTAGE, C.SEQUENCE) or not eff:
            break
        n = n.source(eff)
    return out[::-1]


def footage_of(clip: Node) -> Node | None:
    c = chain(clip)
    return c[0] if c and c[0].type == C.FOOTAGE else None


def footage_info(footage: Node) -> MediaInfo | None:
    try:
        return probe(resolve_path(footage.get("file_in"), must_exist=True))
    except OliveError:
        return None


def media_limit(clip: Node) -> Fraction:
    """Length of the media behind the clip; FOREVER for stills, titles and loops."""
    f = footage_of(clip)
    info = footage_info(f) if f else None
    if not info or info.still or clip.get("loop_in") or not speed(clip):
        return FOREVER
    return info.duration


def handles(clip: Node) -> tuple[Fraction, Fraction]:
    """Unused media before and after the clip, in timeline time."""
    limit = media_limit(clip) if clip.type == C.CLIP else FOREVER
    if limit == FOREVER:
        return FOREVER, FOREVER
    a = clip.get("media_in_in")
    before = max(F0, a) / speed(clip)
    after = max(F0, limit - a - media_span(clip)) / speed(clip)
    return (after, before) if clip.get("reverse_in") else (before, after)


def lay_out(clip: Node) -> None:
    """Refresh node editor positions of a clip's graph."""
    ctx = clip.el.find("context")
    if ctx is not None:
        clip.el.remove(ctx)
    nodes = chain(clip)
    clip.place_in_context(clip, 0, 0)
    for i, n in enumerate(nodes):
        clip.place_in_context(n, -(len(nodes) - i) - 1, 0)


def copy_clip(clip: Node) -> Node:
    """Independent copy: effects are duplicated, footage is shared. Not linked or placed."""
    p = clip.project
    made: dict[Node, Node] = {}

    def dup(n: Node) -> Node:
        if n.type in (C.FOOTAGE, C.SEQUENCE):
            return n
        if n not in made:
            made[n] = c = p.copy_node(n)
            for inp, el, src in n.sources():
                c.connect(inp, dup(src), el, n.stream_hint(inp, el))
        return made[n]

    new = dup(clip)
    lay_out(new)
    return new


def destroy(block: Node) -> None:
    """Remove a block and the nodes only it was using."""
    p = block.project
    srcs = [s for _, _, s in block.sources() if block.type not in C.TRANSITIONS]
    p.remove_node(block)
    for s in srcs:
        if s.type not in (C.FOOTAGE, C.SEQUENCE) and p.by_ptr(s.ptr) and not p.users(s):
            destroy(s)


# --- track ----------------------------------------------------------------------

class Track:
    def __init__(self, seq: Sequence, node: Node, kind: str, index: int):
        self.seq, self.node, self.kind, self.index = seq, node, kind, index

    def __eq__(self, o):
        return isinstance(o, Track) and o.node == self.node

    def __hash__(self):
        return hash(self.node)

    @property
    def name(self) -> str:
        return f"{self.kind}{self.index + 1}"

    def nodes(self) -> list[Node]:
        raw = base64.b64decode(self.node.get("arraymap_in") or "")
        order = struct.unpack(f"<{len(raw) // 4}I", raw)
        src = {e: n for i, e, n in self.node.sources() if i == "block_in"}
        out = []
        for i in order:
            if i not in src:
                break
            out.append(src[i])
        return out

    def blocks(self) -> list[tuple[Node, Fraction, Fraction]]:
        out, t = [], F0
        for n in self.nodes():
            end = t + length(n)
            out.append((n, t, end))
            t = end
        return out

    @property
    def length(self) -> Fraction:
        return sum((length(n) for n in self.nodes()), F0)

    def span(self, block: Node) -> tuple[Fraction, Fraction]:
        for n, a, b in self.blocks():
            if n == block:
                return a, b
        raise OliveError(f"Block {block.ptr} is not on {self.name}")

    def write(self, items: list) -> None:
        """Store the block order. Fractions in the list stand for gaps of that length."""
        p = self.seq.project
        flat: list = []
        for it in items:
            size = it if isinstance(it, Fraction) else length(it)
            if isinstance(it, Fraction) or it.type == C.GAP:
                if size <= 0:
                    continue
                if flat and isinstance(flat[-1], Fraction):
                    flat[-1] += size
                else:
                    flat.append(Fraction(size))
            else:
                if size <= 0:
                    raise OliveError("A clip would end up with no length")
                flat.append(it)
        if flat and isinstance(flat[-1], Fraction):
            flat.pop()
        for g in [n for n in self.nodes() if n.type == C.GAP]:
            p.remove_node(g)
        final = [p.add_node(C.GAP, length_in=x) if isinstance(x, Fraction) else x for x in flat]
        self.node.disconnect("block_in", None)
        self.node.set_array_size("block_in", len(final))
        for i, n in enumerate(final):
            self.node.connect("block_in", n, i)
        self.node.set("arraymap_in",
                      base64.b64encode(struct.pack(f"<{len(final)}I", *range(len(final)))).decode())

    def items(self) -> list:
        return [length(n) if n.type == C.GAP else n for n in self.nodes()]

    # transitions

    def drop_transition(self, tr: Node) -> None:
        """Remove a transition and give its time back to the clips."""
        out_c, in_c = tr.source("out_block_in"), tr.source("in_block_in")
        d, c = length(tr), tr.get("center_in")
        if out_c and in_c:
            in_off, out_off = d / 2 + c, d / 2 - c
        else:
            in_off, out_off = (d if in_c else F0), (d if out_c else F0)
        items = [n for n in self.items() if n != tr]
        if in_c:
            cut_head(in_c, -in_off)
        if out_c:
            cut_tail(out_c, -out_off)
        self.write(items)
        self.seq.project.remove_node(tr)

    def drop_transitions_of(self, clips: list[Node]) -> int:
        n = 0
        for tr in [b for b in self.nodes() if b.type in C.TRANSITIONS]:
            if any(tr.source(i) in clips for i in ("out_block_in", "in_block_in")):
                self.drop_transition(tr)
                n += 1
        return n

    # space

    def is_free(self, a: Fraction, b: Fraction) -> bool:
        return all(n.type == C.GAP or o <= a or i >= b for n, i, o in self.blocks())

    def split(self, clip: Node, at: Fraction) -> Node:
        """Cut at a sequence time strictly inside the clip; returns the right half."""
        self.drop_transitions_of([clip])
        a, b = self.span(clip)
        if not a < at < b:
            raise OliveError(f"{seconds(at)}s is not inside clip {clip.ptr} "
                             f"({seconds(a)}-{seconds(b)}s)")
        right = copy_clip(clip)
        cut_head(right, at - a)
        cut_tail(clip, b - at)
        items = self.items()
        items.insert(items.index(clip) + 1, right)
        self.write(items)
        return right

    def clear(self, a: Fraction, b: Fraction) -> None:
        """Overwrite semantics: empty [a, b), trimming or splitting what is there."""
        if b <= a:
            return
        hit = [n for n, i, o in self.blocks() if n.type != C.GAP and i < b and o > a]
        if not hit:
            return
        self.drop_transitions_of([n for n in hit if is_clip(n)])
        for tr in [n for n in hit if n.type in C.TRANSITIONS and n in self.nodes()]:
            self.drop_transition(tr)
        items: list = []
        gone: list[Node] = []
        for n, i, o in self.blocks():
            if o <= a or i >= b:
                items.append(n)
                continue
            left, right = max(F0, a - i), max(F0, o - b)
            mid = (o - i) - left - right
            if n.type == C.GAP:
                items.append(o - i)
                continue
            tail = copy_clip(n) if left and right else n
            if right:
                cut_head(tail, o - i - right)
            if left:
                cut_tail(n, o - i - left)
                items.append(n)
            items.append(mid)
            if right:
                items.append(tail)
            if not left and not right:
                gone.append(n)
        self.write(items)
        for n in gone:
            destroy(n)

    def put(self, block: Node, at: Fraction) -> None:
        """Drop a block into free space."""
        end = at + length(block)
        items: list = []
        placed = False
        t = F0
        for n, i, o in self.blocks():
            if not placed and n.type == C.GAP and i <= at and end <= o:
                items += [at - i, block, o - end]
                placed = True
            else:
                items.append(n)
            t = o
        if not placed:
            if at < t:
                # may run past the end over a trailing gap; anything else is occupied
                raise OliveError(f"{self.name} is not free at {seconds(at)}s")
            items += [at - t, block]
        self.write(items)

    def lift(self, clip: Node) -> None:
        """Take a clip out, leaving a gap; the clip itself survives."""
        self.drop_transitions_of([clip])
        self.write([length(clip) if x == clip else x for x in self.items()])

    def open_gap(self, at: Fraction, d: Fraction, cut: bool) -> None:
        """Push everything from `at` right by d. A clip straddling `at` is split only if cut."""
        for tr, i, o in self.blocks() if cut else []:
            if tr.type in C.TRANSITIONS and i <= at <= o:
                self.drop_transition(tr)
        items: list = []
        done = False
        for n, i, o in self.blocks():
            if not done and i >= at:
                prev = items[-1] if items else None
                glued = (not isinstance(prev, Fraction) and prev is not None
                         and (n.type in C.TRANSITIONS or prev.type in C.TRANSITIONS))
                if not glued:
                    items.append(d)
                    done = True
            if not done and i < at < o and n.type == C.GAP:
                items += [at - i, d, o - at]
                done = True
                continue
            if not done and i < at < o and cut:
                self.split(n, at)
                return self.open_gap(at, d, cut)
            items.append(length(n) if n.type == C.GAP else n)
        self.write(items)

    def close_gap(self, a: Fraction, b: Fraction) -> Fraction:
        """Pull what starts at or after b left by up to b-a, using only empty space."""
        items = self.blocks()
        for k, (n, i, _) in enumerate(items):
            if n.type != C.GAP and i >= b:
                g, gi, go = items[k - 1] if k else (None, F0, F0)
                if not g or g.type != C.GAP:
                    return b - a if b > a else F0
                d = min(b - a, go - gi)
                out = [length(x) if x.type == C.GAP else x for x, _, _ in items]
                out[k - 1] = go - gi - d
                self.write(out)
                return (b - a) - d
        return F0


# --- compound edits ---------------------------------------------------------------

class Editor:
    """Edits one sequence and collects remarks worth telling the caller."""

    def __init__(self, seq: Sequence):
        self.seq, self.p = seq, seq.project
        self.notes: list[str] = []

    def note(self, s: str) -> None:
        if s not in self.notes:
            self.notes.append(s)

    def _drop(self, track: Track, clips: list[Node]) -> None:
        if track.drop_transitions_of(clips):
            self.note(f"Transitions touching the edited clip on {track.name} were removed; "
                      "add them again if needed.")

    def ripple_others(self, exclude: list[Track], at: Fraction, d: Fraction) -> None:
        """Keep the other tracks in sync after everything past `at` moved by d."""
        for t in self.seq.all_tracks():
            if t in exclude or not d:
                continue
            if d > 0:
                t.open_gap(at, d, cut=False)
            else:
                missing = t.close_gap(at + d, at)
                if missing:
                    self.note(f"{t.name}: later clips could not move left the full "
                              f"{seconds(-d)}s because the space is occupied; check sync there.")

    def make_room(self, tracks: list[Track], at: Fraction, d: Fraction, mode: str) -> None:
        if mode == "insert":
            for t in tracks:
                t.open_gap(at, d, cut=True)
            self.ripple_others(tracks, at, d)
        elif mode == "overwrite":
            for t in tracks:
                t.clear(at, at + d)
        else:
            for t in tracks:
                if not t.is_free(at, at + d):
                    raise OliveError(
                        f"{t.name} is occupied between {seconds(at)}s and {seconds(at + d)}s. "
                        "Use mode 'overwrite' or 'insert', or another track.")

    # adding

    def footage(self, path: Path) -> Node:
        """Existing footage item for the file, or a new one in the root folder."""
        want = str(path).lower()
        for n in self.p.nodes(C.FOOTAGE):
            f = n.get("file_in")
            if f and str(Path(f)).lower() == want:
                return n
        return import_footage(self.p, path)

    def add_media(self, footage: Node, *, start, src_in: Fraction, src_out: Fraction | None,
                  duration: Fraction | None, vtrack: str, atrack: str, mode: str,
                  video: bool, audio: bool, sp: Fraction, fit: str) -> list[Node]:
        info = footage_info(footage)
        if not info:
            raise OliveError(f"Media file missing: {footage.get('file_in')}")
        seq = self.seq
        video, audio = video and info.has_video, audio and info.has_audio
        if not video and not audio:
            raise OliveError("Nothing to add: the file has no matching audio or video")
        if sp <= 0:
            raise OliveError("speed must be greater than 0")
        if info.still:
            size = seq.snap(duration or src_out or Fraction(5))
            src_in = F0
        else:
            src_in = seq.snap(src_in)
            if not 0 <= src_in < info.duration:
                raise OliveError(f"source_in is outside the media (length {seconds(info.duration)}s)")
            limit = seq.floor((info.duration - src_in) / sp)
            size = limit
            if src_out is not None:
                size = seq.snap((src_out - src_in) / sp)
            if duration is not None:
                size = min(size, seq.snap(duration)) if src_out is not None else seq.snap(duration)
            if size > limit:
                self.note(f"{Path(info.path).name}: requested range is longer than the media; "
                          f"shortened to {seconds(limit)}s.")
                size = limit
        if size <= 0:
            raise OliveError("The clip would be shorter than one frame")
        tracks = []
        if video:
            tracks.append(seq.track(vtrack, create=True))
        if audio:
            tracks.append(seq.track(atrack, create=True))
        for t, k in zip(tracks, [k for k, on in (("V", video), ("A", audio)) if on]):
            if t.kind != k:
                raise OliveError(f"{t.name} cannot hold {'video' if k == 'V' else 'audio'}")
        if start is None:
            at = max(t.length for t in tracks)
        else:
            at = seq.snap(start)
            if at < 0:
                raise OliveError("start cannot be negative")
            self.make_room(tracks, at, size, mode)
        clips = []
        for t in tracks:
            clip = self.p.add_node(C.CLIP, length_in=size, media_in_in=src_in, speed_in=float(sp))
            if t.kind == "V":
                fx = self.p.add_node(C.TRANSFORM)
                fx.connect("tex_in", footage, stream="v:0")
                set_fit(fx, info, seq.size, fit)
            else:
                fx = self.p.add_node(C.VOLUME)
                fx.connect("samples_in", footage, stream="a:0")
            clip.connect("buffer_in", fx)
            lay_out(clip)
            t.put(clip, at)
            clips.append(clip)
        if len(clips) == 2:
            clips[0].link(clips[1])
        return clips

    def add_generated(self, source: Node, *, start: Fraction, duration: Fraction,
                      track: str | None, mode: str, label: str) -> Node:
        """Put a title / solid / shape graph on the timeline."""
        seq = self.seq
        at, size = seq.snap(start), max(1 / seq.fps, seq.snap(duration))
        if at < 0:
            raise OliveError("start cannot be negative")
        if track:
            t = seq.track(track, create=True)
        else:
            t = next((t for t in seq.tracks("V")[1:] if t.is_free(at, at + size)), None) \
                or seq.track(f"V{max(2, len(seq.tracks('V')) + 1)}", create=True)
        if t.kind != "V":
            raise OliveError("Titles and shapes need a video track")
        self.make_room([t], at, size, mode)
        clip = self.p.add_node(C.CLIP, label=label, length_in=size)
        clip.connect("buffer_in", source)
        lay_out(clip)
        t.put(clip, at)
        return clip

    # changing

    def split(self, clip: Node, at: Fraction, linked: bool) -> list[Node]:
        at = self.seq.snap(at)
        group = self.seq.group(clip, linked)
        rights: dict[Node, Node] = {}
        for t, c in group:
            a, b = t.span(c)
            if c == clip or a < at < b:
                self._drop(t, [c])
                rights[c] = t.split(c, at)
        for c, r in rights.items():
            for other in c.links():
                if other in rights:
                    r.link(rights[other])
        return list(rights.values())

    def delete(self, clips: list[Node], ripple: bool, linked: bool) -> list[str]:
        done: list[str] = []
        for c in clips:
            if not self.p.by_ptr(c.ptr):
                continue  # already removed as the linked half of another
            group = self.seq.group(c, linked)
            spans = []
            for t, n in group:
                self._drop(t, [n])
                spans.append(t.span(n))
            for (t, n), (a, b) in zip(group, spans):
                items = t.items()
                k = items.index(n)
                items[k:k + 1] = [] if ripple else [b - a]
                t.write(items)
                destroy(n)
                done.append(n.ptr)
            if ripple:
                a, b = spans[0]
                self.ripple_others([t for t, _ in group], b, a - b)
        return done

    def delete_range(self, a: Fraction, b: Fraction, tracks: list[Track], ripple: bool) -> None:
        a, b = self.seq.snap(a), self.seq.snap(b)
        if not 0 <= a < b:
            raise OliveError("end must be after start")
        # split first so that linked halves stay linked on both sides of the cut
        for at in (a, b):
            for t in tracks:
                for n, i, o in t.blocks():
                    if is_clip(n) and i < at < o:
                        full = [x for x in self.seq.group(n, True) if x[0] in tracks]
                        self.split(n, at, linked=len(full) > 1)
        for t in tracks:
            t.clear(a, b)
            if ripple:
                t.close_gap(a, b)
        if ripple:
            self.ripple_others(tracks, b, a - b)

    def trim(self, clip: Node, start_by: Fraction, end_by: Fraction, ripple: bool,
             linked: bool) -> None:
        """Move the in point by start_by and the out point by end_by (sequence time)."""
        group = self.seq.group(clip, linked)
        for t, c in group:
            if ripple:
                gone = (self._remove_side(t, c, "in") if start_by else 0) + (
                    self._remove_side(t, c, "out") if end_by else 0)
                if gone:
                    self.note(f"The transition on the trimmed side ({t.name}) was removed.")
            else:
                self._drop(t, [c])
        for t, c in group:
            before, after = handles(c)
            if -start_by > before or end_by > after:
                raise OliveError(
                    f"Not enough media: clip {c.ptr} can grow by {seconds(min(before, 10**6))}s at "
                    f"the start and {seconds(min(after, 10**6))}s at the end")
            if length(c) - start_by + end_by <= 0:
                raise OliveError("The trim would remove the whole clip; use delete_clips")
        a, b = group[0][0].span(clip)
        for t, c in group:
            i, o = t.span(c)
            if ripple:
                cut_head(c, start_by)
                cut_tail(c, -end_by)
                t.write(t.items())
            else:
                t.lift(c)
                cut_head(c, start_by)
                cut_tail(c, -end_by)
                if not t.is_free(i + start_by, o + end_by) or i + start_by < 0:
                    raise OliveError(f"No room on {t.name} to extend the clip; use ripple=true")
                t.put(c, i + start_by)
        if ripple:
            self.ripple_others([t for t, _ in group], b, end_by - start_by)

    def move(self, clip: Node, start: Fraction | None, track: str | None, mode: str,
             linked: bool) -> None:
        seq = self.seq
        group = seq.group(clip, linked)
        for t, c in group:
            self._drop(t, [c])
        t0 = group[0][0]
        a = t0.span(clip)[0]
        delta = (seq.snap(start) if start is not None else a) - a
        plan = []
        for t, c in group:
            dest = seq.track(track, create=True) if c == clip and track else t
            if dest.kind != t.kind:
                raise OliveError(f"A clip from {t.name} cannot go on {dest.name}")
            at = t.span(c)[0] + delta
            if at < 0:
                raise OliveError("The clip (or its linked half) would start before 0")
            plan.append((t, dest, c, at))
        for t, _, c, _ in plan:
            t.lift(c)
        if mode == "insert":
            self.make_room([d for _, d, _, _ in plan], plan[0][3], length(clip), mode)
        else:
            for _, d, c, at in plan:
                self.make_room([d], at, length(c), mode)
        for _, d, c, at in plan:
            d.put(c, at)

    def set_speed(self, clip: Node, sp: Fraction, ripple: bool, linked: bool) -> None:
        if not Fraction(1, 100) <= sp <= 100:
            raise OliveError("speed must be between 0.01 and 100")
        group = self.seq.group(clip, linked)
        for t, c in group:
            self._drop(t, [c])
        a, b = group[0][0].span(clip)
        delta = F0
        for t, c in group:
            i, o = t.span(c)
            size = max(1 / self.seq.fps, self.seq.floor(media_span(c) / sp + Fraction(1, 10**6)))
            if c == clip:
                delta = size - (o - i)
            if ripple:
                c.set("speed_in", float(sp))
                c.set("length_in", size)
                t.write(t.items())
            else:
                t.lift(c)
                c.set("speed_in", float(sp))
                c.set("length_in", size)
                if not t.is_free(i, i + size):
                    raise OliveError(f"The slower clip does not fit on {t.name}; use ripple=true")
                t.put(c, i)
        if ripple:
            self.ripple_others([t for t, _ in group], b, delta)

    # transitions

    def _neighbours(self, t: Track, c: Node) -> tuple[Node | None, Node | None]:
        ns = t.nodes()
        k = ns.index(c)
        prev, nxt = (ns[k - 1] if k else None), (ns[k + 1] if k + 1 < len(ns) else None)
        return prev, nxt

    def add_transition(self, clip: Node, where: str, type_: str, d: Fraction, linked: bool,
                       color=None, curve: int = 0) -> list[Node]:
        """where: "to_next", "fade_in" or "fade_out" (relative to clip)."""
        seq = self.seq
        d = seq.snap(d)
        if d < (2 if where == "to_next" else 1) / seq.fps:
            raise OliveError("The transition is too short")
        jobs: list[tuple[Track, Node | None, Node | None]] = []
        for t, c in seq.group(clip, linked):
            if c.type != C.CLIP:
                raise OliveError("Transitions only apply to audio and video clips")
            self._remove_side(t, c, "in" if where == "fade_in" else "out")
            if where == "fade_in":
                jobs.append((t, None, c))
            elif where == "fade_out":
                jobs.append((t, c, None))
            else:
                nxt = self._neighbours(t, c)[1]
                if nxt and nxt.type == C.CLIP:
                    jobs.append((t, c, nxt))
                elif c == clip:
                    raise OliveError("There is no clip right after this one; close the gap first, "
                                     "or use fade_out / fade_in")
        if where == "to_next" and (d * seq.fps) % 2:
            d += 1 / seq.fps  # an even number of frames keeps the cut on a frame
        in_off = d / 2 if where == "to_next" else (d if where == "fade_in" else F0)
        out_off = d - in_off
        if where == "to_next":
            miss_a = max(max(F0, in_off - handles(a)[1]) for _, a, _ in jobs)
            miss_b = max(max(F0, out_off - handles(b)[0]) for _, _, b in jobs)
            grid = lambda x: Fraction(-int(-(x * seq.fps) // 1)) / seq.fps  # noqa: E731
            miss_a, miss_b = grid(miss_a), grid(miss_b)
            if miss_a or miss_b:
                _, a, b = jobs[0]
                if length(a) - miss_a <= out_off or length(b) - miss_b <= in_off:
                    raise OliveError("The clips are too short for this transition")
                if miss_a:
                    self.trim(a, F0, -miss_a, True, linked)
                if miss_b:
                    self.trim(b, miss_b, F0, True, linked)
                self.note(f"The clips had no spare media for the overlap: they were trimmed by "
                          f"{seconds(miss_a + miss_b)}s in total and later clips moved left.")
        made = []
        for t, a, b in jobs:
            if (a and length(a) <= out_off) or (b and length(b) <= in_off):
                raise OliveError(f"The transition is longer than the clip on {t.name}")
            # Olive has no audio version of this one: the track would go silent for its duration
            kind = C.CROSSDISSOLVE if t.kind == "A" else type_
            if t.kind == "A" and any(c and (speed(c) != 1 or c.get("reverse_in")) for c in (a, b)):
                self.note(f"{t.name}: Olive ignores speed and reverse for the audio inside a transition, "
                          "so its sound will be wrong there; linked=false leaves the audio as a cut.")
            tr = self.p.add_node(kind, length_in=d, curve_in=curve, center_in=F0)
            if kind == C.DIPTOCOLOR and color is not None:
                tr.set("color_in", color)
            items = t.items()
            items.insert(items.index(b) if b else items.index(a) + 1, tr)
            if a:
                tr.connect("out_block_in", a)
                cut_tail(a, out_off)
            if b:
                tr.connect("in_block_in", b)
                cut_head(b, in_off)
            tr.place_in_context(tr, 0, 0)
            t.write(items)
            made.append(tr)
        return made

    def _remove_side(self, t: Track, c: Node, side: str) -> int:
        inp = "in_block_in" if side == "in" else "out_block_in"
        hit = [b for b in t.nodes() if b.type in C.TRANSITIONS and b.source(inp) == c]
        for tr in hit:
            t.drop_transition(tr)
        return len(hit)

    def remove_transitions(self, clip: Node, side: str, linked: bool) -> int:
        n = 0
        for t, c in self.seq.group(clip, linked):
            for s in ("in", "out") if side == "both" else (side,):
                n += self._remove_side(t, c, s)
        return n


# --- node helpers -------------------------------------------------------------------

def import_footage(p: Project, path: Path, folder: Node | None = None) -> Node:
    probe(path)
    n = p.add_node(C.FOOTAGE, label=path.name, file_in=str(path).replace("\\", "/"))
    p.add_to_folder(folder or p.root_folder, n)
    return n


FITS = ("none", "fit", "fill", "stretch")


def set_fit(tf: Node, info: MediaInfo, size: tuple[int, int], fit: str) -> None:
    if fit not in FITS:
        raise OliveError(f"fit must be one of {', '.join(FITS)}")
    if not info.rotation:
        tf.set("autoscale_in", FITS.index(fit))
        return
    # Olive ignores the rotation flag phones write, so undo it with the transform
    tf.set("rot_in", float(info.rotation))
    tf.set("autoscale_in", 0)
    w, h = info.display_size
    sx, sy = size[0] / w, size[1] / h
    k = {"none": 1.0, "fit": min(sx, sy), "fill": max(sx, sy)}.get(fit)
    if k is None:
        tf.set("uniform_scale_in", False)
        tf.set("scale_in", (sy, sx) if info.rotation in (90, 270) else (sx, sy))
    else:
        tf.set("scale_in", (k, k))


def insert_node(clip: Node, new: Node, before: Node | None) -> None:
    """Splice a node into the clip's graph, feeding `before` (default: the clip)."""
    target, inp = (before, before.spec.effect_input) if before else (clip, "buffer_in")
    src = target.source(inp)
    if not src:
        raise OliveError("This clip has nothing to apply an effect to")
    tag = target.stream_hint(inp)
    if src.type in (C.FOOTAGE, C.SEQUENCE) and not tag:
        tag = "a:0" if new.spec.kind == "audio" else "v:0"
    new.connect(new.spec.effect_input, src, stream=tag)
    target.connect(inp, new)
    lay_out(clip)


def remove_effect(clip: Node, node: Node) -> None:
    nodes = chain(clip)
    if node not in nodes or not node.spec or not node.spec.effect_input:
        raise OliveError("That node is not a removable effect of this clip")
    k = nodes.index(node)
    if k == 0:
        raise OliveError("That node is the source of the clip and cannot be removed")
    target, inp = (nodes[k + 1], nodes[k + 1].spec.effect_input) if k + 1 < len(nodes) \
        else (clip, "buffer_in")
    target.connect(inp, nodes[k - 1], stream=node.stream_hint(node.spec.effect_input))
    clip.project.remove_node(node)
    lay_out(clip)


def find_in_chain(clip: Node, type_: str) -> Node | None:
    return next((n for n in reversed(chain(clip)) if n.type == type_), None)


def ensure_effect(clip: Node, type_: str) -> Node:
    n = find_in_chain(clip, type_)
    if not n:
        n = clip.project.add_node(type_)
        insert_node(clip, n, None)
    return n
