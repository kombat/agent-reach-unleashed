# -*- coding: utf-8 -*-
"""`watch` / `transcribe` for links from any site, through the web channel."""

import http.server
import json
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from agent_reach import transcribe as tr
from agent_reach import watch as w
from agent_reach.channels import web
from agent_reach.channels.instagram import InstagramChannel
from agent_reach.channels.web import WebChannel
from agent_reach.channels.youtube import YouTubeChannel
from agent_reach.runtime import cli, public_ytdlp, state
from agent_reach.runtime.dispatch import run_action
from agent_reach.runtime.result import RATE_LIMITED, ReachError, make_item
from agent_reach.runtime.run import CommandFailed

URL = "https://videos.example.com/watch/42"
INFO = {"id": "42", "title": "A talk", "uploader": "Ada", "upload_date": "20261224", "duration": 61,
        "extractor": "generic", "description": "About it", "vcodec": "h264"}


@pytest.fixture
def ytdlp(monkeypatch):
    """Record yt-dlp calls; answer the info call with INFO."""
    calls = []

    def fake(argv, *, timeout, label=None, **_):
        calls.append(argv)
        return json.dumps(INFO) + "\n"

    monkeypatch.setattr(web, "run_cmd", fake)
    return calls


def _fail(monkeypatch, stderr):
    def fake(argv, **_):
        raise CommandFailed("UPSTREAM_BROKEN", f"yt-dlp exited 1: {stderr}", stderr)

    monkeypatch.setattr(web, "run_cmd", fake)


def _run(action="transcribe", target=URL):
    return run_action(WebChannel(), action, {"target": target}, timeout=30)


# ── what comes back ──


def test_transcribe_returns_words_and_details(ytdlp, monkeypatch):
    monkeypatch.setattr(w, "transcribe_url", lambda url, *, run_ytdlp, timeout: "hello there")
    out = _run()
    item = out["items"][0]
    assert out["ok"] and out["backend"] == "whisper"
    assert (item["title"], item["author"], item["published_at"], item["text"]) == (
        "A talk", "Ada", "2026-12-24", "hello there")
    assert item["raw"]["description"] == "About it"


def test_watch_returns_words_and_frames(ytdlp, monkeypatch, tmp_path):
    seen = {}

    def fake(url, *, run_ytdlp, speech, timeout, every):
        seen.update(url=url, every=every, speech=speech)
        return w.Watched(tmp_path, 61.0, every, 7, [tmp_path / "sheet_01.jpg"], "hello", "whisper", None)

    monkeypatch.setattr(w, "watch", fake)
    out = _run("watch")
    assert out["ok"] and out["items"][0]["raw"]["frames"] == 7
    assert out["items"][0]["raw"]["video_kept"] is False
    assert seen == {"url": URL, "every": 10, "speech": w.whisper_speech}


def test_every_call_is_logged_out_guarded_and_takes_one_video(ytdlp, monkeypatch):
    monkeypatch.setattr(w, "transcribe_url", lambda url, *, run_ytdlp, timeout: run_ytdlp(["-f", "ba", "--", url], 5))
    assert _run()["ok"]
    assert len(ytdlp) == 2
    for argv in ytdlp:
        assert argv[:3] == [sys.executable, "-m", "agent_reach.runtime.public_ytdlp"]
        assert {"--ignore-config", "--no-cookies", "--no-cookies-from-browser"} <= set(argv)
        assert argv[argv.index("--playlist-items") + 1] == "1"
        assert argv[-2:] == ["--", URL]


def test_sound_only_and_live_links_say_so(monkeypatch):
    monkeypatch.setattr(web, "run_cmd", lambda argv, **_: json.dumps({**INFO, "vcodec": "none"}))
    err = _run("watch")["error"]
    assert err["code"] == "BAD_INPUT" and "sound but no picture" in err["message"]
    assert URL not in err["hint"], "a link must not end up inside a suggested command"
    monkeypatch.setattr(web, "run_cmd", lambda argv, **_: json.dumps({**INFO, "is_live": True}))
    assert "live stream" in _run()["error"]["message"]


