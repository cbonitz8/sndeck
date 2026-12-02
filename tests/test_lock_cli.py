import calendar
import json

import pytest

from sndeck import cli, lock
from sndeck.updatesets import CaptureWindowError, captures_since

INSTANCE = "dev"
HOLDER = "sess-1"
STARTED = calendar.timegm((2026, 11, 29, 12, 0, 0))
BEFORE = "2026-11-29 11:59:30"
AFTER = "2026-11-29 12:00:40"
SETS = {"S1": "parallel runs lock", "S2": "someone else's set"}


@pytest.fixture(autouse=True)
def lock_root(tmp_path, monkeypatch):
    root = tmp_path / "locks"
    monkeypatch.setenv("SN_LOCK_DIR", str(root))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", HOLDER)
    return root


def _row(set_id, *, created, updated, target="My BR"):
    return {"sys_created_on": {"value": created, "display_value": created},
            "sys_updated_on": {"value": updated, "display_value": updated},
            "type": {"value": "sys_script", "display_value": "Business Rule"},
            "target_name": {"value": target, "display_value": target},
            "update_set": {"value": set_id, "display_value": SETS[set_id]}}


class FakeClient:
    def __init__(self, xml_rows=(), sets=SETS, fail_on=None, skew=0.0, on_query=None):
        self.xml_rows = list(xml_rows)
        self.skew = skew
        self.on_query = on_query
        self.sets = sets
        self.fail_on = fail_on
        self.queries = []
        self.resets = 0

    def reset_session(self):
        self.resets += 1

    def clock_skew(self):
        return self.skew

    def query(self, table, *, query=None, fields=None, display_value="false",
              limit=None, offset=None):
        self.queries.append((table, query))
        if self.on_query is not None:
            self.on_query(table)
        if table == self.fail_on:
            raise RuntimeError(f"{table} query failed")
        if table == "sys_user":
            return [{"sys_id": "U1", "user_name": "cbonitz"}]
        if table == "sys_update_set":
            return [{"sys_id": {"value": sid}, "name": {"value": name, "display_value": name},
                     "state": {"value": "in progress", "display_value": "In progress"},
                     "application": {"value": "global", "display_value": "Global"}}
                    for sid, name in self.sets.items() if sid in query]
        if table == "sys_update_xml":
            return self.xml_rows
        return []


@pytest.fixture
def switches(monkeypatch):
    calls = []

    def fake_switch(client, set_id):
        calls.append(set_id)
        return True
    monkeypatch.setattr(cli, "switch_current_set", fake_switch)
    return calls


def _held(set_id="S1", holder=HOLDER):
    lock.acquire(INSTANCE, holder, note="t", set_id=set_id, now=lambda: STARTED)


def _acquire(client, **kw):
    args = dict(set_id="S1", holder=None, note="ticket 03", wait=0, ttl=300, as_json=True)
    args.update(kw)
    return cli.cmd_lock_acquire(lambda: client, INSTANCE, **args)


def _release(client, **kw):
    args = dict(holder=None, as_json=True)
    args.update(kw)
    return cli.cmd_lock_release(lambda: client, INSTANCE, **args)


def test_acquire_with_set_switches_through_the_one_switch_path(switches, capsys):
    client = FakeClient()
    assert _acquire(client) == 0
    assert switches == ["S1"]
    assert client.resets == 1
    meta = lock.read_meta(INSTANCE)
    assert (meta.holder, meta.set, meta.note) == (HOLDER, "S1", "ticket 03")
    assert meta.started is not None
    out = json.loads(capsys.readouterr().out)
    assert out["took"] is True and out["holder"] == HOLDER
    assert out["set"] == {"sys_id": "S1", "name": SETS["S1"]}


def test_acquire_unknown_set_fails_and_takes_nothing(switches, capsys):
    assert _acquire(FakeClient(), set_id="NOPE") == 1
    assert switches == []
    assert lock.status(INSTANCE) is None
    assert "NOPE" in json.loads(capsys.readouterr().err)["error"]


def test_acquire_frees_the_lock_when_the_switch_fails(monkeypatch, capsys):
    monkeypatch.setattr(cli, "switch_current_set", lambda c, s: False)
    assert _acquire(FakeClient(), as_json=False) == 1
    assert lock.status(INSTANCE) is None
    assert "sndeck:" in capsys.readouterr().err


def test_acquire_frees_the_lock_when_the_switch_throws(monkeypatch):
    def boom(client, set_id):
        raise RuntimeError("network down")
    monkeypatch.setattr(cli, "switch_current_set", boom)
    with pytest.raises(RuntimeError):
        _acquire(FakeClient())
    assert lock.status(INSTANCE) is None


