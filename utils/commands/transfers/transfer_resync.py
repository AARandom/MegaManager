import json
import os
import subprocess
from database import get_db
from models import File
from utils.rclone_config import rclone_cmd, RCLONE_CONF_PATH, _section_name
from utils.span_marker import MARKER_GLOB


def _resync_span(file_id, local_full, m_path, m_folder_name, plan):
    """A folder spread over several accounts: copy each account's own files, then check every account."""
    import tempfile
    remote_path = f"{m_path}/{m_folder_name}".replace("//", "/")
    by_acc = {}
    for acc, rel, size in plan:
        by_acc.setdefault(acc, []).append((rel, size))
    problems = []
    for acc, items in by_acc.items():
        fd, listing = tempfile.mkstemp(prefix=f"span_resync_{file_id}_", suffix=".txt")
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            for rel, _s in items:
                fh.write(rel + "\n")
        try:
            target = f"{_section_name(acc)}:{remote_path}"
            cp = subprocess.run([rclone_cmd(), "copy", "--config", RCLONE_CONF_PATH, "--files-from-raw", listing,
                                 local_full, target], capture_output=True, text=True)
            if cp.returncode != 0:
                problems.append(f"account #{acc}: {(cp.stderr or cp.stdout).strip()[-120:]}")
                continue
            sz = subprocess.run([rclone_cmd(), "size", "--config", RCLONE_CONF_PATH, "--exclude", MARKER_GLOB, target, "--json"],
                                capture_output=True, text=True)
            got = json.loads(sz.stdout).get("bytes", -1) if sz.returncode == 0 else -1
            want = sum(s for _r, s in items)
            if got != want:
                problems.append(f"account #{acc} holds {got}, expected {want}")
        finally:
            try:
                os.remove(listing)
            except OSError:
                pass
    if problems:
        return {"status": 500, "message": "Re-sync of the spanning folder had problems: " + "; ".join(problems)}
    total = sum(s for _a, _r, s in plan)
    with get_db() as session:
        f = session.query(File).filter(File.id == file_id).first()
        if f:
            f.m_folder_size = str(total)
            session.commit()
    return {"status": 200, "message": f"Re-synced #{file_id} over {len(by_acc)} accounts - {total:,} bytes match."}


def run(args=None):
    """Tracked wrapper: shows up in the Background tasks list while it runs."""
    from utils import jobs
    with jobs.track("resync", f"Re-syncing cloud folder #{args}") as job_id:
        jobs.progress(message="Copying changed files with rclone...")
        result = _run_impl(args)
        if isinstance(result, dict):
            if result.get("status") == 200:
                jobs.progress(message=result.get("message"))
            else:
                jobs.finish(job_id, False, result.get("message"))
        return result


def _run_impl(args=None):
    """Re-sync a mismatched cloud folder.

    Uses ``rclone copy`` to push any locally-changed files to the cloud
    without touching files that are already correct and without deleting
    anything from the remote.  After the copy the DB sizes (l_folder_size
    and m_folder_size) are updated and the stats cache is invalidated so
    the UI badge refreshes immediately.
    """
    try:
        file_id = int(args)
    except (TypeError, ValueError):
        return {"status": 400, "message": "Invalid file ID"}

    with get_db() as session:
        file = session.query(File).filter(File.id == file_id).first()
        if not file:
            return {"status": 404, "message": f"File #{file_id} not found"}

        if not file.m_account_id or not file.m_path or not file.m_folder_name:
            return {"status": 400, "message": "File has no cloud location recorded"}

        if not file.l_path or not file.l_folder_name:
            return {"status": 400, "message": "File has no local path recorded"}

        m_account_id  = file.m_account_id
        m_path        = file.m_path
        m_folder_name = file.m_folder_name
        l_path        = file.l_path
        l_folder_name = file.l_folder_name

    local_full = os.path.join(l_path, l_folder_name)
    if not os.path.exists(local_full):
        return {"status": 404, "message": f"Local folder not found: {local_full}"}

    from utils import folder_span
    with get_db() as session:
        span_rows = folder_span.get_assignments(session, file_id)
        if not span_rows:
            # A marker file on this account means it is one part of a spanning folder whose database
            # rows are gone: rebuild the assignment from MEGA instead of copying the whole folder here.
            f = session.query(File).filter(File.id == file_id).first()
            if f and folder_span.has_markers_on(m_account_id, f):
                found = folder_span.discover(session, f)
                if found and not found["complete"]:
                    return {"status": 200, "message": found["message"]}
                span_rows = folder_span.get_assignments(session, file_id)
        span_plan = [(a.account_id, a.rel_path, int(a.size)) for a in span_rows]
    if span_plan:
        return _resync_span(file_id, local_full, m_path, m_folder_name, span_plan)

    section = _section_name(m_account_id)
    remote_path   = f"{m_path}/{m_folder_name}".replace("//", "/")
    remote_target = f"{section}:{remote_path}"

    # Push files that are missing or differ on the remote; never deletes extras.
    copy_result = subprocess.run(
        [rclone_cmd(), "copy", "--config", RCLONE_CONF_PATH, local_full, remote_target],
        capture_output=True, text=True,
    )
    if copy_result.returncode != 0:
        err = copy_result.stderr.strip() or copy_result.stdout.strip()
        return {"status": 500, "message": f"rclone copy failed: {err}"}

    # Measure the new cloud size.
    size_result = subprocess.run(
        [rclone_cmd(), "size", "--config", RCLONE_CONF_PATH, remote_target, "--json"],
        capture_output=True, text=True,
    )
    new_cloud_size = None
    if size_result.returncode == 0:
        try:
            new_cloud_size = json.loads(size_result.stdout).get("bytes")
        except Exception:
            pass

    # Measure current local size (honours the same ignore list as the indexer).
    from utils.commands.files.file_local_index import calculate_folder_size
    new_local_size = calculate_folder_size(local_full)

    with get_db() as session:
        file = session.query(File).filter(File.id == file_id).first()
        if file:
            file.l_folder_size = str(new_local_size)
            if new_cloud_size is not None:
                file.m_folder_size = str(new_cloud_size)
            session.commit()

    from utils.stats_cache import invalidate_and_refresh_async
    invalidate_and_refresh_async()

    if new_cloud_size == new_local_size:
        return {
            "status": 200,
            "message": f"Re-synced #{file_id} — {new_local_size:,} bytes match.",
        }
    else:
        return {
            "status": 200,
            "message": (
                f"Re-synced #{file_id} — local {new_local_size:,} B / "
                f"cloud {new_cloud_size:,} B"
                + (" (still differ — check for local-only files)." if new_cloud_size != new_local_size else ".")
            ),
        }
