import time

import numpy as np
import pytest

from olive_mcp import media, render, server as S
from olive_mcp.util import OliveError


def near(a, b, tol=4):
    return all(abs(x - y) <= tol for x, y in zip(a, b))


def export(env, tmp_path, name="out.mp4", **k):
    out = str(tmp_path / name)
    st = S.export_video(env.path, out, renderer="builtin", wait=50, **k)
    assert st["state"] == "done", st
    return media.probe(tmp_path / name)


def audio(env, a=0, b=None):
    from fractions import Fraction
    import tempfile
    from pathlib import Path
    seq = env.seq()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
        f = Path(d) / "x"
        if not render.mix_audio(seq, Fraction(a), Fraction(b) if b else seq.length, f, []):
            return np.zeros((0, 2))
        return np.fromfile(f, np.float32).reshape(-1, 2)


def rms(x, a, b, sr=48000):
    return float(np.sqrt((x[int(a * sr):int(b * sr)] ** 2).mean()))


def test_export_frame_accuracy(env, tmp_path):
    env.add(source_in=1)
    info = export(env, tmp_path, quality="high")
    assert (info.width, info.height) == (320, 180) and abs(float(info.duration) - 3) < 0.05
    env2 = str(tmp_path / "check.ove")
    S.create_project(env2, 320, 180, 30)
    S.add_clip(env2, str(tmp_path / "out.mp4"))
    env.path = env2
    assert all(abs(env.number(k / 30) - (30 + k)) <= 1 for k in (0, 17, 45, 89))


@pytest.mark.parametrize("fmt,ext,codec", [("mp4-h265", "mp4", "hevc"), ("mov-prores", "mov", "prores"),
                                           ("webm", "webm", "vp9")])
def test_export_formats(env, tmp_path, fmt, ext, codec):
    env.add(source_out=0.5)
    info = export(env, tmp_path, f"o.{ext}", format=fmt, quality="draft")
    assert info.video_codec == codec and info.has_audio


def test_export_audio_only_and_overwrite(env, tmp_path):
    env.add()
    info = export(env, tmp_path, "a.wav", format="wav")
    assert not info.has_video and abs(float(info.duration) - 4) < 0.02
    with pytest.raises(OliveError, match="already exists"):
        S.export_video(env.path, str(tmp_path / "a.wav"), format="wav")
    with pytest.raises(OliveError, match="source file"):
        S.export_video(env.path, env.media("count.mp4"), overwrite=True)


def test_export_cancel_leaves_nothing(env, tmp_path):
    env.add()
    S.set_clip(env.path, env.spans() and S.get_timeline(env.path)["tracks"][0]["clips"][0]["id"], speed=0.05)
    st = S.export_video(env.path, str(tmp_path / "c.mp4"), wait=0.5, renderer="builtin")
    st = S.export_status(st["job"], cancel=True, wait=20)
    assert st["state"] == "cancelled"
    assert not [f for f in tmp_path.iterdir() if f.suffix == ".mp4"]


def test_parallel_chunks_match_sequential(env, monkeypatch):
    v = env.add()[0]
    S.set_clip(env.path, v, speed=1.7)
    env.add(source_in=1)
    seq, got = env.seq(), []
    n = round(seq.length * 30)
    for workers, memory in ((1, 10**9), (4, 320 * 180 * 3 * 4 * 7)):
        monkeypatch.setattr(render.Frames, "WORKERS", workers)
        monkeypatch.setattr(render.Frames, "MEMORY", memory)
        f = render.Frames(lambda: render.Compositor(seq), 0, n, 320 * 180 * 3)
        got.append(list(f))
        f.close()
    assert len(got[0]) == n and got[0] == got[1]


def test_worker_error_is_reported(env):
    def broken():
        c = render.Compositor(env.seq())
        c.frame = lambda n: 1 / 0
        return c
    f = render.Frames(broken, 0, 100, 1000)
    with pytest.raises(ZeroDivisionError):
        list(f)
    f.close()


def test_blending_is_linear_light(env):
    env.add("red.mp4")
    S.add_shape(env.path, 0, 1, "solid", "#ffffff80")
    r, g, b = env.pixel(0.5)
    assert r > 250 and near((g, b), (180, 180), 3)  # blending the encoded values would give 128


def test_dissolve_midpoint(env):
    S.add_shape(env.path, 0, 2, color="#ffffff", track="V1")
    c = S.add_shape(env.path, 2, 2, color="#000000", track="V1")
    first = S.get_timeline(env.path)["tracks"][0]["clips"][0]["id"]
    S.add_transition(env.path, first, "to_next", 1)
    assert near(env.pixel(2), (180,) * 3)
    assert env.pixel(1.4) == (255,) * 3 and env.pixel(2.6) == (0,) * 3
    S.add_transition(env.path, c["clips"][0]["id"], "fade_out", 1, type="dip_to_color", color="#0000ff")
    assert env.pixel(119 / 30)[2] > 240


