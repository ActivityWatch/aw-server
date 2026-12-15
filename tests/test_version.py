import subprocess

import pytest

from aw_server import __about__ as about


def _git(cwd, *args, date="2026-12-15T12:00:00Z"):
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        env={
            "GIT_COMMITTER_DATE": date,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.com",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
        },
    )


@pytest.fixture
def repo(tmp_path, monkeypatch):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "one")
    monkeypatch.setattr(about, "workdir", str(tmp_path), raising=False)
    return tmp_path


def test_standard_tag_wins_over_research_tag_on_the_same_commit(repo):
    # git describe picks the newest annotated tag, here the research one,
    # pushed after the standard tag as on the v0.14.4b3 release.
    _git(repo, "tag", "-a", "v0.14.4b3", "-m", "v0.14.4b3")
    _git(
        repo,
        "tag",
        "-a",
        "v0.14.4b3-research",
        "-m",
        "v0.14.4b3-research",
        date="2026-12-15T12:05:00Z",
    )
    assert about.detect_version_git() == "v0.14.4b3"


def test_dev_version_is_based_on_the_last_standard_tag(repo):
    _git(repo, "tag", "-a", "v0.14.4b3", "-m", "v0.14.4b3")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "two")
    _git(repo, "tag", "-a", "v0.14.4b3-research", "-m", "v0.14.4b3-research")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "three")
    assert about.detect_version_git().startswith("v0.14.4b3.dev+")
