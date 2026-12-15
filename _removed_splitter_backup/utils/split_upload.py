"""Upload files larger than the split threshold as fixed-size parts, each part to its own account.

Works with utils/file_splitter.py (pure engine), utils/file_parts.py (FilePart rows) and the two
upload lanes in utils/commands/transfers/transfer_upload.py. Part jobs run in the MEGAcmd lane;
join-file jobs run in the rclone lane. Every network step goes through a small _IO object so the
whole flow can be tested with mocks.

This module does not import `database` at load time (tests give it their own get_db).
"""
import os
import posixpath
import re
import shutil
import threading
import time

from utils import file_splitter as fsp
from utils import file_parts as fpd
from utils.config import settings, add_transfer_log

SPLIT_SETTING_KEYS = {"split_staging_dir", "split_threshold_bytes", "split_part_bytes"}
MAX_STAGED = 2                    # parts staged on disk at the same time
MAX_ACCOUNT_TRIES = 3             # accounts tried for one part before giving up
MARGIN = 10 * 1024 * 1024         # free-space margin on an account
_SLEEP = time.sleep               # replaced in tests
_FULL_WORDS = ("quota", "storage", "over limit", "not enough space", "out of space", "full")

get_db = None                     # tests replace this; default imports database lazily
_planning = set()                 # file ids being planned right now
_join_lock = threading.Lock()


class StagingError(Exception):
    """The staging folder cannot be used right now (full disk, unwritable, not allowed)."""


class AccountFull(Exception):
    pass


def _db():
    global get_db
    if get_db is None:
        from database import get_db as real
        get_db = real
    return get_db()


def _tu():
    from utils.commands.transfers import transfer_upload
    return transfer_upload


# ----------------------------------------------------------------------------- settings
def _int_setting(key, default):
    try:
        v = settings.get(key, None)
        if v in (None, ""):
            return default
        v = int(float(str(v).strip()))
        return v if v > 0 else default
    except Exception:
        return default


def split_threshold():
    return _int_setting("split_threshold_bytes", fsp.SPLIT_THRESHOLD)


def part_size_bytes():
    return _int_setting("split_part_bytes", fsp.PART_SIZE)


def default_staging_dir():
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "split_staging")


def _norm(p):
    return os.path.normcase(os.path.realpath(os.path.abspath(p)))


def check_staging_dir(path, monitored=None):
    """Raise StagingError if path may not be used for staging (inside a monitored folder)."""
    if monitored is None:
        try:
            from utils.commands.shared import get_local_paths
            monitored = get_local_paths()
        except Exception:
            monitored = []
    p = _norm(path)
    for m in monitored or []:
        if not m:
            continue
        mm = _norm(m)
        if p == mm or p.startswith(mm.rstrip("\\/") + os.sep) or mm.startswith(p.rstrip("\\/") + os.sep):
            raise StagingError("the staging folder %s overlaps the monitored folder %s; pick a folder "
                               "outside all monitored folders" % (path, m))
    return path


def staging_dir(create=True):
    raw = settings.get("split_staging_dir", None)
    path = str(raw).strip() if raw not in (None, "") else default_staging_dir()
    check_staging_dir(path)
    if create:
        try:
            os.makedirs(path, exist_ok=True)
        except OSError as e:
            raise StagingError("cannot create the staging folder %s: %s" % (path, e))
    return path


def join_files_root():
    return os.path.join(os.path.dirname(staging_dir(create=False).rstrip("\\/")), "split_join_files")


def join_dir_for(file_id, rel_path):
    reldir = posixpath.dirname(rel_path)
    return os.path.join(join_files_root(), str(file_id), *([p for p in reldir.split("/") if p]))


# ----------------------------------------------------------------------------- folder scanning
def folder_split_candidates(local_full, threshold=None):
    return fsp.find_split_candidates(local_full, threshold if threshold is not None else split_threshold())


def folder_split_rels(local_full):
    try:
        if os.path.isdir(local_full):
            return {rel for rel, _ in folder_split_candidates(local_full)}
    except Exception:
        pass
    return set()


