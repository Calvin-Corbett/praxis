"""Batched landings: when several agents wait in the landing line, the one at the front lands the ready ones together.

The agent at the front (the head) takes the agents behind it that are ready, up to `batch_max` in all. In its own
folder, on a detached HEAD (its branch is never touched), it puts each agent's saved commits on top of the newest main
version in line order, so one candidate holds everyone's work. (With praxis.toml's check_folder = "line" all of that
happens in the landing line's own folder instead, and the head's folder stays as it is: see checkfolder.)
The check runs ONCE on that candidate. If it passes,
main moves forward to the candidate (every agent's commits, in line order) and each agent is told it landed. If it
fails, the batch is cut in half and each half is checked on top of the newest main (group testing): halves that pass
land, the one agent left alone in a failing group is refused with the check's output, and everyone else carries on.

Each waiting `praxis land` process is still its own: the head writes each agent's result into a small note next to its
ticket, and that agent's process prints it and exits with its own code. An agent whose work cannot join (its commits
clash with the batch, say) is simply left out and lands on its own turn, as it always did. Nothing lands that was not
checked as exactly what lands. A stopped head leaves a marker file, so the next landing finds out whether main moved,
records the landings that happened, and puts the head's folder back on its branch.
"""

from __future__ import annotations

import dataclasses
import json
import os
import time
from pathlib import Path

from agent_praxis import enough, generated, gitops, hooks, putback
from agent_praxis.agents import Ctx, _tree, folder_state, off_branch
from agent_praxis.errors import PraxisError
from agent_praxis.landing_queue import (
    PROTOCOL,
    clear_dead,
    clear_note,
    free_note,
    in_a_batch,
    read_note,
    ticket_alive,
    ticket_protocol,
    write_note,
)

MARKERS = "batches"


class _Sink:
    """Collects what an agent in the batch would have been told, for that agent's own process to print."""

    def __init__(self) -> None:
        self.lines: list[str] = []

    def __call__(self, text="") -> None:
        self.lines.append(str(text))


@dataclasses.dataclass
class Member:
    row: object  # the agent's row in the database
    ctx: Ctx  # prints to the agent's own process (the head) or to its sink
    token: str
    tip: str  # the agent's saved work when the batch took it (never changes while the batch runs)
    sink: _Sink | None = None
    commit: str | None = None  # the agent's last commit in the candidate
    outcome: str | None = None  # "landed", "refused", "left-out" or None while undecided
    landed_at: str | None = None  # main's version right after the landing that held it

    @property
    def name(self) -> str:
        return self.row["name"]


class Abort(Exception):
    """Stop batching: nobody else is judged; the head's own result is already recorded."""


# --- markers -------------------------------------------------------------------------------------------------------


def _marker_path(ctx: Ctx, agent: str) -> Path:
    return ctx.store.dir / MARKERS / f"{agent}.json"


def _save_marker(ctx: Ctx, marker: dict) -> None:
    path = _marker_path(ctx, marker["agent"])
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(f".tmp{os.getpid()}")
    temp.write_text(json.dumps(marker), encoding="utf-8")
    os.replace(temp, path)


def _drop_marker(ctx: Ctx, agent: str) -> None:
    try:
        _marker_path(ctx, agent).unlink()
    except OSError:
        pass


