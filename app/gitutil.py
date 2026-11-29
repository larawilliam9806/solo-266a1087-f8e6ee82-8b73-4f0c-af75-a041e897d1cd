"""本地 Git 仓库访问：解析提交、取第一父链。"""

from __future__ import annotations

import subprocess


class GitError(RuntimeError):
    pass


def _git(repo: str, *args: str) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", repo, *args],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except FileNotFoundError:
        raise GitError("git executable not found") from None
    except subprocess.TimeoutExpired:
        raise GitError(f"git {' '.join(args)} timed out") from None
    if proc.returncode != 0:
        raise GitError(proc.stderr.strip() or f"git {' '.join(args)} failed")
    return proc.stdout.strip()


def ensure_repo(repo: str) -> None:
    try:
        _git(repo, "rev-parse", "--git-dir")
    except GitError:
        raise GitError(f"{repo} is not a git repository") from None


def resolve_commit(repo: str, rev: str) -> str:
    """把任意引用（SHA/分支/标签）解析成完整提交 SHA。"""
    try:
        return _git(repo, "rev-parse", "--verify", f"{rev}^{{commit}}")
    except GitError:
        raise GitError(f"cannot resolve commit: {rev}") from None


def first_parent_chain(repo: str, good_rev: str, bad_rev: str) -> tuple[str, str, list[str]]:
    """返回 (good完整SHA, bad完整SHA, 第一父链)。

    链上 index 0 是 good，最后一个元素是 bad，中间是按先后排列的提交。
    """
    good = resolve_commit(repo, good_rev)
    bad = resolve_commit(repo, bad_rev)
    if good == bad:
        raise GitError("good_sha and bad_sha refer to the same commit")
    out = _git(repo, "rev-list", "--first-parent", "--reverse", f"{good}..{bad}")
    commits = out.splitlines() if out else []
    if not commits:
        raise GitError(f"{good_rev} is not an ancestor of {bad_rev}: empty first-parent range")
    # 校验 good 确实在 bad 的第一父链上：区间最老提交的第一父必须是 good
    try:
        parent = _git(repo, "rev-parse", "--verify", f"{commits[0]}^1")
    except GitError:
        parent = None
    if parent != good:
        raise GitError(f"{good_rev} is not on the first-parent chain of {bad_rev}")
    if commits[-1] != bad:
        raise GitError("first-parent chain does not end at bad_sha")
    return good, bad, [good, *commits]
