"""`praxis run --heavy`: the machine-wide queue for heavy jobs."""

from __future__ import annotations

import sys
import time
import uuid
from contextlib import contextmanager

import pytest
from conftest import praxis, praxis_process

from agent_praxis import heavy
from agent_praxis.landing_queue import _try_lock, _unlock
from agent_praxis.store import Store


def _set_limit(project, number: int) -> None:
    toml = project / "praxis.toml"
    toml.write_text(
        "\n".join(
            f"heavy_jobs = {number}" if line.startswith("heavy_jobs") else line
            for line in toml.read_text().splitlines()
        )
        + "\n"
    )


def _set_test_lanes(project) -> None:
    cfg = project / "praxis.toml"
    raw = cfg.read_text(encoding="utf-8")
    assert not any(line.startswith("heavy_lanes") for line in raw.splitlines())
    cfg.write_text(raw + "\nheavy_lanes = { gpu = 1, cpu = 1 }\n", encoding="utf-8")


def _py(code: str) -> list[str]:
    return [sys.executable, "-c", code]


def test_a_heavy_job_runs_and_its_exit_code_comes_back(project):
    code, out = praxis("run", "--heavy", *_py("print('hello heavy')"))
    assert code == 0 and "Running the heavy job now" in out, out
    code, out = praxis("run", "--heavy", "--", *_py("import sys; sys.exit(7)"))
    assert code == 7 and "exit code 7" in out, out
    logs = sorted((project / ".git" / "praxis" / "logs").glob("*-heavy-*.log"))
    assert len(logs) == 2 and any("hello heavy" in log.read_text() for log in logs)


def test_the_job_gets_the_agent_environment_and_the_queue_is_empty_afterwards(project, monkeypatch, tmp_path):
    monkeypatch.setenv("PRAXIS_AGENT", "heavy-1")
    seen = tmp_path / "seen.txt"
    praxis("run", "--heavy", *_py(f"import os; open(r'{seen}', 'w').write(os.environ['PRAXIS_AGENT'])"))
    assert seen.read_text() == "heavy-1"
    store = Store(project / ".git" / "praxis")
    try:
        assert store.rows("SELECT * FROM heavy") == []
    finally:
        store.close()


def test_a_command_that_cannot_start_returns_127(project):
    code, out = praxis("run", "--heavy", "definitely-not-a-program-xyz")
    assert code != 0, out  # run through the shell (one word): the shell reports it
    code, out = praxis("run", "--heavy", "definitely-not-a-program-xyz", "arg")
    assert code == 127 and "could not start" in out, out


def test_nothing_to_run_is_refused(project):
    code, out = praxis("run", "--heavy")
    assert code == 1 and "Give the command" in out, out


def test_run_needs_the_heavy_flag(project):
    proc = praxis_process(project, "run", "echo", "hi")
    out = proc.communicate(timeout=60)[0]
    assert proc.returncode == 2 and "--heavy" in out, out


def test_heavy_jobs_must_be_a_positive_whole_number(project):
    _set_limit(project, 0)
    code, out = praxis("status")
    assert code == 1 and "heavy_jobs must be 1 or more" in out, out


def test_a_job_with_a_free_place_is_already_running_when_it_first_appears(project, monkeypatch):
    _set_limit(project, 2)
    committed_states = []
    write = Store.write

    @contextmanager
    def observe_commit(store, exclusive=False):
        with write(store, exclusive) as db:
            yield db
        # Another arrival can first see the job after a commit, before this runner does anything else.
        committed_states.extend(row["started"] is not None for row in store.rows("SELECT started FROM heavy"))

    monkeypatch.setattr(Store, "write", observe_commit)
    code, out = praxis("run", "--heavy", *_py("pass"))
    assert code == 0, out
    assert committed_states and all(committed_states), committed_states


