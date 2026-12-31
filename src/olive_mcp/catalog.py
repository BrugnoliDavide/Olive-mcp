"""Catalogue of the Olive 0.2 nodes this server can create or edit.

The ids, input names, types and defaults mirror the constructors in Olive's
source (app/node/**). Input order matters only for readability.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

P = "org.olivevideoeditor.Olive."
Q = "org.oliveeditor.Olive."

FOLDER = P + "folder"
FOOTAGE = P + "footage"
SEQUENCE = P + "sequence"
TRACK = P + "track"
CLIP = P + "clip"
GAP = P + "gap"
SUBTITLE = P + "subtitle"
CROSSDISSOLVE = P + "crossdissolve"
DIPTOCOLOR = P + "diptocolor"
TRANSFORM = P + "transform"
VOLUME = P + "volume"
PAN = P + "pan"
OPACITY = P + "opacity"
MERGE = P + "merge"
MATH = P + "math"
TEXT = P + "text3"
SHAPE = P + "shape"
SOLID = P + "solidgenerator"
CROP = P + "crop"
BLUR = P + "blur"
FLIP = Q + "flip"
MOSAIC = P + "mosaicfilter"
DROPSHADOW = P + "dropshadow"
GRADING = P + "ociogradingtransformlinear"
GROUP = P + "group"

TRANSITIONS = {CROSSDISSOLVE, DIPTOCOLOR}

# Number of value tracks per data type (NodeValue::get_number_of_keyframe_tracks)
TYPE_TRACKS = {"vec2": 2, "vec3": 3, "vec4": 4, "color": 4, "bezier": 6}


@dataclass(frozen=True)
class Param:
    id: str
    type: str
    default: Any = None
    options: tuple[str, ...] = ()
    keyframable: bool = True
    doc: str = ""

    @property
    def name(self) -> str:
        n = self.id.removeprefix("ocio_grading_primary_")
        return n.removesuffix("_in").removesuffix("_input")

    @property
    def tracks(self) -> int:
        return TYPE_TRACKS.get(self.type, 1)


@dataclass(frozen=True)
class NodeType:
    id: str
    name: str
    kind: str  # video | audio | internal
    effect_input: str | None
    params: tuple[Param, ...] = field(default=())
    doc: str = ""
    # Where add_effect puts it: before the transform (source pixels) or at the end
    before_transform: bool = False
    # True when the built-in renderer reproduces it
    rendered: bool = False

    def param(self, name: str) -> Param | None:
        for p in self.params:
            if name in (p.id, p.name):
                return p
        return None


def _p(id, type, default=None, options=(), key=True, doc=""):
    return Param(id, type, default, tuple(options), key, doc)


_TRANSFORM_PARAMS = (
    _p("pos_in", "vec2", (0, 0), doc="offset from the frame centre, sequence pixels, y down"),
    _p("rot_in", "float", 0.0, doc="degrees, clockwise"),
    _p("scale_in", "vec2", (1, 1), doc="1.0 = 100%"),
    _p("uniform_scale_in", "bool", True, key=False),
    _p("anchor_in", "vec2", (0, 0)),
    _p("autoscale_in", "combo", 0, ("none", "fit", "fill", "stretch")),
    _p("interpolation_in", "combo", 2, ("nearest", "bilinear", "mipmapped")),
)

NODES: dict[str, NodeType] = {
    n.id: n
    for n in (
        NodeType(TRANSFORM, "transform", "video", "tex_in", _TRANSFORM_PARAMS,
                 "Position, scale and rotation.", rendered=True),
        NodeType(OPACITY, "opacity", "video", "tex_in",
                 (_p("opacity_in", "float", 1.0, doc="0..1"),), "Opacity.", rendered=True),
        NodeType(CROP, "crop", "video", "tex_in", (
            _p("left_in", "float", 0.0, doc="0..1 of the width"),
            _p("top_in", "float", 0.0, doc="0..1 of the height"),
            _p("right_in", "float", 0.0, doc="0..1 of the width"),
            _p("bottom_in", "float", 0.0, doc="0..1 of the height"),
            _p("feather_in", "float", 0.0, doc="pixels"),
        ), "Crop the edges.", True, True),
        NodeType(BLUR, "blur", "video", "tex_in", (
            _p("method_in", "combo", 1, ("box", "gaussian", "directional", "radial"), False),
            _p("radius_in", "float", 10.0, doc="pixels"),
            _p("horiz_in", "bool", True),
            _p("vert_in", "bool", True),
            _p("directional_degrees_in", "float", 0.0),
            _p("radial_center_in", "vec2", (0, 0)),
            _p("repeat_edge_pixels_in", "bool", True),
        ), "Blur.", rendered=True),
        NodeType(FLIP, "flip", "video", "tex_in", (
            _p("horiz_in", "bool", False), _p("vert_in", "bool", False),
        ), "Mirror.", True, True),
        NodeType(MOSAIC, "mosaic", "video", "tex_in", (
            _p("horiz_in", "float", 32.0, doc="cells across"),
            _p("vert_in", "float", 18.0, doc="cells down"),
        ), "Pixelate.", rendered=True),
        NodeType(DROPSHADOW, "dropshadow", "video", "tex_in", (
            _p("color_in", "color", (0, 0, 0, 1)),
            _p("distance_in", "float", 10.0),
            _p("angle_in", "float", 135.0),
            _p("radius_in", "float", 10.0),
            _p("opacity_in", "float", 1.0),
            _p("fast_in", "bool", False),
        ), "Drop shadow behind transparent content such as text.", rendered=True),
        NodeType(GRADING, "grading", "video", "tex_in", (
            _p("ocio_grading_primary_contrast", "vec4", (1, 1, 1, 1), doc="[master, r, g, b]"),
            _p("ocio_grading_primary_offset", "vec4", (0, 0, 0, 0), doc="[master, r, g, b]"),
            _p("ocio_grading_primary_exposure", "vec4", (0, 0, 0, 0), doc="[master, r, g, b] stops"),
            _p("ocio_grading_primary_saturation", "float", 1.0),
            _p("ocio_grading_primary_pivot", "float", 0.18),
            _p("clamp_black_enable_in", "bool", False),
            _p("ocio_grading_primary_clampBlack", "float", 0.0),
            _p("clamp_white_enable_in", "bool", False),
            _p("ocio_grading_primary_clampWhite", "float", 1.0),
        ), "Colour correction in linear light: exposure, contrast, saturation, tint.", True, True),
        NodeType(P + "stroke", "stroke", "video", "tex_in", (
            _p("color_in", "color", (1, 1, 1, 1)),
            _p("radius_in", "float", 10.0),
            _p("opacity_in", "float", 1.0),
            _p("inner_in", "bool", False),
        ), "Outline around transparent content."),
        NodeType(P + "chromakey", "chromakey", "video", "tex_in", (
            _p("color_key", "color", (0, 1, 0, 1)),
            _p("lower_tolerence_in", "float", 5.0),
            _p("upper_tolerence_in", "float", 25.0),
            _p("highlights_in", "float", 100.0),
            _p("shadows_in", "float", 100.0),
            _p("invert_in", "bool", False),
            _p("mask_only_in", "bool", False),
        ), "Green screen key on a chosen colour.", True),
        NodeType(P + "colordifferencekey", "colordifferencekey", "video", "tex_in", (
            _p("color_in", "combo", 0, ("green", "blue")),
            _p("highlights_in", "float", 1.0),
            _p("shadows_in", "float", 1.0),
            _p("mask_only_in", "bool", False),
        ), "Green or blue screen key.", True),
        NodeType(P + "despill", "despill", "video", "tex_in", (
            _p("color_in", "combo", 0, ("green", "blue")),
            _p("method_in", "combo", 0,
               ("average", "double red average", "double average", "limit")),
            _p("preserve_luminance_input", "bool", False),
        ), "Remove colour spill after keying.", True),
        NodeType(P + "noise", "noise", "video", "base_in", (
            _p("strength_in", "float", 0.2), _p("color_in", "bool", False),
        ), "Film-like noise."),
        NodeType(P + "cornerpin", "cornerpin", "video", "tex_in", (
            _p("perspective_in", "bool", True),
            _p("top_left_in", "vec2", (0, 0)),
            _p("top_right_in", "vec2", (0, 0)),
            _p("bottom_right_in", "vec2", (0, 0)),
            _p("bottom_left_in", "vec2", (0, 0)),
        ), "Four-corner perspective pin."),
        NodeType(Q + "ripple", "ripple", "video", "tex_in", (
            _p("evolution_in", "float", 0.0), _p("intensity_in", "float", 100.0),
            _p("frequency_in", "float", 1.0), _p("position_in", "vec2", (0, 0)),
            _p("stretch_in", "bool", False),
        ), "Ripple distortion."),
        NodeType(Q + "swirl", "swirl", "video", "tex_in", (
            _p("radius_in", "float", 200.0), _p("angle_in", "float", 10.0),
            _p("pos_in", "vec2", (0, 0)),
        ), "Swirl distortion."),
        NodeType(Q + "wave", "wave", "video", "tex_in", (
            _p("frequency_in", "float", 10.0), _p("intensity_in", "float", 10.0),
            _p("evolution_in", "float", 0.0),
            _p("vertical_in", "combo", 0, ("horizontal", "vertical")),
        ), "Wave distortion."),
        NodeType(Q + "tile", "tile", "video", "tex_in", (
            _p("scale_in", "float", 0.5), _p("position_in", "vec2", (0, 0)),
            _p("anchor_in", "combo", 4, (
                "top-left", "top-center", "top-right", "middle-left", "middle-center",
                "middle-right", "bottom-left", "bottom-center", "bottom-right")),
            _p("mirrorx_in", "bool", False), _p("mirrory_in", "bool", False),
        ), "Repeat the image as tiles."),
        # Generators
        NodeType(TEXT, "text", "video", "base_in", (
            _p("text_in", "text", "", key=False),
            _p("pos_in", "vec2", (0, 0), doc="offset of the box centre from the frame centre"),
            _p("size_in", "vec2", (400, 300)),
            _p("valign_in", "combo", 0, ("top", "middle", "bottom"), False),
        ), "Rich text.", rendered=True),
        NodeType(SHAPE, "shape", "video", "base_in", (
            _p("type_in", "combo", 0, ("rectangle", "ellipse", "rounded_rectangle")),
            _p("pos_in", "vec2", (0, 0)),
            _p("size_in", "vec2", (100, 100)),
            _p("color_in", "color", (1, 0, 0, 1)),
            _p("radius_in", "float", 20.0),
        ), "Rectangle or ellipse.", rendered=True),
        NodeType(SOLID, "solid", "video", None,
                 (_p("color_in", "color", (1, 0, 0, 1)),), "Solid colour.", rendered=True),
        # Audio
        NodeType(VOLUME, "volume", "audio", "samples_in",
                 (_p("volume_in", "float", 1.0, doc="linear gain"),), "Volume.", rendered=True),
        NodeType(PAN, "pan", "audio", "samples_in",
                 (_p("panning_in", "float", 0.0, doc="-1 left .. 1 right"),),
                 "Stereo pan.", rendered=True),
        # Structure
        NodeType(CLIP, "clip", "internal", "buffer_in", (
            _p("length_in", "rational", 0, key=False),
            _p("media_in_in", "rational", 0, key=False),
            _p("speed_in", "float", 1.0, key=False),
            _p("reverse_in", "bool", False, key=False),
            _p("maintain_audio_pitch_in", "bool", False, key=False),
            _p("autocache_in", "bool", False, key=False),
            _p("loop_in", "combo", 0, ("none", "loop", "clamp"), False),
        )),
        NodeType(SUBTITLE, "subtitle", "internal", "buffer_in", (
            _p("length_in", "rational", 0, key=False),
            _p("text_in", "text", "", key=False),
        )),
        NodeType(GAP, "gap", "internal", None, (_p("length_in", "rational", 0, key=False),)),
        NodeType(CROSSDISSOLVE, "crossdissolve", "internal", None, (
            _p("length_in", "rational", 0, key=False),
            _p("curve_in", "combo", 0, ("linear", "exponential", "logarithmic"), False),
            _p("center_in", "rational", 0, key=False),
        )),
        NodeType(DIPTOCOLOR, "diptocolor", "internal", None, (
            _p("length_in", "rational", 0, key=False),
            _p("curve_in", "combo", 0, ("linear", "exponential", "logarithmic"), False),
            _p("center_in", "rational", 0, key=False),
            _p("color_in", "color", (0, 0, 0, 1)),
        )),
        NodeType(TRACK, "track", "internal", None, (
            _p("muted_in", "bool", False, key=False),
            _p("arraymap_in", "binary", "", key=False),
        )),
        NodeType(FOOTAGE, "footage", "internal", None, (_p("file_in", "file", "", key=False),)),
        NodeType(MATH, "math", "internal", None, (
            _p("method_in", "combo", 0, ("add", "subtract", "multiply", "divide", "power"), False),
        )),
        NodeType(MERGE, "merge", "internal", None),
    )
}

ENABLED = Param("enabled_in", "bool", True)


def effect_types() -> list[NodeType]:
    """Nodes that make sense as user-added effects."""
    skip = {TEXT, SHAPE, SOLID}
    return [n for n in NODES.values() if n.kind in ("video", "audio") and n.id not in skip]


def find_effect(name: str) -> NodeType | None:
    key = name.strip().lower().replace(" ", "").replace("_", "").replace("-", "")
    aliases = {"dropshadow": "dropshadow", "pixelate": "mosaic", "mirror": "flip",
               "colorgrading": "grading", "colorcorrection": "grading", "color": "grading",
               "greenscreen": "chromakey"}
    key = aliases.get(key, key)
    for n in effect_types():
        if key == n.name or name == n.id:
            return n
    return None
