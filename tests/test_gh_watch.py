"""bin/gh-watch.sh: wakes a coordinator for PRs waiting on it, and for GitHub changes.

Runs against a stub `gh` that serves canned JSON from files, inside a throwaway git repo.
"""

import fcntl
import json
import os
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "bin" / "gh-watch.sh"

pytestmark = pytest.mark.skipif(
    not (shutil.which("jq") and shutil.which("git")), reason="needs jq and git"
)

# The first two `pr list` reads see prs.json; later ones see prs2.json when it exists.
STUB_GH = textwrap.dedent(
    """\
    #!/usr/bin/env bash
    case "$*" in
      "pr list"*)
        n=$(cat "$STUB/calls" 2>/dev/null || echo 0); echo $((n + 1)) > "$STUB/calls"
        if (( n >= 2 )) && [[ -e $STUB/prs2.json ]]; then cat "$STUB/prs2.json"
        else cat "$STUB/prs.json"; fi ;;
      "run list"*) echo "$*" >> "$STUB/run_lists"; 
        n=$(cat "$STUB/run_calls" 2>/dev/null || echo 0); echo $((n + 1)) > "$STUB/run_calls"
        if (( n >= 1 )) && [[ -e $STUB/runs2.json ]]; then cat "$STUB/runs2.json"
        else cat "$STUB/runs.json" 2>/dev/null || echo '[]'; fi ;;
      *) echo "stub gh: unexpected: $*" >&2; exit 1 ;;
    esac
    """
)


def pr(n, *labels, head="h"):
    return {"number": n, "headRefOid": head, "labels": [{"name": x} for x in labels]}


@pytest.fixture
def watch(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gh").write_text(STUB_GH)
    (bin_dir / "gh").chmod(0o755)
    data = tmp_path / "stub"
    data.mkdir()

    def run(prs, prs2=None, me="claude", **env_extra):
        (data / "prs.json").write_text(json.dumps(prs))
        if prs2 is not None:
            (data / "prs2.json").write_text(json.dumps(prs2))
        env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_KIT_")}
        env.update(
            {
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "STUB": str(data),
                "AGENT_KIT_WATCH_INTERVAL": "0",
                "AGENT_KIT_WATCH_TICKS": "3",
                **env_extra,
            }
        )
        return subprocess.run(
            [str(SCRIPT), "--me", me, "--dir", str(repo)],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    run.data = data
    run.repo = repo
    return run


def test_another_agents_pr_asking_for_a_second_read_is_waiting(watch):
    result = watch([pr(7, "author:agy", "second-read-requested")])
    assert result.returncode == 0
    assert "WAITING ON CLAUDE:" in result.stdout and "#7 " in result.stdout


def test_my_own_review_request_is_not_waiting_on_me(watch):
    result = watch([pr(7, "author:claude", "second-read-requested")])
    assert "WAITING" not in result.stdout
    assert "no change" in result.stdout


@pytest.mark.parametrize("label", ["second-read-approved", "changes-requested"])
def test_my_pr_back_from_review_is_waiting(watch, label):
    result = watch([pr(9, "author:claude", label)])
    assert "WAITING ON CLAUDE:" in result.stdout and "#9 " in result.stdout


def test_owner_labels_take_a_pr_out_of_the_agents_hands(watch):
    result = watch([pr(9, "author:claude", "second-read-approved", "owner-merge")])
    assert "WAITING" not in result.stdout


def test_works_for_any_agent_name(watch):
    result = watch([pr(3, "author:claude", "second-read-requested")], me="agy")
    assert "WAITING ON AGY:" in result.stdout


def test_the_ignore_file_hides_a_pr(watch):
    common = watch.repo / ".git"
    (common / "agent-watch-ignore-claude").write_text("9\n")
    result = watch(
        [pr(9, "author:claude", "second-read-approved"), pr(10, "author:agy", "changes-requested")]
    )
    assert "WAITING" not in result.stdout


def test_a_label_change_wakes_it(watch):
    result = watch(
        [pr(5, "author:agy", "changes-requested")],
        [pr(5, "author:agy", "second-read-requested", head="h2")],
    )
    assert result.stdout.startswith("CHANGED")


def test_deploys_are_watched_on_the_configured_workflow(watch):
    (watch.repo / ".agent-kit.env").write_text("AGENT_KIT_DEPLOY_WORKFLOW=ship.yml\n")
    watch([])
    assert "--workflow ship.yml --branch main" in (watch.data / "run_lists").read_text()


def test_bad_arguments_are_refused(watch, tmp_path):
    result = subprocess.run([str(SCRIPT), "--me", "Bad Name"], capture_output=True, text=True)
    assert result.returncode == 1 and "usage" in result.stderr


def test_a_pr_with_a_merge_waiter_is_not_reported(watch):
    lock = watch.repo / ".git" / "agent-merge-wait-9.lock"
    lock.touch()
    prs = [pr(9, "author:claude", "second-read-approved")]
    with open(lock) as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert "WAITING" not in watch(prs).stdout
    assert "#9 " in watch(prs).stdout  # a lock file left by a finished waiter hides nothing


def test_only_a_finished_deploy_wakes_it(watch):
    done = {"databaseId": 1, "status": "completed", "conclusion": "success"}
    started = {"databaseId": 2, "status": "in_progress", "conclusion": ""}
    (watch.data / "runs.json").write_text(json.dumps([done]))
    (watch.data / "runs2.json").write_text(json.dumps([started, done]))
    assert "no change" in watch([]).stdout
    (watch.data / "run_calls").unlink()
    failed = {**started, "status": "completed", "conclusion": "failure"}
    (watch.data / "runs2.json").write_text(json.dumps([failed, done]))
    assert watch([]).stdout.startswith("CHANGED")
