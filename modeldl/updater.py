"""Update from your git. The app folder is a clone of your repo, so this is fetch + fast-forward."""
import os
import shutil
import subprocess

from . import PKG, ROOT


class UpdateError(RuntimeError):
    pass


def _git(*args) -> str:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")     # never hang on a password prompt
    try:
        r = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True,
                           timeout=120, env=env)
    except (OSError, subprocess.SubprocessError) as e:
        raise UpdateError(f"git could not run: {e}")
    if r.returncode != 0:
        msg = (r.stderr or r.stdout).strip()
        hint = ""
        if args and args[0] == "fetch":
            hint = " If the repo is private, git on this PC needs to be signed in to GitHub."
        raise UpdateError(f"git {' '.join(args)} failed: {msg}{hint}")
    return r.stdout.strip()


def _version_of(text: str) -> str:
    return (text or "").strip() or "unknown"


def fetch_status(step, branch: str = "main") -> dict:
    """Looks at GitHub without changing anything. step(i, n, message) is called as each stage begins."""
    step(1, 3, "Looking at the app folder")
    if not (ROOT / ".git").exists() or not shutil.which("git"):
        raise UpdateError("This copy of the app is not a git clone, so it can't pull updates. "
                          "Clone it with: cd ~ && git clone https://github.com/Benny79/ll-dl")
    step(2, 3, "Fetching from GitHub")
    _git("fetch", "origin", branch)
    step(3, 3, "Comparing versions")
    behind = int(_git("rev-list", "--count", "HEAD..FETCH_HEAD") or 0)
    try:
        remote = _version_of(_git("show", "FETCH_HEAD:modeldl/VERSION"))
    except UpdateError:
        remote = "unknown"
    return {"behind": behind, "remote_version": remote,
            "local_version": _version_of((PKG / "VERSION").read_text() if (PKG / "VERSION").exists() else "")}


def apply_update(step) -> str:
    """Fast-forwards to what fetch_status found. Returns the new version."""
    step(1, 3, "Checking for local edits")
    if _git("status", "--porcelain", "--untracked-files=no"):
        raise UpdateError("You have local changes in the app folder. Commit or stash them "
                          "(git stash), then update again.")
    step(2, 3, "Applying the update (fast-forward only)")
    _git("merge", "--ff-only", "FETCH_HEAD")
    step(3, 3, "Verifying")
    return _version_of((PKG / "VERSION").read_text())