_GLOB_SPECIAL = re.compile(r"([\\*?\[\]{}])")


def glob_escape(rel):
    return _GLOB_SPECIAL.sub(r"\\\1", rel)


def rclone_split_args(local_full, split_rels, tmp_dir):
    """(extra rclone args, temp file to delete) that make rclone skip the split files.

    Uses an --exclude-from file with glob characters escaped. A name that cannot be written safely
    (leading/trailing space, line break) switches to --files-from-raw with an explicit list.
    """
    if not split_rels:
        return [], None
    os.makedirs(tmp_dir, exist_ok=True)
    unsafe = any(r != r.strip() or "\n" in r or "\r" in r for r in split_rels)
    fd_name = os.path.join(tmp_dir, "rclone_filter_%d_%d.txt" % (os.getpid(), threading.get_ident()))
    if not unsafe:
        with open(fd_name, "w", encoding="utf-8", newline="\n") as fh:
            for r in sorted(split_rels):
                fh.write("/" + glob_escape(r) + "\n")
        return ["--exclude-from", fd_name], fd_name
    keep = []
    for root, _d, files in os.walk(local_full):
        for fn in files:
            rel = os.path.relpath(os.path.join(root, fn), local_full).replace(os.sep, "/")
            if rel not in split_rels:
                keep.append(rel)
    with open(fd_name, "w", encoding="utf-8", newline="\n") as fh:
        for r in keep:
            fh.write(r + "\n")
    return ["--files-from-raw", fd_name], fd_name


# ----------------------------------------------------------------------------- planning
def start_planning(file_id, plan_job_id):
    """Scan and split the folder's big files in a background task, then create the part jobs."""
    if file_id in _planning:
        return
    _planning.add(file_id)

    def work():
        from utils import jobs
        try:
            with jobs.track("split_plan", "Splitting big file(s) of folder #%d" % file_id):
                plan_and_create_jobs(file_id, plan_job_id)
        except Exception as e:
            print("ERROR split planning for #%s: %s" % (file_id, e))
        finally:
            _planning.discard(file_id)
            try:
                _tu().ensure_upload_worker()
            except Exception:
                pass

    threading.Thread(target=work, daemon=True).start()


def _fail_plan(plan_job_id, msg):
    add_transfer_log("Split planning failed: %s" % msg, "ERROR")
    _tu()._set_job_status(plan_job_id, ("Failed: " + msg)[:90])


def account_candidates(session, exclude_ids=(), exclude_parts=(), avoid_ids=()):
    from utils.upload_planning import account_free_map
    tu = _tu()
    cands = account_free_map(session, busy_ids=set(tu._accounts_in_flight), exclude_part_ids=exclude_parts)
    ex = set(exclude_ids or ())
    out = []
    for a in cands:
        if a["id"] in ex:
            continue
        a["avoid"] = a["id"] in set(avoid_ids or ())
        out.append(a)
    return out


