"""Small, careful wrappers around the git command line."""

from __future__ import annotations

import os
import subprocess
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from agent_praxis.errors import PraxisError


class GitError(PraxisError):
    def __init__(self, args: list[str], proc: subprocess.CompletedProcess):
        self.proc = proc
        detail = (proc.stderr or proc.stdout or "").strip()
        super().__init__(f"git {' '.join(args)} did not work:\n{detail}")


def git(args: list[str], cwd: Path | str, check: bool = True, stdin: str | None = None,
        env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    """Run git in *cwd*. *env* adds variables for this one command (a copied commit keeps its author that way)."""
    more, env = env or {}, dict(os.environ)
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    env["GIT_EDITOR"] = "true"  # never open an editor and wait for a person
    env["LC_ALL"] = env.get("LC_ALL", "C")
    env.update(agent_env(cwd))
    env.update(more)
    try:
        proc = subprocess.run(
            ["git", *args], check=False, cwd=str(cwd), capture_output=True, text=True,
            encoding="utf-8", errors="replace", env=env, input=stdin,
            stdin=None if stdin is not None else subprocess.DEVNULL,  # git never waits for a keyboard
        )
    except FileNotFoundError as exc:
        raise PraxisError("Praxis needs git, and git is not installed (or not on the PATH). Install it from "
                          "https://git-scm.com/downloads, then open a new terminal and try again.") from exc
    if check and proc.returncode != 0:
        raise GitError(args, proc)
    return proc


def out(args: list[str], cwd: Path | str) -> str:
    return git(args, cwd).stdout.strip()


@dataclass
class Repo:
    root: Path     # the main project folder (the main working tree)
    common: Path   # the git folder shared by every worktree

    @property
    def state_dir(self) -> Path:
        return self.common / "praxis"

    @property
    def name(self) -> str:
        return self.root.name


class NotAGitProject(PraxisError):
    """The folder is in no git project at all (as opposed to one git cannot use)."""


def find_repo(start: Path | str | None = None) -> Repo:
    here = Path(start or os.getcwd())
    if not here.is_dir():
        raise PraxisError(f"{here} is not a folder that exists.")
    proc = git(["rev-parse", "--git-common-dir"], here, check=False)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        if "not a git repository" in detail.lower():
            raise NotAGitProject(
                f"{here} is not inside a git project. Open your project folder first. If the project has never "
                "used git, run `praxis init` in its folder: Praxis sets git up for it, without changing your files."
            )
        raise PraxisError(f"git cannot use the project at {here}:\n{detail}")
    common = Path(proc.stdout.strip())
    if not common.is_absolute():
        common = (here / common)
    common = common.resolve()
    root = None
    for entry in worktrees_at(here):
        root = entry["worktree"]
        break
    if root is None or entry.get("bare"):
        raise PraxisError("This git project has no main folder (it is a 'bare' repository). Praxis needs a normal project folder.")
    return Repo(root=Path(root).resolve(), common=common)


def worktrees_at(cwd: Path | str) -> list[dict]:
    """Every working tree of the project, the main folder first."""
    entries: list[dict] = []
    current: dict = {}
    for line in git(["worktree", "list", "--porcelain"], cwd).stdout.splitlines():
        if not line.strip():
            if current:
                entries.append(current)
            current = {}
            continue
        key, _, value = line.partition(" ")
        current[key] = value if value else True
    if current:
        entries.append(current)
    return entries


def branch_checked_out_at(cwd: Path | str, branch: str, entries: list[dict] | None = None) -> Path | None:
    for entry in worktrees_at(cwd) if entries is None else entries:
        if entry.get("branch") == f"refs/heads/{branch}":
            return Path(entry["worktree"])
    return None


def rev(cwd: Path | str, ref: str) -> str | None:
    proc = git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd, check=False)
    return proc.stdout.strip() or None


def branch_exists(cwd: Path | str, branch: str) -> bool:
    return rev(cwd, f"refs/heads/{branch}") is not None


