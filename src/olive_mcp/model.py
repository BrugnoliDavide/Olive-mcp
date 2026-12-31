"""Read and write Olive project files (.ove / .ovexml, format 230220).

The XML is kept as a tree and edited in place, so anything this server does not
understand survives a round trip untouched.
"""

from __future__ import annotations

import copy
import os
import struct
import tempfile
import threading
import time
import uuid
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path

from . import catalog as C
from .util import OliveError, from_linear, rat, rat_str, to_linear

FORMAT_VERSION = 230220
MAX_BACKUPS = 50
MAX_XML = 512 * 1024 * 1024

EDIT_LOCK = threading.RLock()


def _text(parent: ET.Element, tag: str, value="") -> ET.Element:
    e = ET.SubElement(parent, tag)
    e.text = str(value)
    return e


def num(v) -> str:
    return format(float(v), ".9g")


def encode(type_: str, value) -> list[str]:
    """Python value -> the text of each value track."""
    if type_ in C.TYPE_TRACKS:
        return [num(v) for v in value]
    if type_ == "bool":
        return ["true" if value else "false"]
    if type_ == "rational":
        return [rat_str(value)]
    if type_ == "float":
        return [num(value)]
    if type_ in ("int", "combo"):
        return [str(int(value))]
    return [str(value)]


def decode(type_: str, tracks: list[str]):
    if type_ in C.TYPE_TRACKS:
        return tuple(float(t or 0) for t in tracks)
    s = tracks[0] if tracks else ""
    if type_ == "bool":
        return s.strip().lower() not in ("", "0", "false")
    if type_ == "rational":
        return rat(s)
    if type_ == "float":
        return float(s or 0)
    if type_ in ("int", "combo"):
        if s in ("true", "false"):  # Olive's wave effect saves its combo like this
            return int(s == "true")
        return int(float(s or 0))
    return s


