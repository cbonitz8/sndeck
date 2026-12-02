"""The update-set lock: one mkdir mutex per instance, shared with snkit's guard."""
from __future__ import annotations

import os
import shutil
import socket
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, fields, replace
from pathlib import Path
from typing import Callable, Iterator, Mapping

DEFAULT_TTL = 300
DEFAULT_WAIT = 120
POLL_SECONDS = 2
INT_FIELDS = {"epoch", "ttl", "started"}

Clock = Callable[[], float]
Sleep = Callable[[float], None]


class NoHolderError(Exception):
    pass


class NotHolderError(Exception):
    pass


class CorruptLockError(Exception):
    pass


class LockBusyError(Exception):
    def __init__(self, message: str, meta: "LockMeta"):
        super().__init__(message)
        self.meta = meta


@dataclass(frozen=True)
class LockMeta:
    holder: str | None
    epoch: int | None
    instance: str | None
    ttl: int | None
    note: str | None
    set: str | None
    started: int | None


META_FIELDS = tuple(f.name for f in fields(LockMeta))
EMPTY_META = LockMeta(**dict.fromkeys(META_FIELDS))


@dataclass(frozen=True)
class LockStatus:
    meta: LockMeta
    age: int
    stale: bool


def lock_root() -> Path:
    configured = os.environ.get("SN_LOCK_DIR")
    if configured:
        return Path(configured)
    return Path(os.path.expanduser("~/.config/sn-updateset-locks"))


def lock_dir(instance: str) -> Path:
    return lock_root() / f"{instance}.lock"


def process_holder() -> str:
    return f"{os.getpid()}@{socket.gethostname()}"


def cross_call_holder(explicit: str | None, env: Mapping[str, str]) -> str:
    if explicit:
        return explicit
    session = env.get("CLAUDE_CODE_SESSION_ID")
    if session:
        return session
    raise NoHolderError("a hold across calls needs CLAUDE_CODE_SESSION_ID or --holder")


def parse_meta(text: str) -> LockMeta:
    values: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep and key in META_FIELDS and key not in values:
            values[key] = value
    return LockMeta(**{key: _field(key, values.get(key)) for key in META_FIELDS})


def _field(key: str, raw: str | None):
    if raw is None or key not in INT_FIELDS:
        return raw
    if raw == "":
        return None
    try:
        return int(raw)
    except ValueError:
        raise CorruptLockError(f"lock meta {key}={raw!r} is not a whole number") from None


def format_meta(meta: LockMeta) -> str:
    lines = [f"{key}={_one_line(str(getattr(meta, key)))}"
             for key in META_FIELDS if getattr(meta, key) is not None]
    return "\n".join(lines) + "\n"


def _one_line(text: str) -> str:
    return " ".join(text.splitlines())


def _read_meta_in(directory: Path) -> LockMeta | None:
    try:
        return parse_meta((directory / "meta").read_text(encoding="utf-8"))
    except (FileNotFoundError, NotADirectoryError):
        return None


def read_meta(instance: str) -> LockMeta | None:
    return _read_meta_in(lock_dir(instance))


def _write_meta(directory: Path, meta: LockMeta) -> None:
    tmp = directory / f"meta.tmp.{os.getpid()}"
    tmp.write_text(format_meta(meta), encoding="utf-8")
    os.replace(tmp, directory / "meta")


def _status_of(directory: Path, now: Clock) -> LockStatus | None:
    try:
        mtime = directory.stat().st_mtime
    except FileNotFoundError:
        return None
    found = _read_meta_in(directory)
    meta = EMPTY_META if found is None else found
    since = int(mtime) if meta.epoch is None else meta.epoch
    ttl = DEFAULT_TTL if meta.ttl is None else meta.ttl
    age = int(now()) - since
    return LockStatus(meta, age, age > ttl)


def status(instance: str, *, now: Clock = time.time) -> LockStatus | None:
    return _status_of(lock_dir(instance), now)


def _remove(directory: Path) -> bool:
    tombstone = directory.with_name(f"{directory.name}.gone.{uuid.uuid4().hex}")
    try:
        os.rename(directory, tombstone)
    except FileNotFoundError:
        return False
    shutil.rmtree(tombstone)
    return True


def _break_if_stale(directory: Path, now: Clock) -> None:
    # Re-read right before the rename: a waiter that saw the lock stale a poll ago must not
    # remove a lock another waiter has broken and retaken since.
    current = _status_of(directory, now)
    if current is not None and current.stale:
        _remove(directory)


def _valid_holder(holder: str) -> str:
    if not holder or holder != holder.strip() or any(c.isspace() for c in holder):
        raise NoHolderError(f"lock holder {holder!r} must be non-empty with no whitespace")
    return holder


def acquire(instance: str, holder: str, *, outer: str | None = None, note: str = "",
            set_id: str | None = None, wait: float = DEFAULT_WAIT, ttl: int = DEFAULT_TTL,
            now: Clock = time.time, sleep: Sleep = time.sleep) -> bool:
    _valid_holder(holder)
    directory = lock_dir(instance)
    directory.parent.mkdir(parents=True, exist_ok=True)
    deadline = now() + wait
    while True:
        try:
            directory.mkdir()
        except FileExistsError:
            pass
        else:
            stamp = int(now())
            _write_meta(directory, LockMeta(holder, stamp, instance, ttl, note, set_id, stamp))
            return True
        current = _status_of(directory, now)
        if current is None:
            continue
        if current.meta.holder is not None and current.meta.holder in (holder, outer):
            joining_setless = current.meta.holder != holder and current.meta.set is None
            wanted = None if joining_setless else set_id
            if _refresh_own(directory, current.meta, wanted, now):
                return False
            continue
        if current.stale:
            _break_if_stale(directory, now)
            continue
        remaining = deadline - now()
        if remaining <= 0:
            raise LockBusyError(_busy_message(instance, wait, current), current.meta)
        sleep(min(POLL_SECONDS, remaining))


def _refresh_own(directory: Path, meta: LockMeta, set_id: str | None, now: Clock) -> bool:
    if set_id is not None and set_id != meta.set:
        raise LockBusyError(f"{meta.instance} is already held by {meta.holder} for set "
                            f"{meta.set}; release it before acquiring for set {set_id}", meta)
    try:
        _write_meta(directory, replace(meta, epoch=int(now())))
    except FileNotFoundError:
        return False
    return True


def _busy_message(instance: str, wait: float, current: LockStatus) -> str:
    meta = current.meta
    return (f"timeout after {wait:g}s: {instance} held by {meta.holder} "
            f"(age={current.age}s, note={meta.note})")


def release(instance: str, holder: str) -> bool:
    _valid_holder(holder)
    directory = lock_dir(instance)
    if not directory.exists():
        return False
    meta = read_meta(instance)
    held_by = None if meta is None else meta.holder
    if held_by != holder:
        raise NotHolderError(f"refusing to release {instance}: held by {held_by}, not {holder}")
    return _remove(directory)


def steal(instance: str) -> bool:
    return _remove(lock_dir(instance))


@contextmanager
def hold(instance: str, holder: str, **acquire_kwargs) -> Iterator[bool]:
    took = acquire(instance, holder, **acquire_kwargs)
    try:
        yield took
    finally:
        if took:
            release_if_held(instance, holder)


def release_if_held(instance: str, holder: str) -> bool:
    meta = read_meta(instance)
    if meta is not None and meta.holder == holder:
        return _remove(lock_dir(instance))
    return False