def plan_and_create_jobs(file_id, plan_job_id):
    """Plan every big file of the folder, give every part an account, create one job per part."""
    from models import File, FilePart, UploadJob
    from utils import jobs
    from utils.upload_planning import allocate_parts
    tu = _tu()
    with _db() as s:
        f = s.query(File).filter(File.id == file_id).first()
        if not f:
            return
        local_full = os.path.join(f.l_path or "", f.l_folder_name or "")
        folder_account = f.m_account_id
        cands = folder_split_candidates(local_full)
        total_bytes = sum(sz for _r, sz in cands) or 1
        base = [0]
        stopped = lambda: tu._job_stopped(plan_job_id)
        all_rows = []
        try:
            for rel, size in cands:
                def prog(done, tot, _b=base):
                    pct = int(min(99, (_b[0] + done) * 100 / total_bytes))
                    tu.update_job_progress(plan_job_id, pct, "scanning", None)
                    jobs.progress(_b[0] + done, total_bytes, "Reading %s" % rel)
                rows = fpd.plan_big_file(s, file_id, local_full, rel, part_size_bytes(),
                                         progress=prog, cancel=stopped)
                base[0] += size
                all_rows.extend(rows)
        except fsp.Cancelled:
            return
        except fsp.SplitError as e:
            return _fail_plan(plan_job_id, str(e))
        if stopped():
            return
        todo = [r for r in all_rows if r.state != "Verified"]
        need = [r for r in todo if r.account_id is None]
        if need:
            cand = account_candidates(s, exclude_parts=[r.id for r in need],
                                      avoid_ids=[folder_account] if folder_account else [])
            picks = allocate_parts([r.part_size for r in need], cand)
            if any(p is None for p in picks):
                return _fail_plan(plan_job_id, "not enough free space on any account for %d part(s)"
                                  % sum(1 for p in picks if p is None))
            for r, acc in zip(need, picks):
                r.account_id = acc
        local_root = local_full
        mega_target = None
        try:
            from utils.commands.shared import get_local_paths, strip_local_base
            mega_target = strip_local_base(local_root, get_local_paths())
        except Exception:
            pass
        for r in todo:
            r.remote_path = posixpath.join("/" + str(mega_target or "").strip("/"),
                                           posixpath.dirname(r.rel_path), r.part_name).replace("//", "/")
            s.add(UploadJob(file_id=file_id, lane="megacmd", status="Queued", progress=0,
                            bytes_total=int(r.part_size), account_id=r.account_id, part_id=r.id,
                            kind="part", rel_path=r.rel_path))
        s.commit()
        for rel in sorted({r.rel_path for r in all_rows}):
            maybe_create_join_jobs(s, file_id, rel)
        s.commit()
        add_transfer_log("#%d: %d big file(s) planned into %d part(s), %d to upload" %
                         (file_id, len(cands), len(all_rows), len(todo)), "QUEUE")
    tu._set_job_status(plan_job_id, "Completed", 100)


# ----------------------------------------------------------------------------- join files
def maybe_create_join_jobs(session, file_id, rel_path):
    """When every part of a file is on MEGA, write the join files and queue one upload per account."""
    from models import UploadJob
    with _join_lock:
        rows = fpd.get_parts(session, file_id, rel_path)
        if not rows or any(r.state not in ("Uploaded", "Verified") for r in rows):
            return []
        if session.query(UploadJob).filter(UploadJob.file_id == file_id, UploadJob.kind == "join",
                                           UploadJob.rel_path == rel_path).first():
            return []
        out_dir = join_dir_for(file_id, rel_path)
        fpd.write_join_files_for(session, file_id, rel_path, out_dir)
        made = []
        for acc in sorted({r.account_id for r in rows if r.account_id is not None}):
            j = UploadJob(file_id=file_id, lane="rclone", status="Queued", progress=0, bytes_total=1,
                          account_id=acc, kind="join", rel_path=rel_path)
            session.add(j)
            made.append(j)
        session.flush()
        return made


class _IO:
    """The real network operations; tests substitute a mock with the same methods."""

    def remote_size(self, account_id, remote_path):
        from utils.rclone_config import rclone_cmd, RCLONE_CONF_PATH, _section_name
        from utils.megacmd_upload import remote_size
        return remote_size(rclone_cmd(), RCLONE_CONF_PATH, "%s:%s" % (_section_name(account_id), remote_path))

    def quota_free(self, account_id):
        from utils.rclone_config import get_account_quota
        used, total = get_account_quota(account_id)
        if used is None or total is None:
            return None
        return int(total) - int(used)

    def megacmd_put(self, file_id, email, password, staged, rel_for_put, size, mega_root,
                    account_id, on_progress, should_stop):
        from utils.rclone_config import rclone_cmd, RCLONE_CONF_PATH, _section_name
        from utils.megacmd_upload import upload_big_files, megacmd_enabled
        if not megacmd_enabled():
            return False
        return upload_big_files(file_id, email, password, [(staged, rel_for_put, size)], mega_root,
                                _section_name(account_id), rclone_cmd(), RCLONE_CONF_PATH,
                                on_progress, should_stop)

    def rclone_copyto(self, account_id, local, remote_path):
        import subprocess
        from utils.rclone_config import rclone_cmd, RCLONE_CONF_PATH, _section_name, build_rclone_upload_flags
        res = subprocess.run([rclone_cmd(), "copyto", "--config", RCLONE_CONF_PATH, local,
                              "%s:%s" % (_section_name(account_id), remote_path),
                              *build_rclone_upload_flags(), "--log-level", "INFO"],
                             capture_output=True, text=True)
        if res.returncode != 0:
            raise Exception("rclone copyto exited with code %s: %s" %
                            (res.returncode, (res.stderr or res.stdout or "").strip()[-200:]))


