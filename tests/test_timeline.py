from pathlib import Path

import pytest

from olive_mcp import server as S
from olive_mcp.model import Project
from olive_mcp.util import OliveError


def test_round_trip_is_stable(env):
    env.add()
    S.add_text(env.path, "Ciao è «così» <b>&", 0.5, 1)
    before = S.get_timeline(env.path, detail=True)
    p = Project.load(Path(env.path))
    p.save()
    assert S.get_timeline(env.path, detail=True) == before


def test_uncompressed_project(tmp_path, clips):
    f = tmp_path / "x.ovexml"
    S.create_project(str(f))
    assert f.read_bytes().lstrip().startswith(b"<?xml")
    S.add_clip(str(f), str(clips / "count.mp4"))
    assert S.get_project(str(f))["sequences"][0]["length"] == 4


def test_append_and_source_range(env):
    env.add(source_in=1, source_out=2)
    env.add(source_in=3, source_out=4)
    assert env.spans() == [(0, 1), (1, 2)] == env.spans("A1")
    assert [env.number(t) for t in (0, 29 / 30, 1, 59 / 30)] == [30, 59, 90, 119]


def test_split_delete_ripple(env):
    v, a = env.add()
    pieces = [p["id"] for p in S.split_clip(env.path, v, [1, 2])["pieces"]]
    assert env.spans() == [(0, 1), (1, 2), (2, 4)] == env.spans("A1")
    S.delete_clips(env.path, [pieces[1]], ripple=True)
    assert env.spans() == [(0, 1), (1, 3)] == env.spans("A1")
    assert env.number(29 / 30) == 29 and env.number(1) == 60


def test_delete_leaves_gap(env):
    env.add(source_out=1)
    v = env.add(source_out=1)[0]
    env.add(source_out=1)
    S.delete_clips(env.path, [v])
    assert env.spans() == [(0, 1), (2, 3)]
    assert env.pixel(1.5) == (0, 0, 0)


def test_delete_range_keeps_other_tracks_in_sync(env):
    env.add()
    S.add_text(env.path, "x", 3, 0.5)
    S.delete_range(env.path, 1, 2)
    assert env.spans() == [(0, 1), (1, 3)] == env.spans("A1")
    assert env.spans("V2") == [(2, 2.5)]
    assert env.number(1) == 60


def test_trim(env):
    v = env.add(source_in=1, source_out=3)[0]
    S.trim_clip(env.path, v, start=0.5)
    assert env.spans() == [(0.5, 2)] and env.number(0.5) == 45
    S.trim_clip(env.path, v, start=0)
    assert env.number(0) == 30
    S.trim_clip(env.path, v, end=1)
    assert env.spans() == [(0, 1)] == env.spans("A1")


def test_trim_ripple(env):
    v = env.add()[0]
    env.add("red.mp4")
    S.trim_clip(env.path, v, start=1, ripple=True)
    assert env.spans() == [(0, 3), (3, 6)]
    assert env.number(0) == 30


def test_trim_cannot_exceed_media(env):
    v = env.add()[0]
    before = Path(env.path).read_bytes()
    try:
        S.trim_clip(env.path, v, end=10)
    except OliveError:
        assert Path(env.path).read_bytes() == before
    else:
        assert env.spans()[0][1] <= 4


def test_move_and_modes(env):
    v = env.add(source_out=1)[0]
    r = env.add("red.mp4", source_out=1)[0]
    with pytest.raises(OliveError):
        S.move_clip(env.path, r, start=0.5)
    S.move_clip(env.path, r, start=0.5, track="V2")
    assert env.spans("V2") == [(0.5, 1.5)]
    S.move_clip(env.path, v, start=3)
    assert env.spans() == [(3, 4)] == env.spans("A1")


def test_insert_and_overwrite(env):
    env.add()
    env.add("red.mp4", start=1, duration=1, mode="insert")
    assert env.spans() == [(0, 1), (1, 2), (2, 5)]
    assert env.number(2) == 30 and env.pixel(1.5)[0] > 240
    env.add("red.mp4", start=3, duration=1, mode="overwrite")
    assert env.spans() == [(0, 1), (1, 2), (2, 3), (3, 4), (4, 5)]
    assert env.number(4) == 90


