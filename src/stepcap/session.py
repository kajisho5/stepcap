"""Session directory layout and I/O.

SESSION_DIR/
  session.json   metadata (start/end, OS, monitors, options, version)
  events.jsonl   one event per line (append-only while recording)
  raw/           original screenshots - never modified after recording
  work/          working copies touched by build/edit (blur etc.)
  .lock          held while a process changes work/ or steps.json (session_lock)
  steps.json     canonical, editable list of steps (written by build/edit)
"""

from __future__ import annotations

import contextlib
import json
import os
import platform
import sys
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

from stepcap import __version__
from stepcap.redact import redact_obj

SESSION_FILE = "session.json"
EVENTS_FILE = "events.jsonl"
TERMINAL_FILE = "terminal.jsonl"  # written by `stepcap shell`, merged by load_session
VOICE_FILE = "voice.jsonl"  # written by `record --voice` (stepcap.voice), merged too
STEPS_FILE = "steps.json"
RAW_DIR = "raw"
WORK_DIR = "work"
LOCK_FILE = ".lock"  # empty; only its lock matters
# 1: v0.1.0 - v0.1.3. 2: events.jsonl may also hold context events without "id"
# (app_switch, url, clipboard, terminal) that carry "seq"; nothing else changed.
SESSION_FORMAT = 2


class SessionError(Exception):
    """A user-facing problem with a session directory."""


def now_iso() -> str:
    return datetime.now(UTC).astimezone().isoformat(timespec="seconds")


def default_session_dir() -> Path:
    return Path(f"stepcap-{datetime.now():%Y%m%d-%H%M%S}")


def prepare_new_session(path: Path) -> Path:
    """Create an empty session dir. Refuses to touch a non-empty directory."""
    path = Path(path)
    if path.exists():
        if not path.is_dir():
            raise SessionError(f"{path} exists and is not a directory")
        if any(path.iterdir()):
            raise SessionError(
                f"{path} is not empty; refusing to overwrite. Choose a new -o directory."
            )
    (path / RAW_DIR).mkdir(parents=True, exist_ok=True)
    return path


def base_meta(source: str, options: dict[str, Any]) -> dict[str, Any]:
    return {
        "format": SESSION_FORMAT,
        "stepcap_version": __version__,
        "source": source,
        "started": now_iso(),
        "ended": None,
        "os": platform.platform(),
        "platform": sys.platform,
        "python": platform.python_version(),
        "monitors": [],
        "options": options,
    }


def write_json(path: Path, data: Any) -> bool:
    """Write JSON atomically. Returns False (and does nothing) if content is unchanged."""
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    path = Path(path)
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return False
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, path)
    return True


def read_json(path: Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


if sys.platform == "win32":
    import msvcrt

    def _lock_file(fh: IO[bytes]) -> None:
        while True:
            fh.seek(0)
            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except PermissionError:  # held by someone else
                time.sleep(0.05)

    def _unlock_file(fh: IO[bytes]) -> None:
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _lock_file(fh: IO[bytes]) -> None:
        fcntl.flock(fh, fcntl.LOCK_EX)

    def _unlock_file(fh: IO[bytes]) -> None:
        fcntl.flock(fh, fcntl.LOCK_UN)


@contextlib.contextmanager
def session_lock(session: Path) -> Iterator[None]:
    """Hold the session while reading, changing and writing work/ or steps.json.

    Waits for any other holder, in this process or another (`stepcap edit` and a CLI build of
    the same session). Not reentrant: do not call ``run_build`` or ``load_recording`` inside.
    The operating system releases it when the process ends, however it ends.
    """
    check_session(session)
    with open(Path(session) / LOCK_FILE, "ab") as fh:
        _lock_file(fh)
        try:
            yield
        finally:
            _unlock_file(fh)


class EventWriter:
    """Append-only JSONL writer, flushed per line so a crash loses at most one event."""

    def __init__(self, path: Path) -> None:
        self._fh = open(path, "a", encoding="utf-8", newline="\n")  # noqa: SIM115
        self._lock = threading.Lock()
        self.count = 0

    def write(self, event: dict[str, Any]) -> None:
        # secrets in typed text, titles, URLs, clipboard and notes never reach the disk
        event = redact_obj(event)
        line = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            self._fh.write(line + "\n")
            self._fh.flush()
            self.count += 1

    def close(self) -> None:
        with self._lock:
            self._fh.close()


def is_session(path: Path) -> bool:
    return (Path(path) / EVENTS_FILE).is_file()


def check_session(path: Path) -> None:
    path = Path(path)
    if not path.is_dir():
        raise SessionError(f"{path} does not exist or is not a directory")
    if not is_session(path):
        raise SessionError(f"{path} is not a stepcap session (no {EVENTS_FILE})")


def load_session(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    path = Path(path)
    check_session(path)
    meta: dict[str, Any] = {}
    if (path / SESSION_FILE).is_file():
        meta = read_json(path / SESSION_FILE)
    events = []
    with open(path / EVENTS_FILE, encoding="utf-8") as fh:
        for n, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError as exc:
                # A truncated last line (e.g. power loss) must not make the session unusable.
                print(
                    f"warning: {EVENTS_FILE}:{n}: skipped unreadable line ({exc})", file=sys.stderr
                )
    undone = {ev.get("target") for ev in events if ev.get("kind") == "undo"}
    if undone:  # normally removed when the recording ends; still marked after a crash
        events = [ev for ev in events if ev.get("kind") != "undo" and ev.get("id") not in undone]
    events += _terminal_events(path, meta, events) + _voice_events(path, events)
    return meta, events


def _voice_events(path: Path, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Spoken notes (voice.jsonl, same timeline as events) placed before the next step."""
    p = path / VOICE_FILE
    if not p.is_file():
        return []
    steps = sorted((ev["ts"], ev["id"]) for ev in events if "id" in ev and "ts" in ev)
    after_last = (max((i for _, i in steps), default=0)) + 1
    out = []
    with open(p, encoding="utf-8") as fh:
        for line in fh:
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(ev, dict) or ev.get("kind") != "voice" or not ev.get("text"):
                continue
            ts = ev.get("ts") if isinstance(ev.get("ts"), (int, float)) else None
            seq = next((i for t, i in steps if ts is not None and t >= ts), after_last)
            merged = {"seq": seq, "ts": ts, "kind": "voice", "text": ev["text"]}
            merged.update({k: ev[k] for k in ("end", "lang") if k in ev})
            out.append(merged)
    return out


def _terminal_events(
    path: Path, meta: dict[str, Any], events: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """`stepcap shell` commands as context events, placed by wall-clock time.

    ``meta["t0_epoch"]`` is the wall-clock time of ts 0; without it (older
    sessions) the commands are placed after the last step.
    """
    p = path / TERMINAL_FILE
    if not p.is_file():
        return []
    t0 = meta.get("t0_epoch")
    steps = sorted((ev["ts"], ev["id"]) for ev in events if "id" in ev and "ts" in ev)
    after_last = (max((i for _, i in steps), default=0)) + 1
    out = []
    with open(p, encoding="utf-8") as fh:
        for line in fh:
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(ev, dict) or ev.get("kind") != "terminal":
                continue
            rel = None
            if isinstance(t0, (int, float)) and isinstance(ev.get("time"), (int, float)):
                rel = round(ev["time"] - t0, 3)
            seq = next((i for ts, i in steps if rel is not None and ts >= rel), after_last)
            merged = {"seq": seq, "ts": rel, "kind": "terminal"}
            merged.update({k: ev[k] for k in ("command", "exit", "cwd") if k in ev})
            out.append(merged)
    return out
