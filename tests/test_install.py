"""install.sh warns when git would silently leave an installed file out of the commit."""

import os
import subprocess
from pathlib import Path

INSTALL = Path(__file__).resolve().parents[1] / "install.sh"


def install(tmp_path, gitignore, *args):
    repo = tmp_path / "app"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / ".gitignore").write_text(gitignore)
    cmd = [INSTALL, "--target", repo, "--repo", "acme/app", "--no-labels", "--no-relay", *args]
    env = {**os.environ, "HOME": str(tmp_path)}
    done = subprocess.run(cmd, env=env, capture_output=True, text=True, check=True)
    return [line for line in done.stdout.splitlines() if line.startswith("warning:")]


def test_warns_about_an_ignored_settings_file(tmp_path):
    warnings = install(tmp_path, ".*.env\n", "--apply")
    assert len(warnings) == 1
    assert "git ignores .agent-kit.env" in warnings[0]


def test_dry_run_warns_too(tmp_path):
    assert len(install(tmp_path, "scripts/\n")) == 4


def test_the_suggested_fix_silences_it(tmp_path):
    assert install(tmp_path, ".*.env\n!.agent-kit.env\n", "--apply") == []