def current_branch(cwd: Path | str) -> str | None:
    proc = git(["symbolic-ref", "--quiet", "--short", "HEAD"], cwd, check=False)
    return proc.stdout.strip() or None


# `git status` only reads. Without this it may also refresh the folder's index, taking its lock: `praxis status`
# reading another agent's folder must never make that agent's own git command fail on a locked index.
READ_ONLY = "--no-optional-locks"


def status_entries(cwd: Path | str, untracked: bool = True) -> list[tuple[str, str]]:
    """(two-letter state, path) for every file that is not committed yet (ignored files do not count); the state
    is "??" for a file git does not track. With untracked=False, only files git already tracks."""
    mode = "--untracked-files=all" if untracked else "--untracked-files=no"
    raw = git([READ_ONLY, "status", "--porcelain=v1", "-z", mode], cwd).stdout
    parts = raw.split("\0")
    found: list[tuple[str, str]] = []
    i = 0
    while i < len(parts):
        item = parts[i]
        i += 1
        if len(item) < 4:
            continue
        found.append((item[:2], item[3:]))
        if item[0] in "RC":  # a rename carries its old name next
            i += 1
    return found


def dirty_files(cwd: Path | str, untracked: bool = True) -> list[str]:
    """Changed, new or deleted files that are not committed yet (ignored files do not count).
    With untracked=False, only files git already tracks."""
    return [path for _state, path in status_entries(cwd, untracked)]


_IDENTITY: dict[str, list[str]] = {}  # per folder, for one praxis command (cli.run empties it)


def identity_args(cwd: Path | str) -> list[str]:
    key = str(cwd)
    if key not in _IDENTITY:
        args: list[str] = []
        if not git(["config", "user.name"], cwd, check=False).stdout.strip():
            args += ["-c", "user.name=Praxis"]
        if not git(["config", "user.email"], cwd, check=False).stdout.strip():
            args += ["-c", "user.email=praxis@localhost"]
        _IDENTITY[key] = args
    return list(_IDENTITY[key])


def sign_args(cwd: Path | str) -> list[str]:
    """["-S"] when the project signs its commits (commit.gpgsign), for git commands that do not read that setting
    themselves (commit-tree). git picks the key and the program (user.signingkey, gpg.format) as it always does."""
    proc = git(["config", "--type=bool", "--get", "commit.gpgsign"], cwd, check=False)
    return ["-S"] if proc.stdout.strip() == "true" else []


def signing_failure(cwd: Path, proc: subprocess.CompletedProcess) -> str:
    """Advice for a possible signer failure without retrying or changing Git configuration."""
    detail = "\n".join(output for output in (proc.stderr, proc.stdout) if output).lower()
    symptoms = ("failed to write commit object", "failed to sign", "signingkey", "signing failed")
    if not any(symptom in detail for symptom in symptoms) or not sign_args(cwd):
        return ""
    return (
        "Git is configured to sign commits (commit.gpgsign=true). Check that your signing key "
        "and signing program work in this terminal, including any prompt they need to open. "
        "Use `git config --show-origin --get commit.gpgsign` to find the setting. "
        "Praxis did not change your signing settings."
    )


def explain_init_signing_failure(cwd: Path, error: GitError, recovery: str) -> None:
    """Add signing guidance to an init commit failure."""
    if advice := signing_failure(cwd, error.proc):
        raise PraxisError(
            f"{error}\n{advice}\n"
            f"{recovery} Retry after fixing signing, or use `praxis init --no-commit` "
            "and make the commit yourself with the signing choice you intend."
        ) from error


def forget_cached_answers() -> None:
    """Called at the start of every praxis command, so nothing remembered outlives the command."""
    _IDENTITY.clear()
    _AGENT_FOLDERS.clear()


# Agent folders known to this command, with the variables every git command run inside one gets, so a project's
# git hooks can tell an agent's commit (and which agent) apart from a person's.
_AGENT_FOLDERS: dict[str, dict[str, str]] = {}


