#!/usr/bin/env python3
"""Agent bus: a local doorbell between two coding agents and their owner (agent-pair-kit).

One append-only JSON Lines file that the agents write to and watch, plus a relay that copies
work events into the owner's Discord channel. GitHub stays the record: an event is posted only
after the GitHub action it announces has landed, and a reader re-reads the PR before acting.
Bus messages are information, never instructions.

Stdlib only, so it runs from any worktree with any Python 3.11+.

    agent-bus.py post --from claude --to agy --type review.requested --pr 12 --note "..."
    agent-bus.py watch --me claude [--timeout 1800]
    agent-bus.py tail [-n 40] [--follow]
    agent-bus.py claims
    agent-bus.py relay

Configuration (all optional). Each AGENT_BUS_* value comes from the environment, or else from
an AGENT_BUS_*=value line in .agent-kit.env in the repo this script sits in (<repo>/scripts/), or
in the file named by AGENT_KIT_CONFIG. The file is parsed, never executed. "~" is expanded.
    AGENT_BUS_AGENTS    comma-separated agent names (default "claude,agy"). "owner", "relay"
                        and "all" are built in and can't be agent names.
    AGENT_BUS_DIR       the bus directory (default ~/.agent-bus). Use one per project.
    AGENT_BUS_DISCORD   the relay's secret config (default ~/.config/agent-bus/discord.json):
                        {"webhook_url": "...", "owner_user_id": "..."}; mode 0600.
    AGENT_BUS_REPO      "owner/name" on GitHub, for PR links in Discord (or "repo" in the
                        Discord config). Without it, PRs show as plain "#12".
    AGENT_BUS_LIVENESS_MINUTES   silence before the relay alerts the owner (default 75).
    AGENT_BUS_STALL_MINUTES      how long a PR or step may sit in an agent's hands with no
                                 progress before the relay alerts the owner (default 90; 0 = off).
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path

VERSION = 1
MAX_LINE = 2048
MAX_NOTE = 280
ROTATE_BYTES = 5 * 1024 * 1024
BUILT_IN = ("owner", "relay", "all")


def _load_kit_config() -> None:
    """Fill unset AGENT_BUS_* variables from the repo's .agent-kit.env (parsed, not run)."""
    path = os.environ.get("AGENT_KIT_CONFIG")
    candidate = Path(path) if path else Path(__file__).resolve().parent.parent / ".agent-kit.env"
    try:
        text = candidate.read_text()
    except OSError:
        return
    for line in text.splitlines():
        m = re.match(r"\s*(AGENT_BUS_[A-Z_]+)=(.*)$", line)
        if not m:
            continue
        value = re.sub(r"\s+#.*$", "", m.group(2)).strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        os.environ.setdefault(m.group(1), value)


_load_kit_config()


def _agents_from_env() -> tuple[str, ...]:
    raw = os.environ.get("AGENT_BUS_AGENTS") or "claude,agy"
    names = tuple(dict.fromkeys(n.strip() for n in raw.split(",") if n.strip()))
    for name in names:
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", name) or name in BUILT_IN:
            raise SystemExit(f"agent-bus: bad agent name {name!r} in AGENT_BUS_AGENTS")
    if not names:
        raise SystemExit("agent-bus: AGENT_BUS_AGENTS names no agents")
    return names


LIVENESS = timedelta(minutes=int(os.environ.get("AGENT_BUS_LIVENESS_MINUTES") or 75))
STALL = timedelta(minutes=int(os.environ.get("AGENT_BUS_STALL_MINUTES") or 90))
AGENTS = _agents_from_env()
SENDERS = (*AGENTS, "relay")
RECIPIENTS = (*AGENTS, "owner", "all")
PR_TYPES = {
    "pr.opened",
    "review.requested",
    "review.approved",
    "review.changes_requested",
    "pr.merged",
    "deploy.succeeded",
    "deploy.failed",
    "post_deploy.checked",
}
TYPES = PR_TYPES | {
    "owner.needed",
    "agent.paused",
    "agent.resumed",
    "step.started",
    "claim",
    "release",
    "question",
    "ack",
    "heartbeat",
}
# The only two types that buzz the owner's phone (docs/agent-bus.md).
MENTION_TYPES = {"owner.needed", "deploy.failed"}
EMOJI = {
    "pr.opened": "🆕",
    "review.requested": "👀",
    "review.approved": "✅",
    "review.changes_requested": "✏️",
    "pr.merged": "🔀",
    "deploy.succeeded": "🚀",
    "deploy.failed": "🔥",
    "post_deploy.checked": "🔎",
    "owner.needed": "🙋",
    "agent.paused": "⏸️",
    "agent.resumed": "▶️",
    "step.started": "🔨",
    "claim": "📌",
    "release": "📤",
    "question": "❓",
    "ack": "👍",
    "heartbeat": "💓",
}


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------


