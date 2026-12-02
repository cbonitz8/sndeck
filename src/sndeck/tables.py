from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Callable

STATE_DIR_ENV = "SNKIT_GUARD_STATE_DIR"
FILE_NAME = "tables.json"
CAPTURED_QUERY = "internal_type=collection^attributesLIKEupdate_synch^ORDERBYsys_id"
PLATFORM_CAPTURED = ("sys_choice", "sys_user_preference")
WEBHOOK_HOSTS = ("webhook.office.com", "logic.azure.com", "powerplatform.com")
REST_CALL = "RESTMessageV2"
KNOWN_QUERY = "ORDERBYsys_id"
WEBHOOK_HOLDERS = (("sys_properties", "value", "name"),
                   ("sys_rest_message", "rest_endpoint", "name"),
                   ("sys_rest_message_fn", "rest_endpoint", "rest_message.name"))
PAGE_SIZE = 500
NAMES_PER_QUERY = 20


def state_dir() -> Path:
    configured = os.environ.get(STATE_DIR_ENV)
    if configured:
        return Path(configured)
    return Path(os.path.expanduser("~/.claude/snkit/guard"))


def parse_attributes(text: str) -> dict[str, str]:
    parsed = {}
    for part in text.split(","):
        key, sep, value = part.partition("=")
        key = key.strip()
        if key:
            parsed[key] = value.strip() if sep else "true"
    return parsed


def is_captured(attributes: dict[str, str]) -> bool:
    if "update_synch_custom" in attributes:
        return True
    return "update_synch" in attributes and attributes["update_synch"].lower() == "true"


def like_any(field: str, values: list[str]) -> str:
    return "^OR".join(f"{field}LIKE{value.replace('^', '^^')}" for value in values)


def _rules_query(values: list[str]) -> str:
    return f"active=true^{like_any('script', values)}^ORDERBYsys_id"


def _all_rows(client, table: str, query: str, fields: list[str], page_size: int) -> list[dict]:
    rows: list[dict] = []
    offset = 0
    while True:
        page = client.query(table, query=query, fields=fields, limit=page_size, offset=offset)
        if not page:
            return rows
        rows.extend(page)
        offset += page_size


def _utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _webhook_holder_names(client, page_size: int) -> list[str]:
    names = set()
    for table, field, name_field in WEBHOOK_HOLDERS:
        query = f"{like_any(field, list(WEBHOOK_HOSTS))}^ORDERBYsys_id"
        names.update(row[name_field] for row in
                      _all_rows(client, table, query, [name_field], page_size)
                      if row[name_field])
    return sorted(names)


def _teams_denied(client, page_size: int, names_per_query: int) -> list[str]:
    queries = [_rules_query([*WEBHOOK_HOSTS, REST_CALL])]
    names = _webhook_holder_names(client, page_size)
    queries += [_rules_query(names[i:i + names_per_query])
                for i in range(0, len(names), names_per_query)]
    collections = set()
    for query in queries:
        collections.update(row["collection"] for row in
                           _all_rows(client, "sys_script", query, ["collection"], page_size))
    return sorted(collections)


def build(client, instance: str, *, now: Callable[[], str] = _utc_now,
          page_size: int = PAGE_SIZE, names_per_query: int = NAMES_PER_QUERY) -> dict:
    collections = _all_rows(client, "sys_dictionary", CAPTURED_QUERY, ["name", "attributes"],
                            page_size)
    captured = {row["name"] for row in collections
                if is_captured(parse_attributes(row["attributes"]))}
    captured.update(PLATFORM_CAPTURED)
    known = {row["name"] for row in
             _all_rows(client, "sys_db_object", KNOWN_QUERY, ["name"], page_size)}
    return {"instance": instance,
            "refreshed_at": now(),
            "captured": sorted(captured),
            "known": sorted(known),
            "teams_denied": _teams_denied(client, page_size, names_per_query)}


def _write_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def refresh(client, instance: str, *, now: Callable[[], str] = _utc_now,
            page_size: int = PAGE_SIZE) -> tuple[Path, dict]:
    data = build(client, instance, now=now, page_size=page_size)
    path = state_dir() / FILE_NAME
    _write_atomic(path, data)
    return path, data
