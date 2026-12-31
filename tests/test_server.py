import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import anyio
import psutil
import pytest
from mcp import StdioServerParameters
from mcp.client import Client

from olive_mcp import app, render, server as S, util
from olive_mcp.model import Project

PY = [sys.executable, "-m", "olive_mcp"]


def talk(target, clips, project):
    async def go():
        async with Client(target) as c:
            tools = {t.name: t for t in (await c.list_tools()).tools}
            assert len(tools) > 35 and all(t.description for t in tools.values())
            assert tools["get_timeline"].annotations.read_only_hint
            assert tools["delete_clips"].annotations.destructive_hint

            async def call(name, **k):
                return await c.call_tool(name, k)

            assert not (await call("create_project", project=project)).is_error
            r = await call("assemble", project=project, shots=[{"media": str(clips / "count.mp4")}])
            assert json.loads(r.content[0].text)["sequence_length"] == 4
            img = (await call("view_timeline", project=project, count=2)).content[0]
            assert img.type == "image" and img.mime_type == "image/jpeg"
            bad = await call("probe_media", path=str(Path.home() / "secret.mp4"))
            assert bad.is_error
            return bad.content[0].text
    return anyio.run(go)


def test_stdio(clips, tmp_path):
    root = [x for d in (clips, tmp_path) for x in ("--root", str(d))]
    p = StdioServerParameters(command=PY[0], args=[*PY[1:], *root])
    assert "outside" in talk(p, clips, str(tmp_path / "s.ove")).lower()


