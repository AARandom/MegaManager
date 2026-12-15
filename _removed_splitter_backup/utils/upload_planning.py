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
PART_COMMIT_STATES = ("Planned", "Staged", "Uploaded")   # parts that still take space we have not seen yet


def split_bytes_for_folder(f):
    """Bytes of the folder's files that are uploaded as split parts (so they are not the folder
    account's business). Cheap: only walks the folder when its largest file is above the threshold."""
    try:
        from utils import split_upload
        threshold = split_upload.split_threshold()
        if _bytes(f.l_folder_size) <= threshold:
            return 0                      # the whole folder is smaller than the threshold
        largest = _bytes(f.l_largest_file_size)
        if f.l_largest_file_size not in (None, "") and largest <= threshold:
            return 0                      # indexed, and no single file is big enough
        # not indexed yet (or big enough): look at the files themselves
        import os
        full = os.path.join(f.l_path or "", f.l_folder_name or "")
        return sum(size for _rel, size in split_upload.folder_split_candidates(full))
    except Exception:
        return 0


def part_commitments(session, exclude_part_ids=()):
    """{account_id: bytes} promised to accounts by parts that are not on MEGA yet."""
    from models import FilePart
    exclude = set(exclude_part_ids or ())
    out = {}
    for p in session.query(FilePart).filter(FilePart.account_id.isnot(None),
                                            FilePart.state.in_(PART_COMMIT_STATES)).all():
        if p.id not in exclude:
            out[p.account_id] = out.get(p.account_id, 0) + int(p.part_size or 0)
    return out


def account_free_map(session, busy_ids=(), exclude_part_ids=(), exclude_file_ids=()):
    """[{"id", "free", "busy"}] for Active accounts with a known quota; free = quota - used - margin
    - what is already promised to the account. busy accounts are in use right now."""
    from models import MegaAccount
    committed = pending_commitments(session, exclude_ids=exclude_file_ids)
    part_c = part_commitments(session, exclude_part_ids)
    accounts = session.query(MegaAccount).filter(MegaAccount.status == "Active").all()
    if not accounts:
        accounts = session.query(MegaAccount).all()
    busy = set(busy_ids or ())
    out = []
    for acc in accounts:
        used, total = _bytes(acc.used_quota), _bytes(acc.total_quota)
        if acc.used_quota in (None, "") or acc.total_quota in (None, ""):
            continue
        if not acc.is_pro_account and (total <= 0 or total > FREE_ACCOUNT_CAP):
            total = FREE_ACCOUNT_CAP
        free = total - used - SAFETY_MARGIN - committed.get(acc.id, {}).get("bytes", 0) - part_c.get(acc.id, 0)
        out.append({"id": acc.id, "free": free, "busy": acc.id in busy or acc.id in committed,
                    "avoid": False})
    return out


def allocate_parts(part_sizes, accounts):
    """Choose an account for every part. Returns a list the same length as part_sizes holding an
    account id, or None for a part that fits nowhere.

    A part goes to an account already chosen for an earlier part when it still fits (so a file
    spreads over as few accounts as possible, two 9.5 GiB parts per free account); otherwise to
    a fresh account, idle ones first (an account used by a running job would make the part wait).
    accounts: [{"id", "free", "busy", "avoid"(optional)}]. Never goes over an account's free space.
    """
    left = {a["id"]: int(a["free"]) for a in accounts}
    order = sorted(accounts, key=lambda a: (bool(a.get("avoid")), bool(a.get("busy")), -int(a["free"]), a["id"]))
    used = []
    result = []
    for size in part_sizes:
        pick = next((i for i in used if left[i] >= size), None)
        if pick is None:
            pick = next((a["id"] for a in order if a["id"] not in used and left[a["id"]] >= size), None)
            if pick is not None:
                used.append(pick)
        if pick is not None:
            left[pick] -= size
        result.append(pick)
    return result


def pending_commitments(session, exclude_ids=()):
    """{account_id: {"bytes": still to upload, "count": folders}} for Queued / In Progress folders."""
    exclude = set(exclude_ids or ())
    out = {}
    rows = session.query(File).filter(
        File.upload_status.in_(["Queued", "In Progress"]), File.m_account_id.isnot(None)).all()
    for f in rows:
        if f.id in exclude:
            continue
        size = max(0, _bytes(f.l_folder_size) - split_bytes_for_folder(f))   # parts are counted per account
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