def test_no_whisper_is_a_setup_problem(ytdlp, monkeypatch):
    def none(*_a, **_k):
        raise tr.NoProviderConfigured("none")

    monkeypatch.setattr(w, "transcribe_url", none)
    assert _run()["error"]["code"] == "NEED_SETUP"


# ── errors ──


@pytest.mark.parametrize("stderr, code, words", [
    ("ERROR: Unsupported URL: https://example.com/", "NOT_FOUND", "no video"),
    ("ERROR: [twitter] 20: No video could be found in this tweet", "NOT_FOUND", "no video"),
    ("ERROR: [generic] x: Unable to download webpage: HTTP Error 404: Not Found", "NOT_FOUND", "no video"),
    ("ERROR: [vimeo] 1: The web client only works when logged-in. Use --cookies", "UPSTREAM_BROKEN", "without a login"),
    ("ERROR: [x] 1: This video is DRM protected", "BAD_INPUT", "DRM"),
    ("ERROR: The requested site is known to use DRM protection. It will NOT be supported.", "BAD_INPUT", "DRM"),
    ("ERROR: [x] 1: HTTP Error 429: Too Many Requests", RATE_LIMITED, "limiting"),
    ("ERROR: [x] 1: Sign in to confirm you're not a bot. Use --cookies", "PLATFORM_BLOCKED", "human check"),
    (f"ERROR: [generic] x: <urlopen error [Errno 8] {public_ytdlp.BLOCKED}>", "BAD_INPUT", "private network"),
    ("ERROR: [CloudflareStream] 31c9: Unable to download JSON: HTTP Error 404: Not Found", "NOT_FOUND", "no video"),
    ("ERROR: [generic] x: Got HTTP Error 403 caused by Cloudflare anti-bot challenge; try", "PLATFORM_BLOCKED", "human check"),
    ("ERROR: Unsupported URL: https://other.example/captcha-page", "NOT_FOUND", "no video"),
    ("ERROR: [x] 1: No video formats found!; please report this issue", "UPSTREAM_BROKEN", "could not be opened"),
    ("ERROR: [vimeo] 1: This video is protected by a password, use the --video-password option", "BAD_INPUT", "password"),
    ("ERROR: [x] 1: This video is not available from your location due to geo restriction", "UPSTREAM_BROKEN", "country"),
    ("ERROR: [Weverse] 1: This video is DRM-protected", "BAD_INPUT", "DRM"),
    ("ERROR: unable to write data: [Errno 27] File too large", "BAD_INPUT", "512 MiB"),
    (f"ERROR: {public_ytdlp.EXTERNAL}", "BAD_INPUT", "not supported"),
    ("ERROR: [x] 1: something new", "UPSTREAM_BROKEN", "something new"),
])
def test_failures_are_explained(monkeypatch, stderr, code, words):
    _fail(monkeypatch, stderr)
    err = _run()["error"]
    assert err["code"] == code and words in err["message"], err


def test_words_inside_the_link_do_not_decide_the_error(monkeypatch):
    link = "https://example.com/captcha-login-required-drm-protect"
    _fail(monkeypatch, f"ERROR: Unsupported URL: {link}")
    assert _run(target=link)["error"]["code"] == "NOT_FOUND"


@pytest.mark.parametrize("stderr", [
    "ERROR: HTTP Error 429: Too Many Requests", "ERROR: [x] 1: something new"])
def test_one_site_failing_does_not_pause_the_others(monkeypatch, stderr):
    _fail(monkeypatch, stderr)
    assert not _run()["ok"]
    saved = state.load()
    assert "web" not in saved.get("cooldowns", {}) and not saved.get("backend_health", {}).get("web")
    monkeypatch.setattr(web, "run_cmd", lambda argv, **_: json.dumps(INFO))
    monkeypatch.setattr(w, "transcribe_url", lambda *a, **k: "fine")
    assert _run(target="https://other.example.org/v/1")["ok"]


def test_a_web_search_limit_does_not_block_videos(ytdlp, monkeypatch):
    state.mutate(lambda saved: saved.setdefault("cooldowns", {}).__setitem__(
        "web", {"code": RATE_LIMITED, "message": "limited", "at": state.now()}))
    monkeypatch.setattr(w, "transcribe_url", lambda *a, **k: "fine")
    assert _run()["ok"]
    assert run_action(WebChannel(), "search", {"query": "x"})["error"]["code"] == RATE_LIMITED