def _markers(ctx: Ctx) -> list[dict]:
    found = []
    for path in sorted((ctx.store.dir / MARKERS).glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and "agent" in data:
            found.append(data)
    return found


def _marker_of(ctx: Ctx, agent: str) -> dict | None:
    return next((m for m in _markers(ctx) if m["agent"] == agent), None)


def stopped(ctx: Ctx, agent: str) -> bool:
    """True when a batch *agent* headed was stopped part-way and its folder has not been put back yet."""
    marker = _marker_of(ctx, agent)
    return marker is not None and not ticket_alive(ctx.store, marker["token"])


def put_back(ctx: Ctx, row, folder: Path, marker: dict | None) -> putback.Result:
    """Put a folder that a batch left on no branch back on the agent's own branch, keeping every commit and every
    unsaved edit made in it since (see putback). *marker* says which commits there are the batch's own."""
    marker = marker or {}
    landing = marker.get("landing") or {}
    return putback.put_back(
        folder,
        row["name"],
        row["branch"],
        f"refs/heads/{ctx.cfg.main_branch}",
        known=[*marker.get("candidates", []), landing.get("tip")],
        copies_of=[m.get("tip") for m in marker.get("members", [])],
    )


def _say_put_back(ctx: Ctx, row, result: putback.Result, stopped: bool = True) -> None:
    """*stopped*: a landing that was stopped left the folder there (else: the batch that has just ended)."""
    start = f"{row['name']}'s folder was left on a batch candidate by a landing that was stopped."
    if result.carried:
        when = f"{start} {len(result.carried)} commit(s) were saved in it after that" if stopped else (
            f"{len(result.carried)} commit(s) were saved in {row['name']}'s folder while the batch was being checked"
        )
        ctx.say(
            f"{when}, on no branch. Praxis put them on "
            f"{row['branch']}, in order, and put the folder back on {row['branch']}:\n"
            + "\n".join(f"  - {line}" for line in result.carried)
            + "\nNothing else changed: your own saved work is as it was."
        )
    elif result.moved:
        ctx.say(f"{start} Put it back on {row['branch']}; your own saved work was not changed.")


def restore_folder(ctx: Ctx, row, folder: Path, then: str = "Nothing was landed.") -> None:
    """A batch that was stopped part-way leaves its head's folder on a detached HEAD holding the batch's files. Put
    the folder back on its own branch (the branch itself was never moved), with whatever the agent saved or edited
    in the folder since. When that cannot be done nothing is changed, and the agent is told how to carry on. Only
    when no landing is still running."""
    marker = _marker_of(ctx, row["name"])
    if marker is None or ticket_alive(ctx.store, marker["token"]):
        return
    if gitops.current_branch(folder) is None and gitops.operation_in_progress(folder) is None:
        result = put_back(ctx, row, folder, marker)
        if not result.ok:
            raise PraxisError(putback.explain(result, row["name"], row["branch"], folder) + f"\n{then}")
        _say_put_back(ctx, row, result)


def recover(ctx: Ctx) -> None:
    """At the start of every turn: settle batches whose head stopped. If main moved to a batch's candidate, record the
    landings that happened (and tell the agents still waiting in it); drop markers nobody needs."""
    if (ctx.store.dir / MARKERS).exists():
        for marker in _markers(ctx):
            if not ticket_alive(ctx.store, marker["token"]):
                _settle(ctx, marker)
    clear_dead(ctx.store)  # places in line, and notes, of landings whose process has ended


def _settle(ctx: Ctx, marker: dict) -> None:
    main_ref = f"refs/heads/{ctx.cfg.main_branch}"
    landing = marker.get("landing")
    if landing and not marker.get("recorded"):
        tip = gitops.rev(ctx.repo.root, main_ref)
        if tip and gitops.is_ancestor(ctx.repo.root, landing["tip"], tip):
            names = [m["agent"] for m in marker.get("members", [])]
            for entry in landing["members"]:
                summary = entry["summary"] + " (recorded after the landing was stopped)"
                _record(ctx, entry["agent"], entry["task"], summary, entry.get("log"), entry["commit"], entry["tip"])
                if entry.get("token") and ticket_alive(ctx.store, entry["token"]) and entry["agent"] != marker["agent"]:
                    note = _landed_note(
                        ctx, entry["agent"], entry["task"], entry["tip"], landing["tip"], entry["summary"]
                    )
                    write_note(ctx.store, entry["token"], {**note, "members": names})
        marker["recorded"] = True
        marker["landing"] = None
        _save_marker(ctx, marker)
    for entry in marker.get("members", []):  # agents still waiting, who were never told: they carry on by themselves
        note = read_note(ctx.store, entry["token"]) if entry["agent"] != marker["agent"] else None
        if note and not note.get("done"):
            free_note(ctx.store, entry["token"])
    folder = Path(marker["folder"])
    if not folder.exists() or gitops.current_branch(folder) == marker["branch"]:
        _drop_marker(ctx, marker["agent"])


# --- what a batch landed, for an agent whose own `praxis land` was not there to hear it ------------------------------
#
# A batch lands copies of each agent's commits, so an agent's branch still holds the originals afterwards. Its waiting
# `praxis land` levels the folder when the head tells it. If that process has ended, the database is what remembers:
# each landing a batch records carries, in `signature` (not used by a landing that worked), the saved work it took
# from the agent: its branch as it was. A branch that is still exactly that has nothing left to land.


def _record(ctx: Ctx, agent: str, task: str, summary: str, log: str | None, commit: str, pinned: str | None) -> None:
    """Write down, once, that a batch landed *agent*'s saved work *pinned* as *commit*."""
    with ctx.store.write() as db:
        known = db.execute(
            "SELECT 1 FROM landings WHERE agent = ? AND ok = 1 AND commit_id = ?", (agent, commit)
        ).fetchone()
        if known is None:
            db.execute(
                "INSERT INTO landings (agent, task, at, ok, kind, summary, log, commit_id, signature) "
                "VALUES (?, ?, ?, 1, 'landed', ?, ?, ?, ?)",
                (agent, task, time.time(), summary, log, commit, pinned),
            )


def landed_already(ctx: Ctx, row, tip: str | None = None):
    """The landing (its row) that already put into main exactly what the agent's branch holds now, or None. *tip* is
    the commit the branch is at, when the caller knows it. git is only asked when the database has such a landing."""
    root = ctx.repo.root
    tip = tip or gitops.rev(root, f"refs/heads/{row['branch']}")
    if not tip:
        return None
    found = ctx.store.row(
        "SELECT * FROM landings WHERE agent = ? AND ok = 1 AND signature = ? ORDER BY id DESC LIMIT 1",
        (row["name"], tip),
    )
    if found is None or not found["commit_id"]:
        return None
    return found if gitops.is_ancestor(root, found["commit_id"], f"refs/heads/{ctx.cfg.main_branch}") else None


def already_landed(ctx: Ctx, row, folder: Path, finish: bool = False) -> bool:
    """True when a batch already landed everything the agent has saved (its own `praxis land` had ended before it
    could be told). Says so and levels the folder: no turn in the line is needed, and no second landing is recorded."""
    recover(ctx)  # a batch that was stopped right after it moved main: write down what it landed first
    found = landed_already(ctx, row)
    if found is None:
        return False
    at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(found["at"]))
    ctx.say(
        f'{row["name"]}\'s saved work on "{row["task"]}" already landed at {at} (in a batch): it is in '
        f"{ctx.cfg.main_branch}. Nothing is landed twice."
    )
    pinned = gitops.rev(ctx.repo.root, f"refs/heads/{row['branch']}")
    if catch_up(ctx, row, folder, pinned, found["commit_id"], quiet=True):
        ctx.say(f"{row['name']}'s folder now holds its work as it landed.")
    else:
        ctx.say(
            f"{row['name']}'s folder still holds the commits as they were before landing: it could not be levelled "
            f"just now. Nothing is lost; run `praxis land {row['name']}` again."
        )
    if not finish:
        ctx.say(f"When the task is finished: praxis done {row['name']}")
    return True


