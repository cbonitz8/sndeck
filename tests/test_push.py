import json
import httpx
from sndeck.config import Instance
from sndeck.push import push_all, push_one
from sndeck.rest import TableClient
from sndeck.sync import PushPlan
from sndeck.updatesets import Capture
from sndeck.snapshot import is_dirty, read_meta_extra, write_meta_extra
from storekit import SET_A, make_copy, make_legacy

_INST = Instance("dev", "https://x.service-now.com", "cid",
                 "https://x.service-now.com/oauth_token.do", "cbonitz@x")

_P, _M, _S, _G = "P" * 32, "M" * 32, "S" * 32, "G" * 32


class _Tok:
    def access_token(self): return "AT"
    def invalidate(self): pass


def _client(routes):
    def handler(req):
        table = str(req.url.path).rsplit("/", 1)[-1]
        return httpx.Response(200, json={"result": routes(table, dict(req.url.params))})
    return TableClient(_INST, _Tok(), http=httpx.Client(transport=httpx.MockTransport(handler)))


def _set_row(sys_id, name, scope):
    return {"sys_id": {"value": sys_id}, "name": {"value": name, "display_value": name},
            "state": {"value": "in progress", "display_value": "In progress"},
            "application": {"value": scope, "display_value": scope}}


def _set_routes(sets, prefs):
    """sets: {sys_id: (name, raw scope)}; prefs: value every pref read returns."""
    def routes(table, params):
        q = params.get("sysparm_query", "")
        if table == "sys_user":
            return [{"sys_id": "U1", "user_name": "cbonitz"}]
        if table == "sys_user_preference":
            return [{"value": prefs}] if prefs is not None else []
        if table == "sys_update_set":
            return [_set_row(sid, n, sc) for sid, (n, sc) in sets.items() if sid in q]
        return []
    return routes


def _copy(tmp_path, sys_id, name, target):
    return make_copy(tmp_path, "dev", "sys_script", name, sys_id,
                     target_set={"sys_id": target, "name": "t"}, dirty=True)


def _stub_plan(monkeypatch, by_path):
    monkeypatch.setattr("sndeck.push.build_push_plan",
                        lambda c, path: PushPlan("sys_script", *by_path[str(path)],
                                                 [], [], False))


def _cap(set_id, set_name):
    return Capture("t", "Business Rule", "A", set_name, set_id)


def test_push_all_routes_same_scope_members_to_own_sets(tmp_path, monkeypatch):
    """Two Global copies targeting different sets: the single scope pointer must be
    aimed at each copy's OWN target set right before its push."""
    a, b = "a" * 32, "b" * 32
    fa, fb = _copy(tmp_path, a, "A", _P), _copy(tmp_path, b, "B", _M)
    client = _client(_set_routes({_P: ("phase 1", "global"), _M: ("member", "global")},
                                 "global"))
    _stub_plan(monkeypatch, {str(fa): (a, "A"), str(fb): (b, "B")})
    monkeypatch.setattr("sndeck.push.apply_push", lambda c, plan: None)
    align_calls, pointer_calls = [], []
    monkeypatch.setattr("sndeck.push.set_current_application",
                        lambda c, u, scope: align_calls.append(scope))
    monkeypatch.setattr("sndeck.push.set_scope_pointer",
                        lambda c, u, scope, sid: pointer_calls.append((scope, sid)))
    owners = {a: _P, b: _M}
    monkeypatch.setattr("sndeck.push.capture_for_record",
                        lambda c, t, s: _cap(owners[s], "owner"))

    outcomes = push_all(client, [fa, fb])

    assert [o.pushed for o in outcomes] == [True, True]
    assert pointer_calls == [("global", _P), ("global", _M)]
    assert align_calls == []
    assert all(o.capture_error is None for o in outcomes)