# ── private addresses ──


@pytest.mark.parametrize("target", [
    "http://127.0.0.1/", "http://localhost:3000/", "http://192.168.1.1/a.mp4", "http://[::1]/", "file:///etc/passwd",
    "ftp://example.com/a.mp4", "https://user:pw@example.com/v", "http://169.254.169.254/latest"])
def test_private_links_never_reach_the_downloader(ytdlp, target):
    assert _run(target=target)["error"]["code"] == "BAD_INPUT"
    assert ytdlp == []


@pytest.mark.parametrize("address, public", [
    ("93.184.215.14", True), ("2606:4700::1111", True), ("198.18.0.7", True),
    ("127.0.0.1", False), ("10.0.0.5", False), ("192.168.1.1", False), ("169.254.169.254", False),
    ("0.0.0.0", False), ("::1", False), ("fe80::1%en0", False), ("fd00::1", False), ("::ffff:127.0.0.1", False),
    ("64:ff9b::7f00:1", False), ("64:ff9b::5db8:d70e", True), ("2002:7f00:1::", False),
    ("::127.0.0.1", False), ("::ffff:0:127.0.0.1", False), ("fec0::1", False), ("224.0.0.1", False), ("ff0e::1", False)])
def test_which_addresses_count_as_public(address, public):
    assert public_ytdlp._is_public(address) is public


def _guarded(monkeypatch, answers, proxies=None):
    monkeypatch.setattr(public_ytdlp.urllib.request, "getproxies", lambda: proxies or {})
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, *a, **k: [(2, 1, 6, "", (ip, 80)) for ip in answers])
    public_ytdlp.guard()
    return socket.getaddrinfo


def test_a_public_name_with_any_private_address_is_blocked(monkeypatch):
    with pytest.raises(socket.gaierror, match="private network"):
        _guarded(monkeypatch, ["93.184.215.14", "127.0.0.1"])("example.com", 80)


def test_public_names_and_the_users_own_proxy_still_connect(monkeypatch):
    assert _guarded(monkeypatch, ["93.184.215.14"])("example.com", 80)
    lookup = _guarded(monkeypatch, ["127.0.0.1"], {"https": "http://localhost:7890"})
    assert lookup("localhost", 7890)
    for host, port in (("other.example", 7890), ("localhost", 3000)):
        with pytest.raises(socket.gaierror):
            lookup(host, port)


@pytest.mark.parametrize("no_proxy", ["[::1]", "127.0.0.1", "localhost,127.0.0.1"])
def test_proxy_exceptions_neither_break_nor_open_the_guard(monkeypatch, no_proxy):
    lookup = _guarded(monkeypatch, ["127.0.0.1"], {"no": no_proxy})
    with pytest.raises(socket.gaierror):
        lookup("127.0.0.1", 80)


def test_the_real_downloader_never_reaches_a_local_server(tmp_path):
    """yt-dlp itself, unmocked: a server on this computer must see no request."""
    hits = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.end_headers()

        do_HEAD = do_GET

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    link = f"http://127.0.0.1:{server.server_port}/a.mp4"
    argv = ["--ignore-config", "--dump-json", "--skip-download", "--", link]
    try:
        def run(module):
            return subprocess.run([sys.executable, "-m", module, *argv], cwd=tmp_path, timeout=60,
                                  capture_output=True, text=True)

        blocked = run("agent_reach.runtime.public_ytdlp")
        assert blocked.returncode != 0 and public_ytdlp.BLOCKED in blocked.stderr and hits == []
        run("yt_dlp")
        assert hits, "the server must be reachable without the guard, or this test proves nothing"
    finally:
        server.shutdown()


#: Runs the guarded yt-dlp with video.example.com standing in for a public site served from this computer.
_POSING_AS_PUBLIC = """
import socket
from agent_reach.runtime import public_ytdlp
real = socket.getaddrinfo
public_ytdlp.guard()
guarded = socket.getaddrinfo
socket.getaddrinfo = lambda host, *a, **k: (
    real("127.0.0.1", *a, **k) if host == "video.example.com" else guarded(host, *a, **k))
import yt_dlp
public_ytdlp.no_outside_downloaders()
yt_dlp.main()
"""
_ENCRYPTED_STREAM = """#EXTM3U
#EXT-X-TARGETDURATION:4
#EXT-X-KEY:METHOD=SAMPLE-AES,URI="key.bin"
#EXTINF:4,
part.ts
#EXT-X-ENDLIST
"""


