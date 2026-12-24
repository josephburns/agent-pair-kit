"""bin/agent-start.sh: checks, refreshes the worktrees and starts one coordinator.

Runs on throwaway repos with stub claude, agy, gh, systemctl and wl-copy; no agent is started.
"""

import fcntl
import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "bin" / "agent-start.sh"

pytestmark = pytest.mark.skipif(
    not (shutil.which("flock") and shutil.which("git")), reason="needs flock and git"
)

# An agent stub records where it ran and its arguments, NUL-separated (the prompt has newlines).
AGENT = """#!/usr/bin/env bash
if [[ "$1 $2" == "server status" ]]; then cat "$STUB/agy_status" 2>/dev/null; exit 0; fi
pwd > "$STUB/cwd"; printf '%s\\0' "$(basename "$0")" "$@" > "$STUB/argv"
flock -n "$STUB/../app/.git/agent-start-$(basename "$0").lock" true; echo $? > "$STUB/lock_free"
exit "$(cat "$STUB/agent_exit" 2>/dev/null || echo 0)"
"""
PROMPT = "# Prompt\n\nPaste this:\n\n```\nYou are {name}.\nDo the work.\n```\n\n```\nnot this\n```\n"


class Setup:
    def __init__(self, tmp):
        self.tmp, self.main, self.stub = tmp, tmp / "app", tmp / "stub"
        self.bus, self.bin = tmp / "bus", tmp / "bin"
        for d in (self.stub, self.bus, self.bin):
            d.mkdir()
        stubs = {
            "claude": AGENT,
            "agy": AGENT,
            "gh": '#!/usr/bin/env bash\ncat "$STUB/merged" 2>/dev/null\n',
            "systemctl": '#!/usr/bin/env bash\n[[ ! -e $STUB/relay_down ]]\n',
            "wl-copy": '#!/usr/bin/env bash\ncat > "$STUB/clipboard"\n',
        }
        for name, body in stubs.items():
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)
        (self.stub / "agy_status").write_text("Status: running\nPID: 1\n")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", tmp / "origin"], check=True)
        subprocess.run(["git", "clone", "-q", tmp / "origin", self.main], check=True)
        self.git("checkout", "-q", "-B", "main")
        prompts = self.main / "docs/agents/prompts"
        prompts.mkdir(parents=True)
        (prompts / "claude-loop.md").write_text(PROMPT.format(name="claude"))
        (prompts / "agy-coordinator.md").write_text(PROMPT.format(name="agy"))
        (self.main / "docs/agents/agy-settings.json").write_text("{}")
        (self.main / "scripts").mkdir()
        shutil.copy(SCRIPT, self.main / "scripts")
        self.env_file()
        self.commit("start")
        for agent in ("claude", "agy"):
            for role in ("", "-review", "-merge"):
                self.git("worktree", "add", "-q", "--detach", self.tree(agent, role), "main")

    def env_file(self, extra=""):
        (self.main / ".agent-kit.env").write_text(
            f"AGENT_BUS_DIR={self.bus}\nAGENT_KIT_RELAY_UNIT=the-relay\n{extra}"
        )

    def tree(self, agent, role=""):
        return self.tmp / f"app-{agent}{role}"

    def git(self, *args, cwd=None):
        ident = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        out = subprocess.run(
            ["git", *ident, *args], cwd=cwd or self.main, check=True, capture_output=True, text=True
        )
        return out.stdout.strip()

    def commit(self, name, cwd=None, push=True):
        cwd = cwd or self.main
        (cwd / name).write_text(name)
        self.git("add", "-A", cwd=cwd)
        self.git("commit", "-qm", name, cwd=cwd)
        if push:
            self.git("push", "-q", "origin", "HEAD:main", cwd=cwd)
        return self.git("rev-parse", "HEAD", cwd=cwd)

    def head(self, tree):
        return self.git("rev-parse", "HEAD", cwd=tree)

    def run(self, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("AGENT_KIT_", "AGENT_BUS_"))}
        env.update({"PATH": f"{self.bin}:{os.environ['PATH']}", "STUB": str(self.stub)})
        return subprocess.run(
            [self.main / "scripts/agent-start.sh", *args],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    @property
    def argv(self):
        path = self.stub / "argv"
        return path.read_text().split("\0")[:-1] if path.exists() else None


@pytest.fixture
def app(tmp_path):
    return Setup(tmp_path)


def refused(app, result, *words):
    assert result.returncode == 2, result.stdout + result.stderr
    for word in words:
        assert word in result.stderr
    assert app.argv is None


def test_starts_claude_in_its_worktree_with_the_prompt(app):
    result = app.run("claude")
    assert result.returncode == 0, result.stderr
    assert (app.stub / "cwd").read_text().strip() == str(app.tree("claude"))
    prompt = "/loop You are claude.\nDo the work."
    assert app.argv == ["claude", "--model", "sonnet", "--effort", "low", prompt]


def test_starts_agy_with_its_directories_and_settings(app):
    app.env_file("AGENT_KIT_AGY_MODEL=some-model\nAGENT_KIT_AGY_EFFORT=medium # why not\n")
    result = app.run("agy", "--note", "start with B.3")
    assert result.returncode == 0, result.stderr
    merge = app.tree("agy", "-merge")
    dirs = [app.main, app.bus, app.tree("agy", "-review"), merge]
    assert app.argv == [
        "agy", "--server", "--model", "some-model", "--effort", "medium",
        *[x for d in dirs for x in ("--add-dir", str(d))],
        "--settings", f"{merge}/docs/agents/agy-settings.json", "--prompt-interactive",
        "You are agy.\nDo the work.\n\nFrom the owner, for this start only: start with B.3",
    ]  # fmt: skip


def test_the_agents_exit_code_is_passed_on(app):
    (app.stub / "agent_exit").write_text("7")
    assert app.run("claude").returncode == 7


def test_paste_copies_the_prompt_instead(app):
    assert app.run("claude", "--paste").returncode == 0
    assert app.argv == ["claude", "--model", "sonnet", "--effort", "low"]
    assert (app.stub / "clipboard").read_text() == "/loop You are claude.\nDo the work.\n"


def test_moves_idle_worktrees_and_uses_the_newest_prompt(app):
    path = app.main / "docs/agents/prompts/claude-loop.md"
    path.write_text(path.read_text().replace("Do the work.", "Do the new work."))
    new = app.commit("later")
    assert app.run("claude").returncode == 0
    for role in ("", "-review", "-merge"):
        assert app.head(app.tree("claude", role)) == new
    assert app.head(app.tree("agy")) != new
    assert "Do the new work." in app.argv[-1]


def test_dry_run_moves_and_starts_nothing(app):
    before = app.head(app.tree("claude"))
    app.commit("later")
    result = app.run("claude", "--dry-run")
    assert result.returncode == 0
    assert "would run" in result.stdout
    assert app.argv is None
    assert app.head(app.tree("claude")) == before


def test_unfinished_work_is_left_alone(app):
    work = app.tree("claude")
    app.git("checkout", "-qb", "web/step", cwd=work)
    head = app.commit("wip", cwd=work, push=False)
    app.commit("later")
    result = app.run("claude")
    assert result.returncode == 0
    assert "unfinished work on web/step" in result.stdout
    assert app.head(work) == head
    assert app.git("symbolic-ref", "--short", "HEAD", cwd=work) == "web/step"


def test_a_squash_merged_branch_counts_as_finished(app):
    work = app.tree("claude")
    app.git("checkout", "-qb", "web/step", cwd=work)
    (app.stub / "merged").write_text(app.commit("done", cwd=work, push=False) + "\n")
    new = app.commit("later")
    assert app.run("claude").returncode == 0
    assert app.head(work) == new
    # A commit added after the merge is work again.
    app.git("checkout", "-q", "web/step", cwd=work)
    extra = app.commit("extra", cwd=work, push=False)
    assert app.run("claude").returncode == 0
    assert app.head(work) == extra


@pytest.mark.parametrize("role", ["", "-review"])
def test_uncommitted_changes_are_left_alone(app, role):
    tree = app.tree("claude", role)
    before = app.head(tree)
    (tree / "start").write_text("edited")
    app.commit("later")
    assert app.run("claude").returncode == 0
    assert app.head(tree) == before
    assert (tree / "start").read_text() == "edited"


def test_a_dirty_merge_worktree_refuses(app):
    (app.tree("claude", "-merge") / "stray").write_text("x")
    refused(app, app.run("claude"), "uncommitted changes")


@pytest.mark.parametrize("lock", ["app/.git/agent-start-claude.lock", "bus/cursor-claude.lock"])
def test_refuses_while_the_agent_is_running(app, lock):
    with open(app.tmp / lock, "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        refused(app, app.run("claude"), "claude")
        assert app.run("agy").returncode == 0  # the other agent is free to start


def test_holds_its_lock_while_the_agent_runs_and_not_after(app):
    assert app.run("claude").returncode == 0
    assert (app.stub / "lock_free").read_text().strip() == "1"
    assert app.run("claude").returncode == 0


def test_refuses_without_the_relay_unless_it_is_not_checked(app):
    (app.stub / "relay_down").touch()
    refused(app, app.run("claude"), "relay", "the-relay")
    (app.main / ".agent-kit.env").write_text(f"AGENT_BUS_DIR={app.bus}\nAGENT_KIT_RELAY_UNIT=none\n")
    assert app.run("claude").returncode == 0


def test_agy_needs_its_server_and_claude_does_not(app):
    (app.stub / "agy_status").write_text("Status: not running\n")
    refused(app, app.run("agy"), "agy server start")
    assert app.run("claude").returncode == 0


def test_refuses_a_missing_worktree(app):
    app.git("worktree", "remove", app.tree("claude", "-review"))
    refused(app, app.run("claude"), "worktree add")


@pytest.mark.parametrize("text", ["```\nYou are {{AGENT}}.\n```\n", "no block here\n"])
def test_refuses_an_unusable_prompt(app, text):
    (app.main / "docs/agents/prompts/claude-loop.md").write_text(text)
    app.commit("bad")
    refused(app, app.run("claude"), "claude-loop.md")


@pytest.mark.parametrize("args", [[], ["gpt"], ["claude", "--dryrun"], ["claude", "--note"]])
def test_bad_arguments_start_nothing(app, args):
    refused(app, app.run(*args), "usage")