# --- who can join --------------------------------------------------------------------------------------------------


def _followers(ctx: Ctx, row, ticket) -> list[Member]:
    main_ref = f"refs/heads/{ctx.cfg.main_branch}"
    found: list[Member] = []
    for q in ctx.store.rows("SELECT * FROM queue WHERE id > ? ORDER BY id", (ticket.id,)):
        if len(found) >= ctx.cfg.batch_max - 1:
            break
        if q["agent"] == row["name"] or any(m.name == q["agent"] for m in found):
            continue
        if not ticket_alive(ctx.store, q["token"]) or in_a_batch(read_note(ctx.store, q["token"])):
            continue
        if ticket_protocol(ctx.store, q["token"]) != PROTOCOL:
            continue  # another Praxis version is landing it: no version checks another's work, it lands on its own turn
        other = ctx.store.agent(q["agent"])
        if other is None or other["paused"]:
            continue
        folder = Path(other["worktree"])
        if (
            folder_state(ctx, other) != "ok"
            or gitops.operation_in_progress(folder)
            or off_branch(other, folder) is not None
        ):
            continue
        branch_ref = f"refs/heads/{other['branch']}"
        tip = gitops.rev(ctx.repo.root, branch_ref)
        if not tip or gitops.commits_ahead(ctx.repo.root, main_ref, branch_ref) == 0:
            continue
        fork = gitops.git(["merge-base", tip, main_ref], ctx.repo.root, check=False).stdout.strip()
        merges = gitops.git(
            ["rev-list", "--merges", "-n1", f"{fork}..{tip}"], ctx.repo.root, check=False
        ).stdout.strip()
        if not fork or merges:
            continue  # a merge commit cannot be replayed one commit at a time: it lands on its own turn
        sink = _Sink()
        found.append(Member(other, dataclasses.replace(ctx, say=sink), q["token"], tip, sink))
    return found