def test_acquire_without_set_needs_no_client(switches):
    def no_client():
        raise AssertionError("acquire without --set must not connect")
    rc = cli.cmd_lock_acquire(no_client, INSTANCE, set_id=None, holder=None, note="",
                              wait=0, ttl=300, as_json=True)
    assert rc == 0
    assert switches == []
    assert lock.read_meta(INSTANCE).holder == HOLDER


def test_acquire_with_no_session_and_no_holder_fails(monkeypatch, switches, capsys):
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    assert _acquire(FakeClient()) == 1
    assert lock.status(INSTANCE) is None
    assert "CLAUDE_CODE_SESSION_ID" in capsys.readouterr().err


def test_acquire_busy_names_the_holder(switches, capsys):
    lock.acquire(INSTANCE, "other-session", note="t", set_id="S2")
    assert _acquire(FakeClient()) == 1
    assert "other-session" in capsys.readouterr().err
    assert switches == []


def test_reacquire_own_lock_keeps_the_hold_and_its_start(switches, capsys):
    _held()
    assert _acquire(FakeClient()) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["took"] is False
    meta = lock.read_meta(INSTANCE)
    assert meta.holder == HOLDER and meta.started == STARTED


def test_release_passes_when_every_row_is_in_the_intended_set(capsys):
    _held()
    client = FakeClient([_row("S1", created=AFTER, updated=AFTER)])
    assert _release(client) == 0
    assert lock.status(INSTANCE) is None
    out = json.loads(capsys.readouterr().out)
    assert out["released"] is True and out["checked"] == 1 and out["stray"] == []
    assert out["intended"] == {"sys_id": "S1", "name": SETS["S1"]}


def test_release_fails_naming_both_sets_and_still_frees_the_lock(capsys):
    _held()
    client = FakeClient([_row("S1", created=AFTER, updated=AFTER),
                         _row("S2", created=AFTER, updated=AFTER, target="Stray SI")])
    assert _release(client, as_json=False) == 1
    assert lock.status(INSTANCE) is None
    err = capsys.readouterr().err
    assert SETS["S1"] in err and SETS["S2"] in err and "Stray SI" in err


def test_release_catches_an_in_place_recapture():
    _held()
    client = FakeClient([_row("S2", created=BEFORE, updated=AFTER)])
    assert _release(client) == 1


def test_release_ignores_rows_recorded_before_the_start():
    _held()
    client = FakeClient([_row("S2", created=BEFORE, updated=BEFORE)])
    assert _release(client) == 0


def test_release_frees_the_lock_when_the_check_throws():
    _held()
    with pytest.raises(RuntimeError):
        _release(FakeClient(fail_on="sys_update_xml"))
    assert lock.status(INSTANCE) is None


def test_release_by_someone_else_keeps_the_lock(capsys):
    _held(holder="other-session")
    assert _release(FakeClient()) == 1
    assert lock.read_meta(INSTANCE).holder == "other-session"
    assert "other-session" in capsys.readouterr().err


def test_release_without_a_set_skips_the_check():
    lock.acquire(INSTANCE, HOLDER)

    def no_client():
        raise AssertionError("a lock with no set has no window to check")
    assert cli.cmd_lock_release(no_client, INSTANCE, holder=None, as_json=True) == 0
    assert lock.status(INSTANCE) is None


def test_release_of_a_free_lock_fails(capsys):
    assert _release(FakeClient()) == 1
    assert "not held" in capsys.readouterr().err


def test_captures_since_filters_on_update_time_for_this_user():
    client = FakeClient([_row("S1", created=BEFORE, updated=AFTER),
                         _row("S2", created=BEFORE, updated=BEFORE)])
    caps = captures_since(client, "cbonitz", STARTED, STARTED + 90)
    assert [c.set_id for c in caps] == ["S1"]
    table, query = client.queries[-1]
    assert table == "sys_update_xml"
    assert "sys_updated_by=cbonitz" in query
    assert "sys_updated_on>=javascript:gs.minutesAgoStart(3)" in query
    assert "sys_created_on" not in query


def test_status_free_and_held(capsys):
    assert cli.cmd_lock_status(INSTANCE, as_json=True) == 0
    assert json.loads(capsys.readouterr().out) == {"instance": INSTANCE, "held": False}
    _held()
    assert cli.cmd_lock_status(INSTANCE, as_json=True) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["held"] is True and out["holder"] == HOLDER and out["set"] == "S1"
    assert out["stale"] is True and out["started"] == STARTED


def test_status_human(capsys):
    _held()
    cli.cmd_lock_status(INSTANCE, as_json=False)
    out = capsys.readouterr().out
    assert HOLDER in out and "S1" in out and "stale" in out


def test_steal_breaks_any_hold(capsys):
    _held(holder="other-session")
    assert cli.cmd_lock_steal(INSTANCE, as_json=True) == 0
    assert lock.status(INSTANCE) is None
    assert json.loads(capsys.readouterr().out) == {"instance": INSTANCE, "stolen": True}


