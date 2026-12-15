import os
import re
import json
import subprocess
import threading
import time
from sqlalchemy import func
from database import get_db
from models import File, MegaAccount, UploadJob
from utils.config import cmd, state, add_transfer_log
from utils.rclone_config import get_max_concurrent_uploads
from utils.span_marker import MARKER_GLOB

# Uploads run in two independent lanes. A folder is split into an rclone job (every file up
# to the MEGAcmd size cutoff) and, if it holds bigger files, a MEGAcmd job. Each lane has its
# own queue, workers, Pause and Stop. The rclone lane runs one upload per account at a time and
# up to "Uploads at once" accounts in parallel; MEGAcmd keeps one machine-wide login, so its
# lane runs one file at a time.
#
# One account is only ever used by one job at a time, across both lanes: if a 10 GB file is
# going to an account, a small notes file for the same account waits until it has finished (and
# the MEGAcmd session has logged out) before it signs in. _accounts_in_flight is shared by both.
LANES = ("rclone", "megacmd")
MEGACMD_WORKERS = 1
_ACTIVE = ("Queued", "In Progress")

_worker_lock = threading.Lock()     # guards _active_workers bookkeeping
_claim_lock = threading.Lock()      # serializes "pick the next job" so two workers can never
                                    # claim the same job or two jobs for one account
_mat_lock = threading.Lock()        # serializes splitting folders into jobs
_active_workers = {"rclone": 0, "megacmd": 0}
_jobs_in_flight = set()             # job IDs currently running on a live thread
_accounts_in_flight = set()         # account IDs currently used by a running job (either lane)
_last_progress_update = {}

# --- Pause / resume (per lane) ---------------------------------------------------
_procs_lock = threading.Lock()
_active_procs = {}                  # job_id -> subprocess.Popen of its running rclone copy


def _paused_map():
    m = state.get("lane_paused")
    if not isinstance(m, dict):
        m = {"rclone": False, "megacmd": False}
        state["lane_paused"] = m
    return m


def is_paused(lane=None):
    m = _paused_map()
    return bool(m.get(lane)) if lane else any(m.values())


def _sync_paused_flag():
    state["uploads_paused"] = any(_paused_map().values())


def _set_proc_suspended(proc, suspend):
    """Freeze (suspend=True) or thaw (suspend=False) a running process."""
    try:
        if proc.poll() is not None:
            return
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            kernel32 = ctypes.windll.kernel32
            ntdll = ctypes.windll.ntdll
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            fn = ntdll.NtSuspendProcess if suspend else ntdll.NtResumeProcess
            fn.argtypes = [wintypes.HANDLE]
            handle = kernel32.OpenProcess(0x0800, False, proc.pid)  # PROCESS_SUSPEND_RESUME
            if handle:
                try:
                    fn(handle)
                finally:
                    kernel32.CloseHandle(handle)
        else:
            import signal
            proc.send_signal(signal.SIGSTOP if suspend else signal.SIGCONT)
    except Exception as e:
        print(f"WARNING could not {'suspend' if suspend else 'resume'} rclone pid {getattr(proc, 'pid', '?')}: {e}")


def _register_proc(job_id, proc):
    with _procs_lock:
        _active_procs[job_id] = proc
        if is_paused("rclone"):
            _set_proc_suspended(proc, True)


def _unregister_proc(job_id):
    with _procs_lock:
        _active_procs.pop(job_id, None)


def _lanes_for(lane):
    return [lane] if lane in LANES else list(LANES)


def pause_uploads(lane=None):
    """Pause a lane (or both): freeze running uploads and stop new ones starting."""
    lanes = _lanes_for(lane)
    with _procs_lock:
        for l in lanes:
            _paused_map()[l] = True
        _sync_paused_flag()
        procs = list(_active_procs.items()) if "rclone" in lanes else []
        for _, proc in procs:
            _set_proc_suspended(proc, True)
    if procs:
        try:
            with get_db() as session:
                for job_id, _ in procs:
                    j = session.query(UploadJob).filter(UploadJob.id == job_id).first()
                    if j and j.status == "In Progress":
                        j.speed = None
                        j.eta = None
                session.commit()
        except Exception:
            pass
    frozen = len(procs)
    if "megacmd" in lanes:
        try:
            from utils.megacmd_upload import set_megacmd_paused
            set_megacmd_paused(True)
        except Exception:
            pass
    add_transfer_log(f"Uploads paused: {' + '.join(lanes)} ({frozen} rclone transfer(s) frozen)", "INFO")
    return frozen


def resume_uploads(lane=None, restart_workers=True):
    """Resume a lane (or both): thaw frozen uploads, clear the flag and top workers up."""
    lanes = _lanes_for(lane)
    with _procs_lock:
        for l in lanes:
            _paused_map()[l] = False
        _sync_paused_flag()
        procs = list(_active_procs.items()) if "rclone" in lanes else []
        for _, proc in procs:
            _set_proc_suspended(proc, False)
    if "megacmd" in lanes:
        try:
            from utils.megacmd_upload import set_megacmd_paused
            set_megacmd_paused(False)
        except Exception:
            pass
    add_transfer_log(f"Uploads resumed: {' + '.join(lanes)} ({len(procs)} rclone transfer(s) thawed)", "INFO")
    if restart_workers:
        ensure_upload_worker()
    return len(procs)