# --- the batch -----------------------------------------------------------------------------------------------------


def try_batch(ctx: Ctx, row, folder: Path, ticket, finish: bool = False) -> bool | None:
    """The head's turn, when agents behind it are ready: land them together. Returns the head's own result (True
    landed, False not landed), or None when no batch was made, or the head was left out: then the normal turn runs."""
    cfg = ctx.cfg
    if cfg.batch_max < 2 or cfg.land_method != "rebase" or gitops.dirty_files(folder, untracked=False):
        return None
    followers = _followers(ctx, row, ticket)
    if not followers:
        return None
    failed = _vet_head(ctx, row, folder)
    if failed is not None:
        return failed
    head = Member(row, ctx, ticket.token, gitops.rev(ctx.repo.root, f"refs/heads/{row['branch']}") or "")
    members = [head, *followers]
    marker = {
        "agent": row["name"],
        "token": ticket.token,
        "folder": str(folder),
        "branch": row["branch"],
        "members": [{"agent": m.name, "token": m.token, "tip": m.tip} for m in members],
        "landing": None,
        "recorded": False,
    }
    _save_marker(ctx, marker)
    names = [m.name for m in members]
    for m in followers:
        write_note(ctx.store, m.token, {"members": names})
    ctx.say(
        f"{len(members)} agents are ready to land: {', '.join(names)}. Praxis lands them together: one check "
        "for all of them, and it only looks for the culprit if that check fails."
    )
    run = _Run(ctx, head, folder, marker, finish)
    try:
        run.process(members)
        for m in followers:
            if m.outcome is None:  # left out: it lands on its own turn
                free_note(ctx.store, m.token)
    except Abort:
        for m in followers:
            if m.outcome is None:
                free_note(ctx.store, m.token)
        run.close()
        return False if head.outcome is None else head.outcome == "landed"
    except (
        BaseException
    ):  # stopped (Ctrl+C, a crash): put the folder back, record what happened, keep every agent's work
        run.close(quiet=True)
        _settle(ctx, marker)
        raise
    run.close()
    if head.outcome is None:
        return None
    return head.outcome == "landed"


def _vet_head(ctx: Ctx, row, folder: Path):
    """What a single landing does before its check: clashes with held files, putting the work on top of main, the
    undo check. None when the head's work is ready for the batch, else the recorded failure (False)."""
    from agent_praxis import landing as L

    main = ctx.cfg.main_branch
    main_ref, branch_ref = f"refs/heads/{main}", f"refs/heads/{row['branch']}"
    root = ctx.repo.root
    base = gitops.rev(root, main_ref)
    early = set(gitops.changed_files(root, base, branch_ref)) & set(gitops.changed_between(root, base, branch_ref))
    clashes = L._held_by_others(ctx, row, sorted(early))
    if not clashes:
        problem = L._integrate(ctx, row, folder)
        if problem is not None:
            return problem
        changes = gitops.changed_between(folder, base, "HEAD")
        clashes = L._held_by_others(ctx, row, changes, note=True)
        undone = [] if clashes or ctx.cfg.exclusive_code else L._undoes_landed_work(ctx, row, folder, base, changes)
        if undone:
            return _fail_undo(ctx, row, undone)
    if clashes:
        return _fail_claims(ctx, row, clashes)
    return None