def test_dispatch_wires_lock_commands(switches, capsys):
    client = FakeClient()
    rc = cli.dispatch(["lock", "acquire", "--set", "S1", "--note", "n", "--wait", "0",
                       "--json"], client_factory=lambda name: client)
    assert rc == 0 and switches == ["S1"]
    capsys.readouterr()
    assert cli.dispatch(["lock", "status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["holder"] == HOLDER
    assert cli.dispatch(["lock", "release", "--json"],
                        client_factory=lambda name: client) == 0
    assert cli.dispatch(["lock", "steal"]) == 0


def test_release_uses_the_instance_clock_when_this_machine_runs_ahead():
    lock.acquire(INSTANCE, HOLDER, note="t", set_id="S1", now=lambda: STARTED + 30)
    client = FakeClient([_row("S2", created=AFTER, updated="2026-11-29 12:00:10")], skew=-30)
    assert _release(client) == 1


def test_release_json_miscapture_names_both_sets(capsys):
    _held()
    client = FakeClient([_row("S2", created=AFTER, updated=AFTER)])
    assert _release(client) == 1
    captured = capsys.readouterr()
    out = json.loads(captured.out)
    assert out["intended"]["name"] == SETS["S1"] and out["stray"][0]["set_id"] == "S2"
    error = json.loads(captured.err.splitlines()[-1])["error"]
    assert SETS["S1"] in error and SETS["S2"] in error


def test_release_reports_a_lock_lost_during_the_check(capsys):
    _held()

    def steal_and_retake(table):
        if table == "sys_update_xml":
            lock.steal(INSTANCE)
            lock.acquire(INSTANCE, "other-session")
    client = FakeClient([_row("S1", created=AFTER, updated=AFTER)], on_query=steal_and_retake)
    assert _release(client, as_json=False) == 1
    assert lock.read_meta(INSTANCE).holder == "other-session"
    assert "lost before release" in capsys.readouterr().err


def test_release_fails_loudly_when_the_window_is_full(capsys):
    _held()
    rows = [_row("S1", created=AFTER, updated=AFTER)] * 1000
    assert _release(FakeClient(rows), as_json=False) == 1
    assert lock.status(INSTANCE) is None
    assert "capture not checked" in capsys.readouterr().err


def test_release_with_a_set_but_no_start_fails_and_frees(capsys):
    lock_dir = lock.lock_dir(INSTANCE)
    lock_dir.mkdir(parents=True)
    (lock_dir / "meta").write_text(f"holder={HOLDER}\nset=S1\n")
    assert _release(FakeClient(), as_json=False) == 1
    assert lock.status(INSTANCE) is None
    assert "no start time" in capsys.readouterr().err


def test_captures_since_refuses_a_window_that_ends_before_it_starts():
    with pytest.raises(CaptureWindowError):
        captures_since(FakeClient(), "cbonitz", STARTED, STARTED - 5)


def test_reacquire_whose_switch_fails_keeps_the_hold_and_says_so(monkeypatch, capsys):
    _held()
    monkeypatch.setattr(cli, "switch_current_set", lambda c, s: False)
    assert _acquire(FakeClient(), as_json=False) == 1
    assert lock.read_meta(INSTANCE).holder == HOLDER
    assert "still held" in capsys.readouterr().err


def test_acquire_reports_a_lock_stolen_during_the_switch(monkeypatch, capsys):
    def switch_then_lose(client, set_id):
        lock.steal(INSTANCE)
        return True
    monkeypatch.setattr(cli, "switch_current_set", switch_then_lose)
    assert _acquire(FakeClient(), as_json=False) == 1
    assert "lost during acquire" in capsys.readouterr().err


def test_acquire_whose_switch_throws_after_a_steal_keeps_the_original_error(monkeypatch):
    def lose_then_throw(client, set_id):
        lock.steal(INSTANCE)
        lock.acquire(INSTANCE, "other-session")
        raise RuntimeError("network down")
    monkeypatch.setattr(cli, "switch_current_set", lose_then_throw)
    with pytest.raises(RuntimeError, match="network down"):
        _acquire(FakeClient())
    assert lock.read_meta(INSTANCE).holder == "other-session"


def test_status_json_keeps_the_instance_when_meta_is_missing(capsys):
    lock.lock_dir(INSTANCE).mkdir(parents=True)
    cli.cmd_lock_status(INSTANCE, as_json=True)
    assert json.loads(capsys.readouterr().out)["instance"] == INSTANCE


def test_lock_commands_ignore_a_bad_store_root(tmp_path):
    _held()
    bad_root = tmp_path / "dev"
    assert cli.check_store_root(str(bad_root), ["dev"]) is not None
    assert cli.dispatch(["lock", "steal", "--scratch", str(bad_root)]) == 0
    assert lock.status(INSTANCE) is None
