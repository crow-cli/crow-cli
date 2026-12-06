"""wake_in / wake_on — schedule your own wake, or sensor a running process.

Two names, not one dispatcher (the house rule from task_tool): a timer and a
process sensor take different arguments, fail differently, and mean different
things, so they get separate signatures and separate docstrings.

Both ride the SAME architecture as a launched subagent: an ordinary task row
in crow.db, a celery job as the timer wheel, and a delivery landed in the
owner's mailbox in the same commit that flips the row terminal
(:func:`crow_cli.memory.writes.finish_task`), followed by a wake poke. The
row is the truth; the poke is the courtesy. That means ``task_read`` and
``task_cancel`` work on these handles with no new surface, and a wake that
loses its poke still arrives on the owner's backstop poll.

``wake_in`` is a self-wake: "check the build in ten minutes" without a driver
that sleeps (a sleeping driver cannot be prompted or cancelled, and a sleep
that outlives its process never fires). ``wake_on`` is an Airflow-style
sensor on a process that is NOT an agent — a build, a download, a training
run started with ``proc("start")``. It polls on a celery chain and fires when
the process exits, carrying the real exit code: ``proc("start")`` writes it
to ``<log>.exit``, so the status survives the kernel that started the
process dying. A non-zero exit closes the row ``failed``; the delivery still
lands and still wakes you, because a failed build is exactly what you asked
to be told about.

v2-only (see _LAZY_V2): delivery needs the agent2 driver's mailbox parking.
A v1 kernel has no idle transition to hook, so a wake there would be a latch
nothing reads back.

Verified live:
    r = await wake_in(1200, note="check the splat training and show the user")
    print(r.task_id)                      # task-10 — task_read / task_cancel work on it
    p = await proc("start", "cargo build --release")
    w = await wake_on(pid=p.pid, poll=15, note="build done: run the tests")
    # ...end the turn; the wake arrives as a prompt when the process exits.
    w = await wake_on(log=p.log)          # after a kernel reset: the log path is durable
"""

from __future__ import annotations

from dataclasses import dataclass

from crow_cli.memory import get_engine
from crow_cli.timers import schedule_timer, schedule_watch

from .proc_tool import ProcError, _find
from .register import current_cell, db_uri, redis_url, subtool
from .results import ToolError, ToolResult


class WakeError(ToolError):
    """A wake could not be scheduled, and the message says what to pass instead."""


@dataclass
class WakeResult(ToolResult):
    """One scheduled wake: its durable handle and what it is waiting on.

    ``task_id`` is an ordinary task row — read it with ``task_read``, stop it
    with ``task_cancel``. ``kind`` is "timer" (fires after ``fires_in``
    seconds) or "watch" (fires when ``pid`` exits, checked every ``poll``
    seconds). The completion itself goes to the mailbox, not to this object:
    this is a snapshot of the scheduling call.
    """

    task_id: str
    kind: str
    fires_in: float | None = None
    pid: int | None = None
    poll: float | None = None
    note: str = ""

    result_kind = "task"

    def acp_payload(self) -> dict:
        return {"content": "text", "text": self.text, "subject": self.task_id}

    @property
    def text(self) -> str:
        if self.kind == "timer":
            head = f"{self.task_id}: wake in {self.fires_in:g}s"
        else:
            head = f"{self.task_id}: watching pid {self.pid} (poll {self.poll:g}s)"
        return f"{head} — {self.note}" if self.note else head


def _rail() -> tuple[str, str]:
    ctx = current_cell()
    uri = db_uri()
    if ctx is None or ctx.session_id is None or uri is None:
        raise WakeError(
            "no identity rail — these tools only work inside an execute cell, "
            "where the prologue injects the session and database"
        )
    return ctx.session_id, uri