@pytest.mark.parametrize("limit", [1, 2])
def test_next_heavy_job_waits_until_a_slot_opens(project, tmp_path, limit):
    _set_limit(project, limit)
    stop = tmp_path / "stop"
    sleeper = _py(f"import os, time\nwhile not os.path.exists(r'{stop}'): time.sleep(0.1)")
    holders = [praxis_process(project, "run", "--heavy", *sleeper) for _ in range(limit)]
    waiting = None
    try:
        store = Store(project / ".git" / "praxis")
        try:
            deadline = time.time() + 60
            # A job is in the line a moment before it starts: wait for both to have started, not just to be there.
            while time.time() < deadline and len([r for r in heavy.rows(store) if r["started"]]) < limit:
                time.sleep(0.2)
            assert len([r for r in heavy.rows(store) if r["started"]]) == limit
            waiting = praxis_process(project, "run", "--heavy", *_py("print('waiting job ran')"))
            deadline = time.time() + 60
            while time.time() < deadline and len(heavy.rows(store)) < limit + 1:
                time.sleep(0.2)
            rows = heavy.rows(store)
            assert [bool(r["started"]) for r in rows] == [True] * limit + [False]
            _code, status = praxis("status")
            assert "HEAVY JOBS" in status and status.count("running:") == limit and "waiting:" in status, status
            assert waiting.poll() is None
        finally:
            store.close()
        stop.write_text("go")
        processes = [*holders, waiting]
        outs = [p.communicate(timeout=120)[0] for p in processes]
        assert [p.returncode for p in processes] == [0] * (limit + 1), outs
        assert "Waiting in line for a heavy job place" in outs[-1], outs
        assert all("Waiting in line" not in out for out in outs[:-1]), outs
    finally:
        stop.write_text("go")
        for p in (*holders, waiting):
            if p is not None and p.poll() is None:
                p.wait(timeout=60)


def test_gpu_lane_serializes_gpu_jobs_while_cpu_jobs_use_the_other_place(project, tmp_path):
    _set_limit(project, 2)
    _set_test_lanes(project)
    stop = tmp_path / "release-gpu"
    sleeper = _py(f"import os, time\nwhile not os.path.exists(r'{stop}'): time.sleep(0.1)")
    gpu = praxis_process(project, "run", "--heavy", "--lane", "gpu", *sleeper)
    waiting = cpu = None
    store = Store(project / ".git" / "praxis")
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not any(row["started"] for row in heavy.rows(store)):
            time.sleep(0.05)
        assert sum(bool(row["started"]) for row in heavy.rows(store)) == 1

        waiting = praxis_process(project, "run", "--heavy", "--lane", "gpu", *_py("print('second GPU ran')"))
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and len(heavy.rows(store)) < 2:
            time.sleep(0.05)
        assert [bool(row["started"]) for row in heavy.rows(store)] == [True, False]
        cpu = praxis_process(project, "run", "--heavy", "--lane", "cpu", *_py("print('CPU ran')"))
        output = cpu.communicate(timeout=30)[0]
        assert cpu.returncode == 0 and "CPU ran" in output
        assert gpu.poll() is None and waiting.poll() is None
        assert [bool(row["started"]) for row in heavy.rows(store)] == [True, False]
        status_code, status = praxis("status")
        assert status_code == 0 and "Resource lane limits: cpu: 1, gpu: 1" in status
        assert status.count("[lane: gpu]") == 2

        stop.write_text("go")
        assert "second GPU ran" in waiting.communicate(timeout=30)[0]
        assert waiting.returncode == 0
    finally:
        stop.write_text("go")
        for process in (gpu, waiting, cpu):
            if process is not None and process.poll() is None:
                process.wait(timeout=60)
        store.close()


def test_unconfigured_lane_refuses_to_run(project):
    code, output = praxis("run", "--heavy", "--lane", "gpu", *_py("print('unsafe run')"))
    assert code != 0 and "Unknown heavy job lane 'gpu'" in output
    assert "unsafe run" not in output


