"""Reconcile abandoned objective claims without launching a worker or touching Git."""

from contextlib import closing
from contextvars import ContextVar
from functools import wraps
import os

from .plans import Evidence, read_plan, save_plan
from .call_history import recover_model_calls
from .storage import connect, workspace_operation
from .tasks import utc_now


_claim = ContextVar("objective_claim", default=None)
INTERRUPTED = ("Execution interrupted. Inspect the working tree, dev revision and any external actions "
               "before manually continuing. No action was repeated.")


def claim(task_id, number):
    _claim.set((task_id, number))
    return str(os.getpid())


def guarded_work(function):
    @workspace_operation
    @wraps(function)
    def run(app, *args, **kwargs):
        token = _claim.set(None)
        try:
            return function(app, *args, **kwargs)
        except BaseException:
            if _claim.get():
                _recover(app, _claim.get())
            raise
        finally:
            _claim.reset(token)
    return run


def _exited(pid):
    # Treat unknown ownership or a reused PID as live. Never send a signal on Windows.
    if pid == os.getpid() or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = wintypes.HANDLE
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return ctypes.get_last_error() == 87  # ERROR_INVALID_PARAMETER for a missing PID
        try:
            return kernel.WaitForSingleObject(wintypes.HANDLE(handle), 0) == 0
        finally:
            kernel.CloseHandle(wintypes.HANDLE(handle))
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        pass
    return False


def recover_interrupted(app):
    """Reconcile abandoned calls and planned attempts at application startup."""
    return _recover(app, None)


def _recover(app, failed):
    db = connect(app)
    if db is None:
        return []
    recovered = []
    with closing(db), db:
        db.execute("BEGIN IMMEDIATE")
        recover_model_calls(db, _exited, failed)
        claims = db.execute("""SELECT a.task_id,a.number,e.detail FROM attempts a JOIN phase_evidence e
                               ON e.task_id=a.task_id AND e.attempt=a.number
                               WHERE a.outcome='running' AND e.kind IN ('started','question')""").fetchall()
        for task, number, pid in claims:
            if failed is not None:
                if (task, number) != failed:
                    continue
            elif not pid.isdecimal() or not _exited(int(pid)):
                continue
            plan = read_plan(db, task)
            phase = plan.current
            if phase and phase.status == "running" and number in phase.attempts:
                plan.transition(phase, "blocked", Evidence(plan.version, number, "interrupted", INTERRUPTED))
                save_plan(db, plan)
            db.execute("""UPDATE attempts SET outcome='blocked', finished_at=?, diagnostic=?
                          WHERE task_id=? AND number=? AND outcome='running'""",
                       (utc_now(), INTERRUPTED, task, number))
            recovered.append((task, number))
    return recovered