# --- Jobs ----------------------------------------------------------------------------
def _span_jobs_for(session, f, rows):
    """One job per (account, lane) for the assigned files that are not uploaded yet."""
    groups = {}
    for a in rows:
        if a.state == "Uploaded":
            continue
        groups[(a.account_id, a.lane)] = groups.get((a.account_id, a.lane), 0) + int(a.size or 0)
    for (acc, lane), nbytes in sorted(groups.items()):
        session.add(UploadJob(file_id=f.id, lane=lane, status="Queued", progress=0,
                              bytes_total=nbytes, account_id=acc))
    return len(groups)


def _ensure_marker_jobs(session, file_id):
    """Once every file of a spanning folder is uploaded, queue one marker-file job per account whose
    marker still has to be written (rclone lane). True if jobs were created."""
    from models import FileAssignment
    from utils import folder_span
    rows = folder_span.get_assignments(session, file_id)
    if not rows or any(a.state != "Uploaded" for a in rows):
        return False
    pending = folder_span.ensure_parts(session, file_id)
    created = 0
    for acc in pending:
        active = session.query(UploadJob).filter(
            UploadJob.file_id == file_id, UploadJob.kind == "marker", UploadJob.account_id == acc,
            UploadJob.status.in_(_ACTIVE)).first()
        if active is None:
            session.add(UploadJob(file_id=file_id, lane="rclone", status="Queued", progress=0,
                                  bytes_total=1, account_id=acc, kind="marker"))
            created += 1
    if created:
        add_transfer_log(f"#{file_id}: writing the marker file on {created} account(s)", "QUEUE")
    return created > 0


def requeue_markers(file_id):
    """Retry the marker files that are missing (a failed marker never fails the folder)."""
    from models import FolderPart
    with get_db() as session:
        parts = session.query(FolderPart).filter(FolderPart.file_id == file_id, FolderPart.marker_state != "Written").all()
        for p in parts:
            p.marker_state = "Pending"
        if not parts:
            return 0
        session.query(UploadJob).filter(UploadJob.file_id == file_id, UploadJob.kind == "marker",
                                        UploadJob.status.notin_(_ACTIVE)).delete(synchronize_session=False)
        session.flush()
        if not _ensure_marker_jobs(session, file_id):
            session.rollback()
            return 0
        f = session.query(File).filter(File.id == file_id).first()
        f.upload_status = "Queued"
        _rollup_file(session, file_id)
        session.commit()
        return len(parts)


def _execute_marker_job(task):
    """Write the small "_READ ME - part N of M.txt" file into the folder on one account (rclone).
    A marker that fails after two tries is recorded and the folder still completes."""
    from utils import folder_span
    job_id, file_id, account_id = task["job_id"], task["file_id"], task["account_id"]
    last = None
    for attempt in (1, 2):
        try:
            _local, mega_target, _email, _pw = _resolve_target(file_id, account_id, task["l_path"], task["l_folder_name"])
            with get_db() as session:
                name, text = folder_span.marker_for(session, file_id, account_id)
            result = folder_span.write_marker(folder_span.IO(), account_id, "/" + mega_target.strip("/"), name, text)
            with get_db() as session:
                folder_span.set_marker_state(session, file_id, account_id, "Written")
            add_transfer_log(f"#{file_id}: marker '{name}' {result} on account #{account_id}", "TRANSFER")
            _set_job_status(job_id, "Completed", 100)
            return
        except Exception as e:
            last = e
            if attempt == 1:
                time.sleep(5)
    try:
        with get_db() as session:
            folder_span.set_marker_state(session, file_id, account_id, "Failed")
    except Exception:
        pass
    add_transfer_log(f"#{file_id}: marker file for account #{account_id} could not be written: {last}", "WARNING")
    _set_job_status(job_id, "Marker failed")        # not a "Failed" status: the folder still completes


def _create_span_jobs(session, f, local_full):
    """Jobs for a folder that spans accounts. None = not a spanning folder; "done" = nothing left
    to upload; "stale" = the folder changed since it was planned; "span" = jobs created."""
    from utils import folder_span
    rows = folder_span.get_assignments(session, f.id)
    if not rows:
        return None
    listing = folder_span.list_folder_files(local_full) if os.path.isdir(local_full) else []
    if folder_span.plan_is_stale(rows, listing):
        session.add(UploadJob(file_id=f.id, lane="rclone", progress=0, bytes_total=0, account_id=f.m_account_id,
                              status="Failed: folder changed since it was planned; plan it again"))
        add_transfer_log(f"#{f.id} ({f.l_folder_name}): the folder changed since it was planned; plan it again", "ERROR")
        return "stale"
    count = _span_jobs_for(session, f, rows)
    if count == 0:
        if _ensure_marker_jobs(session, f.id):
            return "span"
        return "done"
    accounts = len({a.account_id for a in rows if a.state != "Uploaded"})
    add_transfer_log(f"#{f.id} ({f.l_folder_name}): {count} job(s) over {accounts} account(s)", "QUEUE")
    return "span"


def _create_jobs(session, f):
    """Split one queued folder into its rclone and MEGAcmd jobs (fresh run)."""
    session.query(UploadJob).filter(UploadJob.file_id == f.id).delete(synchronize_session=False)
    local_full = os.path.join(f.l_path or "", f.l_folder_name or "")
    handled = _create_span_jobs(session, f, local_full)
    if handled:
        return handled
    total, big = 0, []
    try:
        from utils.megacmd_upload import megacmd_enabled, threshold_bytes, scan_sizes
        if os.path.exists(local_full):
            total, big = scan_sizes(local_full, threshold_bytes())
        if not megacmd_enabled():
            big = []
    except Exception as e:
        print(f"WARNING could not scan #{f.id} for large files: {e}")
        big = []
    big_bytes = sum(b[2] for b in big)
    small_bytes = max(0, total - big_bytes)
    if small_bytes > 0 or not big:
        session.add(UploadJob(file_id=f.id, lane="rclone", status="Queued", progress=0, bytes_total=small_bytes))
    if big:
        session.add(UploadJob(file_id=f.id, lane="megacmd", status="Queued", progress=0, bytes_total=big_bytes))
        add_transfer_log(
            f"#{f.id} ({f.l_folder_name}): split into rclone lane ({small_bytes / 1024**3:.2f} GiB) "
            f"and MEGAcmd lane ({len(big)} file(s), {big_bytes / 1024**3:.2f} GiB)", "QUEUE")