class Node:
    """A thin view over a <node> element."""

    def __init__(self, project: "Project", el: ET.Element):
        self.project, self.el = project, el

    def __eq__(self, other):
        return isinstance(other, Node) and other.el is self.el

    def __hash__(self):
        return id(self.el)

    def __repr__(self):
        return f"<{self.short} {self.ptr}>"

    @property
    def ptr(self) -> str:
        return self.el.get("ptr", "")

    @property
    def type(self) -> str:
        return self.el.get("id", "")

    @property
    def spec(self) -> C.NodeType | None:
        return C.NODES.get(self.type)

    @property
    def short(self) -> str:
        return self.spec.name if self.spec else self.type.rsplit(".", 1)[-1]

    @property
    def label(self) -> str:
        return self.el.findtext("label") or ""

    @label.setter
    def label(self, value: str):
        e = self.el.find("label")
        if e is None:
            e = ET.Element("label")
            self.el.insert(0, e)
        e.text = value

    # --- inputs ---

    def input_el(self, input_id: str, create=False) -> ET.Element | None:
        for e in self.el.findall("input"):
            if e.get("id") == input_id:
                return e
        if not create:
            return None
        e = ET.Element("input", id=input_id)
        pos = max((i for i, c in enumerate(self.el) if c.tag in ("input", "label", "color")),
                  default=-1)
        self.el.insert(pos + 1, e)
        return e

    def _param(self, input_id: str) -> C.Param:
        if input_id == "enabled_in":
            return C.ENABLED
        p = self.spec.param(input_id) if self.spec else None
        if not p:
            raise OliveError(f"{self.short} has no parameter {input_id!r}")
        return p

    def get(self, input_id: str):
        p = self._param(input_id)
        e = self.input_el(p.id)
        std = e.find("primary/standard") if e is not None else None
        if std is None:
            return p.default if not isinstance(p.default, int) or p.type != "rational" else rat(p.default)
        return decode(p.type, [t.text or "" for t in std.findall("track")])

    def set(self, input_id: str, value) -> None:
        """Set the static value (and drop any keyframes)."""
        p = self._param(input_id)
        e = self.input_el(p.id, create=True)
        old = e.find("primary")
        if old is not None:
            e.remove(old)
        prim = ET.Element("primary")
        e.insert(0, prim)
        if p.keyframable:
            _text(prim, "keyframing", 0)
        std = ET.SubElement(prim, "standard")
        for t in encode(p.type, value):
            _text(std, "track", t)

    def set_keyframes(self, input_id: str, keys: list[tuple]) -> None:
        """keys: (time Fraction, value, "linear"|"hold"|"ease"), sorted by time."""
        p = self._param(input_id)
        if not p.keyframable:
            raise OliveError(f"{p.name} cannot be keyframed")
        keys = sorted(keys, key=lambda k: k[0])
        self.set(input_id, keys[0][1])
        prim = self.input_el(p.id).find("primary")
        prim.find("keyframing").text = "1"
        kf = ET.SubElement(prim, "keyframes")
        rows = [encode(p.type, k[1]) for k in keys]
        kinds = {"linear": 0, "hold": 1, "ease": 2}
        for tr in range(p.tracks):
            tel = ET.SubElement(kf, "track")
            for i, (t, _, interp) in enumerate(keys):
                hin = float(t - keys[i - 1][0]) / 3 if i else 0.0
                hout = float(keys[i + 1][0] - t) / 3 if i + 1 < len(keys) else 0.0
                ease = interp == "ease"
                k = ET.SubElement(tel, "key", {
                    "input": p.id, "time": rat_str(t), "type": str(kinds[interp]),
                    "inhandlex": num(-hin if ease else 0), "inhandley": "0",
                    "outhandlex": num(hout if ease else 0), "outhandley": "0",
                })
                k.text = rows[i][tr]

    def is_keyframed(self, input_id: str) -> bool:
        e = self.input_el(input_id)
        return e is not None and (e.findtext("primary/keyframing") or "0").strip() == "1"

    def keyframes(self, input_id: str) -> list[list[tuple]]:
        """Per value track: (time, float, type, in(x, y), out(x, y))."""
        e = self.input_el(input_id)
        if e is None:
            return []
        out = []
        for tr in e.findall("primary/keyframes/track"):
            ks = []
            for k in tr.findall("key"):
                txt = (k.text or "0").strip()
                val = 1.0 if txt == "true" else 0.0 if txt == "false" else float(txt)
                g = lambda a: float(k.get(a) or 0)  # noqa: E731
                ks.append((rat(k.get("time", "0")), val, int(k.get("type") or 0),
                           (g("inhandlex"), g("inhandley")), (g("outhandlex"), g("outhandley"))))
            out.append(sorted(ks, key=lambda x: x[0]))
        return out

    # --- arrays ---

    def array_size(self, input_id: str) -> int:
        e = self.input_el(input_id)
        s = e.find("subelements") if e is not None else None
        return int(s.get("count", "0")) if s is not None else 0

    def set_array_size(self, input_id: str, n: int) -> None:
        e = self.input_el(input_id, create=True)
        s = e.find("subelements")
        if s is None:
            s = ET.SubElement(e, "subelements")
        s.set("count", str(n))
        for extra in s.findall("element")[n:]:
            s.remove(extra)

    # --- connections ---

    def sources(self) -> list[tuple[str, int, "Node"]]:
        out = []
        for c in self.el.findall("connections/connection"):
            n = self.project.by_ptr(c.findtext("output") or "")
            if n:
                out.append((c.get("input", ""), int(c.get("element", "-1")), n))
        return out

    def source(self, input_id: str, element: int = -1) -> "Node | None":
        for i, e, n in self.sources():
            if i == input_id and e == element:
                return n
        return None

    def disconnect(self, input_id: str, element: int | None = -1) -> None:
        """element=None removes every connection of the input."""
        def match(c):
            return c.get("input") == input_id and (
                element is None or int(c.get("element", "-1")) == element)

        for tag, item in (("connections", "connection"), ("hints", "hint")):
            box = self.el.find(tag)
            if box is not None:
                for c in [c for c in box.findall(item) if match(c)]:
                    box.remove(c)

    def connect(self, input_id: str, src: "Node", element: int = -1, stream: str | None = None):
        """Feed src into this input. stream ("v:0", "a:0") picks a footage stream."""
        self.disconnect(input_id, element)
        box = self.el.find("connections")
        if box is None:
            box = ET.SubElement(self.el, "connections")
        c = ET.SubElement(box, "connection", input=input_id, element=str(element))
        _text(c, "output", src.ptr)
        if stream:
            hints = self.el.find("hints")
            if hints is None:
                hints = ET.SubElement(self.el, "hints")
            h = ET.SubElement(hints, "hint", input=input_id, element=str(element), version="1")
            # NodeValue::kTexture = 10, kSamples = 11
            _text(ET.SubElement(h, "types"), "type", 11 if stream.startswith("a") else 10)
            _text(h, "index", -1)
            _text(h, "tag", stream)

    def stream_hint(self, input_id: str, element: int = -1) -> str | None:
        for h in self.el.findall("hints/hint"):
            if h.get("input") == input_id and int(h.get("element", "-1")) == element:
                return h.findtext("tag") or None
        return None

    # --- links and context ---

    def links(self) -> list["Node"]:
        ns = (self.project.by_ptr(e.text or "") for e in self.el.findall("links/link"))
        return [n for n in ns if n]

    def link(self, other: "Node") -> None:
        for a, b in ((self, other), (other, self)):
            if b not in a.links() and a != b:
                box = a.el.find("links")
                if box is None:
                    box = ET.SubElement(a.el, "links")
                _text(box, "link", b.ptr)

    def unlink(self, other: "Node") -> None:
        for a, b in ((self, other), (other, self)):
            box = a.el.find("links")
            for e in ([] if box is None else [e for e in box if (e.text or "") == b.ptr]):
                box.remove(e)

    def place_in_context(self, node: "Node", x: float, y: float) -> None:
        ctx = self.el.find("context")
        if ctx is None:
            ctx = ET.SubElement(self.el, "context")
        for e in [e for e in ctx.findall("node") if e.get("ptr") == node.ptr]:
            ctx.remove(e)
        e = ET.SubElement(ctx, "node", ptr=node.ptr)
        _text(e, "x", num(x))
        _text(e, "y", num(y))
        _text(e, "expanded", 0)


