"""bin/agent-bus.py: the local doorbell between the agents (docs/agent-bus.md).

Pure file tests: no database, no network. The Discord sender is injected.
"""

import importlib.util
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "bin" / "agent-bus.py"


def load_bus(name="agent_bus"):
    spec = importlib.util.spec_from_file_location(name, SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


for _var in ("AGENT_BUS_AGENTS", "AGENT_BUS_LIVENESS_MINUTES", "AGENT_BUS_REPO", "AGENT_KIT_CONFIG"):
    os.environ.pop(_var, None)
bus = load_bus()


@pytest.fixture(autouse=True)
def _restore_environ():
    """Loading the module can fill AGENT_BUS_* from a config file; undo that after each test."""
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


@pytest.fixture()
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_BUS_DIR", str(tmp_path / "bus"))
    return tmp_path / "bus"


def _post(root, sender="claude", to="agy", type_="review.requested", **kw):
    kw.setdefault("pr", 535 if type_ in bus.PR_TYPES else None)
    return bus.append(bus.make_event(sender, to, type_, **kw), root)


class TestValidation:
    def test_a_good_event_round_trips(self, root):
        ev = _post(root, note="Atomic job claim", step="J.4a", files=["a.py"])
        lines = bus.events_path(root).read_text().splitlines()
        assert json.loads(lines[0]) == ev
        assert oct(os.stat(bus.events_path(root)).st_mode & 0o777) == "0o600"
        assert oct(os.stat(root).st_mode & 0o777) == "0o700"

    @pytest.mark.parametrize(
        "change",
        [
            {"type": "made.up"},
            {"from": "owner"},
            {"to": "everyone"},
            {"note": "x" * 281},
            {"pr": None},
            {"ts": "yesterday"},
        ],
    )
    def test_bad_events_are_refused(self, change):
        ev = {
            "v": 1,
            "id": "1-ab",
            "ts": "2026-12-20T19:40:12Z",
            "from": "claude",
            "to": "agy",
            "type": "review.requested",
            "pr": 535,
            **change,
        }
        with pytest.raises(ValueError):
            bus.validate(ev)

    def test_non_pr_types_need_no_pr(self, root):
        _post(root, type_="heartbeat", note="idle")

    def test_cli_post_rejects_a_long_note(self, root, capsys):
        rc = bus.main(
            ["post", "--from", "claude", "--to", "agy", "--type", "question", "--note", "x" * 300]
        )
        assert rc == 2
        assert not bus.events_path(root).exists()


class TestReading:
    def test_a_new_reader_starts_at_end_of_file(self, root):
        _post(root)
        events, cursor = bus.read_new(root, "agy")
        assert events == []
        bus.save_cursor(root, "agy", cursor)
        _post(root, note="second")
        events, _ = bus.read_new(root, "agy")
        assert [e["note"] for e, _ in events] == ["second"]

    def test_from_start_replays_on_purpose(self, root):
        _post(root, note="first")
        events, _ = bus.read_new(root, "agy", from_start=True)
        assert [e["note"] for e, _ in events] == ["first"]

    def test_a_partial_line_waits_for_its_newline(self, root):
        _post(root)
        bus.save_cursor(root, "agy", bus.read_new(root, "agy")[1])
        with open(bus.events_path(root), "ab") as fh:
            fh.write(b'{"half": ')
        events, cursor = bus.read_new(root, "agy")
        assert events == []
        with open(bus.events_path(root), "ab") as fh:
            fh.write(b"1}\n")
        bus.save_cursor(root, "agy", cursor)
        events, _ = bus.read_new(root, "agy")
        assert [e for e, _ in events] == [{"half": 1}]

    def test_rotation_finishes_the_archive_then_starts_the_new_file(self, root, monkeypatch):
        _post(root, note="before")
        bus.save_cursor(root, "agy", {"inode": bus._inode(bus.events_path(root)), "offset": 0})
        monkeypatch.setattr(bus, "ROTATE_BYTES", 1)  # the next write rotates
        _post(root, note="after")
        archived = list((root / "archive").glob("events-*.jsonl"))
        assert len(archived) == 1
        events, final = bus.read_new(root, "agy")
        assert [e["note"] for e, _ in events] == ["before", "after"]
        assert final["inode"] == bus._inode(bus.events_path(root))

    def test_two_rotations_in_one_second_keep_both_archives(self, root, monkeypatch):
        monkeypatch.setattr(bus, "ROTATE_BYTES", 1)
        for i in range(3):
            _post(root, note=str(i))
        assert len(list((root / "archive").glob("events-*.jsonl"))) == 2


class TestWatch:
    def test_wakes_on_events_for_me_or_all_and_not_my_own(self, root, capsys):
        bus.save_cursor(root, "claude", {"inode": None, "offset": 0})
        _post(root, sender="claude", to="agy", note="mine")
        _post(root, sender="agy", to="owner", type_="owner.needed", note="not for me")
        _post(root, sender="agy", to="claude", type_="review.approved", note="for me")
        _post(root, sender="agy", to="all", type_="agent.paused", note="for all")
        assert bus.main(["watch", "--me", "claude", "--timeout", "1"]) == 0
        out = capsys.readouterr().out
        assert "for me" in out and "for all" in out
        assert "mine" not in out and "not for me" not in out

    def test_times_out_quietly(self, root, capsys):
        assert bus.main(["watch", "--me", "claude", "--timeout", "1"]) == 2

    def test_one_watcher_per_cursor(self, root):
        import fcntl

        bus.ensure_dir(root)
        with open(root / "cursor-claude.lock", "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            assert bus.main(["watch", "--me", "claude", "--timeout", "1"]) == 3


class TestClaims:
    def test_claim_release_and_merge(self, root):
        _post(root, type_="claim", step="C.9", files=["src/listings/steps.py"])
        _post(root, sender="agy", type_="claim", step="E.6")
        _post(root, sender="agy", type_="claim", step="E.7")
        _post(root, type_="release", step="C.9", files=["src/listings/steps.py"])
        _post(root, sender="agy", type_="pr.merged", step="E.6", pr=600)
        assert [c["step"] for c in bus.open_claims(root)] == ["E.7"]

    def test_a_bare_release_drops_all_of_that_agents_claims(self, root):
        _post(root, type_="claim", step="C.9")
        _post(root, type_="claim", step="C.10")
        _post(root, sender="agy", type_="claim", step="E.7")
        _post(root, type_="release")
        assert [c["step"] for c in bus.open_claims(root)] == ["E.7"]


class TestDiscordMessage:
    def _ev(self, type_, **kw):
        return bus.make_event("agy", kw.pop("to", "claude"), type_, **kw)

    def test_posted_under_the_senders_name_with_a_pr_link(self):
        msg = bus.discord_message(
            self._ev("review.approved", pr=535, step="J.4a"), "123", "acme/widgets"
        )
        assert msg["username"] == "agy"
        assert "github.com/acme/widgets/pull/535" in msg["content"]
        assert "J.4a" in msg["content"]
        assert msg["allowed_mentions"] == {"parse": []}
        assert "<@123>" not in msg["content"]

    @pytest.mark.parametrize("type_", sorted(bus.MENTION_TYPES))
    def test_only_two_types_ping_the_owner(self, type_):
        msg = bus.discord_message(self._ev(type_, pr=1, to="owner"), "123")
        assert msg["content"].startswith("<@123>")
        assert msg["allowed_mentions"] == {"parse": [], "users": ["123"]}

    def test_without_a_repo_the_pr_is_plain_text(self):
        msg = bus.discord_message(self._ev("review.approved", pr=535), "123")
        assert "#535" in msg["content"] and "github.com" not in msg["content"]

    def test_note_text_cannot_ping_anyone(self):
        msg = bus.discord_message(self._ev("question", note="@everyone <@999> look"), "123")
        assert msg["allowed_mentions"] == {"parse": []}


class TestRelay:
    @pytest.fixture()
    def cfg(self, tmp_path, monkeypatch):
        path = tmp_path / "discord.json"
        path.write_text(
            json.dumps({"webhook_url": "https://example.invalid/x", "owner_user_id": "1"})
        )
        monkeypatch.setenv("AGENT_BUS_DISCORD", str(path))

    def test_heartbeats_stay_off_discord_and_work_events_go_through(self, root, cfg):
        sent = []
        bus.save_cursor(root, "relay", {"inode": None, "offset": 0})
        _post(root, type_="heartbeat", note="idle")
        _post(root, note="please read")
        bus.relay(root, send=lambda url, p: (sent.append(p), (204, 0))[1], once=True)
        texts = [p["content"] for p in sent]
        assert texts[0].endswith("relay started")
        assert len(texts) == 2 and "please read" in texts[1]

    def test_the_cursor_only_moves_past_what_discord_accepted(self, root, cfg, monkeypatch):
        monkeypatch.setattr(bus.time, "sleep", lambda s: None)
        bus.save_cursor(root, "relay", {"inode": None, "offset": 0})
        _post(root, note="one")
        bus.relay(root, send=lambda url, p: (503, 0), once=True)
        events, _ = bus.read_new(root, "relay")
        assert [e["note"] for e, _ in events] == ["one"]  # still unread


class TestLiveness:
    T0 = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)

    def _ev(self, sender, type_="heartbeat", at=None, until=None):
        ev = bus.make_event(sender, "all", type_, until=until)
        ev["ts"] = bus.iso(at or self.T0)
        return ev

    def test_quiet_for_75_minutes_is_overdue(self):
        live = bus.Liveness(self.T0)
        live.saw(self._ev("agy"))
        assert live.overdue(self.T0 + timedelta(minutes=74)) == []
        assert "agy" in live.overdue(self.T0 + timedelta(minutes=76))

    def test_a_pause_suppresses_the_alarm_until_its_until(self):
        live = bus.Liveness(self.T0)
        until = self.T0 + timedelta(hours=3)
        live.saw(self._ev("agy", "agent.paused", until=bus.iso(until)))
        live.saw(self._ev("claude", at=self.T0 + timedelta(hours=3, minutes=30)))
        assert live.overdue(self.T0 + timedelta(hours=3, minutes=30)) == []
        assert live.overdue(self.T0 + timedelta(hours=4, minutes=16)) == ["agy"]

    def test_any_later_event_ends_the_pause(self):
        live = bus.Liveness(self.T0)
        live.saw(self._ev("agy", "agent.paused"))
        live.saw(self._ev("agy", at=self.T0 + timedelta(minutes=10)))
        assert "agy" in live.overdue(self.T0 + timedelta(minutes=90))


class TestRoundOneReview:
    """Findings from the original implementation's second read."""

    def test_an_idle_watch_does_not_rewrite_its_cursor(self, root):
        _post(root)
        bus.save_cursor(root, "claude", bus.read_new(root, "claude")[1])
        before = (root / "cursor-claude").stat().st_mtime_ns
        assert bus.main(["watch", "--me", "claude", "--timeout", "1"]) == 2
        assert (root / "cursor-claude").stat().st_mtime_ns == before

    @pytest.mark.skipif(not bus.shutil.which("inotifywait"), reason="needs inotifywait")
    def test_cursor_writes_do_not_wake_other_watchers_but_events_do(self, root):
        import threading
        import time

        bus.ensure_dir(root)

        def later(fn, delay=0.3):
            threading.Timer(delay, fn).start()

        later(lambda: bus.save_cursor(root, "agy", {"inode": 1, "offset": 2}))
        started = time.monotonic()
        bus._wait_for_change(root, 2)
        assert time.monotonic() - started >= 1.5  # slept through the cursor write

        later(lambda: _post(root))
        started = time.monotonic()
        bus._wait_for_change(root, 5)
        assert time.monotonic() - started < 3  # woke on the event

    def test_a_second_relay_exits_without_announcing_itself(self, root, tmp_path, monkeypatch):
        import fcntl

        cfg = tmp_path / "discord.json"
        cfg.write_text(json.dumps({"webhook_url": "https://example.invalid/x"}))
        monkeypatch.setenv("AGENT_BUS_DISCORD", str(cfg))
        bus.ensure_dir(root)
        sent = []
        with open(root / "cursor-relay.lock", "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            rc = bus.relay(root, send=lambda u, p: (sent.append(p), (204, 0))[1], once=True)
        assert rc == 3
        assert sent == []

    def test_a_release_by_step_alone_drops_a_claim_that_named_files(self, root):
        _post(root, type_="claim", step="C.9", files=["src/listings/steps.py"])
        _post(root, type_="release", step="C.9")
        assert bus.open_claims(root) == []

    def test_a_pause_survives_a_relay_restart(self):
        t0 = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
        paused = bus.make_event(
            "agy", "all", "agent.paused", until=bus.iso(t0 + timedelta(hours=3))
        )
        live = bus.Liveness(t0)
        live.seed(paused)
        assert "agy" not in live.overdue(t0 + timedelta(hours=2))
        assert live.last["agy"] == t0  # history never makes the start time look stale


class TestNoLostWakeup:
    """An event appended between a reader's read and the start of its wait must not wait
    out the timeout (seen on the relay's first day)."""

    def test_wait_returns_at_once_when_the_bus_moved_past_the_cursor(self, root):
        import time

        _post(root)
        _, seen = bus.read_new(root, "claude")
        _post(root)  # lands after the read, before the wait
        started = time.monotonic()
        bus._wait_for_change(root, 10, seen)
        assert time.monotonic() - started < 1

    @pytest.mark.skipif(not bus.shutil.which("inotifywait"), reason="needs inotifywait")
    def test_wait_still_blocks_when_nothing_is_new(self, root):
        import time

        _post(root)
        _, seen = bus.read_new(root, "claude")
        started = time.monotonic()
        bus._wait_for_change(root, 2, seen)
        assert time.monotonic() - started >= 1.5

    @pytest.mark.skipif(not bus.shutil.which("inotifywait"), reason="needs inotifywait")
    def test_an_event_landing_while_the_watch_starts_ends_the_wait(self, root, monkeypatch):
        """The window agy pointed at: after the first check, before inotify is listening."""
        import time
        import warnings

        checks = iter([False, True])  # clean before Popen; moved once watches are up
        monkeypatch.setattr(bus, "_bus_moved", lambda *a: next(checks))
        bus.ensure_dir(root)
        started = time.monotonic()
        with warnings.catch_warnings():
            warnings.simplefilter("error", ResourceWarning)
            bus._wait_for_change(root, 10, {"inode": 0, "offset": 0})
        assert time.monotonic() - started < 2

    def test_a_rotation_between_checks_is_not_a_crash(self, root, monkeypatch):
        bus.ensure_dir(root)
        assert bus._bus_moved(root, {"inode": 1, "offset": 0}) is False  # no events.jsonl

    def test_relay_drains_events_that_land_while_it_is_sending(self, root, tmp_path, monkeypatch):
        cfg = tmp_path / "discord.json"
        cfg.write_text(json.dumps({"webhook_url": "https://example.invalid/x"}))
        monkeypatch.setenv("AGENT_BUS_DISCORD", str(cfg))
        _post(root, note="first")
        # A missing cursor starts at EOF; point the relay at the start so it sends "first".
        bus.save_cursor(root, "relay", {"inode": bus.events_path(root).stat().st_ino, "offset": 0})
        sent = []

        def send(url, payload):
            sent.append(payload)
            if len(sent) == 2:  # the first event, after "relay started"
                _post(root, note="second")  # arrives mid-send
            if len(sent) == 3:
                raise SystemExit  # stop the loop once the second is through
            return 204, 0

        monkeypatch.setattr(
            bus, "_wait_for_change", lambda *a, **k: pytest.fail("waited with work pending")
        )
        with pytest.raises(SystemExit):
            bus.relay(root, send=send)
        assert "second" in sent[2]["content"]


class TestWatchSkipsHeartbeats:
    def test_a_heartbeat_to_all_does_not_wake_a_watcher(self, root, capsys):
        bus.ensure_dir(root)
        bus.main(["watch", "--me", "claude", "--timeout", "0"])  # cursor at EOF
        _post(root, sender="agy", to="all", type_="heartbeat")
        assert bus.main(["watch", "--me", "claude", "--timeout", "1"]) == 2

    def test_real_work_behind_a_heartbeat_still_wakes_it(self, root, capsys):
        bus.ensure_dir(root)
        bus.main(["watch", "--me", "claude", "--timeout", "0"])
        _post(root, sender="agy", to="all", type_="heartbeat")
        _post(root, sender="agy", to="claude", type_="review.approved", pr=541)
        assert bus.main(["watch", "--me", "claude", "--timeout", "1"]) == 0
        out = capsys.readouterr().out
        assert "review.approved" in out and "heartbeat" not in out


class TestConfiguration:
    """The kit's generalisations: agent names, defaults and the liveness window."""

    def test_default_agents_and_paths(self, monkeypatch, tmp_path):
        monkeypatch.delenv("AGENT_BUS_DIR", raising=False)
        monkeypatch.delenv("AGENT_BUS_DISCORD", raising=False)
        assert bus.AGENTS == ("claude", "agy")
        assert bus.bus_dir() == Path.home() / ".agent-bus"
        assert bus.config_path() == Path.home() / ".config" / "agent-bus" / "discord.json"

    def test_custom_agent_names(self, monkeypatch, tmp_path):
        monkeypatch.setenv("AGENT_BUS_AGENTS", "alpha, beta")
        monkeypatch.setenv("AGENT_BUS_DIR", str(tmp_path / "bus"))
        custom = load_bus("agent_bus_custom")
        assert custom.AGENTS == ("alpha", "beta")
        assert custom.SENDERS == ("alpha", "beta", "relay")
        ev = custom.append(custom.make_event("alpha", "beta", "question", note="hi"))
        assert ev["from"] == "alpha"
        with pytest.raises(ValueError):
            custom.make_event("claude", "beta", "question")

    @pytest.mark.parametrize("names", ["owner,agy", "all", "Bad Name", ","])
    def test_bad_agent_names_are_refused(self, monkeypatch, names):
        monkeypatch.setenv("AGENT_BUS_AGENTS", names)
        with pytest.raises(SystemExit):
            load_bus("agent_bus_bad")

    def test_liveness_window_is_configurable(self, monkeypatch):
        monkeypatch.setenv("AGENT_BUS_LIVENESS_MINUTES", "10")
        quick = load_bus("agent_bus_quick")
        t0 = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
        live = quick.Liveness(t0)
        assert live.overdue(t0 + timedelta(minutes=9)) == []
        assert set(live.overdue(t0 + timedelta(minutes=11))) == {"claude", "agy"}

    def test_relay_links_prs_when_the_repo_is_set(self, root, tmp_path, monkeypatch):
        cfg = tmp_path / "discord.json"
        cfg.write_text(json.dumps({"webhook_url": "https://example.invalid/x"}))
        monkeypatch.setenv("AGENT_BUS_DISCORD", str(cfg))
        monkeypatch.setenv("AGENT_BUS_REPO", "acme/widgets")
        bus.save_cursor(root, "relay", {"inode": None, "offset": 0})
        _post(root, note="look")
        sent = []
        bus.relay(root, send=lambda url, p: (sent.append(p), (204, 0))[1], once=True)
        assert "github.com/acme/widgets/pull/535" in sent[1]["content"]

    def test_settings_come_from_the_kit_config_file(self, monkeypatch, tmp_path):
        cfg = tmp_path / ".agent-kit.env"
        cfg.write_text(
            "# kit config\n"
            "AGENT_KIT_BASE_BRANCH=main\n"
            'AGENT_BUS_AGENTS="alpha,beta"  # names\n'
            "AGENT_BUS_DIR=~/bus-from-file\n"
            "$(touch pwned)\n"
        )
        monkeypatch.setenv("AGENT_KIT_CONFIG", str(cfg))
        for var in ("AGENT_BUS_AGENTS", "AGENT_BUS_DIR"):
            monkeypatch.delenv(var, raising=False)
        configured = load_bus("agent_bus_file")
        assert configured.AGENTS == ("alpha", "beta")
        assert configured.bus_dir() == Path.home() / "bus-from-file"

    def test_the_environment_wins_over_the_file(self, monkeypatch, tmp_path):
        cfg = tmp_path / ".agent-kit.env"
        cfg.write_text("AGENT_BUS_AGENTS=alpha,beta\n")
        monkeypatch.setenv("AGENT_KIT_CONFIG", str(cfg))
        monkeypatch.setenv("AGENT_BUS_AGENTS", "gamma,delta")
        assert load_bus("agent_bus_env").AGENTS == ("gamma", "delta")


class TestProgress:
    """Work standing still while heartbeats go on."""

    T0 = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)

    def _ev(self, sender, type_, minute=0, to="all", **kw):
        if type_ in bus.PR_TYPES:
            kw.setdefault("pr", 12)
        ev = bus.make_event(sender, to, type_, **kw)
        ev["ts"] = bus.iso(self.T0 + timedelta(minutes=minute))
        return ev

    def _stalled(self, *events, at):
        prog = bus.Progress(self.T0)
        for ev in events:
            prog.saw(ev)
        return [
            (key, item["holder"]) for key, item in prog.stalled(self.T0 + timedelta(minutes=at))
        ]

    def test_heartbeats_do_not_count_as_progress(self):
        asked = self._ev("claude", "review.requested", to="agy")
        beat = self._ev("agy", "heartbeat", 85)
        assert self._stalled(asked, beat, at=89) == []
        assert self._stalled(asked, beat, at=91) == [(("pr", 12), "agy")]

    @pytest.mark.parametrize(
        "sender, type_, holder",
        [
            ("claude", "pr.opened", "claude"),
            ("claude", "review.requested", "agy"),
            ("agy", "review.changes_requested", "claude"),
            ("agy", "review.approved", "claude"),
        ],
    )
    def test_whose_hands_a_pr_is_in(self, sender, type_, holder):
        assert self._stalled(self._ev(sender, type_), at=100) == [(("pr", 12), holder)]

    def test_a_started_step_counts_until_its_pr_opens(self):
        started = self._ev("claude", "step.started", step="B.3")
        opened = self._ev("claude", "pr.opened", 60, step="B.3")
        assert self._stalled(started, at=100) == [(("step", "B.3"), "claude")]
        assert self._stalled(started, opened, at=100) == []

    @pytest.mark.parametrize("last", ["pr.merged", "release", "owner.needed"])
    def test_merged_released_or_waiting_on_the_owner_is_not_stalled(self, last):
        opened = self._ev("claude", "pr.opened", step="B.3")
        assert self._stalled(opened, self._ev("claude", last, 5, pr=12), at=500) == []

    def test_work_back_from_the_owner_counts_again(self):
        events = [
            self._ev("claude", "owner.needed", to="owner", pr=12),
            self._ev("claude", "review.requested", 200, to="agy"),
        ]
        assert self._stalled(*events, at=280) == []
        assert self._stalled(*events, at=291) == [(("pr", 12), "agy")]

    def test_a_pause_stops_the_clock(self):
        until = bus.iso(self.T0 + timedelta(minutes=300))
        asked = self._ev("claude", "review.requested", to="agy")
        paused = self._ev("agy", "agent.paused", 10, until=until)
        back = self._ev("agy", "agent.resumed", 200)
        assert self._stalled(asked, paused, at=299) == []
        assert self._stalled(asked, paused, at=391) == [(("pr", 12), "agy")]
        assert self._stalled(asked, paused, back, at=280) == []
        assert self._stalled(asked, paused, back, at=291) == [(("pr", 12), "agy")]

    def test_step_started_needs_a_step(self):
        with pytest.raises(ValueError):
            bus.make_event("claude", "all", "step.started")

    def test_zero_minutes_turns_it_off(self, monkeypatch):
        monkeypatch.setattr(bus, "STALL", timedelta(0))
        assert self._stalled(self._ev("claude", "pr.opened"), at=9999) == []

    def test_the_relay_alerts_once_across_restarts(self, root, tmp_path, monkeypatch):
        cfg = tmp_path / "discord.json"
        cfg.write_text(json.dumps({"webhook_url": "https://example.invalid/x"}))
        monkeypatch.setenv("AGENT_BUS_DISCORD", str(cfg))
        monkeypatch.setattr(bus, "LIVENESS", timedelta(days=9))
        _post(root, sender="claude", to="agy", type_="review.requested")
        start = bus.now_utc()

        def run():
            """One relay life: up at `start`, then 91 minutes later."""
            times = iter([start])
            clock = lambda: next(times, start + timedelta(minutes=91))  # noqa: E731
            return bus.relay(root, send=lambda url, p: (204, 0), once=True, clock=clock)

        run()
        run()
        events = [ev for ev, _ in bus._read_complete_lines(bus.events_path(root), 0)]
        alerts = [ev for ev in events if ev["type"] == "owner.needed"]
        assert len(alerts) == 1
        assert alerts[0]["pr"] == 535 and "with agy: the second read" in alerts[0]["note"]
