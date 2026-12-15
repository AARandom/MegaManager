"""In-memory registry of background jobs (account refresh, local scan, cloud reorg ...).

Jobs live on the server, so their progress survives a browser refresh. The UI reads them
from /api/jobs and shows them in the "Background tasks" dock.
"""
import itertools
import threading
import time
from contextlib import contextmanager

_lock = threading.Lock()
_jobs = {}
_counter = itertools.count(1)
_local = threading.local()

MAX_FINISHED = 25          # keep at most this many finished jobs
FINISHED_TTL = 3 * 3600    # ...and none older than this many seconds


def _prune_locked():
    now = time.time()
    finished = [j for j in _jobs.values() if j["status"] != "running"]
    finished.sort(key=lambda j: j["finished"] or 0, reverse=True)
    for i, j in enumerate(finished):
        if i >= MAX_FINISHED or now - (j["finished"] or now) > FINISHED_TTL:
            _jobs.pop(j["id"], None)


def start(kind, label, total=None, message=""):
    now = time.time()
    with _lock:
        job_id = next(_counter)
        _jobs[job_id] = {
            "id": job_id, "kind": kind, "label": label, "status": "running",
            "current": 0, "total": total, "message": message,
            "started": now, "finished": None,
        }
        _prune_locked()
    return job_id


def update(job_id, current=None, total=None, message=None):
    if job_id is None:
        return
    with _lock:
        job = _jobs.get(job_id)
        if not job or job["status"] != "running":
            return
        if current is not None:
            job["current"] = current
        if total is not None:
            job["total"] = total
        if message is not None:
            job["message"] = str(message)


def finish(job_id, ok=True, message=None):
    if job_id is None:
        return
    with _lock:
        job = _jobs.get(job_id)
        if not job or job["status"] != "running":
            return
        job["status"] = "done" if ok else "error"
        job["finished"] = time.time()
        if message is not None:
            job["message"] = str(message)
        if ok and job["total"]:
            job["current"] = job["total"]
        _prune_locked()


def progress(current=None, total=None, message=None):
    """Update the job running on the calling thread (no-op when there isn't one)."""
    update(getattr(_local, "job", None), current, total, message)


@contextmanager
def track(kind, label, total=None):
    job_id = start(kind, label, total)
    previous = getattr(_local, "job", None)
    _local.job = job_id
    try:
        yield job_id
    except Exception as e:
        finish(job_id, False, f"Failed: {e}")
        raise
    else:
        finish(job_id, True)
    finally:
        _local.job = previous


def tracked(kind, label, fn):
    """Wrap a callable so each call is recorded as a job (use as a Thread target)."""
    def wrapper(*args, **kwargs):
        with track(kind, label):
            return fn(*args, **kwargs)
    wrapper.__name__ = getattr(fn, "__name__", "tracked")
    return wrapper


def is_running(kind):
    with _lock:
        return any(j["kind"] == kind and j["status"] == "running" for j in _jobs.values())


def snapshot():
    with _lock:
        jobs = [dict(j) for j in _jobs.values()]
    running = sorted((j for j in jobs if j["status"] == "running"), key=lambda j: j["started"])
    done = sorted((j for j in jobs if j["status"] != "running"), key=lambda j: j["finished"] or 0, reverse=True)
    return running + done


def clear_finished():
    with _lock:
        for job_id in [i for i, j in _jobs.items() if j["status"] != "running"]:
            _jobs.pop(job_id, None)