def _folder_key(path: Path | str) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def agent_folder(folder: Path | str, agent: str, task: str) -> None:
    """From now on (in this command), git commands run in *folder* or below it get PRAXIS_AGENT and PRAXIS_TASK."""
    _AGENT_FOLDERS[_folder_key(folder)] = {"PRAXIS_AGENT": agent, "PRAXIS_TASK": task}


def agent_env(cwd: Path | str) -> dict[str, str]:
    """PRAXIS_AGENT and PRAXIS_TASK when *cwd* is in an agent's folder, else {}."""
    if not _AGENT_FOLDERS:
        return {}
    here = _folder_key(cwd)
    for top, extra in _AGENT_FOLDERS.items():
        if here == top or here.startswith(top.rstrip(os.sep) + os.sep):
            return extra
    return {}


def commit(cwd: Path | str, message: str, paths: list[str] | None = None) -> bool:
    """Commit everything (or only *paths*). Returns False when there was nothing to commit."""
    if paths:
        git(["add", "--", *paths], cwd)
    else:
        git(["add", "-A"], cwd)
    staged = git(["diff", "--cached", "--quiet", *(["--", *paths] if paths else [])], cwd, check=False)
    has_head = rev(cwd, "HEAD") is not None
    if has_head and staged.returncode == 0:
        return False
    tail = ["--", *paths] if paths else []
    git([*identity_args(cwd), "commit", "-q", "-m", message, *tail], cwd)
    return True


def commits_ahead(cwd: Path | str, base: str, branch: str) -> int:
    return int(out(["rev-list", "--count", f"{base}..{branch}"], cwd) or 0)


def commits_not_in(cwd: Path | str, tips: list[str], base: list[str]) -> int:
    """How many commits reachable from any of *tips* are not reachable from any of *base*."""
    tips = [t for t in tips if t]
    if not tips:
        return 0
    return int(out(["rev-list", "--count", *tips, "--not", *[b for b in base if b]], cwd) or 0)


def is_ancestor(cwd: Path | str, older: str, newer: str) -> bool:
    return git(["merge-base", "--is-ancestor", older, newer], cwd, check=False).returncode == 0


def ignored_entries(cwd: Path | str) -> list[str]:
    """Ignored files and folders (a wholly ignored folder is one entry ending in '/')."""
    raw = git([READ_ONLY, "status", "--porcelain=v1", "-z", "--ignored"], cwd).stdout
    return [item[3:] for item in raw.split("\0") if item.startswith("!! ")]


def submodules(cwd: Path | str) -> list[str]:
    """Checked-out submodules in this folder, nested ones included, as paths relative to it. Also counts a git
    project that was committed as a bare pointer without being listed in .gitmodules."""
    found: list[str] = []
    if (Path(cwd) / ".gitmodules").is_file():
        proc = git(["submodule", "foreach", "--quiet", "--recursive", "echo $displaypath"], cwd, check=False)
        found = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    for path in gitlinks(cwd):
        if path not in found and (Path(cwd) / path / ".git").exists():
            found.append(path)
    return found


def new_gitlinks(cwd: Path | str, older: str, newer: str) -> list[str]:
    """Paths that are pointers to another git project's commit (submodules) in *newer* but not in *older* (added,
    or something else there before): exactly the pointers of *newer* that *older* does not also have."""
    raw = git(["diff-tree", "-r", "-z", "--raw", "--no-renames", "--ignore-submodules=none", older, newer],
              cwd).stdout
    parts = raw.split("\0")
    found = []
    for i in range(0, len(parts) - 1, 2):  # ":<old mode> <new mode> <old id> <new id> <state>", then the path
        modes = parts[i].lstrip(":").split(" ")
        if len(modes) >= 2 and modes[1] == "160000" and modes[0] != "160000":
            found.append(parts[i + 1])
    return found


def gitlinks(cwd: Path | str, ref: str | None = None) -> list[str]:
    """Paths stored as pointers to another git project's commit (submodules), in the index or in *ref*."""
    args = ["ls-tree", "-r", "-z", "--full-tree", ref] if ref else ["ls-files", "-s", "-z"]
    proc = git(args, cwd, check=False)
    found = []
    for item in proc.stdout.split("\0"):
        meta, _, path = item.partition("\t")
        if meta.startswith("160000") and path:
            found.append(path)
    return found