def test_waiting_jobs_start_in_order(project, tmp_path):
    _set_limit(project, 1)
    store = Store(project / ".git" / "praxis")
    token = uuid.uuid4().hex
    (store.dir / "heavy").mkdir(exist_ok=True)
    holder = open(store.dir / "heavy" / f"{token}.lock", "a+b")  # noqa: SIM115 - held open on purpose: the lock lives as long as the handle  # a live runner holding the only place
    assert _try_lock(holder)
    with store.write() as db:
        db.execute(
            "INSERT INTO heavy (agent, token, command, enqueued, started) VALUES ('other', ?, 'x', ?, ?)",
            (token, time.time(), time.time()),
        )
    order = tmp_path / "order.txt"
    procs = []
    try:
        for name in ("a", "b"):
            procs.append(praxis_process(project, "run", "--heavy", *_py(f"open(r'{order}', 'a').write('{name}')")))
            deadline = time.time() + 60
            while time.time() < deadline and len(heavy.rows(store)) < 2 + len(procs) - 1:
                time.sleep(0.2)
        time.sleep(1)
        assert not order.exists() and all(p.poll() is None for p in procs)
        _unlock(holder)  # the holder ends
        holder.close()
        for p in procs:
            assert p.communicate(timeout=120)[0] is not None
        assert order.read_text() == "ab"
    finally:
        for p in procs:
            if p.poll() is None:
                p.wait(timeout=60)
        store.close()


def test_a_crashed_job_does_not_hold_its_place(project):
    """A runner that died leaves a started row and no live lock: the next job takes over the place."""
    _set_limit(project, 1)
    store = Store(project / ".git" / "praxis")
    try:
        with store.write() as db:
            db.execute(
                "INSERT INTO heavy (agent, token, command, enqueued, started, pid) "
                "VALUES ('ghost', 'deadbeef', 'pytest', ?, ?, 999999)",
                (time.time(), time.time()),
            )
            db.execute(
                "INSERT INTO heavy (agent, token, command, enqueued) VALUES ('ghost2', 'deadbeef2', 'x', ?)",
                (time.time(),),
            )
        assert heavy.rows(store) == []  # status does not list them
    finally:
        store.close()
    code, out = praxis("run", "--heavy", *_py("print('took the place')"))
    assert code == 0 and "Waiting in line" not in out, out
    store = Store(project / ".git" / "praxis")
    try:
        assert store.rows("SELECT * FROM heavy") == []  # the dead rows were cleared too
    finally:
        store.close()


def test_a_runner_that_dies_while_running_is_noticed(project, tmp_path):
    """A live runner holds a place; once its lock is released (its process ended) the waiting job goes."""
    _set_limit(project, 1)
    store = Store(project / ".git" / "praxis")
    token = uuid.uuid4().hex
    (store.dir / "heavy").mkdir(exist_ok=True)
    holder = open(store.dir / "heavy" / f"{token}.lock", "a+b")  # noqa: SIM115 - held open on purpose: the lock lives as long as the handle
    assert _try_lock(holder)
    with store.write() as db:
        db.execute(
            "INSERT INTO heavy (agent, token, command, enqueued, started) VALUES ('crashy', ?, 'x', ?, ?)",
            (token, time.time(), time.time()),
        )
    proc = praxis_process(project, "run", "--heavy", *_py("print('after the crash')"))
    try:
        deadline = time.time() + 60
        while time.time() < deadline and len(heavy.rows(store)) < 2:
            time.sleep(0.2)
        time.sleep(1)
        assert proc.poll() is None, "it must wait while the other runner is alive"
        _unlock(holder)
        holder.close()  # the crashed runner's lock is freed by the operating system
        out = proc.communicate(timeout=120)[0]
        assert proc.returncode == 0 and "Waiting in line" in out and "after the crash" not in out.split("Waiting")[0]
    finally:
        if proc.poll() is None:
            proc.wait(timeout=60)
        store.close()