def _looks_full(err):
    t = str(err).lower()
    return any(w in t for w in _FULL_WORDS)


# ----------------------------------------------------------------------------- staging
def _part_stage_dir(root, row_id):
    return os.path.join(root, "p%d" % row_id)


def _staged_dirs(root):
    try:
        return [d for d in os.listdir(root) if re.fullmatch(r"p\d+", d)]
    except OSError:
        return []


def stage_for_job(session, row, local_full, cancel):
    """Write the part into staging (verified leftovers reused). Returns the staged path."""
    root = staging_dir()
    mine = "p%d" % row.id
    others = [d for d in _staged_dirs(root) if d != mine]
    if len(others) >= MAX_STAGED:
        from models import FilePart
        for d in list(others):          # drop leftovers of parts that are already on MEGA
            pid = int(d[1:])
            other = session.query(FilePart).filter(FilePart.id == pid).first()
            if other is None or other.state in ("Uploaded", "Verified"):
                shutil.rmtree(os.path.join(root, d), ignore_errors=True)
                others.remove(d)
        if len(others) >= MAX_STAGED:
            raise StagingError("%d parts are already staged in %s; waiting for them to be uploaded" %
                               (len(others), root))
    dest = _part_stage_dir(root, row.id)
    final = os.path.join(dest, row.part_name)
    if not os.path.exists(final):
        try:
            free = shutil.disk_usage(root).free
        except OSError:
            free = None
        if free is not None and free < row.part_size + 64 * 1024 * 1024:
            raise StagingError("not enough free disk space in %s: need %.2f GiB, %.2f GiB free" %
                               (root, row.part_size / 1024 ** 3, free / 1024 ** 3))
    try:
        return fpd.stage_part(session, row, local_full, dest, cancel=cancel)
    except fsp.SplitError:
        raise
    except OSError as e:
        raise StagingError("cannot write to the staging folder %s: %s" % (root, e))


def _unstage(row_id):
    try:
        shutil.rmtree(_part_stage_dir(staging_dir(create=False), row_id), ignore_errors=True)
    except Exception:
        pass


# ----------------------------------------------------------------------------- part job
def _fail_whole_file(job_id, file_id, rel, msg):
    from models import UploadJob
    with _db() as s:
        for j in s.query(UploadJob).filter(UploadJob.file_id == file_id, UploadJob.kind == "part",
                                           UploadJob.rel_path == rel,
                                           UploadJob.status.in_(("Queued", "In Progress"))).all():
            if j.id != job_id:
                j.status = ("Failed: " + msg)[:90]
        s.commit()
    add_transfer_log("#%d: %s: %s" % (file_id, rel, msg), "ERROR")
    _tu()._set_job_status(job_id, ("Failed: " + msg)[:90])


def _reassign(job_id, row_id, failed_account):
    """Move the part to another account and requeue its job. False if it must be given up."""
    from models import FilePart, UploadJob
    with _db() as s:
        row = s.query(FilePart).filter(FilePart.id == row_id).first()
        tried = [int(x) for x in (row.tried or "").split(",") if x]
        if failed_account not in tried:
            tried.append(failed_account)
        row.tried = ",".join(str(x) for x in tried)
        if len(tried) >= MAX_ACCOUNT_TRIES:
            s.commit()
            return False
        from utils.upload_planning import allocate_parts
        cand = account_candidates(s, exclude_ids=tried, exclude_parts=[row.id])
        pick = allocate_parts([row.part_size], cand)[0]
        if pick is None:
            s.commit()
            return False
        row.account_id = pick
        job = s.query(UploadJob).filter(UploadJob.id == job_id).first()
        if job and job.status != "Stopped":
            job.account_id = pick
            job.status = "Queued"
            job.speed = None
            job.eta = None
        s.commit()
    add_transfer_log("Part moved from account #%d to account #%d" % (failed_account, pick), "WARNING")
    return True


