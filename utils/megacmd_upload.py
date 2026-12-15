"""Upload very large files with MEGAcmd instead of rclone.

rclone's MEGA backend moves a single file at roughly 1 MiB/s, and one file can
only ever use one stream. MEGAcmd (MEGA's own client) is reported to be much
faster per file, but it holds one logged-in session for the whole machine and
uploads one file at a time. So the app uses it only for files above a size
threshold, and keeps rclone for everything else.

The MEGAcmd session lock is held for the whole upload, so other MEGAcmd work in
the app (refresh, verify, links) waits until the big file has finished.
"""
import json
import os
import posixpath
import re
import subprocess
import time

import threading

from utils.config import cmd, settings, state, add_transfer_log

MEGACMD_DEFAULTS = {
    "megacmd_upload_enabled": "true",   # use MEGAcmd for big files at all
    "megacmd_min_size_gb": 1,           # files larger than this go through MEGAcmd
    "megacmd_upload_connections": 12,   # mega-speedlimit --upload-connections (0 = leave MEGAcmd's own value)
}
MEGACMD_SETTING_KEYS = set(MEGACMD_DEFAULTS)

_GIB = 1024 ** 3
_POLL_SECONDS = 5
_STALL_SECONDS = 20 * 60        # no progress at all for this long = give up
_PCT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%")


def validate_megacmd_setting(key, value):
    """Return (clean_value, was_changed)."""
    default = MEGACMD_DEFAULTS[key]
    raw = value
    try:
        if key == "megacmd_upload_enabled":
            clean = "true" if str(value).strip().lower() in ("true", "1", "yes", "on") else "false"
        elif key == "megacmd_min_size_gb":
            number = float(str(value).strip())
            clean = max(0.1, min(1000.0, number))
            if clean == int(clean):
                clean = int(clean)
        elif key == "megacmd_upload_connections":
            clean = max(0, min(16, int(float(str(value).strip()))))
        else:
            clean = value
    except Exception:
        clean = default
    return clean, str(clean).lower() != str(raw).strip().lower()


def get_megacmd_setting(key):
    stored = settings.get(key, None)
    if stored is None or (isinstance(stored, str) and stored.strip() == ""):
        return MEGACMD_DEFAULTS[key]
    return validate_megacmd_setting(key, stored)[0]


def megacmd_enabled():
    return get_megacmd_setting("megacmd_upload_enabled") == "true"


def threshold_bytes():
    """Files strictly larger than this many bytes go through MEGAcmd.

    Kept a whole number of KiB so the same value can be handed to rclone's
    --max-size (which reads a bare number as KiB) and the two always agree.
    """
    kib = int(float(get_megacmd_setting("megacmd_min_size_gb")) * _GIB // 1024)
    return kib * 1024


def rclone_max_size_flag():
    return f"{threshold_bytes() // 1024}K"


def scan_sizes(local_full_path, limit_bytes):
    """(total_bytes, [(absolute_path, relative_posix_path, size)] for files larger than limit_bytes)."""
    found = []
    total = 0
    if os.path.isfile(local_full_path):
        size = os.path.getsize(local_full_path)
        if size > limit_bytes:
            found.append((local_full_path, os.path.basename(local_full_path), size))
        return size, found
    for root, _dirs, files in os.walk(local_full_path):
        for name in files:
            full = os.path.join(root, name)
            try:
                size = os.path.getsize(full)
            except OSError:
                continue
            total += size
            if size > limit_bytes:
                rel = os.path.relpath(full, local_full_path).replace(os.sep, "/")
                found.append((full, rel, size))
    found.sort(key=lambda t: t[2])      # smallest first: finish what we can sooner
    return total, found


def find_big_files(local_full_path, limit_bytes):
    """[(absolute_path, relative_posix_path, size)] for every file larger than limit_bytes."""
    return scan_sizes(local_full_path, limit_bytes)[1]


def _run(args, timeout=60):
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout)