def _materialize_pending():
    """Make sure every queued folder has jobs. Folders whose jobs have all finished but that
    were queued again (retry / re-upload) get a fresh set."""
    with _mat_lock:
        with get_db() as session:
            files = session.query(File).filter(
                File.upload_status.in_(_ACTIVE), File.m_account_id.isnot(None)).all()
            if not files:
                return
            ids = [f.id for f in files]
            with_active = {
                row[0] for row in session.query(UploadJob.file_id).filter(
                    UploadJob.file_id.in_(ids), UploadJob.status.in_(_ACTIVE)).distinct().all()
            }
            changed = False
            done_ids = []
            for f in files:
                if f.id not in with_active:
                    if _create_jobs(session, f) == "done":
                        done_ids.append(f.id)
                    changed = True
            if changed:
                session.commit()
            for fid in done_ids:
                _finalize_completed_file(fid)      # every file was already uploaded


def _rollup_file(session, file_id):
    """Recompute the folder's overall status/progress from its jobs.
    Returns the overall status ("Completed" is returned but not written: _finalize does that)."""
    f = session.query(File).filter(File.id == file_id).first()
    jobs = session.query(UploadJob).filter(UploadJob.file_id == file_id).all()
    if not f or not jobs:
        return None
    weights = [(j.bytes_total or 0) or 1 for j in jobs]
    wsum = sum(weights) or 1
    prog = sum((100 if j.status == "Completed" else (j.progress or 0)) * w for j, w in zip(jobs, weights)) / wsum
    active = [j for j in jobs if j.status in _ACTIVE]
    if active:
        started = any(j.status in ("In Progress", "Completed") for j in jobs)
        status = "In Progress" if started else "Queued"
        f.upload_status = status
        f.upload_progress = int(prog)
        running = [j for j in active if j.status == "In Progress" and j.speed]
        f.upload_speed = running[0].speed if running else None
        f.upload_eta = running[0].eta if running else None
        return status
    failed = next((j.status for j in jobs if str(j.status).startswith("Failed")), None)
    if failed:
        if any(j.account_id is not None for j in jobs) and any(j.status == "Completed" for j in jobs):
            f.upload_status = "Partial"       # a spanning folder: some accounts finished, others failed
            f.upload_speed = None
            f.upload_eta = None
            return "Partial"
        f.upload_status = failed
        f.upload_speed = None
        f.upload_eta = None
        return failed
    if any(j.status == "Stopped" for j in jobs):
        f.upload_status = "Stopped"
        f.upload_speed = None
        f.upload_eta = None
        return "Stopped"
    return "Completed"


def _set_job_status(job_id, status, progress=None):
    """Set a job's final state, roll the folder up, and finish the folder if every lane is done."""
    file_id = None
    overall = None
    with get_db() as session:
        job = session.query(UploadJob).filter(UploadJob.id == job_id).first()
        if not job:
            return
        file_id = job.file_id
        if job.status == "Stopped" and status != "Stopped":
            return                      # the user stopped it; don't overwrite
        job.status = status
        if progress is not None:
            job.progress = progress
        job.speed = None
        job.eta = None
        overall = _rollup_file(session, file_id)
        if overall == "Completed" and _ensure_marker_jobs(session, file_id):
            overall = _rollup_file(session, file_id)     # marker files still to write: not finished yet
        session.commit()
    if overall == "Completed":
        _finalize_completed_file(file_id)


def _job_stopped(job_id):
    with get_db() as session:
        j = session.query(UploadJob).filter(UploadJob.id == job_id).first()
        return bool(j and j.status == "Stopped")


def update_job_progress(job_id, pct_int, speed_str, eta_str):
    """Write a job's progress to the DB (throttled) and roll the folder up."""
    global _last_progress_update
    try:
        now = time.time()
        last_time, last_pct = _last_progress_update.get(job_id, (0, -1))
        if (now - last_time >= 0.5) or (pct_int != last_pct):
            _last_progress_update[job_id] = (now, pct_int)
            with get_db() as session:
                j = session.query(UploadJob).filter(UploadJob.id == job_id).first()
                if j and j.status in _ACTIVE:
                    j.progress = pct_int
                    j.speed = speed_str
                    j.eta = eta_str
                    j.status = "In Progress"
                    _rollup_file(session, j.file_id)
                    session.commit()
    except Exception:
        pass


