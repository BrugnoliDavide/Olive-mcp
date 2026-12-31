"""Command line: stdio by default, HTTP with --http for ChatGPT."""

from __future__ import annotations

import argparse
import os
import secrets
import sys
from pathlib import Path

from . import __version__
from .util import OliveError, get_roots, set_roots


def saved_token() -> str:
    f = Path.home() / ".olive-mcp" / "http-token"
    if f.is_file() and len(t := f.read_text().strip()) >= 24:
        return t
    t = secrets.token_urlsafe(24)
    f.parent.mkdir(exist_ok=True)
    f.write_text(t)
    if os.name != "nt":
        f.chmod(0o600)
    return t


def export_command(argv: list[str]) -> int:
    """olive-mcp export project.ove video.mp4: render without any assistant."""
    from . import server
    from .render import FORMATS, QUALITY
    ap = argparse.ArgumentParser(prog="olive-mcp export", description="Export an Olive project to a file")
    ap.add_argument("project")
    ap.add_argument("output", help="the extension chooses the format: " +
                    ", ".join(sorted({f["ext"] for f in FORMATS.values()})))
    ap.add_argument("--sequence", help="default: the one open in Olive")
    ap.add_argument("--format", choices=list(FORMATS), help="only needed for mp4-h265")
    ap.add_argument("--quality", choices=QUALITY, default="standard")
    ap.add_argument("--scale", type=float, default=1.0, help="0.5 = half resolution")
    ap.add_argument("--start", help="seconds or MM:SS")
    ap.add_argument("--end", help="seconds or MM:SS")
    ap.add_argument("--burn-subtitles", action="store_true", help="draw the subtitle track")
    ap.add_argument("--renderer", choices=("auto", "olive", "builtin"), default="auto")
    ap.add_argument("-y", "--overwrite", action="store_true")
    a = ap.parse_args(argv)
    if not 0 < a.scale <= 1:
        ap.error("--scale must be between 0 and 1")
    out = Path(a.output).absolute()
    fmt = a.format or next((k for k, f in FORMATS.items() if f["ext"] == out.suffix.lower()), None)
    if not fmt:
        ap.error(f"unknown format {out.suffix or '(no extension)'}")
    try:
        st = server.export_video(str(Path(a.project).absolute()), str(out), fmt, a.quality, a.scale,
                                 a.start, a.end, a.burn_subtitles, a.overwrite, a.renderer, 0, a.sequence)
        while st["state"] == "running":
            print(f"\r{st.get('progress', 0):6.1%}", end="", file=sys.stderr, flush=True)
            st = server.export_status(st["job"], wait=0.5)
    except (OliveError, OSError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    print("\r100.0%" if st["state"] == "done" else "", file=sys.stderr)
    for w in st.get("warnings", []):
        print(f"Warning: {w}", file=sys.stderr)
    if st["state"] != "done":
        print(f"Error: {st.get('error', st['state'])}", file=sys.stderr)
        return 1
    print(st["output"])
    return 0


def main() -> None:
    if sys.argv[1:2] == ["export"]:
        sys.exit(export_command(sys.argv[2:]))
    ap = argparse.ArgumentParser(prog="olive-mcp", description="MCP server for the Olive video editor",
                                 epilog="olive-mcp export PROJECT OUTPUT renders a project from the command line")
    ap.add_argument("--root", action="append", metavar="FOLDER",
                    help="only allow files inside this folder (repeatable)")
    ap.add_argument("--http", action="store_true", help="serve over HTTP instead of stdio")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--public-host", metavar="NAME",
                    help="host name of the HTTPS tunnel in front of this server")
    ap.add_argument("--version", action="version", version=__version__)
    args = ap.parse_args()
    if args.root:
        for r in args.root:
            if not Path(r).is_dir():
                ap.error(f"--root: {r} is not a folder")
        set_roots(args.root)

    from .server import mcp

    if not args.http:
        mcp.run("stdio")
        return
    if not get_roots():
        ap.error("--http needs at least one --root: the server is reachable by others, so say which "
                 "folder it may touch")
    from mcp.server.transport_security import TransportSecuritySettings
    path = f"/{saved_token()}/mcp"
    hosts = [f"127.0.0.1:{args.port}", f"localhost:{args.port}"]
    base = f"http://127.0.0.1:{args.port}"
    if args.public_host:
        name = args.public_host.removeprefix("https://").strip("/")
        hosts += [name, f"{name}:443"]
        base = f"https://{name}"
    print(f"Olive MCP on {base}{path}\nThe address contains a secret key: do not share it.",
          file=sys.stderr, flush=True)
    mcp.settings.log_level = "WARNING"
    mcp.run("streamable-http", host="127.0.0.1", port=args.port, streamable_http_path=path,
            stateless_http=True, json_response=True,
            transport_security=TransportSecuritySettings(allowed_hosts=hosts, allowed_origins=[
                "https://chatgpt.com", "https://chat.openai.com", *(f"http://{h}" for h in hosts)]))


if __name__ == "__main__":
    main()