def _fail_undo(ctx: Ctx, row, undone: list[str]) -> bool:
    from agent_praxis import landing as L

    main = ctx.cfg.main_branch
    return L._fail(
        ctx,
        row,
        "undo",
        "it would restore an older version of shared code",
        "Landing this would put these files back to an older version, undoing newer work in main:\n"
        + "\n".join(undone)
        + "\nTake the newest main version of each: in your folder run\n"
        f"  git checkout {main} -- <file>\n"
        "then make your own change to it again, and land again. If the older version is really wanted, "
        "ask the human.",
    )


def _fail_claims(ctx: Ctx, row, clashes: list[str]) -> bool:
    from agent_praxis import landing as L

    main = ctx.cfg.main_branch
    return L._fail(
        ctx,
        row,
        "claims",
        "it changed files another agent holds",
        "These files are held by another agent, so this work cannot land:\n"
        + "\n".join(clashes)
        + "\nPut each of them back to the newest main version: in your folder run\n"
        f"  git checkout {main} -- <file>\n"
        "then land again (or ask the human to sort it out). Landing never changes files another agent "
        "holds.",
    )


class _Run:
    """One batch in progress: in the head's folder, or with check_folder = "line" in the line's own folder."""

    def __init__(self, ctx: Ctx, head: Member, folder: Path, marker: dict, finish: bool):
        from agent_praxis import checkfolder

        self.ctx, self.head, self.home, self.marker, self.finish = ctx, head, folder, marker, finish
        self.own = checkfolder.take(ctx, head.row)  # the line's own folder, or None
        self.folder = folder if self.own is None else self.own.path  # where candidates are built and checked
        self.root = ctx.repo.root
        self.main_ref = f"refs/heads/{ctx.cfg.main_branch}"
        self.failed: dict[str, tuple[int, str, str]] = {}  # candidate tree -> (check exit code, output, log): it failed
        self.outcome = None  # how the newest candidate's checks went (see checks), None when it has none
        self.words: dict[str | None, tuple[str, str]] = {}  # a failed check's log -> how to say which check failed
        self.size = len(marker["members"])
        self.last_landed: str | None = None
        self.used = ""  # the check command the newest candidate was checked with
        from agent_praxis import early

        self.line = early.Line(ctx, head.row)  # with `speculate`: the early check of the next agent in line

    # building the candidate --------------------------------------------------------------------------------------

    def _build(self, group: list[Member], base: str) -> list[Member]:
        """Detach at *base* and put each agent's commits on top, in line order. Agents that cannot join are left out
        (they land on their own turn) or refused (a held file, undoing newer work: said as a single landing says it)."""
        from agent_praxis import landing as L

        folder = self.folder
        if self.own is None:
            gitops.git(["checkout", "-q", "--detach", base], folder)
        else:
            self._held(lambda: self.own.hold(base))
        built: list[Member] = []
        for m in group:
            if m.outcome is not None:
                continue
            cur = gitops.rev(folder, "HEAD")
            fork = gitops.git(["merge-base", m.tip, base], folder, check=False).stdout.strip()
            proc = (
                gitops.git(
                    [*gitops.identity_args(folder), "rebase", "-q", "--onto", cur, fork, m.tip], folder, check=False
                )
                if fork
                else None
            )
            if proc is not None:
                proc = L._past_generated_clashes(m.ctx, folder, proc)
            if proc is None or proc.returncode != 0:
                gitops.abort_operation(folder)
                gitops.git(["checkout", "-q", "--detach", cur], folder, check=False)
                self._leave_out(m)
                continue
            new = gitops.rev(folder, "HEAD")
            if new == cur:  # everything it did is already there
                self._leave_out(m)
                continue
            files = gitops.changed_between(folder, cur, new)
            clashes = L._held_by_others(m.ctx, m.row, files)
            undone = (
                []
                if clashes or self.ctx.cfg.exclusive_code
                else L._undoes_landed_work(m.ctx, m.row, folder, base, files, ref=new)
            )
            if clashes or undone:
                gitops.git(["checkout", "-q", "--detach", cur], folder, check=False)
                if clashes:
                    _fail_claims(m.ctx, m.row, clashes)
                else:
                    _fail_undo(m.ctx, m.row, undone)
                self._decide(m, "refused", ok=False)
                continue
            m.commit = new
            built.append(m)
        if built:  # written down before the check runs: what is in the folder now is the batch's, not the agent's
            self.marker.setdefault("candidates", []).append(gitops.rev(folder, "HEAD"))
            _save_marker(self.ctx, self.marker)
        return built

    def _held(self, step):
        """Do *step*, which needs the line's own folder to hold a commit. When the folder cannot be made ready,
        nobody is judged: the head is told why, and the others land on their own turn."""
        from agent_praxis import checkfolder

        try:
            return step()
        except checkfolder.NotReady as problem:
            checkfolder.refuse(self.ctx, self.head.row, problem, settled=self.head.outcome is not None)
            self.head.outcome = self.head.outcome or "refused"
            raise Abort from None

    def _leave_out(self, m: Member) -> None:
        m.outcome = "left-out"
        if m is not self.head:
            free_note(self.ctx.store, m.token)

    def _decide(self, m: Member, outcome: str, ok: bool, commit: str | None = None) -> None:
        """Record an agent's result; an agent behind the head is told through its note, and its process prints it."""
        m.outcome = outcome
        if m is self.head:
            return
        if not ticket_alive(self.ctx.store, m.token):
            clear_note(self.ctx.store, m.token)  # its process has ended: what landed is in the database (_record)
            return
        note = {"done": True, "ok": ok, "lines": m.sink.lines if m.sink else [], "commit": commit, "pinned": m.tip}
        write_note(self.ctx.store, m.token, {**note, "members": [e["agent"] for e in self.marker["members"]]})

    # the check ---------------------------------------------------------------------------------------------------

    def _run_check(self, built: list[Member], base: str) -> tuple[int, str, str | None]:
        """Bring the candidate through its checks (see checks): one remembered as passed is skipped, the others run
        once for the whole group, and only a pass is remembered. Gives the first failing check's result."""
        from agent_praxis import checks
        from agent_praxis import landing as L

        ctx, folder = self.ctx, self.folder
        self.line.stop()  # a new candidate: an early check built on the last one is of no use
        changed = gitops.changed_between(folder, base, "HEAD")  # what the whole group changes, together
        plan = checks.plan(ctx.cfg, changed)
        self.used, self.outcome = "", None
        if not plan:
            return 0, "", None
        checked, names = gitops.rev(folder, "HEAD"), [m.name for m in built]
        # before_run: with `speculate`, the next agent's check starts beside this one
        outcome = self._held(lambda: checks.run(
            ctx, self.head.row, folder, checked, plan, base=base, changed=changed, batch=names, own=self.own,
            before_run=lambda: self.line.start(checked, names)))
        self.used, self.outcome = outcome.used(ctx.cfg), outcome
        bad = outcome.failed
        if bad is not None:
            self.words[bad.log] = bad.failure()
            return bad.code, bad.output, bad.log
        if outcome.moved:
            if self.head not in built:
                # The check was of other agents' work only: the head's own result (it landed, or was refused, in
                # an earlier group of this batch) stands, and no second failure is written against it.
                files = [line for line in outcome.moved.splitlines() if line.startswith("  - ")]
                ctx.say(
                    f"Files changed in {self.head.name}'s folder while the check of {', '.join(names)} ran in it, so "
                    "that check does not count: they land on their own turn."
                    + "".join(f"\n{line}" for line in files)
                    + f"\n{self.head.name}'s own result stands. Do not change the folder while a landing runs."
                    if self.own is None
                    else self.own.does_not_count(self.head.name, names, files)
                )
                raise Abort
            L._fail(ctx, self.head.row, "changed-during-check", "files changed while the check ran", outcome.moved)
            self.head.outcome = "refused"
            raise Abort
        return 0, "", outcome.log

    # one group: check it, land it or cut it in half ---------------------------------------------------------------

    def process(self, group: list[Member]) -> None:
        from agent_praxis import landing as L

        ctx = self.ctx
        for _try in range(L.RETRIES_WHEN_MAIN_MOVES):
            base = gitops.rev(self.root, self.main_ref)
            built = self._build([m for m in group if m.outcome is None], base)
            if not built:
                return
            tree = _tree(self.folder, "HEAD")
            if tree in self.failed:  # the very files that already failed as a whole: no need to run it again
                code, output, log = self.failed[tree]
            else:
                code, output, log = self._run_check(built, base)
            if code == L.NEEDS_THE_HUMAN:
                L._needs_the_human(ctx, self.head.row, output, log)
                self.head.outcome = "refused"
                raise Abort
            if code != 0:
                self.line.stop()
                self.failed[tree] = (code, output, log)
                if len(built) == 1:
                    self._refuse(built[0], output, log, alone=self.size == 1)
                    return
                ctx.say(
                    f"The check failed for the {len(built)} agents together. Checking them in two halves to find "
                    "which work broke it."
                )
                half = (len(built) + 1) // 2
                self.process(built[:half])
                self.process(built[half:])
                return
            if gitops.rev(self.root, self.main_ref) != base:
                ctx.say("The main version changed while the check ran. Doing it again on top of the newest version.")
                continue
            if self._land(built, base, log):
                return
            ctx.say(
                "The main version changed just as Praxis was moving it forward. Doing it again on top of the "
                "newest version."
            )
        L._fail(
            ctx,
            self.head.row,
            "busy-main",
            "the main version kept changing during the check",
            f"The main version changed {L.RETRIES_WHEN_MAIN_MOVES} times while Praxis was checking. Someone is "
            "committing to it directly, outside Praxis. Land again when that stops.",
        )
        self.head.outcome = "refused"
        raise Abort

    def _refuse(self, m: Member, output: str, log: str | None, alone: bool) -> None:
        from agent_praxis import landing as L

        count = enough.problem_count(output)
        tail = "\n".join(output.rstrip().splitlines()[-L.TAIL_LINES :])
        short, sentence = self.words.get(log, ("the check failed", "The check failed"))
        why = (
            ""
            if alone
            else (
                f"Praxis checked {self.size} agents' work together and then in smaller groups: this "
                f"is the work that broke the check.\n"
            )
        )
        L._fail(
            m.ctx,
            m.row,
            "check",
            short + (f" ({count} problem(s))" if count else ""),
            f"{sentence}, so nothing landed. {why}The end of its output:\n{tail}\nFull output: {log}\n"
            "Fix the problem in your folder, then land again.",
            problems=count,
            log=log,
            sig_text=output,
        )
        self._decide(m, "refused", ok=False)

    # landing a group that passed ---------------------------------------------------------------------------------

    def _land(self, built: list[Member], base: str, log: str | None) -> bool:
        """Move main to the candidate the check passed on. False when main moved just before (do it again)."""
        from agent_praxis import landing as L

        ctx = self.ctx
        tip = gitops.rev(self.folder, "HEAD")
        together = "" if len(built) == 1 else f", checked together with {', '.join(m.name for m in built)}"
        summary = (
            "check passed" if ctx.cfg.check.strip() or ctx.cfg.checks else "no check is set, so nothing was tested"
        )
        if self.outcome is not None and not self.outcome.steps[0].check.alone:
            summary = self.outcome.summary()  # named checks: which ones passed, and which from memory
        summary += together if len(built) > 1 else ""
        self.marker["landing"] = {
            "base": base,
            "tip": tip,
            "members": [
                {
                    "agent": m.name,
                    "task": m.row["task"],
                    "token": m.token,
                    "tip": m.tip,
                    "commit": m.commit,
                    "summary": summary,
                    "log": log,
                }
                for m in built
            ],
        }
        self.marker["recorded"] = False
        _save_marker(ctx, self.marker)
        advanced = L._advance(ctx, self.head.row, base, tip)
        if advanced == L.MAIN_MOVED:
            self.marker["landing"] = None
            _save_marker(ctx, self.marker)
            return False
        if advanced is not True:
            self.marker["landing"] = None
            _save_marker(ctx, self.marker)
            L._fail(ctx, self.head.row, "main-folder", "the main version could not be moved forward safely", advanced)
            self.head.outcome = "refused"
            raise Abort
        for m in built:
            _record(ctx, m.name, m.row["task"], summary, log, m.commit, m.tip)
            m.outcome, m.landed_at = "landed", tip
        self.marker["recorded"] = True
        _save_marker(ctx, self.marker)
        self.last_landed = tip
        main = ctx.cfg.main_branch
        for m in built:
            m.ctx.say(f'Landed: {m.name}\'s work on "{m.row["task"]}" is now in {main} ({summary}).')
        generated.rebuild_after_landing(ctx, built[0].row, base, tip)  # still the head's turn: nobody else moves main
        final = gitops.rev(self.root, self.main_ref) or tip
        if final == tip:
            self.line.keep()  # main is exactly what the early check was built on: let it finish
        for m in built:
            hooks.run_after_land(m.ctx, m.row, final)
        L._full_check_after(ctx, self.used, tip)
        L._audit_after(ctx, ", ".join(m.name for m in built), base, tip, self.outcome)
        for m in built:
            self._decide(m, "landed", ok=True, commit=tip)
        return True

    # the end -----------------------------------------------------------------------------------------------------

    def close(self, quiet: bool = False) -> None:
        """Put the head's folder back on its branch (and level with main when its work landed). The marker goes
        once that is done; if it cannot be done, it stays, and the head's next landing does it."""
        from agent_praxis import checkfolder

        ctx, folder, head = self.ctx, self.home, self.head
        self.line.stop()  # still here: the candidate it was built on did not land
        checkfolder.give_back(self.own)  # the line's own folder stays as it is: the next landing makes it its own
        branch = head.row["branch"]
        mine = self.own is None  # the batch was in the head's folder (else that folder is the agent's alone)
        if mine and gitops.operation_in_progress(folder):
            gitops.abort_operation(folder)
        if mine and gitops.current_branch(folder) != branch:
            # A commit made in the folder while the batch ran (the agent kept working) is carried onto the branch.
            result = put_back(ctx, head.row, folder, self.marker)
            if not result.ok:
                if not quiet and result.why:  # (on another branch: the agent's next landing says what to do)
                    ctx.say(putback.explain(result, head.name, branch, folder, stopped=False))
                return
            if result.carried:
                _say_put_back(ctx, head.row, result, stopped=False)
        if head.outcome == "landed" and head.landed_at:
            level = catch_up(ctx, head.row, folder, head.tip, head.landed_at, quiet=quiet)
            if self.own is not None and not level and not quiet:
                self.own.say_what_stays(folder, head.tip)  # the head kept working while the batch was checked
        if not self.marker.get("landing") or self.marker.get("recorded"):
            _drop_marker(ctx, head.name)