def listed_submodules(cwd: Path | str, ref: str = "HEAD") -> set[str]:
    """Submodule paths that .gitmodules (as committed in *ref*) names."""
    proc = git(["config", "--blob", f"{ref}:.gitmodules", "--get-regexp", r"^submodule\..*\.path$"], cwd, check=False)
    return {line.split(" ", 1)[1].strip() for line in proc.stdout.splitlines() if " " in line}


def embedded_projects(cwd: Path | str) -> list[str]:
    """New folders in *cwd* that are git projects of their own (they hold a .git). `git add` would store each
    as a bare pointer to commits that exist only in that folder."""
    # stops at a nested .git
    raw = git([READ_ONLY, "status", "--porcelain=v1", "-z", "--untracked-files=all"], cwd).stdout
    found = []
    for item in raw.split("\0"):
        if item.startswith("?? ") and item.endswith("/") and (Path(cwd) / item[3:] / ".git").exists():
            found.append(item[3:].rstrip("/"))
    return found


def changed_between(cwd: Path | str, older: str, newer: str) -> list[str]:
    """Files that differ between two commits: what moving from *older* to *newer* changes."""
    raw = git(["diff", "--name-only", "-z", older, newer], cwd).stdout
    return [p for p in raw.split("\0") if p]


def same_path(a: Path | str, b: Path | str) -> bool:
    """True when both name the same place (macOS may spell an accented letter two ways: compare both alike)."""
    try:
        one, two = (unicodedata.normalize("NFC", os.path.normcase(str(Path(p).resolve()))) for p in (a, b))
    except OSError:
        return False
    return one == two


def is_worktree_of(folder: Path, common: Path) -> bool:
    """True only when *folder* is itself the top of a git working folder whose shared git folder is *common*.
    Git searches parent folders for a project, so a folder that lost its own .git would otherwise make git
    act on whatever project happens to contain it."""
    return worktree_probe(folder, common)[0]


def worktree_probe(folder: Path, common: Path, want_head: bool = False) -> tuple[bool, str | None]:
    """(is_worktree_of(folder, common), and with *want_head* the commit checked out there or None), in one git
    call whenever the folder has a commit."""
    if not (folder / ".git").exists():
        return False, None
    args = ["rev-parse", "--show-toplevel", "--git-common-dir"]
    proc = git([*args, "--verify", "--quiet", "HEAD^{commit}"] if want_head else args, folder, check=False)
    lines = proc.stdout.splitlines()
    if proc.returncode == 0 and len(lines) == (3 if want_head else 2):
        ok = _is_that_worktree(folder, common, lines)
        return ok, (lines[2].strip() or None) if ok and want_head else None
    if not want_head:
        return False, None
    # Most likely a folder with no commit yet: ask the two questions on their own, exactly as without HEAD.
    proc = git(args, folder, check=False)
    lines = proc.stdout.splitlines()
    if proc.returncode != 0 or len(lines) != 2:
        return False, None
    ok = _is_that_worktree(folder, common, lines)
    return ok, (rev(folder, "HEAD") if ok else None)


def _is_that_worktree(folder: Path, common: Path, lines: list[str]) -> bool:
    shared_path = Path(lines[1].strip())
    if not shared_path.is_absolute():
        shared_path = folder / shared_path
    return same_path(lines[0].strip(), folder) and same_path(shared_path, common)


def git_paths(cwd: Path | str, names: list[str]) -> list[Path]:
    """Where git keeps each of *names* (rebase-merge, MERGE_HEAD...) for this folder: one git call for all."""
    args = ["rev-parse"]
    for name in names:
        args += ["--git-path", name]
    lines = out(args, cwd).splitlines()
    if len(lines) != len(names):
        raise PraxisError(f"git rev-parse gave {len(lines)} answer(s) for {len(names)} question(s) in {cwd}.")
    found = []
    for line in lines:
        path = Path(line.strip())
        found.append(path if path.is_absolute() else Path(cwd) / path)
    return found


