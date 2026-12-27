# -*- coding: utf-8 -*-
"""A run that another program stops must not leave its video behind."""

import signal
import subprocess
import sys
import time

import pytest

#: The real command, with a fake downloader that writes part of a video and then hangs.
_RUN = """
import signal, sys, time
# A background job starts with Ctrl-C ignored; a user's terminal does not.
signal.signal(signal.SIGINT, signal.default_int_handler)
from pathlib import Path
from agent_reach import cli, transcribe
from agent_reach.channels import web
from agent_reach.runtime import state

root = Path(sys.argv[1])
action = sys.argv[2]
state.root = lambda: root

def hang(argv, **_):
    if "--dump-json" in argv:
        return '{"id": "1", "vcodec": "h264"}'
    Path(argv[argv.index("-o") + 1].replace("%(ext)s", "mp4.part")).write_bytes(b"x")
    time.sleep(60)

web.run_cmd = hang
transcribe._require = lambda *_: None
transcribe._bin = lambda name: name
sys.argv = ["agent-reach-unleashed", action, "https://videos.example.com/1"]
cli.main()
"""


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no such signals")
@pytest.mark.parametrize("action", ["watch", "transcribe"])
@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP", "SIGINT"])
def test_a_stopped_run_leaves_no_video(tmp_path, name, action):
    root = tmp_path / "reach"
    root.mkdir()
    run = subprocess.Popen([sys.executable, "-c", _RUN, str(root), action],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.time() + 30
        while not list(root.rglob("*.part")):
            assert run.poll() is None and time.time() < deadline, run.communicate(timeout=5)
            time.sleep(0.02)
        run.send_signal(getattr(signal, name))
        run.communicate(timeout=15)
    finally:
        run.kill()
    assert not list(root.rglob("*.part")) and not list((root / "watch").iterdir())
    if name != "SIGINT":
        assert run.returncode == 128 + getattr(signal, name)


@pytest.mark.parametrize("command, handled", [("watch", True), ("youtube", True), ("update", False), ("setup", False)])
def test_installs_and_updates_are_not_cut_off(monkeypatch, command, handled):
    from agent_reach import cli
    from agent_reach.runtime import cli as unified
    from agent_reach.runtime import stopping

    called = []
    monkeypatch.setattr(stopping, "exit_cleanly_when_stopped", lambda: called.append(1))
    monkeypatch.setattr(unified, "main", lambda argv: 0)
    monkeypatch.setattr(sys, "argv", ["agent-reach-unleashed", command])
    with pytest.raises(SystemExit):
        cli.main()
    assert bool(called) is handled