def test_speed_and_reverse(env):
    v = env.add()[0]
    S.set_clip(env.path, v, speed=2)
    assert env.spans() == [(0, 2)] == env.spans("A1")
    assert env.number(1) == 60
    S.set_clip(env.path, v, speed=1, reverse=True)
    assert env.spans() == [(0, 4)]
    assert env.number(0) in (118, 119) and env.number(3) in (28, 29, 30)


def test_reverse_split_keeps_picture(env):
    v = env.add()[0]
    S.set_clip(env.path, v, reverse=True)
    before = [env.number(t) for t in (0.5, 1.5, 3)]
    S.split_clip(env.path, v, [1, 2])
    assert [env.number(t) for t in (0.5, 1.5, 3)] == before


def test_transition_with_handles_keeps_length(env):
    a = env.add(source_in=1, source_out=3)[0]
    env.add("red.mp4", source_in=1, source_out=2)
    r = S.add_transition(env.path, a, "to_next", 1)
    assert r["sequence_length"] == 3 and not r["notes"]
    assert env.spans() == [(0, 1.5), (1.5, 2.5), (2.5, 3)]
    assert env.number(1) == 60


def test_transition_without_handles_trims(env):
    a = env.add()[0]
    env.add("red.mp4")
    r = S.add_transition(env.path, a, "to_next", 1)
    assert r["sequence_length"] == 6 and r["notes"]
    S.remove_transition(env.path, a, "out")
    assert len(env.spans()) == 2


def test_assemble_is_all_or_nothing(env):
    before = Path(env.path).read_bytes()
    with pytest.raises(OliveError, match="Shot 2"):
        S.assemble(env.path, [S.Shot(media=env.media("count.mp4")), S.Shot(media=env.media("nope.mp4"))])
    assert Path(env.path).read_bytes() == before


def test_undo_redo(env):
    env.add(source_out=1)
    env.add(source_out=1)
    S.undo(env.path)
    assert len(env.spans()) == 1
    S.redo(env.path)
    assert len(env.spans()) == 2
    S.undo(env.path, 2)
    assert env.spans() == []
    with pytest.raises(OliveError):
        S.undo(env.path, 5)


def test_subtitles_from_srt(env, tmp_path):
    env.add()
    srt = tmp_path / "a.srt"
    srt.write_text("1\n00:00:00,500 --> 00:00:01,500\nPrima <i>riga</i>\n\n2\n00:00:02,000 --> "
                   "00:00:03,000\nSeconda\nriga\n", "utf-8")
    assert S.add_subtitles(env.path, srt_file=str(srt), style="track")["count"] == 2
    assert env.spans("S1") == [(0.5, 1.5), (2, 3)]
    assert S.add_subtitles(env.path, srt_file=str(srt))["track"] == "V2"
    assert env.spans("V2") == [(0.5, 1.5), (2, 3)]


def test_markers_and_work_area(env):
    env.add()
    S.add_marker(env.path, 1.5, "qui")
    assert S.get_timeline(env.path)["markers"] == [{"time": 1.5, "name": "qui"}]
    S.set_work_area(env.path, 1, 2)
    S.set_work_area(env.path)


def test_errors_are_clear(env):
    v = env.add()[0]
    for bad in (lambda: S.set_effect(env.path, v, "transform", {"boh": 1}),
                lambda: S.add_effect(env.path, v, "boh"),
                lambda: S.add_effect(env.path, v, "blur", {"radius": "tanto"}),
                lambda: S.trim_clip(env.path, "99999", end=1),
                lambda: S.add_clip(env.path, env.media("count.mp4"), start="boh"),
                lambda: S.add_clip(env.path, env.media("count.mp4"), source_in=3, source_out=2)):
        before = Path(env.path).read_bytes()
        with pytest.raises(OliveError):
            bad()
        assert Path(env.path).read_bytes() == before
