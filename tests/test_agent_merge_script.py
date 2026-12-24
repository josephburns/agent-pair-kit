"""bin/agent-merge.sh refuses every merge the agent-pair contract forbids.

The script runs against a stub `gh` that serves canned JSON, inside a throwaway git repo (the
lock lives in its git dir), so nothing touches GitHub.
"""

import fcntl
import json
import os
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "bin" / "agent-merge.sh"

pytestmark = pytest.mark.skipif(
    not (shutil.which("jq") and shutil.which("flock") and shutil.which("git")),
    reason="needs jq, flock and git",
)

STUB_GH = textwrap.dedent(
    """\
    #!/usr/bin/env bash
    # Stub gh: serves $STUB/<name>.json, records merges.
    args="$*"
    # next <name>: serve <name>.json, or <name>.1.json, <name>.2.json ... first when they exist
    next() {
        local n f
        n=$(cat "$STUB/$1.calls" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "$STUB/$1.calls"
        f="$STUB/$1.$n.json"; [[ -e $f ]] || f="$STUB/$1.json"
        cat "$f"
    }
    case "$args" in
      "repo view"*) echo "owner/repo" ;;
      "pr view"*mergeCommit*) echo "mergesha0000000000000000000000000000000" ;;
      "pr view"*) next pr ;;
      "pr checks"*)
        [[ -e $STUB/checks_error ]] && { echo "stub gh: HTTP 502" >&2; exit 1; }
        next checks ;;
      "run list"*"-q"*)
        # fail_polls holds how many deploy polls fail before one succeeds
        n=$(cat "$STUB/fail_polls" 2>/dev/null || echo 0)
        if (( n > 0 )); then echo $((n - 1)) > "$STUB/fail_polls"; exit 1; fi
        cat "$STUB/run_id" 2>/dev/null ;;
      "run list"*) echo "$args" >> "$STUB/run_lists"; next runs ;;
      "run view"*) cat "$STUB/deploy_result" ;;
      "pr comment"*) echo "$args" >> "$STUB/comments" ;;
      "pr merge"*) echo "$args" >> "$STUB/merged" ;;
      "api -X DELETE"*) echo "$args" >> "$STUB/deleted" ;;
      *) echo "stub gh: unexpected: $args" >&2; exit 1 ;;
    esac
    """
)

HEAD = "bead" * 10
OTHER = "f00d" * 10


def signed(sha=HEAD, by="agy", at="2026-12-20T10:00:00Z", role="OWNER", verdict="Approved-head"):
    body = f"1. Looks right.\n\n{verdict}: {sha}\n\n— {by}"
    return {"body": body, "submittedAt": at, "authorAssociation": role}


GOOD_PR = {
    "state": "OPEN",
    "isDraft": False,
    "baseRefName": "main",
    "headRefName": "test/some-step",
    "headRefOid": HEAD,
    "mergeable": "MERGEABLE",
    "labels": [{"name": "author:claude"}, {"name": "second-read-approved"}],
    "title": "test: some step",
    "reviews": [signed()],
    "comments": [],
}
GOOD_CHECKS = [{"name": "test", "bucket": "pass"}, {"name": "js-test", "bucket": "skipping"}]
GOOD_RUNS = [{"databaseId": 1, "status": "completed", "conclusion": "success", "headSha": "a"}]