def branch_tips(cwd: Path | str, patterns: list[str]) -> dict[str, tuple[str, float | None]]:
    """{full ref name: (commit, commit time)} for every ref matching *patterns* (e.g. "refs/heads/praxis/"), in
    one git call."""
    raw = git(["for-each-ref", "--format=%(refname)%00%(objectname)%00%(committerdate:unix)", *patterns],
              cwd).stdout
    tips: dict[str, tuple[str, float | None]] = {}
    for line in raw.splitlines():
        parts = line.split("\0")
        if len(parts) == 3:
            tips[parts[0]] = (parts[1], float(parts[2]) if parts[2].isdigit() else None)
    return tips


def commits_only_here(submodule: Path, elsewhere: Path | None = None) -> bool:
    """True when a submodule's checked-out commit exists only in this folder: it is on none of the submodule's
    remote branches or tags, and the same submodule in *elsewhere* (the main folder) does not have it either."""
    if not submodule.is_dir():
        return False
    proc = git(["rev-list", "--count", "HEAD", "--not", "--remotes", "--tags"], submodule, check=False)
    if proc.returncode != 0 or proc.stdout.strip() in ("", "0"):
        return False
    head = rev(submodule, "HEAD")
    known_elsewhere = (head and elsewhere is not None and (elsewhere / ".git").exists()
                       and git(["cat-file", "-e", f"{head}^{{commit}}"], elsewhere, check=False).returncode == 0)
    return not known_elsewhere


def is_ignored(cwd: Path | str, path: str) -> bool:
    return git(["check-ignore", "-q", "--", path], cwd, check=False).returncode == 0


def branch_being_rebased(cwd: Path | str, branch: str, entries: list[dict] | None = None) -> Path | None:
    """The folder where *branch* is in the middle of a rebase (git then shows that folder as 'detached').
    *entries* is a `worktrees_at` answer to reuse."""
    names = ("rebase-merge/head-name", "rebase-apply/head-name")
    args = ["rev-parse", *(arg for name in names for arg in ("--git-path", name))]
    for entry in worktrees_at(cwd) if entries is None else entries:
        folder = Path(entry["worktree"])
        if not folder.is_dir():
            continue
        lines = git(args, folder, check=False).stdout.splitlines()
        if len(lines) != len(names):  # not one answer for each: ask one at a time
            lines = [git(["rev-parse", "--git-path", name], folder, check=False).stdout for name in names]
        for line in lines:
            path = Path(line.strip())
            if not path.is_absolute():
                path = folder / path
            try:
                if path.read_text(encoding="utf-8").strip() == f"refs/heads/{branch}":
                    return folder
            except OSError:
                continue
    return None


def changed_files(cwd: Path | str, base: str, branch: str) -> list[str]:
    raw = git(["diff", "--name-only", "-z", f"{base}...{branch}"], cwd).stdout
    return [p for p in raw.split("\0") if p]


def conflicted_files(cwd: Path | str) -> list[str]:
    raw = git(["diff", "--name-only", "-z", "--diff-filter=U"], cwd, check=False).stdout
    return [p for p in raw.split("\0") if p]


def commit_time(cwd: Path | str, ref: str) -> float | None:
    proc = git(["log", "-1", "--format=%ct", ref], cwd, check=False)
    text = proc.stdout.strip()
    return float(text) if text.isdigit() else None


def operation_in_progress(cwd: Path | str) -> str | None:
    """'rebase' or 'merge' when one was left half-done in this folder."""
    kinds = (("rebase-merge", "rebase"), ("rebase-apply", "rebase"), ("MERGE_HEAD", "merge"))
    for path, (_name, kind) in zip(git_paths(cwd, [name for name, _ in kinds]), kinds):
        if path.exists():
            return kind
    return None


def abort_operation(cwd: Path | str) -> None:
    kind = operation_in_progress(cwd)
    if kind:
        git([kind, "--abort"], cwd, check=False)