def remote_size(rclone_exe, conf_path, remote_file):
    """Size in bytes of a file on the remote, or None if it isn't there."""
    try:
        res = _run([rclone_exe, "lsjson", "--config", conf_path, remote_file], timeout=60)
        if res.returncode != 0:
            return None
        items = json.loads(res.stdout or "[]")
        for item in items:
            if not item.get("IsDir"):
                return int(item.get("Size", -1))
    except Exception:
        pass
    return None


def _list_upload_percents():
    """Percent of every upload MEGAcmd currently lists (queued or active)."""
    res = None
    for args in ([cmd("mega-transfers"), "--only-uploads"], [cmd("mega-transfers")]):
        try:
            res = _run(args, timeout=30)
        except Exception:
            res = None
        if res is not None and res.returncode == 0:
            break
    if res is None or res.returncode != 0:
        return []
    out = []
    for line in (res.stdout or "").splitlines():
        m = _PCT_RE.search(line)
        if m:
            out.append(float(m.group(1)))
    return out


def apply_upload_connections(file_id=None):
    """Set MEGAcmd's max connections per upload for the current login.

    MEGAcmd forgets this limit when it logs out, and the app logs out after every job, so
    it has to be applied again after each login, before the upload starts.
    """
    wanted = int(get_megacmd_setting("megacmd_upload_connections") or 0)
    if wanted <= 0:
        return
    tag = f"#{file_id}: " if file_id is not None else ""
    try:
        res = _run([cmd("mega-speedlimit"), "--upload-connections", str(wanted)], timeout=30)
        if res.returncode != 0:
            msg = (res.stderr or res.stdout or "").strip()[:200]
            add_transfer_log(f"{tag}MEGAcmd refused {wanted} upload connection(s): {msg}", "WARNING")
            return
        back = _run([cmd("mega-speedlimit"), "--upload-connections"], timeout=30)
        shown = (back.stdout or back.stderr or "").strip().replace("\n", " ")[:120]
        add_transfer_log(f"{tag}MEGAcmd upload connections set to {wanted} (reports: {shown or 'no output'})", "TRANSFER")
    except Exception as e:
        add_transfer_log(f"{tag}could not set MEGAcmd upload connections: {e}", "WARNING")


def _cancel_uploads():
    try:
        _run([cmd("mega-transfers"), "-c", "-a"], timeout=30)
    except Exception:
        pass


_active_count = 0
_active_lock = threading.Lock()


def set_megacmd_paused(paused):
    """Pause/resume MEGAcmd's own uploads (documented: transfers -p/-r -a). Only acts while one is running."""
    with _active_lock:
        if _active_count <= 0:
            return
    try:
        _run([cmd("mega-transfers"), "-p" if paused else "-r", "-a", "--only-uploads"], timeout=30)
    except Exception as e:
        print(f"WARNING could not {'pause' if paused else 'resume'} MEGAcmd uploads: {e}")


def cancel_all_megacmd_uploads():
    """Best-effort: used by Stop All."""
    _cancel_uploads()


def _fmt_speed(bps):
    if bps <= 0:
        return None
    mib = bps / (1024 * 1024)
    return f"{mib:.2f} MiB/s"


def _fmt_eta(seconds):
    if seconds is None or seconds <= 0 or seconds > 86400 * 30:
        return None
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60}s"
    return f"{seconds // 3600}h {(seconds % 3600) // 60}m"