def test_dip_to_color_leaves_audio_audible(env):
    # as measured on Olive's own export: a dip on an audio track is silence
    a, b = env.add(duration=1), env.add(duration=1)
    S.add_transition(env.path, a[0], "to_next", 0.4, type="dip_to_color")
    tracks = {t["track"]: t for t in S.get_timeline(env.path)["tracks"]}
    kinds = {k: [c["transition"] for c in t["clips"] if "transition" in c] for k, t in tracks.items()}
    assert kinds["V1"] == ["dip_to_color"] and kinds["A1"] == ["dissolve"]


def test_transition_on_fast_audio_is_reported(env):
    a, b = env.add(duration=1), env.add(source_in=1, duration=2)
    S.set_clip(env.path, b[0], speed=2)
    assert "Olive ignores speed" in S.add_transition(env.path, a[0], "to_next", 0.4)["notes"][0]


def test_grading_uses_olives_curve(env):
    c = env.add("red.mp4")[0]
    S.add_effect(env.path, c, "grading", {"saturation": 0.4})
    r, g, b = env.pixel(0.5)
    assert near((g, b), (86, 86), 4)  # Rec.709; an sRGB curve would give 100


def test_transform(env):
    c = env.add("red.mp4", video_track="V2")[0]
    S.set_clip(env.path, c, scale=0.5, position=[80, 45])
    assert env.pixel(0, (240, 135))[0] > 240 and env.pixel(0, (150, 80)) == (0, 0, 0)
    S.set_clip(env.path, c, position=[0, 0], rotation=90)
    assert env.pixel(0, (160, 25))[0] > 240 and env.pixel(0, (220, 90)) == (0, 0, 0)


def test_fit_modes(env):
    c = env.add("green.png", duration=1)[0]
    assert env.pixel(0, (20, 90)) == (0, 0, 0) and env.pixel(0, (160, 2))[1] > 250
    S.set_clip(env.path, c, fit="fill")
    assert env.pixel(0, (2, 90))[1] > 250


def test_phone_rotation(env):
    assert media.probe(env.clips / "phone.mp4").display_size == (180, 320)
    env.add("phone.mp4")
    top, bottom, side = (env.pixel(0.5, p) for p in ((160, 30), (160, 150), (40, 30)))
    assert top[0] > 240 and bottom[0] < 15 and side == (0, 0, 0)


def test_keyframes(env):
    c = env.add("red.mp4")[0]
    S.animate(env.path, c, "opacity", "opacity",
              [S.Key(time=0, value=0), S.Key(time=1, value=1), S.Key(time=2, value=0, interpolation="hold")])
    vals = [env.pixel(t)[0] for t in (0, 0.5, 1)]
    assert vals[0] == 0 and 175 < vals[1] < 200 and vals[2] > 240
    # keyframes follow the clip when its start is trimmed
    S.trim_clip(env.path, c, start=0.5)
    assert abs(env.pixel(0.5)[0] - vals[1]) < 4
    fx = next(e for e in env.clip(c)["effects"] if e["type"] == "opacity")
    assert [k["time"] for k in fx["opacity"]["keyframes"]] == [-0.5, 0.5, 1.5]


def test_effects(env):
    c = env.add("red.mp4")[0]
    S.add_effect(env.path, c, "grading", {"saturation": 0})
    r, g, b = env.pixel(0)
    assert abs(r - g) < 3 and abs(g - b) < 3 and 110 < r < 140
    S.set_effect(env.path, c, "grading", {"enabled": False})
    assert env.pixel(0)[0] > 240
    S.remove_effect(env.path, c, "grading")
    S.add_effect(env.path, c, "crop", {"left": 0.5})
    assert env.pixel(0, (100, 90)) == (0, 0, 0) and env.pixel(0, (220, 90))[0] > 240


def test_every_effect_can_be_added_and_rendered(env):
    v, a = env.add()
    for name, d in S.list_effects().items():
        r = S.add_effect(env.path, v, name)
        assert r["clip"] == (a if d["for"] == "audio" else v)
    env.frame(1)
    assert len(audio(env))