def test_push_one_reports_failure_reason(tmp_path, monkeypatch):
    a = "a" * 32
    fa = _copy(tmp_path, a, "A", _P)
    client = _client(_set_routes({_P: ("phase 1", "global")}, None))
    _stub_plan(monkeypatch, {str(fa): (a, "A")})
    monkeypatch.setattr("sndeck.push.set_scope_pointer", lambda *a, **k: None)
    monkeypatch.setattr("sndeck.push.set_current_application", lambda *a, **k: None)

    def boom(c, plan):
        raise RuntimeError("instance changed since pull")
    monkeypatch.setattr("sndeck.push.apply_push", boom)

    outcome = push_one(client, fa)
    assert outcome.pushed is False
    assert "instance changed" in outcome.reason
    assert outcome.name == "A"


def _scoped(tmp_path, monkeypatch, app_pref, events):
    """One copy targeting scoped set S (scope SCOPE9), with G a Global set."""
    a = "a" * 32
    fa = _copy(tmp_path, a, "A", _S)
    client = _client(_set_routes({_S: ("scoped set", "SCOPE9"),
                                  _G: ("global set", "global")}, app_pref))
    monkeypatch.setattr(client, "reset_session", lambda: events.append("reset"))
    _stub_plan(monkeypatch, {str(fa): (a, "A")})
    monkeypatch.setattr("sndeck.push.apply_push", lambda c, plan: events.append("put"))
    monkeypatch.setattr("sndeck.push.set_scope_pointer", lambda *a, **k: None)
    monkeypatch.setattr("sndeck.push.set_current_application",
                        lambda c, u, scope: events.append(f"app:{scope}"))
    return client, fa


def test_push_all_resets_server_session_after_changing_app(tmp_path, monkeypatch):
    """The open SN session keeps the scope it started in; a PUT in that session after
    PATCHing apps.current_app captures into the old scope's set."""
    events = []
    client, fa = _scoped(tmp_path, monkeypatch, "global", events)
    monkeypatch.setattr("sndeck.push.capture_for_record",
                        lambda c, t, s: _cap(_S, "scoped set"))

    [o] = push_all(client, [fa])

    assert events == ["app:SCOPE9", "reset", "put"]
    assert o.pushed and o.routed_scope == "SCOPE9" and o.capture_error is None


def test_push_all_keeps_session_when_app_already_aligned(tmp_path, monkeypatch):
    events = []
    client, fa = _scoped(tmp_path, monkeypatch, "SCOPE9", events)
    monkeypatch.setattr("sndeck.push.capture_for_record",
                        lambda c, t, s: _cap(_S, "scoped set"))

    [o] = push_all(client, [fa])

    assert events == ["put"]
    assert o.capture_error is None


def test_push_all_reports_miscapture_naming_both_sets(tmp_path, monkeypatch):
    client, fa = _scoped(tmp_path, monkeypatch, "SCOPE9", [])
    monkeypatch.setattr("sndeck.push.capture_for_record",
                        lambda c, t, s: _cap(_G, "global set"))

    [o] = push_all(client, [fa])

    assert o.pushed is True
    assert "global set" in o.capture_error and _G in o.capture_error
    assert "scoped set" in o.capture_error and _S in o.capture_error


def test_push_all_reports_missing_capture(tmp_path, monkeypatch):
    client, fa = _scoped(tmp_path, monkeypatch, "SCOPE9", [])
    monkeypatch.setattr("sndeck.push.capture_for_record", lambda c, t, s: None)

    [o] = push_all(client, [fa])

    assert o.pushed is True
    assert "no sys_update_xml" in o.capture_error and "scoped set" in o.capture_error


def test_push_all_resets_session_when_only_the_scope_pointer_moves(tmp_path, monkeypatch):
    """App already aligned, but the per-scope pointer moved: the open session would
    still route by the pointer it read at open, so the PUT needs a fresh session."""
    events = []
    client, fa = _scoped(tmp_path, monkeypatch, "SCOPE9", events)
    monkeypatch.setattr("sndeck.push.set_scope_pointer",
                        lambda c, u, scope, sid: events.append("pointer") or True)
    monkeypatch.setattr("sndeck.push.capture_for_record",
                        lambda c, t, s: _cap(_S, "scoped set"))

    [o] = push_all(client, [fa])

    assert events == ["pointer", "reset", "put"]
    assert o.routed_scope is None and o.capture_error is None


