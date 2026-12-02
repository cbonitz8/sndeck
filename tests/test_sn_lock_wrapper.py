"""snkit's sn-lock.sh is a thin wrapper: every command drives `sndeck lock`."""
import json
import os
import subprocess
import sys

import pytest

from conftest import _REAL_HOME
from sndeck import lock

SCRIPT = _REAL_HOME / "git stuff" / "snkit" / "skills" / "snwork" / "scripts" / "sn-lock.sh"

pytestmark = pytest.mark.skipif(not SCRIPT.exists(), reason="snkit checkout not found")


@pytest.fixture
def run(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "sndeck"
    shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m sndeck "$@"\n')
    shim.chmod(0o755)
    env = dict(os.environ, PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    def _run(*args):
        return subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True,
                              text=True, timeout=60)
    return _run


def test_acquire_and_release_drive_the_sndeck_lock(run):
    took = run("acquire", "--instance", "dev", "--holder", "w1", "--note", "ticket 4")
    assert took.returncode == 0, took.stderr
    meta = lock.read_meta("dev")
    assert (meta.holder, meta.note) == ("w1", "ticket 4")

    freed = run("release", "--instance", "dev", "--holder", "w1")
    assert freed.returncode == 0, freed.stderr
    assert lock.status("dev") is None


def test_status_names_the_holder(run):
    lock.acquire("dev", "w2", note="busy")
    shown = run("status", "--instance", "dev")
    assert shown.returncode == 0, shown.stderr
    assert "w2" in shown.stdout


def test_release_by_another_holder_refuses(run):
    lock.acquire("dev", "w2")
    refused = run("release", "--instance", "dev", "--holder", "w1")
    assert refused.returncode != 0
    assert lock.read_meta("dev").holder == "w2"


@pytest.mark.parametrize("args", [("steal",), ("release", "--force"),
                                  ("release", "--force", "--holder", "w1")])
def test_steal_and_forced_release_break_any_lock(run, args):
    lock.acquire("dev", "w2")
    broken = run(*args, "--instance", "dev")
    assert broken.returncode == 0, broken.stderr
    assert lock.status("dev") is None


def test_acquire_with_no_session_and_no_holder_fails(run):
    refused = run("acquire", "--instance", "dev")
    assert refused.returncode != 0
    assert "CLAUDE_CODE_SESSION_ID" in refused.stderr
    assert lock.status("dev") is None


def test_the_old_protocol_body_is_gone():
    text = SCRIPT.read_text()
    assert "mkdir" not in text and "rm -rf" not in text


def test_forced_release_keeps_json(run):
    lock.acquire("dev", "w2")
    broken = run("release", "--force", "--json", "--instance", "dev")
    assert broken.returncode == 0, broken.stderr
    assert json.loads(broken.stdout)


@pytest.mark.parametrize("args", [("status", "--holder", "w1", "--note", "x"),
                                  ("release", "--holder", "w2", "--note", "x", "--wait", "5")])
def test_flags_a_command_does_not_take_are_ignored(run, args):
    lock.acquire("dev", "w2")
    done = run(*args, "--instance", "dev")
    assert done.returncode == 0, done.stderr
