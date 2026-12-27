"""Download diagnostics and repeatable setup, without network access."""

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_reach import __version__
from agent_reach.runtime import tools
from agent_reach.runtime.result import TIMEOUT, ReachError


def _no_proxy(monkeypatch):
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(tools, "extend_path", lambda: None)


def test_package_version_matches_runtime_version():
    # The package metadata and --version must describe the same release.
    import re

    project = (Path(__file__).parents[1] / "pyproject.toml").read_text()
    assert re.search(r'^version = "([^"]+)"', project, re.MULTILINE).group(1) == __version__


def test_download_env_copies_system_proxy_for_both_install_stages(monkeypatch):
    _no_proxy(monkeypatch)
    monkeypatch.setattr(tools.urllib.request, "getproxies", lambda: {"https": "http://127.0.0.1:8899", "no": "localhost"})
    env = tools.install_env()
    assert env["HTTPS_PROXY"] == env["HTTP_PROXY"] == "http://127.0.0.1:8899"
    assert env["NO_PROXY"] == "localhost"
    assert "HTTPS_PROXY" not in os.environ


@pytest.mark.parametrize("key", ["https_proxy", "HTTP_PROXY", "ALL_PROXY"])
def test_explicit_proxy_is_kept_without_consulting_system(monkeypatch, key):
    _no_proxy(monkeypatch)
    monkeypatch.setenv(key, "http://127.0.0.1:7788")
    monkeypatch.setattr(tools.urllib.request, "getproxies", lambda: pytest.fail("explicit proxy must win"))
    env = tools.install_env()
    assert env["HTTPS_PROXY"] == env["HTTP_PROXY"] == "http://127.0.0.1:7788"


def test_pip_timeout_names_stage_and_redacts_proxy(monkeypatch):
    monkeypatch.setattr(tools, "_install_env", lambda: {"HTTPS_PROXY": "http://user:secret@127.0.0.1:7788"})

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])

    monkeypatch.setattr(tools.subprocess, "run", timeout)
    with pytest.raises(ReachError) as err:
        tools._run(["python", "-m", "pip"], timeout=1, stage="cloakbrowser:pip_packages")
    assert err.value.code == TIMEOUT
    assert "cloakbrowser:pip_packages" in err.value.message
    assert "configured proxy" in err.value.hint
    assert "secret" not in str(err.value) + err.value.hint


def test_install_failure_scrubs_upstream_url_credentials(monkeypatch):
    monkeypatch.setattr(tools, "_install_env", lambda: {})
    monkeypatch.setattr(tools.subprocess, "run", lambda *a, **kw: SimpleNamespace(
        returncode=1, stdout="", stderr="Could not connect to https://user:secret@example.com/download?token=abc"))
    with pytest.raises(ReachError) as err:
        tools._run(["pip", "install", "cloakbrowser"], stage="cloakbrowser:pip_packages")
    assert "secret" not in str(err.value)
    assert "token=abc" not in str(err.value)
    assert "direct network" in err.value.hint


def test_rerunning_pip_setup_preserves_partial_environment(monkeypatch, tmp_path):
    tool = tools.TOOLS["cloakbrowser"]
    monkeypatch.setattr(tools, "tool_dir", lambda name: tmp_path / name)
    venv = tmp_path / tool.name / "venv"
    py = venv / ("Scripts/python.exe" if tools._WIN else "bin/python")
    py.parent.mkdir(parents=True)
    py.write_text("already installed interpreter")
    marker = venv / "partially-installed-package"
    marker.write_text("keep")
    calls = []
    monkeypatch.setattr(tools, "_run", lambda argv, **kwargs: calls.append((argv, kwargs)) or "")
    tools._install_pip(tool)
    assert marker.read_text() == "keep"
    assert not any("venv" in argv for argv, _ in calls)
    assert calls[-1][0][:4] == [str(py), "-m", "pip", "install"]
    assert calls[-1][1]["stage"] == "cloakbrowser:pip_packages"
    assert "cloakbrowser==0.6.3" in calls[-1][0]