def test_http(clips, tmp_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {**os.environ, "USERPROFILE": str(tmp_path), "HOME": str(tmp_path)}
    p = subprocess.Popen([*PY, "--http", "--port", str(port), "--root", str(clips), "--root", str(tmp_path)],
                         stderr=subprocess.PIPE, text=True, env=env)
    try:
        url = p.stderr.readline().split()[-1]
        assert url.endswith("/mcp") and len(url.split("/")[-2]) >= 24
        for _ in range(100):
            with socket.socket() as s:
                if not s.connect_ex(("127.0.0.1", port)):
                    break
            time.sleep(0.1)
        talk(url, clips, str(tmp_path / "h.ove"))
        import httpx2 as httpx
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        head = {"accept": "application/json, text/event-stream"}
        assert httpx.post(f"http://127.0.0.1:{port}/mcp", json=body, headers=head).status_code == 404
        assert httpx.post(url, json=body, headers={**head, "host": "evil.example"}).status_code in (403, 421)
    finally:
        p.kill()
        p.wait()


def test_http_needs_root():
    r = subprocess.run([*PY, "--http"], capture_output=True, text=True)
    assert r.returncode == 2 and "--root" in r.stderr


def test_sandbox(tmp_path, clips):
    old = util.get_roots()
    (tmp_path / "in").mkdir()
    util.set_roots([str(tmp_path / "in")])
    try:
        for p in (tmp_path / "x.ove", tmp_path / "in" / ".." / "x.ove"):
            with pytest.raises(util.OliveError):
                S.create_project(str(p))
        S.create_project(str(tmp_path / "in" / "ok.ove"))
        with pytest.raises(util.OliveError):
            S.add_clip(str(tmp_path / "in" / "ok.ove"), str(clips / "red.mp4"))
    finally:
        util.set_roots([str(r) for r in old])


def test_command_line_export(env, tmp_path):
    env.add(source_out=0.5)
    out = tmp_path / "cli.mp4"
    r = subprocess.run([*PY, "export", env.path, str(out), "--quality", "draft", "--renderer", "builtin"],
                       capture_output=True, text=True)
    assert r.returncode == 0 and out.stat().st_size > 1000 and str(out) in r.stdout
    r = subprocess.run([*PY, "export", env.path, str(out)], capture_output=True, text=True)
    assert r.returncode == 1 and "already exists" in r.stderr


@pytest.mark.parametrize("name, args, field", [
    ("list_effects", {"typo": 1}, "typo"),
    ("assemble", {"shots": [{"media": "count.mp4", "start": 1}]}, "shots.0.start"),
])
def test_unknown_arguments_are_errors(env, name, args, field):
    if name == "assemble":
        args = {**args, "project": env.path}

    async def go():
        async with Client(S.mcp) as c:
            r = await c.call_tool(name, args)
            assert r.is_error and field in r.content[0].text
            tools = (await c.list_tools()).tools
            assert all(t.input_schema["additionalProperties"] is False for t in tools)
    anyio.run(go)


@pytest.fixture
def fake_olive(tmp_path, monkeypatch):
    """Stands in for an Olive build with the headless-export patch: checks how we call it."""
    script = tmp_path / "fake.py"
    script.write_text(
        "import sys, json, pathlib\n"
        "a = sys.argv[1:]\n"
        "if a == ['--help']: print('    --range-out <seconds>'); sys.exit()\n"
        "pathlib.Path(__file__).with_name('args.json').write_text(json.dumps(a))\n"
        "if 'bad' in a: print('[ERROR] Missing footage: x.mp4', file=sys.stderr); sys.exit(1)\n"
        "print('progress 50%', flush=True)\n"
        "out = pathlib.Path(a[a.index('--output') + 1])\n"
        "out.write_bytes(b'video')\n"
        "out.with_suffix('.srt').write_text('subs')\n")
    exe = tmp_path / ("olive.cmd" if os.name == "nt" else "olive.sh")
    exe.write_text(f'@"{sys.executable}" "{script}" %*\n' if os.name == "nt"
                   else f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
    exe.chmod(0o755)
    monkeypatch.setenv("OLIVE_PATH", str(exe))
    return tmp_path


def test_export_through_olive(env, fake_olive):
    env.add()
    assert app.exporter()
    st = S.export_video(env.path, str(fake_olive / "o.mp4"), start=1, end=2, scale=0.5, wait=30)
    assert (st["state"], st["renderer"]) == ("done", "olive"), st
    assert (fake_olive / "o.mp4").read_bytes() == b"video"
    a = json.loads((fake_olive / "args.json").read_text())
    assert a[:2] == ["--export", env.path]
    opts = dict(zip(a[5::2], a[6::2]))
    assert (opts["--range-in"], opts["--range-out"], opts["--size"]) == ("1.0", "2.0", "160x90")


def test_export_through_olive_keeps_subtitles(env, fake_olive):
    env.add()
    out = fake_olive / "subs"
    st = S.export_video(env.path, str(out / "o.mp4"), wait=30)
    assert "saved to" in st["warnings"][0] and (out / "o.srt").read_text() == "subs"
    (out / "o.srt").write_text("mine")
    st = S.export_video(env.path, str(out / "o.mp4"), overwrite=True, wait=30)
    assert "already exists" in st["warnings"][0] and (out / "o.srt").read_text() == "mine"
    assert sorted(p.name for p in out.iterdir()) == ["o.mp4", "o.srt"]


def test_wave_saved_by_olive(env):
    c = S.add_shape(env.path, 0, 1)["clips"][0]["id"]
    S.add_effect(env.path, c, "wave")
    p = Project.load(Path(env.path))
    wave = next(n for n in p.nodes() if n.short == "wave")
    wave.set("vertical_in", 0)
    wave.input_el("vertical_in").find("primary/standard/track").text = "false"
    assert wave.get("vertical_in") == 0


def test_export_through_olive_reports_errors(env, fake_olive, tmp_path):
    S.add_sequence(env.path, "bad", 320, 180)
    S.add_shape(env.path, 0, 1, sequence="bad")
    st = S.export_video(env.path, str(tmp_path / "e.mp4"), sequence="bad", wait=30)
    assert st["state"] == "failed" and "Missing footage: x.mp4" in st["error"]
    assert not (tmp_path / "e.mp4").exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows folders")
def test_finds_olive_in_user_programs(monkeypatch, tmp_path):
    monkeypatch.delenv("OLIVE_PATH", raising=False)
    monkeypatch.setenv("PATH", "")
    for v in ("ProgramFiles", "ProgramFiles(x86)"):
        monkeypatch.setenv(v, str(tmp_path / "none"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert app.find_olive() is None
    exe = tmp_path / "Programs" / "Olive" / "olive-editor.exe"
    exe.parent.mkdir(parents=True)
    exe.touch()
    assert Path(app.find_olive()) == exe


@pytest.mark.skipif(os.name != "nt", reason="job objects")
def test_olive_outlives_the_server(tmp_path):
    out = tmp_path / "è uno.txt"
    code = f"import os, time; open({str(out)!r}, 'w').write(os.getcwd()); time.sleep(30)"
    pid = app._start_outside([sys.executable, "-c", code], str(tmp_path))
    p = psutil.Process(pid)
    try:
        assert os.getpid() not in [x.pid for x in p.parents()]
        for _ in range(50):
            if out.exists() and out.read_text():
                break
            time.sleep(0.1)
        assert Path(out.read_text()) == tmp_path
    finally:
        for c in [*p.children(recursive=True), p]:
            c.kill()


def test_without_olive(env, monkeypatch, tmp_path):
    monkeypatch.setenv("OLIVE_PATH", str(tmp_path / "none.exe"))
    assert app.find_olive() is None and app.exporter() is None
    env.add()
    with pytest.raises(util.OliveError, match="not found"):
        S.open_in_olive(env.path)
    with pytest.raises(util.OliveError, match="command line export"):
        S.export_video(env.path, str(tmp_path / "n.mp4"), renderer="olive")
    assert render.QUALITY