@subtool(tool="wake_in")
async def wake_in(seconds: float, note: str = "", priority: str = "low") -> WakeResult:
    """Schedule a wake for THIS session ``seconds`` from now, then end the turn.

    The note rides on the task row and is delivered verbatim when the timer
    fires — write it as instructions to your future self ("check X, then do
    Y"), because that is exactly who reads it. The wake arrives as a new
    prompt once the session is idle; nothing polls and no driver sleeps.

    Args:
        seconds: delay until the wake, > 0.
        note: delivered with the wake; also the row's prompt.
        priority: mailbox priority (low/normal/high).

    Returns:
        WakeResult with ``task_id`` — cancel it with ``task_cancel`` before it
        fires and the cancel wins the race against the job.

    Raises:
        WakeError: seconds <= 0, or no identity rail (outside an execute cell).
    """
    if seconds <= 0:
        raise WakeError("seconds must be > 0")
    owner, uri = _rail()
    engine = get_engine(uri)
    try:
        task_id = schedule_timer(
            engine,
            db_uri=uri,
            redis_url=redis_url(),
            owner=owner,
            delay=seconds,
            note=note,
            priority=priority,
            tool_call_id=current_cell().parent_tool_call_id,
        )
    finally:
        engine.dispose()
    return WakeResult(task_id=task_id, kind="timer", fires_in=seconds, note=note)


@subtool(tool="wake_on")
async def wake_on(
    pid: int | None = None,
    log: str | None = None,
    poll: float = 10.0,
    note: str = "",
    priority: str = "low",
) -> WakeResult:
    """Wake THIS session when a non-agent process exits — an Airflow-style sensor.

    Pass the ``pid`` from ``proc("start")`` (the record supplies the log and
    exit-file paths), or the ``log`` path it printed — the log path is durable
    on disk, so this still works after a kernel reset dropped the proc table.
    The exit code is read from ``<log>.exit``, which proc's wrapper writes on
    ANY exit of the command, so the sensor reports the real status even if the
    kernel that started the process is gone.

    The row closes ``completed`` on exit 0 and ``failed`` on any other code or
    a process that vanished without an exit record; either way the delivery
    lands (exit code + log tail + your note) and the wake is published.

    Args:
        pid: a pid started by proc("start") in this session.
        log: the log path proc("start") printed; use when the pid is unknown.
        poll: seconds between liveness checks, > 0. Each poll is one celery
            job; the chain stops itself when the row goes terminal.
        note: delivered with the wake, as instructions to your future self.
        priority: mailbox priority (low/normal/high).

    Returns:
        WakeResult with ``task_id`` (kind "watch") — ``task_cancel`` stops the
        sensor chain at its next poll.

    Raises:
        WakeError: neither pid nor log given; poll <= 0; pid unknown to this
            kernel AND no log given (pass log= — the path outlives the table);
            or no identity rail.
    """
    if pid is None and log is None:
        raise WakeError("pass pid= (from proc start) or log= (the path proc start printed)")
    if poll <= 0:
        raise WakeError("poll must be > 0")
    log_path = str(log) if log else ""
    exit_path = ""
    if pid is not None:
        try:
            rec = _find(pid)
        except ProcError:
            rec = None
        if rec is not None:
            log_path = log_path or rec.get("log", "")
            exit_path = rec.get("exit", "")
        elif not log_path:
            raise WakeError(
                f"pid {pid} is not in this kernel's proc table (reset?) — "
                "pass log= the path proc start printed; it outlives the table"
            )
    if not exit_path and log_path:
        exit_path = log_path + ".exit"
    if not exit_path and pid is None:
        raise WakeError("cannot sensor without a pid or an exit-file path (log=)")
    owner, uri = _rail()
    engine = get_engine(uri)
    try:
        task_id = schedule_watch(
            engine,
            db_uri=uri,
            redis_url=redis_url(),
            owner=owner,
            pid=pid,
            exit_path=exit_path,
            log_path=log_path,
            poll=poll,
            note=note,
            priority=priority,
            tool_call_id=current_cell().parent_tool_call_id,
        )
    finally:
        engine.dispose()
    return WakeResult(task_id=task_id, kind="watch", pid=pid, poll=poll, note=note)
