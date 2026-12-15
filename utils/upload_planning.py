"""Helpers for choosing which account a folder should be uploaded to.

Uploads run in two lanes (rclone for small files, MEGAcmd for large ones) and an account is
only ever used by one running job at a time, across both lanes. Good planning therefore means:
  * counting what is already promised to an account (queued or part-uploaded folders), so an
    account is not handed more than it can hold;
  * keeping folders with large files together on the same accounts (an account holds about two
    10 GB files, and each account the MEGAcmd lane touches costs a sign-out and sign-in);
  * keeping folders that are only small files on other accounts where possible, so rclone work
    never has to wait for a large file to finish on the same account.
"""
from models import File
from utils.commands.shared import size_to_bytes


def _bytes(value):
    try:
        return size_to_bytes(str(value)) if value not in (None, "") else 0
    except Exception:
        return 0


SAFETY_MARGIN = 10 * 1024 * 1024               # same 10 MB margin the upload code uses
FREE_ACCOUNT_CAP = 20 * 1024 * 1024 * 1024     # a free account holds 20 GiB


def pending_commitments(session, exclude_ids=()):
    """{account_id: {"bytes": still to upload, "count": folders}} for Queued / In Progress folders.

    A folder that spans accounts counts per account: only its not-yet-uploaded files, on the
    account each file is assigned to (not the whole folder on its primary account)."""
    from models import FileAssignment
    exclude = set(exclude_ids or ())
    out = {}
    rows = session.query(File).filter(
        File.upload_status.in_(["Queued", "In Progress"]), File.m_account_id.isnot(None)).all()
    span_by_file = {}
    for a in session.query(FileAssignment).filter(FileAssignment.state != "Uploaded").all():
        span_by_file.setdefault(a.file_id, []).append(a)
    spanning = {a.file_id for a in session.query(FileAssignment.file_id).distinct().all()} if rows else set()
    for f in rows:
        if f.id in exclude:
            continue
        if f.id in spanning:
            per = {}
            for a in span_by_file.get(f.id, []):
                per[a.account_id] = per.get(a.account_id, 0) + int(a.size or 0)
            for acc_id, nbytes in per.items():
                slot = out.setdefault(acc_id, {"bytes": 0, "count": 0})
                slot["bytes"] += nbytes
                slot["count"] += 1
            continue
        size = _bytes(f.l_folder_size)
        if f.upload_status == "In Progress":
            pct = max(0, min(100, int(f.upload_progress or 0)))
            size = int(size * (100 - pct) / 100)
        slot = out.setdefault(f.m_account_id, {"bytes": 0, "count": 0})
        slot["bytes"] += size
        slot["count"] += 1
    return out


def megacmd_cutoff_bytes():
    """The size above which a file uses MEGAcmd, or None when MEGAcmd uploads are switched off."""
    try:
        from utils.megacmd_upload import megacmd_enabled, threshold_bytes
        return threshold_bytes() if megacmd_enabled() else None
    except Exception:
        return None


def folder_has_big_file(f, cutoff):
    """True if the folder holds a file above the MEGAcmd cutoff (uses the indexed largest-file size)."""
    if not cutoff:
        return False
    largest = _bytes(f.l_largest_file_size)
    if largest:
        return largest > cutoff
    return False


def account_free_map(session, busy_ids=(), exclude_file_ids=()):
    """[{"id", "email", "free", "busy", "holds_large"}] for Active accounts with a known quota.

    free = quota - used - margin - what is already promised (queued / part-uploaded folders, and
    the not-yet-uploaded files of spanning folders). busy = something is queued or running there."""
    from models import MegaAccount
    committed = pending_commitments(session, exclude_ids=exclude_file_ids)
    accounts = session.query(MegaAccount).filter(MegaAccount.status == "Active").all()
    if not accounts:
        accounts = session.query(MegaAccount).all()
    busy = set(busy_ids or ())
    cutoff = megacmd_cutoff_bytes()
    large_accounts = set()
    if cutoff:
        for f in session.query(File).filter(File.upload_status.in_(["Queued", "In Progress"]),
                                            File.m_account_id.isnot(None)).all():
            if folder_has_big_file(f, cutoff):
                large_accounts.add(f.m_account_id)
    out = []
    for acc in accounts:
        if acc.used_quota in (None, "") or acc.total_quota in (None, ""):
            continue
        used, total = _bytes(acc.used_quota), _bytes(acc.total_quota)
        if not acc.is_pro_account and (total <= 0 or total > FREE_ACCOUNT_CAP):
            total = FREE_ACCOUNT_CAP
        free = total - used - SAFETY_MARGIN - committed.get(acc.id, {}).get("bytes", 0)
        out.append({"id": acc.id, "email": acc.email, "free": free, "capacity": total - SAFETY_MARGIN,
                    "busy": acc.id in busy or committed.get(acc.id, {}).get("count", 0) > 0,
                    "holds_large": acc.id in large_accounts})
    return out