def test_text(env):
    env.add("red.mp4")
    c = S.add_text(env.path, "MMMM", 0, 1, size=60, color="#0000ff")["clips"][0]["id"]
    img = np.asarray(env.frame(0.5))
    blue = (img[..., 2] > 200) & (img[..., 0] < 60)
    ys, xs = np.nonzero(blue)
    assert 0.03 < blue.mean() < 0.4
    assert abs(xs.mean() - 160) < 6 and abs(ys.mean() - 90) < 10
    S.edit_text(env.path, c, "i")
    img = np.asarray(env.frame(0.5))
    assert ((img[..., 2] > 200) & (img[..., 0] < 60)).mean() < blue.mean() / 3


def test_places_stay_in_frame(env):
    S.add_shape(env.path, 0, 5, color="#ffffff", track="V1")
    for i, place in enumerate(("top", "bottom", "lower_third", "center")):
        S.add_text(env.path, "Riga uno\nRiga due", i, 1, place=place, background="#000000")
        dark = np.asarray(env.frame(i + 0.5))[..., 0] < 60
        ys = np.nonzero(dark)[0]
        assert ys.min() > 4 and ys.max() < 175, place


def test_mute_and_disable(env):
    v = env.add("red.mp4")[0]
    S.set_clip(env.path, v, enabled=False)
    assert env.pixel(0) == (0, 0, 0)
    S.set_clip(env.path, v, enabled=True)
    S.set_track(env.path, "V1", muted=True)
    assert env.pixel(0) == (0, 0, 0)


def test_missing_media_warns(env, tmp_path, clips):
    f = tmp_path / "gone.mp4"
    f.write_bytes((clips / "red.mp4").read_bytes())
    S.add_clip(env.path, str(f))
    f.unlink()
    assert env.pixel(0) == (0, 0, 0) and env.warnings
    assert S.get_project(env.path)["media"][0]["missing_file"]


def test_audio_position_and_speed(env):
    v = env.add()[0]
    x = audio(env)
    # mono becomes stereo at -3 dB per channel: swresample does it, here and in Olive
    assert rms(x, 1.05, 1.95) == pytest.approx(0.5 / 2, rel=0.05)
    assert rms(x, 0, 0.95) < 0.01 and rms(x, 2.05, 3.9) < 0.01
    S.set_clip(env.path, v, speed=2)
    x = audio(env)
    assert rms(x, 0.55, 0.95) > 0.2 and rms(x, 1.1, 1.9) < 0.01
    S.set_clip(env.path, v, speed=1, reverse=True)
    x = audio(env)
    assert rms(x, 2.05, 2.95) > 0.2 and rms(x, 0, 1.95) < 0.01


def test_audio_volume_pan_fade_mix(env):
    a = env.add("tone.wav", duration=4)[0]
    base = rms(audio(env), 0, 4)
    S.set_clip(env.path, a, volume_db=-6)
    assert rms(audio(env), 0, 4) == pytest.approx(base * 0.501, rel=0.02)
    S.set_clip(env.path, a, pan=1)
    x = audio(env)
    assert abs(x[:, 0]).max() < 1e-6 < abs(x[:, 1]).max()
    S.set_clip(env.path, a, pan=0, volume_db=0)
    S.add_transition(env.path, a, "fade_in", 2)
    x = audio(env)
    assert rms(x, 0.9, 1.1) == pytest.approx(base / 2, rel=0.05) and rms(x, 2.5, 4) == pytest.approx(base, rel=0.02)
    env.add("tone.wav", start=0, duration=4, audio_track="A2")
    assert rms(audio(env), 2.5, 4) == pytest.approx(base * 2, rel=0.02)


def test_volume_ducking(env):
    a = env.add("tone.wav", duration=4)[0]
    S.animate(env.path, a, "volume", "volume", [S.Key(time=t, value=v) for t, v in
                                               ((0, 1), (1, 1), (1.5, 0.2), (3, 0.2))])
    x = audio(env)
    assert rms(x, 2, 3) == pytest.approx(rms(x, 0, 1) * 0.2, rel=0.03)


def test_detect(env, clips, tmp_path):
    keep = S.detect_silence(env.media("count.mp4"), padding=0)["keep"]
    assert len(keep) == 1 and abs(keep[0][0] - 1) < 0.1 and abs(keep[0][1] - 2) < 0.1
    S.assemble(env.path, [S.Shot(media=env.media("red.mp4"), source_out=1),
                          S.Shot(media=env.media("green.png"), duration=1)])
    export(env, tmp_path, "cuts.mp4")
    shots = S.detect_scenes(str(tmp_path / "cuts.mp4"))["shots"]
    assert len(shots) == 2 and abs(shots[0][1] - 1) < 0.05


def test_preview_speed(env):
    env.add()
    t = time.perf_counter()
    S.view_timeline(env.path)
    S.view_media(env.media("count.mp4"))
    assert time.perf_counter() - t < 30
