"""Git repository facts read from .git (loose + packed objects). The fixture repo is built with git; the code under test
never runs git."""
import os, shutil, subprocess, sys, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from llav_gate.expand import Expander  # noqa: E402
from llav_gate.facts import facts  # noqa: E402
from llav_gate.repo import RepoView  # noqa: E402


def _git(cwd, *a):
    subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True,
                   env=dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
                            GIT_COMMITTER_EMAIL="t@t"))


def test_branch_unique_commits_packed():
    if not shutil.which("git"):
        return
    d = tempfile.mkdtemp()
    try:
        w = os.path.join(d, "w")
        os.makedirs(w)
        _git(w, "init", "-q", "-b", "main")
        for i in range(3):
            Path(w, f"f{i}").write_text(str(i))
            _git(w, "add", ".")
            _git(w, "commit", "-qm", f"c{i}")
        _git(w, "checkout", "-q", "-b", "exp")
        Path(w, "g").write_text("x")
        _git(w, "add", ".")
        _git(w, "commit", "-qm", "e")
        _git(w, "checkout", "-q", "main")
        _git(w, "gc", "-q")
        Path(w, "f0").write_text("changed")
        repo = RepoView.real(w)
        t = facts(Expander(repo).expand("git branch -D exp", w).units, repo)
        assert "git branch exp: 1 commit that no other branch" in t
        assert "1 tracked file with uncommitted changes (f0)" in t
    finally:
        shutil.rmtree(d)