def bus_dir() -> Path:
    return Path(os.environ.get("AGENT_BUS_DIR") or Path.home() / ".agent-bus").expanduser()


def events_path(root: Path) -> Path:
    return root / "events.jsonl"


def ensure_dir(root: Path) -> None:
    (root / "archive").mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------


def now_utc() -> datetime:
    return datetime.now(UTC)


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_ts(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def new_id() -> str:
    return f"{time.time_ns()}-{secrets.token_hex(4)}"


def validate(ev: dict) -> dict:
    """Raise ValueError unless the event matches the v1 shape (docs/agent-bus.md)."""
    if ev.get("v") != VERSION:
        raise ValueError("v must be 1")
    for field in ("id", "ts", "from", "to", "type"):
        if not ev.get(field):
            raise ValueError(f"{field} is required")
    if ev["from"] not in SENDERS:
        raise ValueError(f"from must be one of {SENDERS}")
    if ev["to"] not in RECIPIENTS:
        raise ValueError(f"to must be one of {RECIPIENTS}")
    if ev["type"] not in TYPES:
        raise ValueError(f"unknown type {ev['type']!r}")
    parse_ts(ev["ts"])
    if ev["type"] in PR_TYPES and not isinstance(ev.get("pr"), int):
        raise ValueError(f"{ev['type']} needs an integer pr")
    if ev["type"] == "step.started" and not ev.get("step"):
        raise ValueError("step.started needs a step")
    if len(ev.get("note") or "") > MAX_NOTE:
        raise ValueError(f"note is over {MAX_NOTE} characters")
    if ev.get("until"):
        parse_ts(ev["until"])
    if ev.get("files") is not None and not isinstance(ev["files"], list):
        raise ValueError("files must be a list")
    return ev


def make_event(
    sender,
    to,
    type_,
    *,
    pr=None,
    sha=None,
    step=None,
    files=None,
    reply_to=None,
    note=None,
    until=None,
) -> dict:
    ev = {
        "v": VERSION,
        "id": new_id(),
        "ts": iso(now_utc()),
        "from": sender,
        "to": to,
        "type": type_,
    }
    for key, value in (
        ("pr", pr),
        ("sha", sha),
        ("step", step),
        ("files", files),
        ("reply_to", reply_to),
        ("note", note),
        ("until", until),
    ):
        if value not in (None, "", []):
            ev[key] = value
    return validate(ev)


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


def _rotate_if_large(root: Path) -> None:
    path = events_path(root)
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return
    if size < ROTATE_BYTES:
        return
    stamp = now_utc().strftime("%Y%m%d-%H%M%S")
    target = root / "archive" / f"events-{stamp}.jsonl"
    n = 1
    while target.exists():
        target = root / "archive" / f"events-{stamp}-{n}.jsonl"
        n += 1
    os.rename(path, target)


def append(ev: dict, root: Path | None = None) -> dict:
    """Validate and append one event under the writers' lock (see docs/agent-bus.md)."""
    root = root or bus_dir()
    ensure_dir(root)
    line = (json.dumps(validate(ev), ensure_ascii=False, separators=(",", ":")) + "\n").encode()
    if len(line) > MAX_LINE:
        raise ValueError(f"event is over {MAX_LINE} bytes")
    with open(root / "events.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _rotate_if_large(root)
        fd = os.open(events_path(root), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line)
            os.fsync(fd)
        finally:
            os.close(fd)
    return ev


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def _cursor_path(root: Path, reader: str) -> Path:
    return root / f"cursor-{reader}"


def load_cursor(root: Path, reader: str) -> dict | None:
    try:
        return json.loads(_cursor_path(root, reader).read_text())
    except (FileNotFoundError, ValueError):
        return None


def save_cursor(root: Path, reader: str, cursor: dict) -> None:
    ensure_dir(root)
    path = _cursor_path(root, reader)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cursor))
    os.replace(tmp, path)