def run_part_job(task, io=None):
    """Upload one part: stage, upload (MEGAcmd, rclone fallback), verify size, clean up."""
    from models import File, FilePart
    io = io or _IO()
    tu = _tu()
    job_id, file_id, account_id, part_id = task["job_id"], task["file_id"], task["account_id"], task["part_id"]
    stop = lambda: tu._job_stopped(job_id)
    with _db() as s:
        row = s.query(FilePart).filter(FilePart.id == part_id).first()
        if row is None:
            return tu._fail_job(job_id, 1, "#%d: the part record is gone" % file_id)
        rel, part_name, size = row.rel_path, row.part_name, int(row.part_size)
    local_full, mega_target, email, password = tu._resolve_target(
        file_id, account_id, task["l_path"], task["l_folder_name"])
    reldir = posixpath.dirname(rel)
    remote_rel = posixpath.join(reldir, part_name)
    remote_path = posixpath.join("/" + mega_target.strip("/"), remote_rel)
    label = "%s part %d" % (rel, row.part_no)
    attempt, last = 0, None
    while attempt < 2:
        attempt += 1
        try:
            if stop():
                return
            if io.remote_size(account_id, remote_path) == size:
                add_transfer_log("#%d: %s already on MEGA, skipping" % (file_id, label), "TRANSFER")
                _mark_uploaded(part_id, job_id, file_id, rel)
                return
            free = io.quota_free(account_id)
            if free is not None and free < size + MARGIN:
                raise AccountFull("account has %.2f GiB free, the part needs %.2f GiB" %
                                  (free / 1024 ** 3, size / 1024 ** 3))
            tu.update_job_progress(job_id, 0, "staging", None)
            with _db() as s:
                row = s.query(FilePart).filter(FilePart.id == part_id).first()
                staged = stage_for_job(s, row, local_full, stop)
            tu.update_job_progress(job_id, 0, None, None)
            add_transfer_log("#%d: uploading %s (%.2f GiB) to %s" % (file_id, label, size / 1024 ** 3, email), "TRANSFER")

            def progress(done, speed, eta):
                tu.update_job_progress(job_id, int(min(99, done * 100 / max(1, size))), speed, eta)
            used = io.megacmd_put(file_id, email, password, staged, remote_rel, size,
                                  mega_target, account_id, progress, stop)
            if stop():
                return
            if not used:
                add_transfer_log("#%d: MEGAcmd not usable for %s, using rclone" % (file_id, label), "WARNING")
                io.rclone_copyto(account_id, staged, remote_path)
            landed = io.remote_size(account_id, remote_path)
            if landed != size:
                raise Exception("%s is not on MEGA with the right size (found %s, expected %d)" %
                                (label, landed, size))
            _mark_uploaded(part_id, job_id, file_id, rel)
            _unstage(part_id)
            return
        except fsp.Cancelled:
            return
        except fsp.SourceChangedError as e:
            return _fail_whole_file(job_id, file_id, rel, "source file changed (%s)" % e)
        except StagingError as e:
            add_transfer_log("Staging problem, MEGAcmd lane paused: %s" % e, "ERROR")
            _requeue(job_id)
            tu.pause_uploads("megacmd")
            tu.state["lane_pause_reason"] = {"megacmd": str(e)}
            return
        except AccountFull as e:
            last = e
        except Exception as e:
            last = e
            if _looks_full(e):
                last = AccountFull(str(e))
            else:
                try:
                    f2 = io.quota_free(account_id)
                    if f2 is not None and f2 < size + MARGIN:
                        last = AccountFull(str(e))
                except Exception:
                    pass
        if isinstance(last, AccountFull):
            if _reassign(job_id, part_id, account_id):
                return
            return tu._fail_job(job_id, attempt, "#%d: %s: no account with room after %d tries (%s)" %
                                (file_id, label, MAX_ACCOUNT_TRIES, last))
        add_transfer_log("#%d: %s attempt %d failed: %s" % (file_id, label, attempt, last), "WARNING")
        if attempt < 2:
            _SLEEP(5)
    tu._fail_job(job_id, attempt, "#%d: %s: %s" % (file_id, label, last))