class Project:
    def __init__(self, root: ET.Element, path: Path | None = None, compressed=True):
        self.root, self.path, self.compressed = root, path, compressed
        self._stat: tuple | None = None
        self.inner = root.find("project/project")
        if self.inner is None:
            raise OliveError("This file does not contain an Olive project")
        self.nodes_el = self.inner.find("nodes")
        if self.nodes_el is None:
            self.nodes_el = ET.SubElement(self.inner, "nodes")
        self._renumber()
        self._reindex()

    # --- creation and IO ---

    @classmethod
    def new(cls) -> "Project":
        root = ET.Element("olive", version=str(FORMAT_VERSION))
        outer = ET.SubElement(root, "project")
        inner = ET.SubElement(outer, "project", version="1")
        _text(inner, "uuid", "{%s}" % uuid.uuid4())
        ET.SubElement(inner, "nodes")
        ET.SubElement(inner, "settings")
        layout = ET.SubElement(outer, "layout", version="1")
        for t in ("folders", "timeline", "viewers", "data"):
            ET.SubElement(layout, t)
        p = cls(root)
        folder = p.add_node(C.FOLDER, label="Root")
        _text(inner.find("settings"), "root", folder.ptr)
        return p

    @staticmethod
    def _stamp(path: Path) -> tuple:
        s = path.stat()
        return (s.st_mtime_ns, s.st_size)

    @classmethod
    def load(cls, path: Path) -> "Project":
        try:
            stamp = cls._stamp(path)
            data = path.read_bytes()
        except OSError as e:
            raise OliveError(f"Cannot read {path}: {e.strerror}") from e
        compressed = data[:4] == b"OVEC"
        if compressed:
            try:
                d = zlib.decompressobj()  # qCompress: 4-byte size, then zlib
                data = d.decompress(data[8:], MAX_XML)
            except zlib.error as e:
                raise OliveError(f"{path.name} is corrupt: {e}") from e
        try:
            root = ET.fromstring(data)
        except ET.ParseError as e:
            raise OliveError(f"{path.name} is not a readable Olive project: {e}") from e
        version = root.get("version") or root.findtext("version") or "?"
        if root.tag != "olive" or version != str(FORMAT_VERSION):
            raise OliveError(
                f"{path.name} uses project format {version}; this server needs {FORMAT_VERSION}. "
                "Open it in Olive 0.2 nightly (December 2024) and save it again.")
        p = cls(root, path, compressed)
        p._stat = stamp
        return p

    def to_bytes(self, compressed: bool) -> bytes:
        tree = copy.deepcopy(self.root)
        ET.indent(tree, " ")
        xml = b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(tree, encoding="utf-8")
        if not compressed:
            return xml
        return b"OVEC" + struct.pack(">I", len(xml)) + zlib.compress(xml)

    def save(self, path: Path | None = None, backup=True) -> None:
        path = path or self.path
        if path is None:
            raise OliveError("No file name for the project")
        if self._stat and path == self.path:
            if not path.exists() or self._stamp(path) != self._stat:
                raise OliveError(
                    f"{path.name} changed on disk during this edit (saved from Olive?). "
                    "Nothing was written; call the tool again.")
            if backup:
                _push(path, "undo")
                _clear(path, "redo")
        self.root.set("url", str(path))
        # Cached renders on disk no longer match an edited graph: let Olive rebuild them
        for n in self.nodes():
            for e in n.el.findall("caches") if n.type != C.FOOTAGE else ():
                n.el.remove(e)
        write_atomic(path, self.to_bytes(path.suffix.lower() != ".ovexml"))
        self.path, self._stat = path, self._stamp(path)

    # --- nodes ---

    def _renumber(self) -> None:
        """Replace Olive's 64-bit pointers with short, repeatable ids."""
        els = self.nodes_el.findall("node")
        if all(int(e.get("ptr", "0")) < 10**7 for e in els):
            return
        if any(e.get("id") == C.GROUP for e in els):
            return  # groups keep pointers inside their own private data
        m = {e.get("ptr"): str(100 + i) for i, e in enumerate(els)}
        for e in els:
            e.set("ptr", m[e.get("ptr")])
            for x in e.findall("context/node"):
                x.set("ptr", m.get(x.get("ptr"), "0"))
            ctx = e.find("context")
            for x in ([] if ctx is None else [x for x in ctx if x.get("ptr") == "0"]):
                ctx.remove(x)
            for x in e.findall("links/link") + e.findall("connections/connection/output"):
                x.text = m.get((x.text or "").strip(), "0")
        rootset = self.inner.find("settings/root")
        if rootset is not None:
            rootset.text = m.get((rootset.text or "").strip(), "0")
        for tag in ("folders", "timeline", "viewers"):
            box = self.root.find(f"project/layout/{tag}")
            for x in ([] if box is None else list(box)):
                if (x.text or "").strip() in m:
                    x.text = m[x.text.strip()]
                else:
                    box.remove(x)

    def _reindex(self) -> None:
        self._index = {e.get("ptr"): Node(self, e) for e in self.nodes_el.findall("node")}
        self._next = max((int(k) for k in self._index if k), default=99) + 1

    def by_ptr(self, ptr) -> Node | None:
        return self._index.get(str(ptr).strip())

    def nodes(self, *types: str) -> list[Node]:
        return [n for n in self._index.values() if not types or n.type in types]

    def add_node(self, type_: str, label: str = "", **values) -> Node:
        el = ET.SubElement(self.nodes_el, "node", version="1", id=type_, ptr=str(self._next))
        self._next += 1
        n = Node(self, el)
        self._index[n.ptr] = n
        if label:
            n.label = label
        for k, v in values.items():
            n.set(k, v)
        return n

    def copy_node(self, src: Node) -> Node:
        """Duplicate values and hints, but no connections, links, context or caches."""
        el = copy.deepcopy(src.el)
        for tag in ("connections", "hints", "links", "context", "caches"):
            for e in el.findall(tag):
                el.remove(e)
        el.set("ptr", str(self._next))
        self._next += 1
        self.nodes_el.append(el)
        n = Node(self, el)
        self._index[n.ptr] = n
        return n

    def remove_node(self, node: Node) -> None:
        self.nodes_el.remove(node.el)
        self._index.pop(node.ptr, None)
        for el in self.nodes_el:
            for tag, get in (("links", lambda e: e.text), ("context", lambda e: e.get("ptr")),
                             ("connections", lambda e: e.findtext("output"))):
                box = el.find(tag)
                if box is None:
                    continue
                for e in [e for e in box if (get(e) or "").strip() == node.ptr]:
                    if tag == "connections":
                        Node(self, el).disconnect(e.get("input"), int(e.get("element", "-1")))
                    else:
                        box.remove(e)

    def users(self, node: Node) -> list[Node]:
        return [n for n in self._index.values() if any(s == node for _, _, s in n.sources())]

    @property
    def root_folder(self) -> Node:
        n = self.by_ptr(self.inner.findtext("settings/root") or "")
        if not n:
            raise OliveError("The project has no root folder")
        return n

    def add_to_folder(self, folder: Node, item: Node) -> None:
        n = folder.array_size("child_in")
        folder.set_array_size("child_in", n + 1)
        folder.connect("child_in", item, n)

    def open_in_layout(self, seq: Node) -> None:
        """Make the sequence the one Olive shows when the project opens."""
        layout = self.root.find("project/layout")
        if layout is None:
            layout = ET.SubElement(self.root.find("project"), "layout", version="1")
        for tag, item in (("timeline", "sequence"), ("viewers", "viewer")):
            box = layout.find(tag)
            if box is None:
                box = ET.SubElement(layout, tag)
            for e in [e for e in box if e.text == seq.ptr]:
                box.remove(e)
            _text(box, item, seq.ptr)