@pytest.fixture
def public_site(tmp_path):
    """(run yt-dlp on a path of the site, paths requested so far)"""
    hits = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            if self.path.startswith("/go"):
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/private.mp4")
                self.end_headers()
                return
            body = _ENCRYPTED_STREAM.encode() if self.path.endswith(".m3u8") else b"x" * 64
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl" if body[:1] == b"#" else "video/mp4")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command == "GET":
                self.wfile.write(body)

        do_HEAD = do_GET

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def run(path):
        link = f"http://video.example.com:{server.server_port}{path}"
        return subprocess.run(
            [sys.executable, "-c", _POSING_AS_PUBLIC, *web._VIDEO_ARGS, "-o", str(tmp_path / "out.%(ext)s"), "--", link],
            cwd=tmp_path, timeout=60, capture_output=True, text=True)

    yield run, hits
    server.shutdown()


def test_the_stand_in_public_site_can_be_downloaded(public_site, tmp_path):
    run, hits = public_site
    done = run("/video.mp4")
    assert done.returncode == 0 and (tmp_path / "out.mp4").read_bytes() == b"x" * 64, done.stderr


def test_a_redirect_to_this_computer_is_blocked(public_site):
    run, hits = public_site
    done = run("/go.mp4")
    assert done.returncode != 0 and public_ytdlp.BLOCKED in done.stderr
    assert hits and "/private.mp4" not in hits


def test_streams_are_never_handed_to_another_program(public_site):
    """ffmpeg would connect by itself, past the address check."""
    run, hits = public_site
    done = run("/stream.m3u8")
    assert done.returncode != 0 and public_ytdlp.EXTERNAL in done.stderr
    assert "/part.ts" not in hits and "/key.bin" not in hits


@pytest.mark.parametrize("scheme", ["http_proxy", "https_proxy"])
def test_a_proxy_on_this_computer_does_not_open_its_other_ports(tmp_path, scheme):
    """The proxy's own address must stay reachable, but a redirect to another local port must not."""
    private_hits, proxy_hits = [], []

    def server(hits, reply):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                reply(self)

            do_HEAD = do_GET

            def log_message(self, *args):
                pass

        made = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=made.serve_forever, daemon=True).start()
        return made

    def ok(handler):
        handler.send_response(200)
        handler.end_headers()

    private = server(private_hits, ok)

    def redirect(handler):
        handler.send_response(302)
        handler.send_header("Location", f"http://127.0.0.1:{private.server_port}/admin")
        handler.end_headers()

    proxy = server(proxy_hits, redirect)
    env = {k: v for k, v in os.environ.items() if "proxy" not in k.lower()}
    env.update({"http_proxy": f"http://127.0.0.1:{proxy.server_port}", "no_proxy": "localhost,127.0.0.1,::1"})
    env[scheme] = f"http://127.0.0.1:{proxy.server_port}"
    try:
        done = subprocess.run(
            [sys.executable, "-m", public_ytdlp.__name__, *web._VIDEO_ARGS, "--dump-json", "--", "http://video.example.com/go.mp4"],
            cwd=tmp_path, env=env, timeout=60, capture_output=True, text=True)
    finally:
        proxy.shutdown()
        private.shutdown()
    assert proxy_hits, done.stderr
    assert private_hits == [] and public_ytdlp.BLOCKED in done.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no such limit")
def test_a_stricter_limit_already_in_place_is_kept(tmp_path):
    code = ("import resource; resource.setrlimit(resource.RLIMIT_FSIZE, (500, 500))\n"
            "from agent_reach.runtime import public_ytdlp; public_ytdlp.limit_file_size()\n"
            "print(resource.getrlimit(resource.RLIMIT_FSIZE))")
    done = subprocess.run([sys.executable, "-B", "-c", code], cwd=tmp_path, capture_output=True, text=True, timeout=30)
    assert done.stdout.strip() == "(500, 500)", done.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="checked after the download on Windows")