def test_push_all_resets_once_when_pointer_and_app_both_move(tmp_path, monkeypatch):
    events = []
    client, fa = _scoped(tmp_path, monkeypatch, "global", events)
    monkeypatch.setattr("sndeck.push.set_scope_pointer",
                        lambda c, u, scope, sid: events.append("pointer") or True)
    monkeypatch.setattr("sndeck.push.capture_for_record",
                        lambda c, t, s: _cap(_S, "scoped set"))

    push_all(client, [fa])

    assert events == ["pointer", "app:SCOPE9", "reset", "put"]


def test_push_refuses_copy_without_target_set(tmp_path, monkeypatch):
    fa = make_copy(tmp_path, "dev", "sys_script", "A", "a" * 32, target_set=None, dirty=True)
    client = _client(_set_routes({}, None))
    _stub_plan(monkeypatch, {str(fa): ("a" * 32, "A")})
    puts = []
    monkeypatch.setattr("sndeck.push.apply_push", lambda c, plan: puts.append(plan))

    [o] = push_all(client, [fa])

    assert not o.pushed and "no target update set" in o.reason and puts == []


def test_push_refuses_target_set_missing_on_instance(tmp_path, monkeypatch):
    fa = _copy(tmp_path, "a" * 32, "A", _P)
    client = _client(_set_routes({}, None))
    _stub_plan(monkeypatch, {str(fa): ("a" * 32, "A")})
    puts = []
    monkeypatch.setattr("sndeck.push.apply_push", lambda c, plan: puts.append(plan))

    [o] = push_all(client, [fa])

    assert not o.pushed and "not found on dev" in o.reason and puts == []


def _routes(state="in progress", application="global"):
    def routes(table, params):
        if table == "sys_update_set":
            return [{"sys_id": SET_A["sys_id"], "name": "Set A", "state": state,
                     "application": application}]
        if table == "sys_script":
            return [{"sys_id": "111", "name": "A", "script": "gs.info('x');"}]
        return []
    return routes


def test_push_refuses_ref_copy(tmp_path, sn_client):
    f = make_copy(tmp_path, "dev", "sys_script", "A", "111", kind="ref", dirty=True)
    [o] = push_all(sn_client(_routes()), [f])
    assert not o.pushed and "reference copies are never pushed" in o.reason


def test_push_refuses_shipped_target(tmp_path, sn_client):
    f = make_copy(tmp_path, "dev", "sys_script", "A", "111", dirty=True)
    [o] = push_all(sn_client(_routes("complete")), [f])
    assert not o.pushed and "sndeck retarget" in o.reason


def test_push_puts_local_edit(tmp_path, sn_client):
    f = make_copy(tmp_path, "dev", "sys_script", "A", "111", dirty=True)
    writes = []

    def write(method, table, sys_id, body):
        writes.append((method, table, sys_id, body))
        return {}
    [o] = push_all(sn_client(_routes(), write), [f])
    assert ("PUT", "sys_script", "111", {"script": "gs.info('x'); // EDITED"}) in writes


def test_push_refuses_target_set_without_application_scope(tmp_path, sn_client):
    f = make_copy(tmp_path, "dev", "sys_script", "A", "111", dirty=True)
    writes = []

    def write(method, table, sys_id, body):
        writes.append((method, table, sys_id, body))
        return {}
    [o] = push_all(sn_client(_routes(application=""), write), [f])
    assert not o.pushed and "has no application scope" in o.reason
    assert writes == []


def test_push_refuses_legacy_copy_without_store_metadata(tmp_path, sn_client):
    f = make_legacy(tmp_path, "sys_script", "A", "111", dirty=True)
    [o] = push_all(sn_client(_routes()), [f])
    assert not o.pushed and "sndeck migrate" in o.reason