def _async_post_sync(acc_id, f_id, expected_bytes, remote_target):
    try:
        from utils.rclone_config import get_account_quota, rclone_cmd, RCLONE_CONF_PATH
        r_used, r_total = get_account_quota(acc_id)
        if r_used is not None and r_total is not None:
            with get_db() as session_q:
                acc = session_q.query(MegaAccount).filter(MegaAccount.id == acc_id).first()
                if acc:
                    acc.used_quota = r_used
                    acc.total_quota = r_total
                    session_q.commit()

        # Record the folder's cloud size now, but only if it matches what we uploaded.
        if expected_bytes and expected_bytes > 0:
            try:
                size_res = subprocess.run(
                    [rclone_cmd(), "size", "--config", RCLONE_CONF_PATH, remote_target, "--json"],
                    capture_output=True, text=True, timeout=30
                )
                if size_res.returncode == 0:
                    remote_bytes = json.loads(size_res.stdout).get("bytes", -1)
                    if remote_bytes == expected_bytes:
                        with get_db() as session_sz:
                            f_sz = session_sz.query(File).filter(File.id == f_id).first()
                            if f_sz:
                                f_sz.m_folder_size = str(remote_bytes)
                                session_sz.commit()
                    else:
                        print(f"WARNING Post-upload size mismatch for #{f_id}: remote={remote_bytes} local={expected_bytes} - leaving for Cloud Verification to reconcile")
            except Exception as size_err:
                print(f"WARNING Post-upload size check failed for #{f_id}: {size_err}")

        from utils.stats_cache import refresh_all_caches
        refresh_all_caches()
    except Exception as sync_err:
        print(f"WARNING Post-upload sync warning for #{f_id}: {sync_err}")


def _async_post_sync_span(file_id):
    """A spanning folder finished: refresh every account's quota and record the folder's cloud
    size (the sum over accounts) when each account holds exactly what was assigned to it."""
    try:
        from models import FileAssignment
        from utils.rclone_config import get_account_quota, rclone_cmd, RCLONE_CONF_PATH, _section_name
        with get_db() as session:
            f = session.query(File).filter(File.id == file_id).first()
            rows = session.query(FileAssignment).filter(FileAssignment.file_id == file_id).all()
            if not f or not rows:
                return
            remote = f"{(f.m_path or '').rstrip('/')}/{f.m_folder_name}".replace("//", "/")
            expected = {}
            for a in rows:
                expected[a.account_id] = expected.get(a.account_id, 0) + int(a.size)
            all_ok = True
            for acc_id, want in expected.items():
                used, total = get_account_quota(acc_id)
                if used is not None and total is not None:
                    acc = session.query(MegaAccount).filter(MegaAccount.id == acc_id).first()
                    if acc:
                        acc.used_quota, acc.total_quota = used, total
                try:
                    res = subprocess.run([rclone_cmd(), "size", "--config", RCLONE_CONF_PATH,
                                          "--exclude", MARKER_GLOB,
                                          f"{_section_name(acc_id)}:{remote}", "--json"],
                                         capture_output=True, text=True, timeout=60)
                    got = json.loads(res.stdout).get("bytes", -1) if res.returncode == 0 else -1
                except Exception:
                    got = -1
                if got != want:
                    all_ok = False
                    print(f"WARNING spanning folder #{file_id}: account #{acc_id} holds {got}, expected {want}")
            if all_ok:
                f.m_folder_size = str(sum(expected.values()))
            session.commit()
        from utils.stats_cache import refresh_all_caches
        refresh_all_caches()
    except Exception as e:
        print(f"WARNING post-upload check for spanning folder #{file_id}: {e}")


def _finalize_completed_file(file_id):
    """Every lane of the folder finished: mark it Completed and refresh stats in the background."""
    from utils.commands.shared import get_local_paths, strip_local_base
    from utils.rclone_config import _section_name
    with get_db() as session:
        f = session.query(File).filter(File.id == file_id).first()
        if not f or f.upload_status == "Completed":
            return
        account_id = f.m_account_id
        local_full_path = os.path.join(f.l_path, f.l_folder_name)
        mega_target_path = strip_local_base(local_full_path, get_local_paths())
        total_bytes = sum((j.bytes_total or 0) for j in session.query(UploadJob).filter(UploadJob.file_id == file_id).all())
        from utils import folder_span
        is_span = folder_span.has_assignments(session, file_id)
        name = f.l_folder_name
        if mega_target_path:
            f.m_path = os.path.dirname(mega_target_path) or "/"
            f.m_folder_name = os.path.basename(local_full_path)
        f.m_account_id = account_id
        f.upload_progress = 100
        f.upload_speed = None
        f.upload_eta = None
        f.upload_status = "Completed"
        session.commit()
    add_transfer_log(f"Upload completed for #{file_id} ({name})", "SUCCESS")
    print(f"INFO Upload completed for #{file_id} ({name})")
    if mega_target_path and is_span:
        threading.Thread(target=_async_post_sync_span, args=(file_id,), daemon=True).start()
    elif mega_target_path:
        threading.Thread(
            target=_async_post_sync,
            args=(account_id, file_id, total_bytes, f"{_section_name(account_id)}:{mega_target_path}"),
            daemon=True
        ).start()


# --- Stop ----------------------------------------------------------------------------
def stop_uploads(lane=None):
    """Stop a lane (or both): mark its jobs Stopped, kill/cancel what is running."""
    lanes = _lanes_for(lane)
    # Thaw first: a frozen process can't act on being killed.
    resume_uploads(lane=lane, restart_workers=False)
    stopped = 0
    with get_db() as session:
        jobs = session.query(UploadJob).filter(UploadJob.lane.in_(lanes), UploadJob.status.in_(_ACTIVE)).all()
        file_ids = set()
        for j in jobs:
            j.status = "Stopped"
            j.speed = None
            j.eta = None
            file_ids.add(j.file_id)
            stopped += 1
        session.commit()
        for fid in file_ids:
            _rollup_file(session, fid)
        # Queued folders that haven't been split into jobs yet count as the rclone lane.
        if "rclone" in lanes:
            with_jobs = {r[0] for r in session.query(UploadJob.file_id).distinct().all()}
            for f in session.query(File).filter(File.upload_status.in_(_ACTIVE)).all():
                if f.id not in with_jobs:
                    f.upload_status = "Stopped"
                    f.upload_speed = None
                    f.upload_eta = None
                    stopped += 1
        session.commit()
    if "rclone" in lanes:
        with _procs_lock:
            procs = list(_active_procs.values())
        for proc in procs:
            try:
                proc.terminate()
            except Exception:
                pass
    if "megacmd" in lanes:
        try:
            from utils.megacmd_upload import cancel_all_megacmd_uploads
            cancel_all_megacmd_uploads()
        except Exception:
            pass
    add_transfer_log(f"Stop triggered for {' + '.join(lanes)} - {stopped} upload(s) stopped", "ERROR")
    return stopped