def color_to_node(rgba) -> tuple:
    """Display values with straight alpha -> linear, premultiplied (what Olive's shaders expect)."""
    return tuple(to_linear(c) * rgba[3] for c in rgba[:3]) + (rgba[3],)


def color_from_node(v) -> tuple:
    a = v[3]
    return tuple(from_linear(c / a if a else 0) for c in v[:3]) + (a,)


# --- files and history ------------------------------------------------------

def write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".olive-mcp-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except OSError as e:
        Path(tmp).unlink(missing_ok=True)
        raise OliveError(f"Cannot write {path}: {e.strerror}") from e


def _history(path: Path, kind: str) -> Path:
    return path.parent / ".olive-mcp" / path.name / kind


def _entries(path: Path, kind: str) -> list[Path]:
    d = _history(path, kind)
    return sorted(d.glob("*" + path.suffix)) if d.is_dir() else []


def _push(path: Path, kind: str) -> None:
    d = _history(path, kind)
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{time.time_ns():020d}{path.suffix}").write_bytes(path.read_bytes())
    for old in _entries(path, kind)[:-MAX_BACKUPS]:
        old.unlink(missing_ok=True)


def _clear(path: Path, kind: str) -> None:
    for e in _entries(path, kind):
        e.unlink(missing_ok=True)


def step_history(path: Path, back: bool, steps: int = 1) -> dict:
    src, dst = ("undo", "redo") if back else ("redo", "undo")
    done = 0
    for _ in range(max(1, steps)):
        entries = _entries(path, src)
        if not entries:
            break
        _push(path, dst)
        write_atomic(path, entries[-1].read_bytes())
        entries[-1].unlink()
        done += 1
    if not done:
        raise OliveError(f"Nothing to {src}")
    return {"steps": done, "undo_left": len(_entries(path, "undo")),
            "redo_left": len(_entries(path, "redo"))}