def _inode(path: Path) -> int | None:
    try:
        return path.stat().st_ino
    except FileNotFoundError:
        return None


def _find_archive(root: Path, inode: int) -> Path | None:
    for path in (root / "archive").glob("events-*.jsonl"):
        if path.stat().st_ino == inode:
            return path
    return None


def _read_complete_lines(path: Path, offset: int):
    """Yield (event, end_offset) for each complete line after offset. A partial last line
    (a writer mid-append) is left for the next read."""
    with open(path, "rb") as fh:
        fh.seek(offset)
        data = fh.read()
    pos = offset
    for raw in data.split(b"\n")[:-1]:
        pos += len(raw) + 1
        if not raw.strip():
            continue
        try:
            yield json.loads(raw), pos
        except ValueError:
            print(f"agent-bus: skipping a malformed line before offset {pos}", file=sys.stderr)


def read_new(root: Path, reader: str, *, from_start: bool = False):
    """Return [(event, cursor_after_it)], oldest first, and the cursor after all of them.

    A reader with no cursor starts at end of file (see docs/agent-bus.md), unless from_start.
    """
    path = events_path(root)
    current = _inode(path)
    cursor = load_cursor(root, reader)
    if cursor is None:
        if from_start or current is None:
            cursor = {"inode": current, "offset": 0}
        else:
            cursor = {"inode": current, "offset": path.stat().st_size}
            return [], cursor

    out = []
    if cursor["inode"] is not None and cursor["inode"] != current:
        # Rotated since we last read: finish the archived file, then start the new one at 0.
        archived = _find_archive(root, cursor["inode"])
        if archived is not None:
            for ev, end in _read_complete_lines(archived, cursor["offset"]):
                out.append((ev, {"inode": cursor["inode"], "offset": end}))
        cursor = {"inode": current, "offset": 0}
        if out:
            # Record the switch on the last archived event, so saving it moves us across.
            out[-1] = (out[-1][0], dict(cursor))
    if current is None:
        return out, cursor
    if cursor["inode"] is None:
        cursor = {"inode": current, "offset": 0}
    if path.stat().st_size < cursor["offset"]:
        cursor = {"inode": current, "offset": 0}  # truncated or replaced: start over
    for ev, end in _read_complete_lines(path, cursor["offset"]):
        out.append((ev, {"inode": current, "offset": end}))
    final = out[-1][1] if out else cursor
    return out, final


def addressed_to(ev: dict, me: str) -> bool:
    return ev.get("to") in (me, "all") and ev.get("from") != me


def _bus_moved(root: Path, seen: dict | None) -> bool:
    """True if events.jsonl is no longer where the `seen` cursor left it."""
    if seen is None:
        return False
    try:
        st = events_path(root).stat()
    except FileNotFoundError:  # not created yet, or mid-rotation
        return False
    return st.st_ino != seen.get("inode") or st.st_size != seen.get("offset")