@pytest.fixture
def stub(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(STUB_GH)
    gh.chmod(0o755)
    data = tmp_path / "stub"
    data.mkdir()
    (data / "deploy_result").write_text("success")

    def run(pr=GOOD_PR, checks=GOOD_CHECKS, runs=GOOD_RUNS, run_id="999", *extra, env_extra=None):
        (data / "pr.json").write_text(json.dumps(pr))
        (data / "checks.json").write_text(json.dumps(checks))
        (data / "runs.json").write_text(json.dumps(runs))
        if run_id is not None:
            (data / "run_id").write_text(run_id)
        env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_KIT_")}
        env.update({"PATH": f"{bin_dir}:{os.environ['PATH']}", "STUB": str(data)})
        env.update({"AGENT_BUS_DIR": str(tmp_path / "bus"), "AGENT_KIT_MERGE_POLL_SECONDS": "0.1"})
        env.update(env_extra or {})
        return subprocess.run(
            [str(SCRIPT), "42", *extra],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    run.data = data
    run.repo = repo
    run.bus = tmp_path / "bus" / "events.jsonl"
    return run


def _with_labels(*names):
    return {**GOOD_PR, "labels": [{"name": n} for n in names]}


def test_dry_run_passes_a_ready_pr_without_merging(stub):
    result = stub(GOOD_PR, GOOD_CHECKS, GOOD_RUNS, "999", "--dry-run")
    assert result.returncode == 0, result.stderr
    assert "DRY RUN: would merge #42" in result.stdout
    assert not (stub.data / "merged").exists()


def test_merges_pinned_to_the_checked_head_and_waits_for_the_deploy_run(stub):
    result = stub()
    assert result.returncode == 0, result.stderr
    merged = (stub.data / "merged").read_text()
    assert "--squash" in merged
    assert f"--match-head-commit {HEAD}" in merged
    assert "--delete-branch" not in merged
    assert "git/refs/heads/test/some-step" in (stub.data / "deleted").read_text()
    assert "DEPLOY RUN: 999" in result.stdout


@pytest.mark.parametrize(
    "labels, reason",
    [
        (("author:claude",), "no second-read-approved"),
        (("second-read-approved", "second-read-requested"), "has second-read-requested"),
        (("second-read-approved", "changes-requested"), "has changes-requested"),
        (("second-read-approved", "owner-review"), "has owner-review"),
        (("second-read-approved", "owner-merge"), "has owner-merge"),
        (("second-read-approved", "owner-later"), "has owner-later"),
    ],
)
def test_refuses_without_approval_or_with_a_blocking_label(stub, labels, reason):
    result = stub(_with_labels(*labels))
    assert result.returncode == 2
    assert reason in result.stderr
    assert not (stub.data / "merged").exists()


@pytest.mark.parametrize(
    "change, reason",
    [
        ({"state": "MERGED"}, "is MERGED"),
        ({"isDraft": True}, "is a draft"),
        ({"baseRefName": "develop"}, "targets develop"),
        ({"mergeable": "CONFLICTING"}, "is CONFLICTING"),
        ({"mergeable": "UNKNOWN"}, "is UNKNOWN"),
    ],
)
def test_refuses_a_pr_that_is_not_mergeable(stub, change, reason):
    result = stub({**GOOD_PR, **change})
    assert result.returncode == 2
    assert reason in result.stderr


@pytest.mark.parametrize(
    "bucket, reason",
    [
        ("fail", "did not pass: test (fail)"),
        ("cancel", "did not pass: test (cancel)"),
        ("pending", "still running"),
        ("something-new", "did not pass: test (something-new)"),
    ],
)
def test_refuses_on_failed_or_running_checks(stub, bucket, reason):
    result = stub(GOOD_PR, [{"name": "test", "bucket": bucket}])
    assert result.returncode == 2
    assert reason in result.stderr


def test_refuses_when_the_checks_cannot_be_read(stub):
    (stub.data / "checks_error").touch()
    result = stub()
    assert result.returncode == 2
    assert "could not read the checks" in result.stderr
    assert not (stub.data / "merged").exists()


def test_refuses_a_pr_with_no_checks_yet(stub):
    result = stub(GOOD_PR, [])
    assert result.returncode == 2
    assert "no checks yet" in result.stderr


@pytest.mark.parametrize("args", [["--dryrun"], ["-n"], ["--dry-run", "extra"], ["43"]])
def test_refuses_any_argument_but_dry_run(stub, args):
    result = stub(GOOD_PR, GOOD_CHECKS, GOOD_RUNS, "999", *args)
    assert result.returncode == 2
    assert "usage" in result.stderr
    assert not (stub.data / "merged").exists()


def test_a_failed_deploy_poll_is_retried_not_fatal(stub):
    (stub.data / "fail_polls").write_text("1")
    result = stub()
    assert result.returncode == 0, result.stderr
    assert "DEPLOY RUN: 999" in result.stdout


def test_refuses_while_a_deploy_is_running(stub):
    runs = [
        {"databaseId": 2, "status": "in_progress", "conclusion": "", "headSha": "b"},
        *GOOD_RUNS,
    ]
    result = stub(GOOD_PR, GOOD_CHECKS, runs)
    assert result.returncode == 2
    assert "still queued or in progress" in result.stderr


def test_refuses_after_a_failed_deploy(stub):
    runs = [{"databaseId": 2, "status": "completed", "conclusion": "failure", "headSha": "b"}]
    result = stub(GOOD_PR, GOOD_CHECKS, runs)
    assert result.returncode == 2
    assert "ended 'failure'" in result.stderr


def test_refuses_when_another_merge_holds_the_lock(stub, tmp_path):
    lock = tmp_path / "repo" / ".git" / "agent-merge.lock"
    with subprocess.Popen(["flock", str(lock), "sleep", "5"]) as holder:
        try:
            for _ in range(50):  # wait until the holder has the lock
                if subprocess.run(["flock", "-n", str(lock), "true"]).returncode != 0:
                    break
                subprocess.run(["sleep", "0.1"])
            result = stub()
        finally:
            holder.kill()
    assert result.returncode == 3
    assert "BUSY" in result.stderr
    assert not (stub.data / "merged").exists()


class TestKitConfig:
    """The kit's configuration: .agent-kit.env in the worktree, overridden by the environment."""

    def test_a_custom_owner_label_prefix_blocks(self, stub):
        (stub.repo / ".agent-kit.env").write_text("AGENT_KIT_OWNER_LABEL_PREFIX=hold-\n")
        result = stub(_with_labels("second-read-approved", "hold-legal"))
        assert result.returncode == 2
        assert "has hold-legal" in result.stderr

    def test_the_environment_wins_over_the_file(self, stub):
        (stub.repo / ".agent-kit.env").write_text("AGENT_KIT_BASE_BRANCH=develop\n")
        result = stub(env_extra={"AGENT_KIT_BASE_BRANCH": "main"})
        assert result.returncode == 0, result.stderr

    def test_the_base_branch_comes_from_the_file(self, stub):
        (stub.repo / ".agent-kit.env").write_text(
            '# comment\nAGENT_KIT_BASE_BRANCH="develop"  # trunk\n'
        )
        result = stub()
        assert result.returncode == 2
        assert "targets main, not develop" in result.stderr

    def test_the_deploy_workflow_name_is_used(self, stub):
        (stub.repo / ".agent-kit.env").write_text("AGENT_KIT_DEPLOY_WORKFLOW=release.yml\n")
        result = stub()
        assert result.returncode == 0, result.stderr
        assert "--workflow release.yml" in (stub.data / "run_lists").read_text()

    def test_no_deploy_workflow_skips_deploy_gating(self, stub):
        (stub.repo / ".agent-kit.env").write_text("AGENT_KIT_DEPLOY_WORKFLOW=none\n")
        failed = [{"databaseId": 2, "status": "completed", "conclusion": "failure", "headSha": "b"}]
        result = stub(GOOD_PR, GOOD_CHECKS, failed, None)
        assert result.returncode == 0, result.stderr
        assert "MERGED" in result.stdout and "DEPLOY RUN" not in result.stdout
        assert not (stub.data / "run_lists").exists()

    def test_the_file_is_parsed_not_executed(self, stub, tmp_path):
        marker = tmp_path / "pwned"
        (stub.repo / ".agent-kit.env").write_text(f"touch {marker}\nAGENT_KIT_X=$(touch {marker})\n")
        result = stub()
        assert result.returncode == 0, result.stderr
        assert not marker.exists()


class TestApprovalIsForThisCommit:
    """second-read-approved survives a later push, so the gate also wants the approved SHA."""

    def refused(self, stub, reviews, reason, **change):
        result = stub({**GOOD_PR, "reviews": reviews, **change})
        assert result.returncode == 2, result.stdout
        assert reason in result.stderr
        assert not (stub.data / "merged").exists()

    def test_no_approved_head_is_refused(self, stub):
        self.refused(stub, [], "no 'Approved-head")

    def test_the_authors_own_approval_does_not_count(self, stub):
        self.refused(stub, [signed(by="claude")], "agent other than claude")

    def test_an_unsigned_approval_does_not_count(self, stub):
        review = {**signed(), "body": f"Approved-head: {HEAD}"}
        self.refused(stub, [review], "no 'Approved-head")

    def test_a_strangers_approval_does_not_count(self, stub):
        self.refused(stub, [signed(role="NONE")], "no 'Approved-head")

    def test_a_quoted_or_short_sha_does_not_count(self, stub):
        self.refused(stub, [signed(verdict="> Approved-head"), signed(sha=HEAD[:7])], "no 'Appr")

    @pytest.mark.parametrize("labels", [(), ("author:claude", "author:agy")])
    def test_the_author_must_be_known(self, stub, labels):
        pr = _with_labels("second-read-approved", *labels)
        self.refused(stub, [signed()], "exactly one author", labels=pr["labels"])

    def test_the_newest_approval_wins_wherever_it_was_posted(self, stub):
        late = signed(at="2026-12-21T10:00:00Z")
        comment = {**late, "createdAt": late["submittedAt"]}
        del comment["submittedAt"]
        result = stub({**GOOD_PR, "reviews": [signed(sha=OTHER)], "comments": [comment]})
        assert result.returncode == 0, result.stderr

    def test_markdown_and_crlf_are_tolerated(self, stub):
        review = {**signed(), "body": f"ok\r\n**Approved-head:** `{HEAD}`\r\nDone. — agy\r\n"}
        result = stub({**GOOD_PR, "reviews": [review]})
        assert result.returncode == 0, result.stderr


@pytest.fixture
def history(stub, tmp_path):
    """The stub's repo with a real origin: a base, and a branch approved at its first commit."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)

    def git(*args):
        cmd = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args]
        return subprocess.run(
            cmd, cwd=stub.repo, check=True, capture_output=True, text=True
        ).stdout.strip()

    def commit(name, text):
        (stub.repo / name).write_text(text)
        git("add", name)
        git("commit", "-qm", name)
        return git("rev-parse", "HEAD")

    git("checkout", "-qb", "main")
    git("remote", "add", "origin", str(origin))
    commit("shared.py", "one\ntwo\nthree\n")
    git("push", "-q", "origin", "main")
    git("checkout", "-qb", "step")
    approved = commit("feature.py", "if a:\n    b()\n    c()\n")

    def base_moves(name, text):
        git("checkout", "-q", "main")
        commit(name, text)
        git("push", "-q", "origin", "main")
        git("checkout", "-q", "step")

    def merge(head=None):
        head = head or git("rev-parse", "HEAD")
        return stub({**GOOD_PR, "headRefOid": head, "reviews": [signed(sha=approved)]})

    class H:
        pass

    h = H()
    h.git, h.commit, h.base_moves, h.merge, h.approved = git, commit, base_moves, merge, approved
    return h


class TestUpdatedFromBase:
    def test_a_clean_base_merge_keeps_the_approval(self, history):
        history.base_moves("other.py", "x\n")
        history.git("merge", "-q", "--no-edit", "main")
        result = history.merge()
        assert result.returncode == 0, result.stderr

    def test_a_clean_rebase_keeps_the_approval(self, history):
        history.base_moves("other.py", "x\n")
        history.git("rebase", "-q", "main")
        result = history.merge()
        assert result.returncode == 0, result.stderr

    @pytest.mark.parametrize(
        "text", ["if a:\n    b()\n    d()\n", "if a:\n    b()\nc()\n"], ids=["code", "indent"]
    )
    def test_any_edit_after_approval_is_refused(self, history, text):
        history.commit("feature.py", text)
        result = history.merge()
        assert result.returncode == 2
        assert "changed after its approval" in result.stderr

    def test_an_edit_hidden_in_a_base_merge_is_refused(self, history):
        history.base_moves("other.py", "x\n")
        history.git("merge", "-q", "--no-commit", "--no-ff", "main")
        history.commit("feature.py", "sneaky\n")
        result = history.merge()
        assert result.returncode == 2
        assert "changed after its approval" in result.stderr

    def test_a_hand_resolved_conflict_is_refused(self, history):
        history.base_moves("feature.py", "theirs\n")
        merge = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "merge", "main"]
        repo = history.git("rev-parse", "--show-toplevel")
        assert subprocess.run(merge, cwd=repo, capture_output=True).returncode != 0
        history.commit("feature.py", "resolved\n")
        result = history.merge()
        assert result.returncode == 2
        assert "changed after its approval" in result.stderr

    def test_an_approved_commit_that_cannot_be_fetched_never_merges(self, history, stub):
        pr = {**GOOD_PR, "headRefOid": history.approved, "reviews": [signed(sha=OTHER)]}
        result = stub(pr)
        assert result.returncode == 2
        assert "could not fetch" in result.stderr


class TestWait:
    def wait(self, stub, *args, **env):
        return stub(*(args or (GOOD_PR, GOOD_CHECKS, GOOD_RUNS)), "999", "--wait", env_extra=env)

    def events(self, stub):
        return [json.loads(line) for line in stub.bus.read_text().splitlines()]

    def test_waits_for_checks_and_the_running_deploy_then_reports(self, stub):
        pending = [{"name": "test", "bucket": "pending"}]
        (stub.data / "checks.1.json").write_text("[]")
        (stub.data / "checks.2.json").write_text(json.dumps(pending))
        (stub.data / "checks.3.json").write_text(json.dumps(pending))
        running = [{"databaseId": 2, "status": "in_progress", "conclusion": "", "headSha": "b"}]
        (stub.data / "runs.1.json").write_text(json.dumps(running))
        result = self.wait(stub)
        assert result.returncode == 0, result.stderr
        assert result.stdout.count("checks still running") == 1  # said once, not every poll
        assert "DEPLOYED: #42" in result.stdout
        events = self.events(stub)
        assert [e["type"] for e in events] == ["pr.merged", "deploy.succeeded"]
        assert all(e["from"] == "claude" and e["to"] == "all" for e in events)
        assert events[0]["step"] == "some-step"
        comment = (stub.data / "comments").read_text()
        assert "succeeded" in comment and "— claude" in comment

    def test_unreadable_github_is_waited_out(self, stub):
        (stub.data / "pr.1.json").write_text("")
        result = self.wait(stub)
        assert result.returncode == 0, result.stderr

    def test_a_decision_ends_the_wait_at_once(self, stub):
        (stub.data / "checks.1.json").write_text('[{"name": "test", "bucket": "pending"}]')
        (stub.data / "pr.2.json").write_text(
            json.dumps(_with_labels("author:claude", "second-read-approved", "owner-merge"))
        )
        result = self.wait(stub)
        assert result.returncode == 2
        assert "has owner-merge" in result.stderr
        assert not (stub.data / "merged").exists()

    def test_a_failed_check_is_not_waited_out_while_others_run(self, stub):
        checks = [{"name": "a", "bucket": "pending"}, {"name": "b", "bucket": "fail"}]
        result = self.wait(stub, GOOD_PR, checks, GOOD_RUNS)
        assert result.returncode == 2
        assert "did not pass: b (fail)" in result.stderr

    def test_gives_up_without_merging(self, stub):
        checks = [{"name": "test", "bucket": "pending"}]
        result = self.wait(
            stub, GOOD_PR, checks, GOOD_RUNS, AGENT_KIT_MERGE_WAIT_MINUTES="0"
        )
        assert result.returncode == 5
        assert "GAVE UP" in result.stderr and "still running" in result.stderr
        assert not (stub.data / "merged").exists()

    def test_a_failed_deploy_is_reported(self, stub):
        (stub.data / "deploy_result").write_text("failure")
        result = self.wait(stub)
        assert result.returncode == 6
        assert [e["type"] for e in self.events(stub)] == ["pr.merged", "deploy.failed"]

    def test_a_broken_bus_does_not_hide_the_merge(self, stub, tmp_path):
        (tmp_path / "bus").write_text("not a directory")
        result = self.wait(stub)
        assert result.returncode == 0, result.stderr
        assert "could not post pr.merged" in result.stderr

    def test_one_waiter_per_pr(self, stub):
        lock = stub.repo / ".git" / "agent-merge-wait-42.lock"
        lock.touch()
        with open(lock) as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            result = self.wait(stub)
        assert result.returncode == 3
        assert "already has" in result.stderr

    def test_waits_for_another_merge(self, stub):
        lock = stub.repo / ".git" / "agent-merge.lock"
        with subprocess.Popen(["flock", str(lock), "sleep", "1"]):
            result = self.wait(stub)
        assert result.returncode == 0, result.stderr

    def test_the_merge_lock_is_free_while_waiting(self, stub):
        """One PR's slow CI must not hold back another PR's merge."""
        lock = stub.repo / ".git" / "agent-merge.lock"
        gh = stub.data.parent / "bin" / "gh"
        # The probe is a fake `sleep`: it records whether the lock is free at each pause.
        probe = gh.parent / "sleep"
        probe.write_text(
            f'#!/usr/bin/env bash\nflock -n "{lock}" echo free >> "$STUB/probe" '
            f'|| echo held >> "$STUB/probe"\n'
        )
        probe.chmod(0o755)
        (stub.data / "checks.1.json").write_text('[{"name": "test", "bucket": "pending"}]')
        result = self.wait(stub)
        assert result.returncode == 0, result.stderr
        assert (stub.data / "probe").read_text().split() == ["free"]

    def test_without_wait_nothing_is_announced(self, stub):
        assert stub().returncode == 0
        assert not stub.bus.exists() and not (stub.data / "comments").exists()