def upload_big_files(file_id, email, password, big_files, mega_target_path,
                     remote_section, rclone_exe, conf_path, on_progress, should_stop, base_done=0):
    """Upload each (abs_path, rel_path, size) with mega-put, one at a time.

    on_progress(done_bytes_for_these_files, speed_str, eta_str) is called while running.
    should_stop() returns True when the user pressed Stop All.
    Returns True when everything is on MEGA with the right size. Raises Exception on failure.
    Returns False if MEGAcmd could not log in (caller falls back to rclone).
    """
    from utils.mega_session import mega_session

    mega_root = "/" + str(mega_target_path).strip("/")
    total = sum(s for _, _, s in big_files)

    add_transfer_log(
        f"#{file_id}: {len(big_files)} large file(s) ({total / _GIB:.2f} GiB) go through MEGAcmd "
        f"(waiting for the MEGAcmd session; other MEGAcmd work pauses until these finish)", "TRANSFER")

    global _active_count
    with mega_session(email, password) as ok:
        if not ok:
            add_transfer_log(f"#{file_id}: MEGAcmd login failed for {email}; using rclone for the large files instead", "WARNING")
            return False

        apply_upload_connections(file_id)
        with _active_lock:
            _active_count += 1
        try:
            return _upload_loop(file_id, big_files, mega_root, remote_section, rclone_exe,
                                conf_path, on_progress, should_stop)
        finally:
            with _active_lock:
                _active_count -= 1
            # Release the account: the next user of it (rclone, or MEGAcmd for another
            # account) starts from a clean, logged-out state.
            try:
                _run([cmd("mega-logout")], timeout=30)
            except Exception:
                pass


def _upload_loop(file_id, big_files, mega_root, remote_section, rclone_exe, conf_path, on_progress, should_stop):
    if True:
        done = 0
        for abs_path, rel, size in big_files:
            if should_stop():
                return True
            rel_dir = posixpath.dirname(rel)
            dest_dir = posixpath.join(mega_root, rel_dir) if rel_dir else mega_root
            remote_file = f"{remote_section}:{posixpath.join(mega_root, rel)}"

            # Resume support: already there with the right size -> nothing to do.
            existing = remote_size(rclone_exe, conf_path, remote_file)
            if existing == size:
                add_transfer_log(f"#{file_id}: {rel} already on MEGA, skipping", "TRANSFER")
                done += size
                on_progress(done, None, None)
                continue

            add_transfer_log(f"#{file_id}: MEGAcmd uploading {rel} ({size / _GIB:.2f} GiB)", "TRANSFER")
            _cancel_uploads()   # clear anything stale in the MEGAcmd queue
            put = _run([cmd("mega-put"), "-c", "-q", "--", abs_path, dest_dir.rstrip("/") + "/"], timeout=120)
            if put.returncode != 0:
                raise Exception(f"mega-put failed for {rel}: {(put.stderr or put.stdout or '').strip()[:300]}")

            start = time.time()
            last_change = start
            best_pct = 0.0
            samples = [(start, 0.0)]
            absent_since = None

            while True:
                time.sleep(_POLL_SECONDS)
                if should_stop():
                    _cancel_uploads()
                    return True

                pcts = _list_upload_percents()
                now = time.time()
                if state.get("uploads_paused"):
                    last_change = now       # a paused upload isn't stalled
                if pcts:
                    absent_since = None
                    pct = max(pcts) if len(pcts) == 1 else pcts[0]
                    if pct > best_pct:
                        best_pct = pct
                        last_change = now
                    samples.append((now, best_pct))
                    samples = [s for s in samples if now - s[0] <= 60]
                    t0, p0 = samples[0]
                    speed = 0.0
                    if now > t0 and best_pct > p0:
                        speed = (best_pct - p0) / 100.0 * size / (now - t0)
                    remaining = size * (1 - best_pct / 100.0)
                    eta = remaining / speed if speed > 0 else None
                    on_progress(done + int(size * best_pct / 100.0), _fmt_speed(speed), _fmt_eta(eta))
                    if now - last_change > _STALL_SECONDS:
                        _cancel_uploads()
                        raise Exception(f"MEGAcmd upload of {rel} made no progress for {_STALL_SECONDS // 60} minutes")
                    continue

                # Nothing listed: either finished, or it failed and was dropped.
                if absent_since is None:
                    absent_since = now
                landed = remote_size(rclone_exe, conf_path, remote_file)
                if landed == size:
                    break
                if now - absent_since > 60:
                    raise Exception(
                        f"MEGAcmd finished but {rel} is not on MEGA with the right size "
                        f"(found {landed}, expected {size})")

            done += size
            on_progress(done, None, None)
            add_transfer_log(f"#{file_id}: {rel} done via MEGAcmd in {(time.time() - start) / 60:.1f} min", "TRANSFER")
        return True