def test_status_lists_running_and_waiting_jobs_with_agent_and_age(project):
    store = Store(project / ".git" / "praxis")
    handles = []
    try:
        (store.dir / "heavy").mkdir(exist_ok=True)
        for agent, started in (("alice", time.time() - 7200), ("bob", None)):
            token = uuid.uuid4().hex
            handle = open(store.dir / "heavy" / f"{token}.lock", "a+b")  # noqa: SIM115 - held open on purpose: the lock lives as long as the handle
            store.stamp(handle, order=heavy.PLACED)  # a job of this Praxis says so in its file
            assert _try_lock(handle)
            handles.append(handle)
            with store.write() as db:
                db.execute(
                    "INSERT INTO heavy (agent, token, command, enqueued, started) VALUES (?, ?, 'pytest -q', ?, ?)",
                    (agent, token, time.time() - 7300, started),
                )
        code, out = praxis("status")
        assert code == 0 and "HEAVY JOBS (at most 2 run at once" in out, out
        assert "running: alice, started 2 hours ago: pytest -q" in out, out
        assert "waiting: bob, joined 2 hours ago: pytest -q" in out, out
    finally:
        for handle in handles:
            _unlock(handle)
            handle.close()
        store.close()


def _praxis_inside(args: list[str], then: str = "") -> str:
    """Source of a job that runs `python -m agent_praxis <args>` from inside a heavy job (a nested call)."""
    return (
        "import subprocess, sys\n"
        f"r = subprocess.run([sys.executable, '-m', 'agent_praxis', *{args!r}], capture_output=True, text=True,"
        " check=False, timeout=60)\n" + then
    )


def test_a_heavy_job_inside_a_heavy_job_runs_directly_at_the_limit(project, tmp_path):
    _set_limit(project, 1)
    seen = tmp_path / "seen.txt"
    inner = ["run", "--heavy", sys.executable, "-c", "import sys; sys.exit(5)"]
    outer = _praxis_inside(inner, f"open(r'{seen}', 'w').write(str(r.returncode) + '|' + r.stdout)\n")
    proc = praxis_process(project, "run", "--heavy", *_py(outer))
    out = proc.communicate(timeout=120)[0]  # a nested call that queued would wait forever: the inner timeout fails it
    assert proc.returncode == 0, out
    code, text = seen.read_text().split("|", 1)
    assert code == "5", text  # the inner job's own exit code
    assert "Already inside a heavy job" in text and "Waiting in line" not in text, text
    store = Store(project / ".git" / "praxis")
    try:
        assert store.rows("SELECT * FROM heavy") == []
    finally:
        store.close()


def test_nested_heavy_job_can_reuse_its_lane_but_cannot_switch(project, tmp_path):
    _set_limit(project, 1)
    _set_test_lanes(project)
    for resource, expected, message in (
        ("gpu", 7, "Already inside a heavy job"),
        ("cpu", 1, "must use its outer job's lane"),
    ):
        inner = ["run", "--heavy", "--lane", resource, sys.executable, "-c", "import sys; sys.exit(7)"]
        seen = tmp_path / f"{resource}.txt"
        outer = _praxis_inside(inner, f"open(r'{seen}', 'w').write(r.stdout + r.stderr); raise SystemExit(r.returncode)\n")
        code, output = praxis("run", "--heavy", "--lane", "gpu", *_py(outer))
        assert code == expected, output
        assert message in seen.read_text()


def test_status_inside_a_nested_call_shows_only_the_outer_job(project, tmp_path):
    _set_limit(project, 1)
    seen = tmp_path / "status.txt"
    status = _praxis_inside(["status"], f"open(r'{seen}', 'w').write(r.stdout)\n")
    outer = _praxis_inside(["run", "--heavy", sys.executable, "-c", status])
    proc = praxis_process(project, "run", "--heavy", *_py(outer))
    out = proc.communicate(timeout=120)[0]
    assert proc.returncode == 0, out
    text = seen.read_text()
    assert text.count("running:") == 1 and "waiting:" not in text, text


def test_a_stale_token_is_ignored_and_the_call_queues_normally(project, monkeypatch):
    monkeypatch.setenv(heavy.TOKEN_ENV, "deadbeefdeadbeef")  # no such row in this project
    code, out = praxis("run", "--heavy", *_py("print('queued normally')"))
    assert code == 0 and "Already inside" not in out and "Running the heavy job now" in out, out
    store = Store(project / ".git" / "praxis")
    try:
        assert store.rows("SELECT * FROM heavy") == []
    finally:
        store.close()
