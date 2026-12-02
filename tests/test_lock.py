import os
from pathlib import Path

import pytest

from sndeck.lock import (DEFAULT_TTL, DEFAULT_WAIT, CorruptLockError, LockBusyError, LockMeta,
                         NoHolderError, NotHolderError, acquire, cross_call_holder, hold, lock_dir, lock_root,
                         parse_meta, process_holder, read_meta, release, status, steal)

FIXTURE = Path(__file__).parent / "fixtures" / "lock-meta"


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t
        self.slept = []

    def now(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += s


@pytest.fixture
def root(tmp_path, monkeypatch):
    r = tmp_path / "locks"
    monkeypatch.setenv("SN_LOCK_DIR", str(r))
    return r


@pytest.fixture
def clock():
    return Clock()


def _take(holder, clock, **kw):
    return acquire("dev", holder, now=clock.now, sleep=clock.sleep, **kw)


def test_defaults_match_the_spec():
    assert DEFAULT_TTL == 300
    assert DEFAULT_WAIT == 120


def test_lock_root_defaults_under_config(monkeypatch):
    monkeypatch.delenv("SN_LOCK_DIR", raising=False)
    assert lock_root() == Path(os.path.expanduser("~/.config/sn-updateset-locks"))


def test_lock_root_follows_env(root):
    assert lock_root() == root
    assert lock_dir("dev") == root / "dev.lock"


def test_acquire_free_lock_writes_meta(root, clock):
    took = _take("sess-a", clock, note="t 03", set_id="SET1")
    assert took is True
    meta = read_meta("dev")
    assert meta == LockMeta(holder="sess-a", epoch=1_000_000, instance="dev", ttl=300,
                            note="t 03", set="SET1", started=1_000_000)
    lines = (root / "dev.lock" / "meta").read_text().splitlines()
    assert [ln.split("=", 1)[0] for ln in lines] == [
        "holder", "epoch", "instance", "ttl", "note", "set", "started"]


def test_release_by_holder_frees_lock(root, clock):
    _take("sess-a", clock)
    assert release("dev", "sess-a") is True
    assert not (root / "dev.lock").exists()
    assert status("dev", now=clock.now) is None


def test_release_when_free_is_a_no_op(root):
    assert release("dev", "sess-a") is False


def test_release_by_other_holder_refuses_and_keeps_lock(root, clock):
    _take("sess-a", clock)
    with pytest.raises(NotHolderError, match="sess-a"):
        release("dev", "sess-b")
    assert read_meta("dev").holder == "sess-a"


def test_release_refuses_a_lock_dir_with_no_meta_but_steal_clears_it(root):
    (root / "dev.lock").mkdir(parents=True)
    with pytest.raises(NotHolderError, match="None"):
        release("dev", "sess-a")
    assert steal("dev") is True
    assert not (root / "dev.lock").exists()


def test_release_and_steal_leave_no_tombstones(root, clock):
    _take("sess-a", clock)
    release("dev", "sess-a")
    _take("sess-a", clock)
    steal("dev")
    assert list(root.iterdir()) == []


def test_status_reports_holder_age_and_staleness(root, clock):
    assert status("dev", now=clock.now) is None
    _take("sess-a", clock, note="n")
    clock.t += 30
    st = status("dev", now=clock.now)
    assert (st.meta.holder, st.age, st.stale) == ("sess-a", 30, False)
    clock.t += 300
    assert status("dev", now=clock.now).stale is True


def test_steal_clears_any_lock(root, clock):
    _take("sess-a", clock)
    assert steal("dev") is True
    assert not (root / "dev.lock").exists()
    assert steal("dev") is False


def test_busy_lock_waits_then_fails_naming_holder_and_note(root, clock):
    _take("sess-a", clock, note="vendor rep ops")
    with pytest.raises(LockBusyError) as err:
        _take("sess-b", clock, wait=10)
    assert "sess-a" in str(err.value)
    assert "vendor rep ops" in str(err.value)
    assert err.value.meta.holder == "sess-a"
    assert sum(clock.slept) >= 10
    assert read_meta("dev").holder == "sess-a"


def test_busy_lock_is_taken_once_freed_during_wait(root, clock):
    _take("sess-a", clock)
    real_sleep = clock.sleep

    def sleep_then_free(s):
        real_sleep(s)
        release("dev", "sess-a")
    took = acquire("dev", "sess-b", wait=10, now=clock.now, sleep=sleep_then_free)
    assert took is True
    assert read_meta("dev").holder == "sess-b"


def test_lock_past_ttl_is_broken_on_next_acquire(root, clock):
    _take("sess-a", clock, ttl=60)
    clock.t += 61
    assert _take("sess-b", clock, wait=0) is True
    assert read_meta("dev").holder == "sess-b"
    assert clock.slept == []


def test_staleness_uses_the_holders_ttl_not_the_callers(root, clock):
    _take("sess-a", clock, ttl=600)
    clock.t += 400
    with pytest.raises(LockBusyError):
        _take("sess-b", clock, wait=0, ttl=60)


def test_stale_lock_that_cannot_be_removed_raises_instead_of_spinning(root, clock, monkeypatch):
    _take("sess-a", clock, ttl=60)
    clock.t += 61

    def refuse(*a):
        raise PermissionError("read-only lock root")
    monkeypatch.setattr(os, "rename", refuse)
    with pytest.raises(PermissionError):
        _take("sess-b", clock, wait=0)


def test_lock_dir_without_meta_is_stale_by_its_mtime(root, clock):
    d = root / "dev.lock"
    d.mkdir(parents=True)
    os.utime(d, (clock.t - 301, clock.t - 301))
    assert _take("sess-b", clock, wait=0) is True
    assert read_meta("dev").holder == "sess-b"


def test_reacquire_own_lock_refreshes_epoch_and_takes_nothing(root, clock):
    _take("sess-a", clock, note="outer", set_id="SET1")
    clock.t += 250
    assert _take("sess-a", clock, wait=0) is False
    meta = read_meta("dev")
    assert meta.epoch == 1_000_250
    assert (meta.note, meta.set, meta.started) == ("outer", "SET1", 1_000_000)
    clock.t += 250
    assert status("dev", now=clock.now).stale is False


def test_reacquire_own_lock_with_the_same_set_passes(root, clock):
    _take("sess-a", clock, set_id="SET1")
    assert _take("sess-a", clock, set_id="SET1", wait=0) is False


def test_reacquire_own_lock_for_a_different_set_fails_and_keeps_the_hold(root, clock):
    _take("sess-a", clock, set_id="SET1")
    with pytest.raises(LockBusyError, match="SET1"):
        _take("sess-a", clock, set_id="SET2", wait=0)
    assert read_meta("dev").set == "SET1"


def test_inner_hold_exit_leaves_outer_hold(root, clock):
    _take("sess-a", clock, note="outer")
    with hold("dev", "sess-a", now=clock.now, sleep=clock.sleep) as took:
        assert took is False
    assert read_meta("dev").holder == "sess-a"


def test_hold_releases_a_lock_it_took_even_on_throw(root, clock):
    with pytest.raises(RuntimeError):
        with hold("dev", "sess-a", now=clock.now, sleep=clock.sleep) as took:
            assert took is True
            raise RuntimeError("push blew up")
    assert not (root / "dev.lock").exists()


def test_hold_inner_throw_still_leaves_outer_hold(root, clock):
    _take("sess-a", clock)
    with pytest.raises(RuntimeError):
        with hold("dev", "sess-a", now=clock.now, sleep=clock.sleep):
            raise RuntimeError("inner")
    assert read_meta("dev").holder == "sess-a"


def test_hold_does_not_release_a_lock_stolen_from_it(root, clock):
    with hold("dev", "sess-a", now=clock.now, sleep=clock.sleep):
        steal("dev")
        _take("sess-b", clock)
    assert read_meta("dev").holder == "sess-b"


@pytest.mark.parametrize("holder", ["", " ", " sess-a ", "sess a", "sess\na"])
def test_acquire_and_release_refuse_an_unclean_holder(root, clock, holder):
    with pytest.raises(NoHolderError):
        _take(holder, clock)
    assert not (root / "dev.lock").exists()
    with pytest.raises(NoHolderError):
        release("dev", holder)


def test_acquire_without_a_set_reads_back_as_no_set(root, clock):
    _take("sess-a", clock)
    meta = read_meta("dev")
    assert (meta.set, meta.note) == (None, "")
    assert "set=" not in (root / "dev.lock" / "meta").read_text()


def test_malformed_number_in_meta_fails_loudly(root, clock):
    d = root / "dev.lock"
    d.mkdir(parents=True)
    (d / "meta").write_text("holder=w1-p3\nepoch=1764500000x\nttl=300\n")
    with pytest.raises(CorruptLockError, match="epoch"):
        status("dev", now=clock.now)
    with pytest.raises(CorruptLockError):
        _take("sess-b", clock, wait=0)


def test_cross_call_holder_prefers_explicit_then_session_id():
    assert cross_call_holder("me", {"CLAUDE_CODE_SESSION_ID": "sess"}) == "me"
    assert cross_call_holder(None, {"CLAUDE_CODE_SESSION_ID": "sess"}) == "sess"


@pytest.mark.parametrize("env", [{}, {"CLAUDE_CODE_SESSION_ID": ""},
                                 {"HERDR_PANE_ID": "w1-p2"}, {"USER": "caleb"}])
def test_cross_call_holder_without_session_id_or_holder_fails(env):
    with pytest.raises(NoHolderError):
        cross_call_holder(None, env)


def test_process_holder_is_pid_at_host():
    pid, host = process_holder().split("@", 1)
    assert pid == str(os.getpid())
    assert host


def test_reads_a_lock_written_by_the_shell_script(root, clock):
    d = root / "dev.lock"
    d.mkdir(parents=True)
    (d / "meta").write_text("holder=w1-p3\nepoch=999990\ninstance=dev\nttl=300\n"
                            "note=onboardList ops -> set c97b1e\n")
    meta = read_meta("dev")
    assert meta == LockMeta(holder="w1-p3", epoch=999_990, instance="dev", ttl=300,
                            note="onboardList ops -> set c97b1e", set=None, started=None)
    st = status("dev", now=clock.now)
    assert (st.age, st.stale) == (10, False)
    with pytest.raises(LockBusyError, match="w1-p3"):
        _take("sess-b", clock, wait=0)
    assert release("dev", "w1-p3") is True


def test_shared_sample_meta_parses():
    meta = parse_meta(FIXTURE.read_text())
    assert meta == LockMeta(holder="8f1c2a6e-3b4d-4e5f-9a0b-1c2d3e4f5a6b", epoch=1764500000,
                            instance="dev", ttl=300, note="parallel-runs 03 lock cli",
                            set="0b0d6aae477c1710daaa4511516d43ed", started=1764499990)


def test_note_newlines_cannot_forge_meta_fields(root, clock):
    _take("sess-a", clock, note="x\nholder=sess-evil")
    meta = read_meta("dev")
    assert meta.holder == "sess-a"
    assert "\n" not in meta.note


def test_instances_lock_independently(root, clock):
    _take("sess-a", clock)
    assert acquire("prod", "sess-b", now=clock.now, sleep=clock.sleep) is True
    assert read_meta("prod").instance == "prod"


def test_a_hold_inside_the_outer_holders_lock_joins_it_and_leaves_it(root, clock):
    _take("sess-a", clock, note="outer", set_id="SET1")
    clock.t += 100
    with hold("dev", "4242@host", outer="sess-a", set_id="SET1",
              now=clock.now, sleep=clock.sleep) as took:
        assert took is False
    meta = read_meta("dev")
    assert (meta.holder, meta.note, meta.epoch) == ("sess-a", "outer", 1_000_100)


def test_a_hold_with_an_outer_holder_takes_a_free_lock_as_itself(root, clock):
    with hold("dev", "4242@host", outer="sess-a", now=clock.now, sleep=clock.sleep) as took:
        assert took is True
        assert read_meta("dev").holder == "4242@host"
    assert status("dev") is None


def test_a_lock_with_no_holder_is_never_taken_as_your_own(root, clock):
    d = root / "dev.lock"
    d.mkdir(parents=True)
    (d / "meta").write_text(f"epoch={int(clock.t)}\nttl=300\n")
    with pytest.raises(LockBusyError):
        _take("sess-a", clock, wait=0)
