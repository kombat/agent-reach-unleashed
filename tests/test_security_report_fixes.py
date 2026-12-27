"""Fixes from the 1.6.1 private security report."""

import os

import pytest

from agent_reach.channels import bilibili
from agent_reach.runtime import cdp, sessions
from agent_reach.runtime.result import ReachError

_real_json = cdp._json  # conftest stubs it for every test


@pytest.mark.parametrize("target", [
    "file:///etc/hosts#b23.tv/x",
    "http://127.0.0.1:8080/admin?b23.tv/x",
    "https://b23.tv.evil.example/x",
    "https://evil.example/b23.tv/x",
])
def test_b23_short_link_check_never_fetches_other_hosts(monkeypatch, target):
    opened = []
    monkeypatch.setattr(bilibili.urllib.request, "urlopen", lambda *a, **k: opened.append(a) or None)
    with pytest.raises(ReachError):
        bilibili._bvid(target, 1)
    assert opened == []


@pytest.mark.parametrize("target", ["b23.tv/abc", "https://b23.tv/abc"])
def test_b23_short_link_is_still_resolved(monkeypatch, target):
    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def geturl(self):
            return "https://www.bilibili.com/video/BV1xx411c7mD"

    seen = []
    monkeypatch.setattr(bilibili.urllib.request, "urlopen", lambda req, **k: seen.append(req.full_url) or Resp())
    assert bilibili._bvid(target, 1) == "BV1xx411c7mD"
    assert seen == ["https://b23.tv/abc"]


def test_bili_cli_cannot_import_browser_cookie3(tmp_path, monkeypatch):
    import subprocess
    import sys

    monkeypatch.setenv("HOME", str(tmp_path))
    env = sessions.session_env("bili-cli")
    probe = "import browser_cookie3"
    result = subprocess.run([sys.executable, "-c", probe], env={**os.environ, **env}, capture_output=True, text=True)
    assert result.returncode != 0 and "own browser cookies" in result.stderr
    assert "PYTHONPATH" not in sessions.session_env("other-tool")


def test_cdp_only_connects_to_our_loopback_port(monkeypatch):
    monkeypatch.setattr(cdp, "_json", lambda path: {"webSocketDebuggerUrl": "ws://10.0.0.9:9999/devtools/browser/x"})
    seen = []

    def fake_connect(addr, timeout):
        seen.append(addr)
        raise OSError("stop")

    monkeypatch.setattr(cdp.socket, "create_connection", fake_connect)
    assert cdp.call("Browser.getVersion") is None
    ours = cdp.urlparse(cdp.CDP_URL)
    assert seen == [(ours.hostname, ours.port)]


def test_debugging_port_replies_are_never_followed_to_another_port(monkeypatch):
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from agent_reach.runtime import onboarding

    reached = []

    class Elsewhere(BaseHTTPRequestHandler):
        def do_GET(self):
            reached.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"[]")

        def log_message(self, *args):
            pass

    other = HTTPServer(("127.0.0.1", 0), Elsewhere)

    class Redirects(Elsewhere):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{other.server_port}/stolen")
            self.end_headers()

    ours = HTTPServer(("127.0.0.1", 0), Redirects)
    for server in (other, ours):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{ours.server_port}"
    monkeypatch.setattr(onboarding, "cdp_url", lambda: url)
    monkeypatch.setattr(cdp, "CDP_URL", url)
    try:
        assert _real_json("/json/version") is None
        assert onboarding.cdp_status()["connected"] is False
    finally:
        for server in (other, ours):
            server.shutdown()
            server.server_close()
    assert reached == []