# --- Workers -------------------------------------------------------------------------
def _lane_cap(lane):
    return get_max_concurrent_uploads() if lane == "rclone" else MEGACMD_WORKERS


def ensure_upload_worker():
    """Tops up each lane's pool of worker threads.

    Only spawns as many workers as there are distinct accounts with claimable jobs in that
    lane right now (an account already in use by a job in either lane is not claimable).
    Spawning more would start a thread that finds nothing, exits, and (since a worker's exit
    calls this again while work remains) respawn forever in a busy loop.
    """
    _materialize_pending()
    with _worker_lock:
        for lane in LANES:
            if is_paused(lane):
                continue
            capacity = _lane_cap(lane) - _active_workers[lane]
            if capacity <= 0:
                continue
            with get_db() as session:
                accounts = {
                    row[0] for row in session.query(func.coalesce(UploadJob.account_id, File.m_account_id))
                    .join(File, UploadJob.file_id == File.id)
                    .filter(UploadJob.lane == lane, UploadJob.status.in_(_ACTIVE),
                            File.upload_status.in_(_ACTIVE), File.m_account_id.isnot(None))
                    .distinct().all()
                }
            claimable = accounts - _accounts_in_flight
            for _ in range(max(0, min(capacity, len(claimable)))):
                _active_workers[lane] += 1
                threading.Thread(target=_worker_loop, args=(lane,), daemon=True).start()


def run(args=None):
    if not args or ":" not in args:
        return {"status": 400, "message": "Usage: transfer_upload:<file_id>:<mega_account_id>"}

    try:
        file_id_str, account_id_str = args.split(":")
        file_id = int(file_id_str)
        account_id = int(account_id_str)
    except ValueError:
        return {"status": 400, "message": "Invalid file or account ID."}

    from utils import folder_span
    with get_db() as session:
        spanning = folder_span.has_assignments(session, file_id)
        requeued = folder_span.requeue(session, file_id) if spanning else False
    if spanning:
        if not requeued:
            return {"status": 400, "message": "This folder is uploading right now."}
        add_transfer_log(f"Queued #{file_id} again (spans several accounts; uploaded files are skipped)", "QUEUE")
        state["uploads_active"] = True
        ensure_upload_worker()
        return {"status": 200, "message": f"Upload queued for file #{file_id} (spanning accounts)"}

    with get_db() as session:
        file = session.query(File).filter(File.id == file_id).first()
        if not file:
            return {"status": 404, "message": f"No file found with ID {file_id}"}

        if not file.l_path or not file.l_folder_name:
            return {"status": 400, "message": "Missing local path or folder name"}

        account = session.query(MegaAccount).filter(MegaAccount.id == account_id).first()
        if not account:
            return {"status": 404, "message": f"No MEGA account found with ID {account_id}"}

        local_full_path = os.path.join(file.l_path, file.l_folder_name)
        if not os.path.exists(local_full_path):
            return {"status": 404, "message": f"Local folder does not exist: {local_full_path}"}

        # Queue the file for upload (finished jobs from an earlier run are dropped; it is split fresh)
        session.query(UploadJob).filter(
            UploadJob.file_id == file_id, UploadJob.status.notin_(_ACTIVE)
        ).delete(synchronize_session=False)
        file.m_account_id = account.id
        file.upload_status = 'Queued'
        file.upload_progress = 0
        file.upload_speed = None
        file.upload_eta = None
        session.commit()
        add_transfer_log(f"Queued #{file_id} ({file.l_folder_name}) -> {account.email}", "QUEUE")

    state["uploads_active"] = True
    ensure_upload_worker()

    return {"status": 200, "message": f"Upload queued for file #{file_id}"}


def _claim_next_job(lane):
    """Atomically pick and claim the next job for this lane, skipping any account that is
    already in use by a running job in either lane."""
    _materialize_pending()
    with _claim_lock:
        if is_paused(lane):
            return None
        with get_db() as session:
            rows = session.query(UploadJob, File).join(File, File.id == UploadJob.file_id).filter(
                UploadJob.lane == lane,
                UploadJob.status.in_(_ACTIVE),
                File.upload_status.in_(_ACTIVE),
                File.m_account_id.isnot(None),
            ).all()
            # Resume leftovers ("In Progress" after a restart) first, then oldest first.
            rows.sort(key=lambda r: (0 if r[0].status == "In Progress" else 1, r[0].id))
            for job, file in rows:
                acc = job.account_id or file.m_account_id      # a spanning folder's job has its own account
                if job.id in _jobs_in_flight or acc in _accounts_in_flight:
                    continue
                task = {
                    "job_id": job.id,
                    "file_id": file.id,
                    "account_id": acc,
                    "l_path": file.l_path,
                    "l_folder_name": file.l_folder_name,
                    "kind": job.kind,
                }
                job.status = "In Progress"
                file.upload_status = "In Progress"
                session.commit()
                _jobs_in_flight.add(job.id)
                _accounts_in_flight.add(acc)
                return task
    return None