def test_opencli_uses_pristine_compatible_release_without_install_hooks(monkeypatch, tmp_path):
    from agent_reach.runtime import tools
    calls=[]
    monkeypatch.setattr(tools,"_npm_cmd",lambda:"npm")
    monkeypatch.setattr(tools,"_run",lambda argv,**kwargs:calls.append(argv) or "")
    tools._install_npm(tools.TOOLS["opencli"],global_prefix=tmp_path/"npm")
    assert "--ignore-scripts" in calls[0]
    assert calls[0][-1]=="@jackwener/opencli@1.8.7"
    assert not tools.allowed(tools.TOOLS["opencli"],"1.8.8")


@pytest.mark.skipif(tools._WIN, reason="Windows venvs copy the interpreter instead of linking it")
def test_private_tool_is_rebuilt_when_its_python_was_upgraded_away(monkeypatch, tmp_path):
    tool = tools.TOOLS["faster-whisper"]
    monkeypatch.setattr(tools, "tool_dir", lambda name: tmp_path / name)
    venv = tmp_path / tool.name / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python3.1").symlink_to(tmp_path / "removed" / "python3.1")
    (venv / "bin" / "python").symlink_to("python3.1")
    old_package = venv / "lib" / "python3.1" / "site-packages" / "old"
    old_package.mkdir(parents=True)
    installs = []

    def run(argv, **kwargs):
        if "venv" in argv:
            subprocess.run([*argv, "--without-pip"], check=True)
        elif "install" in argv:
            installs.append(argv)
        return ""

    monkeypatch.setattr(tools, "_run", run)
    tools._install_pip(tool)

    py = venv / "bin" / "python"
    assert subprocess.run([str(py), "-c", ""]).returncode == 0
    assert not old_package.exists()
    assert installs[0][0] == str(py)


def _pip_broken(monkeypatch, tmp_path, code="UPSTREAM_BROKEN"):
    """A private tool whose Python file exists but cannot load pip; returns (venv, calls)."""
    monkeypatch.setattr(tools, "tool_dir", lambda name: tmp_path / name)
    venv = tmp_path / "faster-whisper" / "venv"
    py = venv / ("Scripts/python.exe" if tools._WIN else "bin/python")
    py.parent.mkdir(parents=True)
    py.write_text("python")
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        if argv[1] == "-c":
            raise ReachError(code, "No module named pip")
        return ""

    monkeypatch.setattr(tools, "_run", run)
    return venv, calls


def test_private_tool_is_rebuilt_when_its_python_no_longer_loads_its_packages(monkeypatch, tmp_path):
    venv, calls = _pip_broken(monkeypatch, tmp_path)
    tools._install_pip(tools.TOOLS["faster-whisper"])
    assert calls[1][1:] == ["-m", "venv", "--clear", str(venv)]
    assert "install" in calls[2]


def test_a_slow_check_never_deletes_a_private_tool(monkeypatch, tmp_path):
    _venv, calls = _pip_broken(monkeypatch, tmp_path, code=TIMEOUT)
    with pytest.raises(ReachError):
        tools._install_pip(tools.TOOLS["faster-whisper"])
    assert not any("venv" in argv for argv in calls)


def test_rebuilding_never_empties_the_target_of_a_linked_folder(monkeypatch, tmp_path):
    venv, _calls = _pip_broken(monkeypatch, tmp_path)
    elsewhere = tmp_path / "elsewhere"
    venv.rename(elsewhere)
    try:
        venv.symlink_to(elsewhere, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation not available")
    tools._install_pip(tools.TOOLS["faster-whisper"])
    assert not venv.is_symlink()
    assert any(elsewhere.iterdir())


def test_bad_pip_settings_never_make_a_working_tool_look_broken(tmp_path):
    import sys

    venv = tmp_path / "venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True)
    py = venv / ("Scripts/python.exe" if tools._WIN else "bin/python")
    assert tools._venv_works(py) is False, "no pip at all"

    site = next(venv.glob("Lib/site-packages")) if tools._WIN else next(venv.glob("lib/python*/site-packages"))
    (site / "pip").mkdir()
    (site / "pip" / "__init__.py").write_text("")
    (site / "pip" / "__main__.py").write_text("raise SystemExit(3)  # pip with an invalid setting")
    assert tools._venv_works(py) is True
