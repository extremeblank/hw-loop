"""Git operations, including the rollback that keeps agents honest.

`rollback_to_latest_github` restores the working tree to the newest commit the remote
has — the agents cannot keep half-fixed garbage or a clever workaround, because every
failed attempt starts again from GitHub.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from hwloop import config as cfgmod
from hwloop.findings import Finding


def git(repo: Path, *args: str, timeout: int = 180) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=repo, text=True, capture_output=True, timeout=timeout,
    )


def ok(res: subprocess.CompletedProcess) -> bool:
    return res.returncode == 0


@dataclass
class RepoState:
    is_repo: bool
    has_remote: bool
    branch: str
    head: str
    upstream: str
    dirty: list[str] = field(default_factory=list)
    message: str = ""


def status(cfg) -> RepoState:
    repo = cfg.repo_dir
    if not (repo / ".git").exists():
        return RepoState(False, False, cfg.branch, "", "", message="not a git repo")
    head = git(repo, "rev-parse", "--short", "HEAD").stdout.strip()
    up = git(repo, "rev-parse", "--short", f"{cfg.remote_name}/{cfg.branch}").stdout.strip()
    has_remote = ok(git(repo, "remote", "get-url", cfg.remote_name))
    porcelain = git(repo, "status", "--porcelain").stdout.splitlines()
    dirty = [ln[3:].strip().split(" -> ")[-1] for ln in porcelain if len(ln) >= 4]
    return RepoState(True, has_remote, cfg.branch, head, up if ok(git(repo, "cat-file", "-e", up)) else "",
                     dirty, f"head={head} upstream={up or 'none'}")


def create_private_repo(cfg, name: str, description: str = "") -> tuple[bool, str]:
    """Create the ending-point repo from the shell, privately, and seed it.

    Uses the GitHub CLI when it is authenticated; otherwise falls back to a local
    private repo so the loop still runs offline (pushing then reports instead of lying).
    """
    repo = cfg.repo_dir
    repo.mkdir(parents=True, exist_ok=True)

    if not (repo / ".git").exists():
        init = git(repo, "init", "-b", cfg.branch)
        if not ok(init):
            return False, f"git init failed: {init.stderr.strip()}"

    if not ok(git(repo, "remote", "get-url", cfg.remote_name)):
        git(repo, "remote", "add", cfg.remote_name, str(_fallback_remote(cfg)))

    gh = subprocess.run(["gh", "auth", "status"], text=True, capture_output=True, timeout=60)
    if gh.returncode == 0:
        create = subprocess.run(
            ["gh", "repo", "create", name, "--private", "--source", str(repo),
             "--remote", cfg.remote_name, "--push", "--description", description or name],
            text=True, capture_output=True, timeout=180,
        )
        if create.returncode == 0:
            return True, f"created private GitHub repo `{name}` via gh: {create.stdout.strip()}"
        add = subprocess.run(
            ["git", "remote", "set-url", cfg.remote_name,
             f"https://github.com/{_gh_user()}/{name}.git"],
            cwd=repo, text=True, capture_output=True, timeout=60,
        )
        if ok(add):
            push = git(repo, "push", "-u", cfg.remote_name, cfg.branch)
            if ok(push):
                return True, f"linked and pushed private repo `{name}`"
        return False, f"gh repo create failed: {(create.stderr or create.stdout).strip()}"

    return False, (
        "gh is not authenticated (run `gh auth login`). Local private repo is ready; "
        "push/rollback will use the local 'origin' until GitHub is linked."
    )


def _gh_user() -> str:
    res = subprocess.run(["gh", "api", "user", "--jq", ".login"],
                         text=True, capture_output=True, timeout=60)
    return res.stdout.strip() or "you"


def _fallback_remote(cfg) -> Path:
    # A local bare remote stands in for GitHub so rollback semantics are identical offline.
    mirror = cfg.project_root / ".scratch" / "origin-mirror.git"
    mirror.parent.mkdir(parents=True, exist_ok=True)
    if not mirror.exists():
        subprocess.run(["git", "init", "--bare", str(mirror)], text=True,
                       capture_output=True, timeout=60)
    return mirror


def fetch_latest(cfg) -> str:
    """Ask GitHub for its newest commit. Returns the upstream sha ('' if unknown)."""
    git(cfg.repo_dir, "fetch", "--quiet", cfg.remote_name, cfg.branch)
    res = git(cfg.repo_dir, "rev-parse", "--short", f"{cfg.remote_name}/{cfg.branch}")
    return res.stdout.strip() if ok(res) else ""


def rollback_to_latest_github(cfg, reason: Finding | None = None) -> tuple[str, list[str]]:
    """Discard everything local and restore the latest commit from GitHub.

    Returns (upstream_sha, discarded_file_list). The reason is the gate finding that
    forced it, so the journal connects the rollback to the exact failure.

    The journal is deliberately *not* discarded: it is the record of every attempt, and
    `git reset --hard`/`git clean -fd` would otherwise erase the very history the next
    agents and the GitHub expert depend on.
    """
    upstream = fetch_latest(cfg)
    discarded = [f for f in status(cfg).dirty if f != cfg.journal_name]

    journal_path = cfg.journal_path
    saved_journal = journal_path.read_text(encoding="utf-8") if journal_path.exists() else None

    if upstream:
        git(cfg.repo_dir, "reset", "--hard", upstream)
    else:
        # No upstream yet: fall back to the last commit that actually passed the gates.
        last = git(cfg.repo_dir, "rev-parse", "--short", "HEAD")
        git(cfg.repo_dir, "reset", "--hard", "HEAD")
        upstream = last.stdout.strip() if ok(last) else ""
    git(cfg.repo_dir, "clean", "-fd")

    if saved_journal is not None:
        current = journal_path.read_text(encoding="utf-8") if journal_path.exists() else None
        if current != saved_journal:
            journal_path.write_text(saved_journal, encoding="utf-8")

    return upstream, discarded


def commit_local(cfg, message: str) -> str:
    git(cfg.repo_dir, "add", "-A")
    res = git(cfg.repo_dir, "-c", "user.name=hw-loop", "-c", "user.email=hw-loop@local",
              "commit", "-m", message)
    if not ok(res):
        return ""
    return git(cfg.repo_dir, "rev-parse", "--short", "HEAD").stdout.strip()


def seed_repo(cfg, files: dict[str, str]) -> list[str]:
    """Write harness files into the repo (harness only, never agents)."""
    written: list[str] = []
    for rel, content in files.items():
        path = cfg.repo_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        written.append(rel)
    return written
