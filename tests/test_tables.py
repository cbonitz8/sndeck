import json

import httpx
import pytest

from sndeck import cli, tables

INSTANCE = "dev"
NOW = "2026-11-30T05:00:00Z"


def _collection(name, attributes):
    return {"name": name, "attributes": attributes}


DICTIONARY = [
    _collection("sys_script", "no_table_trace=true,update_synch=true"),
    _collection("sp_widget", "update_synch=true,synch_attachments=true"),
    _collection("survey_master", "update_synch"),
    _collection("sysauto_script", "update_synch=false"),
    _collection("sys_portal_page", "update_synch=false,no_attachment=true"),
    _collection("sys_ui_list", "update_synch_custom=true"),
    _collection("wf_element_activity", "update_synch=false,update_synch_custom=true"),
    _collection("x_spaced", " update_synch = TRUE "),
    _collection("x_lookalike", "no_update_synch=true"),
]

TEAMS_RULES = [
    {"collection": "u_dealership", "script": "post('https://x.webhook.office.com/a')"},
    {"collection": "u_dealership", "script": "post('https://y.webhook.office.com/b')"},
    {"collection": "u_dealer_packet", "script": "post('https://prod-1.westus.logic.azure.com/w')"},
    {"collection": "u_flow", "script": "post('https://e.environment.api.powerplatform.com/w')"},
    {"collection": "u_rest_call", "script": "var r = new sn_ws.RESTMessageV2(); r.execute();"},
    {"collection": "u_by_property", "script": "doPost(gs.getProperty('x.teams.hook'));"},
    {"collection": "u_by_message", "script": "Notifier.send('Teams Alerts');"},
    {"collection": "u_by_function", "script": "Notifier.send('Packet Hook');"},
    {"collection": "u_quiet", "script": "current.u_note = 'nothing posted';"},
    {"collection": "u_inactive", "script": "post('https://z.webhook.office.com/c')",
     "active": False},
]

PROPERTIES = [
    {"name": "x.teams.hook", "value": "https://x.webhook.office.com/a"},
    {"name": "x.other", "value": "https://example.com"},
]

REST_MESSAGES = [
    {"name": "Teams Alerts", "rest_endpoint": "https://x.webhook.office.com/a"},
    {"name": "Weather", "rest_endpoint": "https://weather.example.com"},
]

REST_FUNCTIONS = [
    {"rest_message.name": "Packet Hook",
     "rest_endpoint": "https://prod-2.eastus.logic.azure.com/w"},
    {"rest_message.name": "Weather", "rest_endpoint": "https://weather.example.com/today"},
]

DB_OBJECTS = [{"name": name} for name in (
    "sys_script", "sp_widget", "sysauto_script", "u_dealership", "u_dealer_packet")]


def _like_terms(query):
    terms = []
    for part in query.split("^"):
        part = part[2:] if part.startswith("OR") else part
        field, sep, value = part.partition("LIKE")
        if sep:
            terms.append((field, value))
    return terms


def _matches(row, query):
    if "active=true" in query.split("^") and row.get("active") is False:
        return False
    terms = _like_terms(query)
    return not terms or any(value in row[field] for field, value in terms)


class FakeClient:
    def __init__(self, dictionary=DICTIONARY, rules=TEAMS_RULES, properties=PROPERTIES,
                 messages=REST_MESSAGES, functions=REST_FUNCTIONS, db_objects=DB_OBJECTS):
        self.dictionary = list(dictionary)
        self.tables = {"sys_script": list(rules), "sys_properties": list(properties),
                       "sys_rest_message": list(messages),
                       "sys_rest_message_fn": list(functions),
                       "sys_db_object": list(db_objects)}
        self.calls = []

    def _paged(self, rows, limit, offset):
        start = offset if offset is not None else 0
        return rows[start:start + limit] if limit is not None else rows[start:]

    def query(self, table, *, query=None, fields=None, display_value="false",
              limit=None, offset=None):
        self.calls.append((table, query, tuple(fields), limit, offset))
        if table == "sys_dictionary":
            return self._paged(self.dictionary, limit, offset)
        if table in self.tables:
            hits = [{f: row[f] for f in fields} for row in self.tables[table]
                    if _matches(row, query)]
            return self._paged(hits, limit, offset)
        raise AssertionError(f"unexpected read of {table}")

    def post(self, *a, **k):
        raise AssertionError("tables refresh must not write")

    patch = put = post