def _worker_loop(lane):
    """Worker loop for one lane: processes jobs for accounts no other running job owns."""
    print(f"INFO Upload worker thread started ({lane}).")
    add_transfer_log(f"Upload worker thread started ({lane})", "INFO")

    try:
        while True:
            with _worker_lock:
                if _active_workers[lane] > _lane_cap(lane):
                    break   # the cap was lowered while running - retire this worker
            task = _claim_next_job(lane)
            if not task:
                break

            state["uploads_active"] = True
            try:
                if lane == "rclone" and task.get("kind") == "marker":
                    _execute_marker_job(task)
                elif lane == "rclone":
                    _execute_rclone_job(task)
                else:
                    _execute_megacmd_job(task)
            finally:
                _jobs_in_flight.discard(task["job_id"])
                _accounts_in_flight.discard(task["account_id"])
            time.sleep(1)

    except Exception as e:
        print(f"ERROR Upload worker thread ({lane}) encountered error: {e}")
        add_transfer_log(f"Upload worker thread ({lane}) error: {e}", "ERROR")
    finally:
        with _worker_lock:
            _active_workers[lane] -= 1
            still_running = sum(_active_workers.values()) > 0
        with get_db() as session:
            remaining = session.query(File).filter(File.upload_status.in_(_ACTIVE)).count()
            if remaining > 0:
                ensure_upload_worker()     # an account freed here may unblock the other lane
            elif not still_running:
                state["uploads_active"] = False
        print(f"INFO Upload worker thread stopped ({lane}).")


def _resolve_target(file_id, account_id, l_path, l_folder_name):
    """(local_full_path, mega_target_path, email, password) for an upload."""
    with get_db() as session:
        account = session.query(MegaAccount).filter(MegaAccount.id == account_id).first()
        if not account:
            raise Exception(f"Account ID #{account_id} not found.")
        email, password = account.email, account.password
    from utils.commands.shared import get_local_paths, strip_local_base
    local_full_path = os.path.join(l_path, l_folder_name)
    mega_target_path = strip_local_base(local_full_path, get_local_paths())
    if not mega_target_path:
        raise Exception(
            f"Local path {local_full_path} does not match any configured local_paths entry "
            f"- refusing to upload to an unpredictable destination. Check Settings > Local Paths."
        )
    return local_full_path, mega_target_path, email, password


def _files_from_args(rels, file_id, job_id):
    """rclone --files-from-raw list for the files assigned to one account (names are taken as is)."""
    import tempfile
    fd, path = tempfile.mkstemp(prefix=f"span_{file_id}_{job_id}_", suffix=".txt")
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
        for r in rels:
            fh.write(r + "\n")
    return ["--files-from-raw", path], path


def _remove_quiet(path):
    try:
        if path:
            os.remove(path)
    except OSError:
        pass


def _span_mark_uploaded(file_id, account_id, lane):
    from utils import folder_span
    with get_db() as session:
        if folder_span.has_assignments(session, file_id):
            folder_span.mark_uploaded(session, file_id, account_id, lane)


def _account_looks_full(session, file_id, account_id):
    """Live check: does the account have less room than the files still assigned to it need?"""
    from models import FileAssignment
    try:
        from utils.rclone_config import get_account_quota
        used, total = get_account_quota(account_id)
        if used is None or total is None:
            return False
        need = sum(int(a.size) for a in session.query(FileAssignment).filter(
            FileAssignment.file_id == file_id, FileAssignment.account_id == account_id,
            FileAssignment.state != "Uploaded").all())
        return (int(total) - int(used)) < need + 10 * 1024 * 1024
    except Exception:
        return False


def _span_handle_failure(task, err):
    """A job of a spanning folder failed. If its account is full, move the account's remaining
    files to other accounts (new jobs replace this one) and return True; otherwise False."""
    try:
        from utils import folder_span
        file_id, account_id = task["file_id"], task["account_id"]
        with get_db() as session:
            if not folder_span.has_assignments(session, file_id):
                return False
            if not (folder_span.looks_full(err) or _account_looks_full(session, file_id, account_id)):
                return False
            moved = folder_span.reassign_rows(session, file_id, account_id, busy_ids=set(_accounts_in_flight))
            if not moved:
                return False
            session.query(UploadJob).filter(
                UploadJob.file_id == file_id, UploadJob.account_id == account_id,
                UploadJob.status.in_(_ACTIVE)).delete(synchronize_session=False)
            f = session.query(File).filter(File.id == file_id).first()
            _span_jobs_for(session, f, moved)
            session.commit()
            _rollup_file(session, file_id)
            session.commit()
        add_transfer_log(f"#{file_id}: account #{account_id} is full, its remaining files were moved", "WARNING")
        return True
    except Exception as e:
        print(f"WARNING could not move files off a full account: {e}")
        return False


def _fail_job(job_id, attempt, err):
    print(f"ERROR Upload failed (job {job_id}): {err}")
    add_transfer_log(f"Upload failed (job {job_id}): {err}", "ERROR")
    _set_job_status(job_id, f"Failed after {attempt} attempt(s)")