def test_push_refuses_unknown_copy_kind(tmp_path, sn_client):
    f = make_copy(tmp_path, "dev", "sys_script", "A", "111", dirty=True)
    write_meta_extra(f, kind="weird")
    [o] = push_all(sn_client(_routes()), [f])
    assert not o.pushed and "unknown copy kind 'weird'" in o.reason


def test_push_refuses_malformed_target_set(tmp_path, sn_client):
    f = make_copy(tmp_path, "dev", "sys_script", "A", "111", dirty=True,
                  target_set={"sys_id": SET_A["sys_id"]})
    writes = []

    def write(method, table, sys_id, body):
        writes.append((method, table, sys_id, body))
        return {}
    [o] = push_all(sn_client(_routes(), write), [f])
    assert not o.pushed and "malformed target_set" in o.reason and writes == []


def _widget_copy(root, sid):
    """sp_widget edit copy: `script` edited locally, `client_script` clean at c0."""
    folder = make_copy(root, "dev", "sp_widget", "W", sid, script="s0")
    snap = {"sys_id": sid, "name": "W", "script": "s0", "client_script": "c0"}
    (folder / ".snapshot.json").write_text(json.dumps(snap))
    (folder / "script.js").write_text("s1")
    (folder / "client_script.js").write_text("c0")
    return folder


def test_push_rebaselines_multi_field_copy_whose_other_field_drifted(tmp_path, sn_client):
    """client_script drifted on the instance, script edited locally: the PUT carries
    script only, and the copy must come out clean with the live client_script."""
    sid = "w" * 32
    f = _widget_copy(tmp_path, sid)
    live = {"sys_id": sid, "name": "W", "script": "s0", "client_script": "c1"}

    def routes(table, params):
        if table == "sys_update_set":
            return _routes()(table, params)
        if table == "sp_widget":
            return [dict(live)]
        return []

    def write(method, table, sys_id, body):
        live.update(body)
        return {}
    [o] = push_all(sn_client(routes, write), [f])

    assert o.pushed and o.warning is None
    assert not is_dirty(f)
    assert (f / "client_script.js").read_text() == "c1"
    assert (f / "script.js").read_text() == "s1"
    extra = read_meta_extra(f)
    assert extra["instance"] == "dev" and extra["kind"] == "edit"
    assert extra["target_set"] == SET_A


def test_push_failed_rebaseline_is_still_a_push_with_a_warning(tmp_path, sn_client):
    f = make_copy(tmp_path, "dev", "sys_script", "A", "111", dirty=True)
    put_done = []

    def routes(table, params):
        if table == "sys_script" and put_done:
            raise RuntimeError("instance unreachable")
        return _routes()(table, params)

    def write(method, table, sys_id, body):
        put_done.append(body)
        return {}
    [o] = push_all(sn_client(routes, write), [f])

    assert put_done == [{"script": "gs.info('x'); // EDITED"}]
    assert o.pushed is True and o.reason is None
    assert "pushed, but could not re-baseline the local copy" in o.warning
    assert o.capture_error is not None and "no sys_update_xml capture" in o.capture_error


def test_push_refuses_copy_from_another_instance(tmp_path, sn_client):
    f = make_copy(tmp_path, "prod", "sys_script", "A", "111", dirty=True)
    writes = []

    def write(method, table, sys_id, body):
        writes.append((method, table, sys_id, body))
        return {}
    [o] = push_all(sn_client(_routes(), write), [f])
    assert not o.pushed and o.reason == "copy belongs to instance 'prod', not 'dev'"
    assert writes == []