@pytest.fixture(autouse=True)
def state_dir(tmp_path, monkeypatch):
    root = tmp_path / "guard"
    monkeypatch.setenv(tables.STATE_DIR_ENV, str(root))
    return root


def test_parse_attributes_reads_keys_values_and_bare_keys():
    assert tables.parse_attributes("a=1, update_synch ,b=X") == {
        "a": "1", "update_synch": "true", "b": "X"}
    assert tables.parse_attributes("") == {}


@pytest.mark.parametrize("attributes,captured", [
    ("update_synch=true", True),
    ("update_synch", True),
    ("update_synch=TRUE", True),
    ("update_synch=false", False),
    ("update_synch_custom=true", True),
    ("update_synch=false,update_synch_custom=true", True),
    ("no_update_synch=true", False),
    ("", False),
])
def test_is_captured_follows_the_ticket_01_parse_rule(attributes, captured):
    assert tables.is_captured(tables.parse_attributes(attributes)) is captured


def test_build_lists_captured_known_and_teams_tables():
    client = FakeClient()
    result = tables.build(client, INSTANCE, now=lambda: NOW)
    assert result == {
        "instance": INSTANCE,
        "refreshed_at": NOW,
        "captured": ["sp_widget", "survey_master", "sys_choice", "sys_script", "sys_ui_list",
                     "sys_user_preference", "wf_element_activity", "x_spaced"],
        "known": ["sp_widget", "sys_script", "sysauto_script", "u_dealer_packet",
                  "u_dealership"],
        "teams_denied": ["u_by_function", "u_by_message", "u_by_property", "u_dealer_packet",
                         "u_dealership", "u_flow", "u_rest_call"],
    }


def test_build_reads_with_the_proved_and_widened_queries():
    client = FakeClient()
    tables.build(client, INSTANCE, now=lambda: NOW)
    hosts = "webhook.office.com^ORscriptLIKElogic.azure.com^ORscriptLIKEpowerplatform.com"
    queried = {(table, query, fields) for table, query, fields, _, _ in client.calls}
    assert queried == {
        ("sys_dictionary", "internal_type=collection^attributesLIKEupdate_synch^ORDERBYsys_id",
         ("name", "attributes")),
        ("sys_db_object", "ORDERBYsys_id", ("name",)),
        ("sys_script", f"active=true^scriptLIKE{hosts}^ORscriptLIKERESTMessageV2"
                       "^ORDERBYsys_id", ("collection",)),
        ("sys_properties", "valueLIKEwebhook.office.com^ORvalueLIKElogic.azure.com"
                           "^ORvalueLIKEpowerplatform.com^ORDERBYsys_id", ("name",)),
        ("sys_rest_message", "rest_endpointLIKEwebhook.office.com"
                             "^ORrest_endpointLIKElogic.azure.com"
                             "^ORrest_endpointLIKEpowerplatform.com^ORDERBYsys_id", ("name",)),
        ("sys_rest_message_fn", "rest_endpointLIKEwebhook.office.com"
                                "^ORrest_endpointLIKElogic.azure.com"
                                "^ORrest_endpointLIKEpowerplatform.com^ORDERBYsys_id",
         ("rest_message.name",)),
        ("sys_script", "active=true^scriptLIKEPacket Hook^ORscriptLIKETeams Alerts"
                       "^ORscriptLIKEx.teams.hook^ORDERBYsys_id", ("collection",)),
    }


def test_rules_naming_webhook_holders_are_read_in_chunks():
    names = [{"name": f"p{i:02d}", "value": "https://webhook.office.com/x"} for i in range(5)]
    rules = [{"collection": f"u_t{i}", "script": f"gs.getProperty('p{i:02d}')"}
             for i in range(5)]
    client = FakeClient(rules=rules, properties=names, messages=[], functions=[])
    result = tables.build(client, INSTANCE, now=lambda: NOW, names_per_query=2)
    assert result["teams_denied"] == ["u_t0", "u_t1", "u_t2", "u_t3", "u_t4"]
    holder_reads = {q for t, q, _, _, _ in client.calls
                    if t == "sys_script" and "p0" in q}
    assert len(holder_reads) == 3


def test_no_webhook_holders_means_no_holder_rule_read():
    client = FakeClient(properties=[], messages=[], functions=[])
    tables.build(client, INSTANCE, now=lambda: NOW)
    assert len({q for t, q, *_ in client.calls if t == "sys_script"}) == 1


