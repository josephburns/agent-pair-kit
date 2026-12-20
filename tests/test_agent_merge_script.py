"""bin/agent-merge.sh refuses every merge the agent-pair contract forbids.

The script runs against a stub `gh` that serves canned JSON, inside a throwaway git repo (the
lock lives in its git dir), so nothing touches GitHub.
"""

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
    case "$args" in
      "repo view"*) echo "owner/repo" ;;
      "pr view"*mergeCommit*) echo "mergesha0000000000000000000000000000000" ;;
      "pr view"*) cat "$STUB/pr.json" ;;
      "pr checks"*)
        [[ -e $STUB/checks_error ]] && { echo "stub gh: HTTP 502" >&2; exit 1; }
        cat "$STUB/checks.json" ;;
      "run list"*"-q"*)
        # fail_polls holds how many deploy polls fail before one succeeds
        n=$(cat "$STUB/fail_polls" 2>/dev/null || echo 0)
        if (( n > 0 )); then echo $((n - 1)) > "$STUB/fail_polls"; exit 1; fi
        cat "$STUB/run_id" 2>/dev/null ;;
      "run list"*) echo "$args" >> "$STUB/run_lists"; cat "$STUB/runs.json" ;;
      "pr merge"*) echo "$args" >> "$STUB/merged" ;;
      "api -X DELETE"*) echo "$args" >> "$STUB/deleted" ;;
      *) echo "stub gh: unexpected: $args" >&2; exit 1 ;;
    esac
    """
)

GOOD_PR = {
    "state": "OPEN",
    "isDraft": False,
    "baseRefName": "main",
    "headRefName": "test/some-step",
    "headRefOid": "headsha000000000000000000000000000000000",
    "mergeable": "MERGEABLE",
    "labels": [{"name": "author:claude"}, {"name": "second-read-approved"}],
    "title": "test: some step",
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

    def run(pr=GOOD_PR, checks=GOOD_CHECKS, runs=GOOD_RUNS, run_id="999", *extra, env_extra=None):
        (data / "pr.json").write_text(json.dumps(pr))
        (data / "checks.json").write_text(json.dumps(checks))
        (data / "runs.json").write_text(json.dumps(runs))
        if run_id is not None:
            (data / "run_id").write_text(run_id)
        env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_KIT_")}
        env.update({"PATH": f"{bin_dir}:{os.environ['PATH']}", "STUB": str(data)})
        env.update(env_extra or {})
        return subprocess.run(
            [str(SCRIPT), "42", *extra], cwd=repo, env=env, capture_output=True, text=True
        )

    run.data = data
    run.repo = repo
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
    assert "--match-head-commit headsha000000000000000000000000000000000" in merged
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