def _execute_rclone_job(task):
    """The rclone lane: every file up to the MEGAcmd cutoff (or the whole folder if there is no MEGAcmd lane)."""
    job_id, file_id, account_id = task["job_id"], task["file_id"], task["account_id"]
    l_path, l_folder_name = task["l_path"], task["l_folder_name"]
    max_attempts = 2
    attempt = 0
    process = None
    span_list = None
    try:
        local_full_path, mega_target_path, account_email, _pw = _resolve_target(file_id, account_id, l_path, l_folder_name)

        with get_db() as session:
            job = session.query(UploadJob).filter(UploadJob.id == job_id).first()
            file_size_bytes = int(job.bytes_total or 0) if job else 0
            has_big_lane = session.query(UploadJob).filter(
                UploadJob.file_id == file_id, UploadJob.lane == "megacmd").first() is not None

        max_size_flags = []
        if has_big_lane:
            from utils.megacmd_upload import rclone_max_size_flag
            max_size_flags = ["--max-size", rclone_max_size_flag()]

        from utils import folder_span
        span_args = []
        with get_db() as session:
            if folder_span.has_assignments(session, file_id):
                # A folder spanning accounts: this job uploads only the files assigned to this account.
                rels = [r for r, _s in folder_span.job_files(session, file_id, account_id, "rclone")]
                max_size_flags = []
                span_args, span_list = _files_from_args(rels, file_id, job_id)
        is_span = bool(span_args)

        mega_remote_parent = os.path.dirname(mega_target_path) or "/"
        success = False
        last_error = None

        while attempt < max_attempts:
            attempt += 1
            print(f"INFO rclone upload #{file_id} ({l_folder_name}) - Attempt {attempt}/{max_attempts}")
            add_transfer_log(f"Starting #{file_id} ({l_folder_name}) -> {account_email} via rclone (Attempt {attempt}/{max_attempts})", "TRANSFER")

            try:
                if not os.path.exists(local_full_path):
                    raise Exception(f"Local path not found: {local_full_path}")

                from utils.rclone_config import rclone_cmd, RCLONE_CONF_PATH, _section_name, build_rclone_upload_flags
                section = _section_name(account_id)
                # rclone copy transfers contents of the source dir to the destination dir.
                # So we must use mega_target_path to ensure the folder itself is created on the remote.
                remote_dest = f"{section}:{mega_target_path}"

                # --- Pre-flight quota check via rclone about ---
                if file_size_bytes > 0:
                    try:
                        already_on_remote = 0
                        try:
                            size_res = subprocess.run(
                                [rclone_cmd(), "size", "--config", RCLONE_CONF_PATH, remote_dest, "--json"],
                                capture_output=True, text=True, timeout=30
                            )
                            if size_res.returncode == 0:
                                already_on_remote = json.loads(size_res.stdout).get("bytes", 0) or 0
                        except Exception:
                            already_on_remote = 0

                        bytes_still_needed = max(0, file_size_bytes - already_on_remote)

                        from utils.rclone_config import get_account_quota
                        used_b, total_b = get_account_quota(account_id)
                        if used_b is not None and total_b is not None:
                            free_b = total_b - used_b
                            MARGIN = 10 * 1024 * 1024  # 10 MB
                            if bytes_still_needed > (free_b - MARGIN):
                                raise Exception(
                                    f"Quota pre-flight failed: need {bytes_still_needed/(1024**3):.2f} GB "
                                    f"but only {free_b/(1024**3):.2f} GB free on {account_email}."
                                )
                            already_note = f" ({already_on_remote/(1024**3):.2f} GB already there)" if already_on_remote > 0 else ""
                            add_transfer_log(
                                f"Quota OK #{file_id}: {bytes_still_needed/(1024**3):.2f} GB needed{already_note}, "
                                f"{free_b/(1024**3):.2f} GB free on {account_email}", "TRANSFER"
                            )
                    except Exception as quota_err:
                        if "Quota pre-flight failed" in str(quota_err):
                            raise
                        print(f"WARNING rclone quota pre-flight skipped for #{file_id}: {quota_err}")

                # --- Launch rclone copy ---
                rclone_command = [
                    rclone_cmd(),
                    "copy",
                    "--config", RCLONE_CONF_PATH,
                    local_full_path,
                    remote_dest,
                    *build_rclone_upload_flags(),   # tuning from Settings > rclone
                    *max_size_flags,                # files above the MEGAcmd cutoff belong to the other lane
                    *span_args,                     # only this account's files (spanning folders)
                    "--stats", "1s",                # 1s keeps the progress bar smooth
                    "--log-level", "INFO",
                    "-P",                           # progress to stderr
                ]

                process = subprocess.Popen(
                    rclone_command,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True
                )
                _register_proc(job_id, process)

                # e.g. "Transferred: 1.234 GiB / 5.678 GiB, 22%, 50.000 MiB/s, ETA 30s"
                PROGRESS_RE = re.compile(
                    r'Transferred:\s+([\d.]+)\s+(\S+)\s*/\s*([\d.]+)\s+(\S+),\s*(\d+)%,\s*([\d.]+)\s+(\S+)/s,\s*ETA\s+(\S+)',
                    re.IGNORECASE
                )
                last_logged_pct = [-1]

                for line in process.stdout:
                    line = line.rstrip()
                    m = PROGRESS_RE.search(line)
                    if m:
                        up_val, up_unit, tot_val, tot_unit, pct, spd_val, spd_unit, eta_raw = m.groups()
                        pct_int = int(pct)
                        speed_str = f"{spd_val} {spd_unit}/s"
                        eta_str = eta_raw if eta_raw != "-" else None

                        update_job_progress(job_id, pct_int, speed_str, eta_str)

                        if last_logged_pct[0] == -1 or pct_int >= last_logged_pct[0] + 10:
                            last_logged_pct[0] = pct_int
                            add_transfer_log(
                                f"#{file_id} {pct_int}% ({up_val} {up_unit} / {tot_val} {tot_unit}) @ {speed_str}",
                                "PROGRESS"
                            )

                return_code = process.wait()
                _unregister_proc(job_id)

                # The user stopped this lane while rclone was running: respect that.
                if _job_stopped(job_id):
                    add_transfer_log(f"rclone upload for #{file_id} ({l_folder_name}) was stopped by user", "INFO")
                    success = True
                    break

                if return_code != 0:
                    raise Exception(f"rclone exited with code {return_code}")

                if is_span:
                    _span_mark_uploaded(file_id, account_id, "rclone")
                _set_job_status(job_id, "Completed", 100)
                add_transfer_log(f"rclone lane finished for #{file_id} ({l_folder_name})", "SUCCESS")
                success = True
                break

            except Exception as attempt_err:
                last_error = attempt_err
                _unregister_proc(job_id)
                print(f"ERROR Upload attempt {attempt}/{max_attempts} failed for #{file_id}: {attempt_err}")
                add_transfer_log(f"Upload attempt {attempt}/{max_attempts} failed for #{file_id}: {attempt_err}", "WARNING")
                try:
                    if process:
                        process.terminate()
                except Exception:
                    pass

                if "Quota pre-flight failed" in str(attempt_err):
                    break

                if attempt < max_attempts:
                    time.sleep(5)

        if not success:
            raise Exception(f"Failed after {attempt} attempt(s). Last error: {last_error}")

    except Exception as e:
        if not _span_handle_failure(task, e):
            _fail_job(job_id, attempt, f"#{file_id}: {e}")
    finally:
        _remove_quiet(span_list)
        _unregister_proc(job_id)
        state["current_upload_speed_bps"] = 0