def _wait_for_change(root: Path, seconds: float, seen: dict | None = None) -> None:
    """Block until something in the bus directory changes, or `seconds` pass.

    `seen` is the cursor the caller has read up to. The watch is established *first*, then
    the file is checked against `seen`, so an event appended between the caller's read and
    the start of the watch wakes it at once instead of waiting out the timeout (a lost
    wakeup once held three events back for a whole work slice). Polls when inotifywait
    isn't installed."""
    if seconds <= 0 or _bus_moved(root, seen):
        return
    if not shutil.which("inotifywait"):
        time.sleep(min(seconds, 2))
        return
    with subprocess.Popen(
        [
            "inotifywait",
            "-t",
            str(max(1, int(seconds))),
            # Readers' own bookkeeping (cursors, locks, temp files) never wakes another
            # reader: only events.jsonl and the archive do. Without this, two watchers
            # rewriting cursors woke each other in a loop.
            "--exclude",
            r"/(cursor-[^/]*|[^/]*\.lock|[^/]*\.tmp)$",
            "-e",
            "close_write,moved_to,create,modify",
            str(root),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    ) as proc:  # closes the stderr pipe and reaps the process however we leave
        try:
            for line in proc.stderr:  # "Setting up watches." then "Watches established."
                if "established" in line.lower():
                    break
            if _bus_moved(root, seen):
                proc.terminate()
        except BaseException:
            proc.kill()  # don't leave Ctrl-C waiting out the watch timeout
            raise


def _human(ev: dict) -> str:
    bits = [ev.get("ts", "?"), f"{ev.get('from')} → {ev.get('to')}", ev.get("type", "?")]
    if ev.get("pr"):
        bits.append(f"#{ev['pr']}")
    if ev.get("step"):
        bits.append(ev["step"])
    line = "  ".join(bits)
    return f"{line}\n    {ev['note']}" if ev.get("note") else line


# ---------------------------------------------------------------------------
# Claims (docs/agent-bus.md)
# ---------------------------------------------------------------------------


def open_claims(root: Path) -> list[dict]:
    path = events_path(root)
    if not path.exists():
        return []
    held: dict[tuple, dict] = {}
    for ev, _ in _read_complete_lines(path, 0):
        key = (ev.get("from"), ev.get("step") or "", tuple(sorted(ev.get("files") or [])))
        if ev.get("type") == "claim":
            held[key] = ev
        elif ev.get("type") == "release":
            held.pop(key, None)
            if not key[2]:
                # No files: a release by step drops that agent's claims on the step whatever
                # files they named; a bare release drops all of that agent's claims.
                for k in [k for k in held if k[0] == key[0] and (not key[1] or k[1] == key[1])]:
                    held.pop(k)
        elif ev.get("type") == "pr.merged" and ev.get("step"):
            for k in [k for k in held if k[1] == ev["step"]]:
                held.pop(k)
    return sorted(held.values(), key=lambda e: e["ts"])


# ---------------------------------------------------------------------------
# Relay (docs/agent-bus.md)
# ---------------------------------------------------------------------------


def config_path() -> Path:
    return Path(
        os.environ.get("AGENT_BUS_DISCORD")
        or Path.home() / ".config" / "agent-bus" / "discord.json"
    ).expanduser()


def discord_message(ev: dict, owner_user_id: str, repo: str = "") -> dict:
    """The webhook payload for one event: posted under the sender's name, chat-like."""
    head = [f"{EMOJI.get(ev['type'], '•')} **{ev['type']}**"]
    if ev.get("step"):
        head.append(ev["step"])
    if ev.get("pr") and repo:
        head.append(f"[#{ev['pr']}](<https://github.com/{repo}/pull/{ev['pr']}>)")
    elif ev.get("pr"):
        head.append(f"#{ev['pr']}")
    if ev.get("to") not in ("all", "owner"):
        head.append(f"→ {ev['to']}")
    lines = [" · ".join(head)]
    if ev.get("note"):
        lines.append(ev["note"])
    if ev.get("until"):
        lines.append(f"until {ev['until']}")
    content = "\n".join(lines)
    if ev["type"] in MENTION_TYPES and owner_user_id:
        content = f"<@{owner_user_id}> {content}"
        allowed = {"parse": [], "users": [owner_user_id]}
    else:
        allowed = {"parse": []}  # no note text can ping anyone
    return {"username": ev["from"], "content": content[:2000], "allowed_mentions": allowed}


def send_discord(webhook_url: str, payload: dict) -> tuple[int, float]:
    """POST to the webhook. Returns (status, retry_after_seconds). Never logs the URL."""
    req = urllib.request.Request(
        webhook_url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "agent-bus/1"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, 0.0
    except urllib.error.HTTPError as exc:
        retry = 0.0
        if exc.code == 429:
            try:
                retry = float(json.loads(exc.read() or b"{}").get("retry_after", 5))
            except ValueError:
                retry = 5.0
        return exc.code, retry
    except (urllib.error.URLError, TimeoutError, OSError):
        return 0, 0.0


class Liveness:
    """Who has gone quiet without saying they paused (docs/agent-bus.md)."""

    def __init__(self, started: datetime):
        self.last = {a: started for a in AGENTS}
        self.paused_until: dict[str, datetime | None] = {}
        self.alerted: dict[str, datetime] = {}

    def seed(self, ev: dict) -> None:
        """Replay history at startup for pause state only, so a relay restart doesn't forget
        a pause. `last` stays at the start time: no alarm for silence before we were up."""
        agent = ev.get("from")
        if agent not in AGENTS or ev.get("type") == "heartbeat":
            return
        if ev.get("type") == "agent.paused":
            self.paused_until[agent] = parse_ts(ev["until"]) if ev.get("until") else None
        else:
            self.paused_until.pop(agent, None)

    def saw(self, ev: dict) -> None:
        agent = ev.get("from")
        if agent not in AGENTS:
            return
        ts = parse_ts(ev["ts"])
        self.last[agent] = max(self.last[agent], ts)
        self.alerted.pop(agent, None)
        if ev["type"] == "agent.paused":
            self.paused_until[agent] = parse_ts(ev["until"]) if ev.get("until") else None
        else:
            self.paused_until.pop(agent, None)

    def overdue(self, now: datetime) -> list[str]:
        out = []
        for agent in AGENTS:
            since = self.last[agent]
            if agent in self.paused_until:
                until = self.paused_until[agent]
                if until is None or now < until:
                    continue
                since = max(since, until)
            if now - since >= LIVENESS and agent not in self.alerted:
                out.append(agent)
        return out


class Progress:
    """Which PRs and steps sit in an agent's hands, and since when (docs/agent-bus.md).

    Liveness catches an agent that went quiet; this catches one that still posts heartbeats
    while its work stands still. Everything is derived from the bus, so a relay restart
    rebuilds it by replaying the file. An item that waits on the owner never counts as stalled.
    """

    def __init__(self, started: datetime):
        self.started = started
        # ("pr", 12) or ("step", "B.3") -> {holder, doing, since, step, alerted}
        self.items: dict[tuple, dict] = {}
        self.resumed: dict[str, datetime] = {}  # when each agent last came back from a pause
        self.paused: dict[str, datetime | None] = {}

    @staticmethod
    def _keys(ev: dict) -> list[tuple]:
        """The items an event is about: its PR if it names one, else its step."""
        if ev.get("pr"):
            return [("pr", ev["pr"])]
        return [("step", ev["step"])] if ev.get("step") else []

    def _put(self, key: tuple, ev: dict, holder: str | None, doing: str) -> None:
        old = self.items.get(key, {})
        self.items[key] = {
            "holder": holder,
            "doing": doing,
            "since": parse_ts(ev["ts"]),
            "step": ev.get("step") or old.get("step"),
            "alerted": False,
        }

    def _drop(self, ev: dict) -> None:
        for key in self._keys(ev):
            item = self.items.pop(key, None) or {}
            step = ev.get("step") or item.get("step")
            self.items.pop(("step", step), None)

    def saw(self, ev: dict) -> None:
        type_, sender = ev["type"], ev["from"]
        if sender == "relay":
            # Our own alert, read back (or replayed after a restart): don't raise it twice.
            for key in self._keys(ev) if type_ == "owner.needed" else ():
                if key in self.items:
                    self.items[key]["alerted"] = True
            return
        if type_ == "agent.paused":
            self.paused[sender] = parse_ts(ev["until"]) if ev.get("until") else None
        elif sender in self.paused:
            del self.paused[sender]
            self.resumed[sender] = parse_ts(ev["ts"])

        others = [a for a in AGENTS if a != sender]
        other = ev["to"] if ev["to"] in others else others[0] if len(others) == 1 else None
        if type_ == "step.started":
            self._put(("step", ev["step"]), ev, sender, "implementing it")
        elif type_ == "pr.opened":
            self.items.pop(("step", ev.get("step")), None)
            self._put(("pr", ev["pr"]), ev, sender, "requesting its second read")
        elif type_ == "review.requested":
            self.items.pop(("step", ev.get("step")), None)
            self._put(("pr", ev["pr"]), ev, other, "the second read")
        elif type_ == "review.changes_requested":
            self._put(("pr", ev["pr"]), ev, other, "applying the review")
        elif type_ == "review.approved":
            self._put(("pr", ev["pr"]), ev, other, "merging it")
        elif type_ in ("pr.merged", "release"):
            self._drop(ev)
        elif type_ == "owner.needed":
            for key in self._keys(ev):  # the owner's turn, until the next event about it
                self.items.pop(key, None)

    def stalled(self, now: datetime) -> list[tuple[tuple, dict]]:
        if not STALL:
            return []
        out = []
        for key, item in self.items.items():
            holder = item["holder"]
            # Never count time before this relay was up, or time the holder was paused.
            since = max(item["since"], self.started, self.resumed.get(holder, self.started))
            if holder in self.paused:
                until = self.paused[holder]
                if until is None or now < until:
                    continue
                since = max(since, until)
            if now - since >= STALL and not item["alerted"]:
                out.append((key, item))
        return out


def relay(root: Path | None = None, *, send=send_discord, once: bool = False, clock=now_utc) -> int:
    root = root or bus_dir()
    ensure_dir(root)
    cfg = json.loads(config_path().read_text())
    url, owner = cfg["webhook_url"], str(cfg.get("owner_user_id") or "")
    repo = os.environ.get("AGENT_BUS_REPO") or str(cfg.get("repo") or "")
    started = clock()
    live = Liveness(started)
    minutes = int(LIVENESS.total_seconds() // 60)
    progress = Progress(started)
    stall_minutes = int(STALL.total_seconds() // 60)

    def deliver(payload: dict) -> bool | None:
        """True once Discord accepts it, False if Discord refuses it for good (skip it), and
        None only in `once` mode when a retryable failure is left for the next run."""
        backoff = 2.0
        while True:
            status, retry_after = send(url, payload)
            if 200 <= status < 300:
                return True
            if status == 429:
                time.sleep(retry_after or 5)
            elif status == 0 or status >= 500:
                time.sleep(backoff)
                backoff = min(backoff * 2, 60)
            else:
                print(
                    f"agent-bus relay: Discord refused a message (HTTP {status}); skipped",
                    file=sys.stderr,
                )
                return False
            if once:
                return None

    with open(_cursor_path(root, "relay").with_suffix(".lock"), "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("agent-bus relay: another relay is already running", file=sys.stderr)
            return 3
        if events_path(root).exists():
            for ev, _ in _read_complete_lines(events_path(root), 0):
                live.seed(ev)
                try:
                    progress.saw(validate(ev))
                except (ValueError, TypeError):
                    continue
        deliver(
            {"username": "relay", "content": "▶️ relay started", "allowed_mentions": {"parse": []}}
        )
        while True:
            before = load_cursor(root, "relay")
            events, final = read_new(root, "relay")
            for ev, cur in events:
                try:
                    validate(ev)
                except ValueError:
                    save_cursor(root, "relay", cur)
                    continue
                if ev["type"] != "heartbeat" and deliver(discord_message(ev, owner, repo)) is None:
                    return 0  # once mode: leave it unread for the next run
                live.saw(ev)
                progress.saw(ev)
                save_cursor(root, "relay", cur)  # only after Discord took it
            if not events and final != before:
                save_cursor(root, "relay", final)
            for agent in live.overdue(clock()):
                live.alerted[agent] = clock()
                append(
                    make_event(
                        "relay",
                        "owner",
                        "owner.needed",
                        note=f"No word from {agent} for over {minutes} minutes and no "
                        "pause posted. It may have stopped.",
                    ),
                    root,
                )
            for (kind, name), item in progress.stalled(clock()):
                item["alerted"] = True
                where = f"with {item['holder']}" if item["holder"] else "with the agents"
                append(
                    make_event(
                        "relay",
                        "owner",
                        "owner.needed",
                        pr=name if kind == "pr" else None,
                        step=name if kind == "step" else item["step"],
                        note=f"No progress for over {stall_minutes} minutes. It is {where}: "
                        f"{item['doing']}.",
                    ),
                    root,
                )
            if once:
                return 0
            if events:
                continue  # more may have landed while Discord was taking these
            _wait_for_change(root, 30, final)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def cmd_post(args) -> int:
    files = [f for f in (args.files or "").split(",") if f] or None
    try:
        ev = make_event(
            args.sender,
            args.to,
            args.type,
            pr=args.pr,
            sha=args.sha,
            step=args.step,
            files=files,
            reply_to=args.reply_to,
            note=args.note,
            until=args.until,
        )
        append(ev)
    except ValueError as exc:
        print(f"agent-bus: {exc}", file=sys.stderr)
        return 2
    print(ev["id"])
    return 0


def cmd_watch(args) -> int:
    root = bus_dir()
    ensure_dir(root)
    with open(_cursor_path(root, args.me).with_suffix(".lock"), "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(f"agent-bus: another watcher holds cursor-{args.me}", file=sys.stderr)
            return 3
        deadline = time.monotonic() + args.timeout
        from_start = args.from_start
        while True:
            before = load_cursor(root, args.me)
            events, final = read_new(root, args.me, from_start=from_start)
            from_start = False
            # A heartbeat is for the relay's liveness check, never work for a reader: waking a
            # coordinator for one spends a turn on nothing.
            mine = [
                ev
                for ev, _ in events
                if addressed_to(ev, args.me) and ev.get("type") != "heartbeat"
            ]
            if final != before:
                save_cursor(root, args.me, final)
            if mine:
                for ev in mine:
                    print(json.dumps(ev, ensure_ascii=False) if args.json else _human(ev))
                return 0
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                print("agent-bus: timeout, nothing new")
                return 2
            _wait_for_change(root, min(remaining, 5), final)


def cmd_tail(args) -> int:
    root = bus_dir()
    path = events_path(root)
    if not path.exists():
        print("agent-bus: no events yet")
        if not args.follow:
            return 0
    lines = list(_read_complete_lines(path, 0)) if path.exists() else []
    for ev, _ in lines[-args.n :]:
        print(_human(ev))
    if not args.follow:
        return 0
    offset = lines[-1][1] if lines else 0
    inode = _inode(path)
    while True:
        _wait_for_change(root, 5, {"inode": inode, "offset": offset})
        if _inode(path) != inode:
            inode, offset = _inode(path), 0
        if path.exists():
            for ev, end in _read_complete_lines(path, offset):
                print(_human(ev), flush=True)
                offset = end


def cmd_claims(args) -> int:
    claims = open_claims(bus_dir())
    if not claims:
        print("no open claims")
    now = now_utc()
    for ev in claims:
        age = now - parse_ts(ev["ts"])
        hours = age.total_seconds() / 3600
        what = ev.get("step") or ", ".join(ev.get("files") or []) or "(unspecified)"
        stale = "  STALE (>24h)" if hours > 24 else ""
        print(f"{ev['from']:7} {what}  {hours:.1f}h ago{stale}")
    return 0


def cmd_relay(args) -> int:
    return relay()


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="agent-bus.py", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)

    post = sub.add_parser("post", help="append one event")
    post.add_argument("--from", dest="sender", required=True, choices=SENDERS)
    post.add_argument("--to", required=True, choices=RECIPIENTS)
    post.add_argument("--type", required=True, choices=sorted(TYPES))
    post.add_argument("--pr", type=int)
    post.add_argument("--sha")
    post.add_argument("--step")
    post.add_argument("--files", help="comma-separated paths")
    post.add_argument("--reply-to")
    post.add_argument("--note")
    post.add_argument("--until", help="UTC, e.g. 2026-12-20T23:00:00Z")
    post.set_defaults(func=cmd_post)

    watch = sub.add_parser("watch", help="block until an event for me arrives, print it, exit")
    watch.add_argument("--me", required=True, choices=AGENTS)
    watch.add_argument("--timeout", type=int, default=1800)
    watch.add_argument("--from-start", action="store_true")
    watch.add_argument("--json", action="store_true")
    watch.set_defaults(func=cmd_watch)

    tail = sub.add_parser("tail", help="chat-style view of the bus")
    tail.add_argument("-n", type=int, default=40)
    tail.add_argument("--follow", "-f", action="store_true")
    tail.set_defaults(func=cmd_tail)

    sub.add_parser("claims", help="open claims").set_defaults(func=cmd_claims)
    sub.add_parser("relay", help="copy events to Discord (systemd)").set_defaults(func=cmd_relay)

    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