def test_push_keeps_local_edit_the_instance_did_not_take(tmp_path, sn_client):
    """SN answers 200 but a field ACL or before-BR keeps the old value: the local edit
    must survive and the outcome must say which field did not land."""
    f = make_copy(tmp_path, "dev", "sys_script", "A", "111", dirty=True)

    def write(method, table, sys_id, body):
        return {}
    [o] = push_all(sn_client(_routes(), write), [f])

    assert o.pushed
    assert (f / "script.js").read_text() == "gs.info('x'); // EDITED"
    assert is_dirty(f)
    assert o.warning is not None and "script" in o.warning
    assert "did not take" in o.warning


from sndeck import lock
from sndeck.auth import AuthExpiredError


def _locked_pair(tmp_path, monkeypatch, *, on_build=None, on_put=None):
    """Two Global copies, A targeting _P and B targeting _M, with routing stubbed.
    on_build(name) runs as each plan is built (before the lock); on_put(name) as each
    record is PUT (inside the lock)."""
    a, b = "a" * 32, "b" * 32
    fa, fb = _copy(tmp_path, a, "A", _P), _copy(tmp_path, b, "B", _M)
    client = _client(_set_routes({_P: ("phase 1", "global"), _M: ("member", "global")},
                                 "global"))
    by_path = {str(fa): (a, "A"), str(fb): (b, "B")}

    def build(c, path):
        sys_id, name = by_path[str(path)]
        if on_build:
            on_build(name)
        return PushPlan("sys_script", sys_id, name, [], [], False)
    monkeypatch.setattr("sndeck.push.build_push_plan", build)

    def put(c, plan):
        if on_put:
            on_put(plan.name)
    monkeypatch.setattr("sndeck.push.apply_push", put)
    monkeypatch.setattr("sndeck.push.set_current_application", lambda *a, **k: None)
    monkeypatch.setattr("sndeck.push.set_scope_pointer", lambda *a, **k: None)
    owners = {a: _P, b: _M}
    monkeypatch.setattr("sndeck.push.capture_for_record",
                        lambda c, t, s: _cap(owners[s], "owner"))
    return client, [fa, fb]


def test_push_all_holds_the_lock_per_record_and_frees_it_between(tmp_path, monkeypatch):
    seen = []
    client, paths = _locked_pair(
        tmp_path, monkeypatch,
        on_build=lambda name: seen.append((name, "build", lock.read_meta("dev"))),
        on_put=lambda name: seen.append((name, "put", lock.read_meta("dev"))))

    outcomes = push_all(client, paths)

    assert all(o.pushed and o.capture_error is None for o in outcomes)
    held = {(name, step): meta for name, step, meta in seen}
    assert held[("A", "build")] is None and held[("B", "build")] is None
    assert held[("A", "put")].holder == lock.process_holder()
    assert held[("A", "put")].set == _P and held[("B", "put")].set == _M
    assert lock.status("dev") is None


def test_push_all_holds_the_lock_through_the_capture_check(tmp_path, monkeypatch):
    client, paths = _locked_pair(tmp_path, monkeypatch)
    during = []

    def capture(c, t, s):
        during.append(lock.read_meta("dev"))
        return _cap(_P, "owner")
    monkeypatch.setattr("sndeck.push.capture_for_record", capture)

    push_all(client, paths[:1])

    assert during[0] is not None and during[0].holder == lock.process_holder()


def test_push_all_frees_the_lock_when_a_push_throws(tmp_path, monkeypatch):
    def boom(name):
        raise RuntimeError("instance changed since pull")
    client, paths = _locked_pair(tmp_path, monkeypatch, on_put=boom)

    outcomes = push_all(client, paths)

    assert [o.pushed for o in outcomes] == [False, False]
    assert lock.status("dev") is None


def test_push_all_frees_the_lock_when_auth_expires_mid_record(tmp_path, monkeypatch):
    def expire(name):
        raise AuthExpiredError("token expired")
    client, paths = _locked_pair(tmp_path, monkeypatch, on_put=expire)

    try:
        push_all(client, paths)
    except AuthExpiredError:
        pass
    else:
        raise AssertionError("AuthExpiredError must propagate")
    assert lock.status("dev") is None