def test_like_values_escape_the_query_separator():
    assert tables.like_any("script", ["a^b", "c"]) == "scriptLIKEa^^b^ORscriptLIKEc"


def test_build_pages_through_every_row():
    client = FakeClient()
    result = tables.build(client, INSTANCE, now=lambda: NOW, page_size=2)
    assert "x_spaced" in result["captured"]
    assert "u_dealer_packet" in result["teams_denied"]
    assert "u_dealership" in result["known"]
    offsets = [offset for table, _, _, _, offset in client.calls if table == "sys_dictionary"]
    assert offsets == [0, 2, 4, 6, 8, 10]


def test_a_short_page_does_not_end_the_read():
    class Trimmed(FakeClient):
        def query(self, table, **kw):
            rows = super().query(table, **kw)
            return rows[1:] if table == "sys_dictionary" and kw["offset"] == 0 else rows

    result = tables.build(Trimmed(), INSTANCE, now=lambda: NOW, page_size=4)
    assert "x_spaced" in result["captured"]


def test_empty_dictionary_result_keeps_only_the_platform_tables():
    result = tables.build(FakeClient(dictionary=[]), INSTANCE, now=lambda: NOW)
    assert result["captured"] == ["sys_choice", "sys_user_preference"]


def test_empty_teams_result_writes_an_empty_list():
    result = tables.build(FakeClient(rules=[]), INSTANCE, now=lambda: NOW)
    assert result["teams_denied"] == []


def test_empty_known_result_writes_an_empty_list():
    result = tables.build(FakeClient(db_objects=[]), INSTANCE, now=lambda: NOW)
    assert result["known"] == []


def test_refresh_writes_one_file_with_every_key(state_dir):
    path, data = tables.refresh(FakeClient(), INSTANCE, now=lambda: NOW)
    assert path == state_dir / tables.FILE_NAME
    written = json.loads(path.read_text())
    assert written == data
    assert set(written) == {"instance", "refreshed_at", "captured", "known", "teams_denied"}
    assert written["instance"] == INSTANCE and written["refreshed_at"] == NOW
    assert list(state_dir.iterdir()) == [path]


def test_refresh_replaces_an_older_file(state_dir):
    tables.refresh(FakeClient(rules=[]), INSTANCE, now=lambda: "old")
    tables.refresh(FakeClient(), INSTANCE, now=lambda: NOW)
    written = json.loads((state_dir / tables.FILE_NAME).read_text())
    assert written["refreshed_at"] == NOW and written["teams_denied"]


def test_a_failed_read_leaves_the_old_file_in_place(state_dir):
    tables.refresh(FakeClient(), INSTANCE, now=lambda: "old")

    class Broken(FakeClient):
        def query(self, table, **kw):
            if table == "sys_script":
                raise RuntimeError("sys_script read failed")
            return super().query(table, **kw)

    with pytest.raises(RuntimeError):
        tables.refresh(Broken(), INSTANCE, now=lambda: NOW)
    assert json.loads((state_dir / tables.FILE_NAME).read_text())["refreshed_at"] == "old"


def test_state_dir_defaults_under_home(monkeypatch, hermetic_home):
    monkeypatch.delenv(tables.STATE_DIR_ENV)
    assert tables.state_dir() == hermetic_home / ".claude" / "snkit" / "guard"


def test_dispatch_wires_tables_refresh(state_dir, capsys):
    client = FakeClient()
    rc = cli.dispatch(["tables", "refresh", "--instance", INSTANCE, "--json"],
                      client_factory=lambda name: client)
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["path"] == str(state_dir / tables.FILE_NAME)
    assert out["captured"] == 8 and out["known"] == 5 and out["teams_denied"] == 7
    assert out["instance"] == INSTANCE


def test_dispatch_reports_a_failed_read_as_an_error(state_dir, capsys):
    class Forbidden(FakeClient):
        def query(self, table, **kw):
            request = httpx.Request("GET", "https://x/api/now/table/sys_script")
            raise httpx.HTTPStatusError("403", request=request,
                                        response=httpx.Response(403, request=request))

    rc = cli.dispatch(["tables", "refresh", "--instance", INSTANCE, "--json"],
                      client_factory=lambda name: Forbidden())
    assert rc == 1
    assert "403" in json.loads(capsys.readouterr().err)["error"]
    assert not (state_dir / tables.FILE_NAME).exists()