def catch_up(ctx: Ctx, row, folder: Path, pinned: str, commit: str, quiet: bool = False) -> bool:
    """After an agent's work landed as rebased copies: level its folder with the version that holds them, when that is
    safe (still on its branch, at the saved work the batch took, nothing unsaved). The landed copies hold every one of
    its changes, so nothing is lost; if it is not safe, the agent's next landing simply sets the old commits aside.
    True when the folder was levelled."""
    branch = row["branch"]
    if (
        gitops.current_branch(folder) != branch
        or gitops.rev(folder, f"refs/heads/{branch}") != pinned
        or gitops.dirty_files(folder, untracked=False)
    ):
        return False
    # --keep, not --hard: git then refuses (changing nothing) rather than write over an edit made this instant, or
    # over a new file of the agent's that git does not know and that another agent's landed work also adds.
    if gitops.git(["reset", "-q", "--keep", commit], folder, check=False).returncode != 0:
        return False
    if not quiet:
        ctx.say(f"{row['name']}'s folder now matches the main version.")
    return True


# --- the other agents' side ----------------------------------------------------------------------------------------


def _landed_note(ctx: Ctx, agent: str, task: str, pinned: str, commit: str, summary: str) -> dict:
    main = ctx.cfg.main_branch
    return {
        "done": True,
        "ok": True,
        "pinned": pinned,
        "commit": commit,
        "lines": [
            f'Landed: {agent}\'s work on "{task}" is now in {main} ({summary}, recorded after the landing was stopped).'
        ],
    }


def apply_verdict(ctx: Ctx, row, folder: Path, note: dict, finish: bool) -> bool:
    """An agent behind the head, told how its work went: print it, level its folder if it landed, and give its result."""
    for line in note.get("lines", []):
        ctx.say(line)
    if note.get("ok"):
        if note.get("commit") and note.get("pinned"):
            catch_up(ctx, row, folder, note["pinned"], note["commit"])
        if not finish:
            ctx.say(f"When the task is finished: praxis done {row['name']}")
        return True
    return False