def test_a_file_that_hides_its_size_still_stops_at_the_limit(tmp_path):
    code = ("from agent_reach import watch; watch.MAX_VIDEO_BYTES = 1000\n"
            "from agent_reach.runtime import public_ytdlp; public_ytdlp.limit_file_size()\n"
            "open('big', 'wb', buffering=0).write(b'x' * 1000)\n"
            "open('big', 'ab', buffering=0).write(b'x')")
    done = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, capture_output=True, text=True, timeout=30)
    assert "File too large" in done.stderr and (tmp_path / "big").stat().st_size == 1000


def test_a_download_over_the_limit_is_refused_everywhere(tmp_path, monkeypatch):
    monkeypatch.setattr(w, "MAX_VIDEO_BYTES", 10)
    monkeypatch.setattr(tr, "_bin", lambda name: name)

    def big(args, _timeout):
        Path(args[args.index("-o") + 1].replace("%(ext)s", "mp4")).write_bytes(b"x" * 11)

    with pytest.raises(tr.TranscribeError, match="over the 512 MiB limit"):
        w._download(URL, tmp_path, "b", "video", big, 5)


# ── `watch <url>` and `transcribe <url>` ──


@pytest.mark.parametrize("link, channel", [
    ("https://www.youtube.com/watch?v=jNQXAC9IVRw", "youtube"), ("youtu.be/jNQXAC9IVRw", "youtube"),
    ("https://www.instagram.com/reel/abc/", "instagram"), ("https://x.com/a/status/1", "web"),
    ("https://www.bilibili.com/video/BV1xx411c7mD", "web"), (URL, "web"),
    ("https://youtube.com.evil.test/watch?v=jNQXAC9IVRw", "web")])
def test_watch_picks_the_channel_from_the_link(monkeypatch, capsys, link, channel):
    for cls in (YouTubeChannel, InstagramChannel, WebChannel):
        monkeypatch.setattr(cls, "_ytdlp_watch", lambda self, *, target, every, timeout: [
            make_item(url=target, text=f"{every}")])
    assert cli.main(["watch", link, "--every", "3"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["channel"] == channel and out["items"][0]["text"] == "3"


def test_transcribe_command_and_missing_link(monkeypatch, capsys):
    monkeypatch.setattr(WebChannel, "_whisper_transcribe", lambda self, *, target, timeout: [make_item(url=target)])
    assert cli.main(["transcribe", URL]) == 0
    assert json.loads(capsys.readouterr().out)["channel"] == "web"
    assert cli.main(["transcribe", "--timeout", "60", "https://x.com/a/status/1"]) == 0
    assert json.loads(capsys.readouterr().out)["items"][0]["url"] == "https://x.com/a/status/1"
    for args in (["transcribe", "--", URL], ["transcribe", "--timeout", "60", "--", URL], ["transcribe", "--timeout=60", URL]):
        assert cli.main(args) == 0, args
        assert json.loads(capsys.readouterr().out)["items"][0]["url"] == URL
    for args in (["watch"], ["transcribe", "--every", "3"]):
        assert cli.main(args) == 1
        assert json.loads(capsys.readouterr().out)["error"]["code"] == "BAD_INPUT"


def test_failure_leaves_no_media(monkeypatch):
    def fake(argv, **_):
        if "--dump-json" in argv:
            return json.dumps(INFO)
        Path(argv[argv.index("-o") + 1].replace("%(ext)s", "mp4.part")).write_bytes(b"x")
        raise CommandFailed("UPSTREAM_BROKEN", "yt-dlp exited 1", "ERROR: [x] 1: something new")

    monkeypatch.setattr(web, "run_cmd", fake)
    monkeypatch.setattr(tr, "_require", lambda *_: None)
    monkeypatch.setattr(tr, "_bin", lambda name: name)
    for action in ("watch", "transcribe"):
        with pytest.raises(ReachError):
            getattr(WebChannel(), "_ytdlp_watch" if action == "watch" else "_whisper_transcribe")(
                target=URL, timeout=30, **({"every": 5} if action == "watch" else {}))
    assert not [p for p in w.watch_root().rglob("*") if p.is_file()]