def test_push_inside_the_sessions_own_hold_passes_through_and_keeps_it(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-1")
    lock.acquire("dev", "sess-1", note="MCP writes", set_id=_P)
    holders = []
    client, paths = _locked_pair(
        tmp_path, monkeypatch, on_put=lambda name: holders.append(lock.read_meta("dev").holder))

    outcomes = push_all(client, paths[:1])

    assert outcomes[0].pushed and outcomes[0].reason is None
    assert holders == ["sess-1"]
    after = lock.read_meta("dev")
    assert after.holder == "sess-1" and after.note == "MCP writes"


def test_push_inside_the_sessions_hold_refuses_a_record_for_another_set(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-1")
    lock.acquire("dev", "sess-1", set_id=_P)
    client, paths = _locked_pair(tmp_path, monkeypatch)

    outcomes = push_all(client, paths)

    assert outcomes[0].pushed and not outcomes[1].pushed
    assert "sess-1" in outcomes[1].reason and _M in outcomes[1].reason
    assert lock.read_meta("dev").holder == "sess-1"


def test_a_busy_lock_fails_that_record_naming_the_holder_and_the_rest_still_try(
        tmp_path, monkeypatch):
    def build(name):
        if name == "A":
            lock.acquire("dev", "sess-other", note="ticket 9")
        else:
            lock.release("dev", "sess-other")
    client, paths = _locked_pair(tmp_path, monkeypatch, on_build=build)

    outcomes = push_all(client, paths, lock_wait=0)

    assert not outcomes[0].pushed and "sess-other" in outcomes[0].reason
    assert outcomes[1].pushed and outcomes[1].reason is None


def test_two_pushes_in_one_session_do_not_share_a_hold(tmp_path, monkeypatch):
    """Each push process holds as pid@host, never as the session id, so a second
    `sndeck push` from the same session waits for the first instead of joining it."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-1")
    first_push = "4242@elsewhere"
    lock.acquire("dev", first_push, note="sndeck push in session sess-1")
    client, paths = _locked_pair(tmp_path, monkeypatch)

    outcomes = push_all(client, paths[:1], lock_wait=0)

    assert not outcomes[0].pushed and first_push in outcomes[0].reason
    assert lock.read_meta("dev").holder == first_push


def test_a_push_names_its_session_in_the_lock_note(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-1")
    notes = []
    client, paths = _locked_pair(
        tmp_path, monkeypatch, on_put=lambda name: notes.append(lock.read_meta("dev")))

    push_all(client, paths[:1])

    assert notes[0].holder == lock.process_holder()
    assert "sess-1" in notes[0].note


def test_push_inside_a_set_less_session_hold_passes_through(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-1")
    lock.acquire("dev", "sess-1", note="sn-lock.sh acquire, no set")
    client, paths = _locked_pair(tmp_path, monkeypatch)

    outcomes = push_all(client, paths)

    assert [o.pushed for o in outcomes] == [True, True]
    after = lock.read_meta("dev")
    assert (after.holder, after.set) == ("sess-1", None)


def test_two_pushes_in_one_process_take_turns(tmp_path, monkeypatch):
    """The TUI's write worker is a thread Textual cannot cancel, so a second push-all can
    start while the first runs; both hold as the same pid@host."""
    import threading
    release_first = threading.Event()
    first_in = threading.Event()
    order = []

    def put(name):
        order.append(f"put:{name}")
        if name == "A":
            first_in.set()
            release_first.wait(5)
    client, paths = _locked_pair(tmp_path, monkeypatch, on_put=put)

    first = threading.Thread(target=push_all, args=(client, paths[:1]))
    first.start()
    assert first_in.wait(5)
    second = threading.Thread(target=push_all, args=(client, paths[1:]))
    second.start()
    second.join(0.5)
    blocked = second.is_alive()
    release_first.set()
    first.join(5)
    second.join(5)

    assert blocked
    assert order == ["put:A", "put:B"]