def _execute_megacmd_job(task):
    """The MEGAcmd lane: files above the size cutoff, uploaded one at a time with mega-put."""
    job_id, file_id, account_id = task["job_id"], task["file_id"], task["account_id"]
    l_path, l_folder_name = task["l_path"], task["l_folder_name"]
    max_attempts = 2
    attempt = 0
    try:
        local_full_path, mega_target_path, account_email, account_password = _resolve_target(
            file_id, account_id, l_path, l_folder_name)
        success = False
        last_error = None

        while attempt < max_attempts:
            attempt += 1
            add_transfer_log(f"Starting #{file_id} ({l_folder_name}) -> {account_email} via MEGAcmd (Attempt {attempt}/{max_attempts})", "TRANSFER")
            try:
                if not os.path.exists(local_full_path):
                    raise Exception(f"Local path not found: {local_full_path}")

                from utils.rclone_config import rclone_cmd, RCLONE_CONF_PATH, _section_name, build_rclone_upload_flags
                from utils.megacmd_upload import threshold_bytes, find_big_files, upload_big_files
                section = _section_name(account_id)
                from utils import folder_span
                with get_db() as _s:
                    span_pairs = (folder_span.job_files(_s, file_id, account_id, "megacmd")
                                  if folder_span.has_assignments(_s, file_id) else None)
                if span_pairs is not None:
                    big_files = [(os.path.join(local_full_path, *rel.split("/")), rel, sz) for rel, sz in span_pairs]
                else:
                    big_files = find_big_files(local_full_path, threshold_bytes())
                total = sum(b[2] for b in big_files)

                if big_files:
                    def _progress(done_bytes, speed, eta):
                        update_job_progress(job_id, int(min(99, done_bytes * 100 / max(1, total))), speed, eta)

                    used_megacmd = upload_big_files(
                        file_id, account_email, account_password, big_files, mega_target_path,
                        section, rclone_cmd(), RCLONE_CONF_PATH, _progress, lambda: _job_stopped(job_id))

                    if not used_megacmd:
                        # MEGAcmd unavailable: upload these files with rclone after all.
                        fb_extra, fb_list = (_files_from_args([b[1] for b in big_files], file_id, job_id)
                                             if span_pairs is not None else
                                             (["--min-size", f"{threshold_bytes() // 1024}K"], None))
                        fb = subprocess.run(
                            [rclone_cmd(), "copy", "--config", RCLONE_CONF_PATH, local_full_path,
                             f"{section}:{mega_target_path}", *build_rclone_upload_flags(),
                             *fb_extra, "--log-level", "INFO"],
                            capture_output=True, text=True)
                        _remove_quiet(fb_list)
                        if fb.returncode != 0:
                            raise Exception(f"rclone fallback for large files exited with code {fb.returncode}")

                if _job_stopped(job_id):
                    add_transfer_log(f"MEGAcmd upload for #{file_id} ({l_folder_name}) was stopped by user", "INFO")
                    success = True
                    break

                if span_pairs is not None:
                    _span_mark_uploaded(file_id, account_id, "megacmd")
                _set_job_status(job_id, "Completed", 100)
                add_transfer_log(f"MEGAcmd lane finished for #{file_id} ({l_folder_name})", "SUCCESS")
                success = True
                break

            except Exception as attempt_err:
                last_error = attempt_err
                print(f"ERROR MEGAcmd attempt {attempt}/{max_attempts} failed for #{file_id}: {attempt_err}")
                add_transfer_log(f"MEGAcmd attempt {attempt}/{max_attempts} failed for #{file_id}: {attempt_err}", "WARNING")
                if attempt < max_attempts:
                    time.sleep(5)

        if not success:
            raise Exception(f"Failed after {attempt} attempt(s). Last error: {last_error}")

    except Exception as e:
        if not _span_handle_failure(task, e):
            _fail_job(job_id, attempt, f"#{file_id}: {e}")
    finally:
        state["current_upload_speed_bps"] = 0


# Kept for any caller still using the old name.
def update_file_progress_rclone(file_id, pct_int, speed_str, eta_str):
    return None