def _requeue(job_id):
    from models import UploadJob
    with _db() as s:
        j = s.query(UploadJob).filter(UploadJob.id == job_id).first()
        if j and j.status != "Stopped":
            j.status = "Queued"
            j.speed = None
            j.eta = None
            s.commit()


def _mark_uploaded(part_id, job_id, file_id, rel):
    from models import FilePart
    with _db() as s:
        row = s.query(FilePart).filter(FilePart.id == part_id).first()
        if row.state != "Verified":
            row.state = "Uploaded"
        s.commit()
        maybe_create_join_jobs(s, file_id, rel)
        s.commit()
    _tu()._set_job_status(job_id, "Completed", 100)


# ----------------------------------------------------------------------------- join job
def run_join_job(task, io=None):
    """Upload the three join files of one split file to one account (rclone lane)."""
    from models import FilePart
    io = io or _IO()
    tu = _tu()
    job_id, file_id, account_id, rel = task["job_id"], task["file_id"], task["account_id"], task["rel_path"]
    last, attempt = None, 0
    try:
        local_full, mega_target, _e, _p = tu._resolve_target(file_id, account_id, task["l_path"], task["l_folder_name"])
        name = posixpath.basename(rel)
        out_dir = join_dir_for(file_id, rel)
        names = list(fsp.join_file_names(name).values())
        remote_dir = posixpath.join("/" + mega_target.strip("/"), posixpath.dirname(rel))
        while attempt < 2:
            attempt += 1
            try:
                if not all(os.path.exists(os.path.join(out_dir, n)) for n in names):
                    with _db() as s:
                        fpd.write_join_files_for(s, file_id, rel, out_dir)
                for n in names:
                    io.rclone_copyto(account_id, os.path.join(out_dir, n), posixpath.join(remote_dir, n))
                tu._set_job_status(job_id, "Completed", 100)
                add_transfer_log("#%d: join files for %s uploaded to account #%d" % (file_id, rel, account_id), "SUCCESS")
                return
            except Exception as e:
                last = e
                if attempt < 2:
                    _SLEEP(5)
    except Exception as e:
        last = e
    tu._fail_job(job_id, attempt or 1, "#%d: join files for %s: %s" % (file_id, rel, last))


# ----------------------------------------------------------------------------- verify support
JOIN_FILES_SLACK = 512 * 1024      # the three small join files that sit next to the parts


def expected_account_bytes(session, f, account_id):
    """Bytes a split folder should occupy on one account (None when the folder has no parts).
    For the folder's own account that is everything except the split files, plus its own parts."""
    from models import FilePart
    rows = session.query(FilePart).filter(FilePart.file_id == f.id).all()
    if not rows:
        return None
    try:
        local = int(f.l_folder_size or 0)
    except (TypeError, ValueError):
        local = 0
    originals = {r.rel_path: r.orig_size for r in rows}
    base = max(0, local - sum(originals.values())) if account_id == f.m_account_id else 0
    return base + sum(int(r.part_size) for r in rows if r.account_id == account_id)


def verify_parts(session, file_id, io=None):
    """Check every part on MEGA by size. Marks matching parts Verified; returns names that are wrong."""
    from models import FilePart
    io = io or _IO()
    bad = []
    for r in fpd.get_parts(session, file_id):
        if r.account_id is None or not r.remote_path or r.state == "Planned":
            continue
        if io.remote_size(r.account_id, r.remote_path) == int(r.part_size):
            r.state = "Verified"
        else:
            bad.append(r.part_name)
    session.commit()
    return bad
