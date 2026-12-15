from database import get_db
from models import File, MegaAccount
from utils.commands.shared import size_to_bytes
from utils.upload_planning import pending_commitments, megacmd_cutoff_bytes, folder_has_big_file

MARGIN_BYTES = 10 * 1024 * 1024  # same safety margin the upload pre-flight uses


def run(args=None):
    try:
        file_id = int(args)
    except (TypeError, ValueError):
        return {"status": 400, "message": "Invalid file ID"}

    with get_db() as session:
        file = session.query(File).filter(File.id == file_id).first()
        if not file or not file.l_folder_size:
            return {"status": 404, "message": "Local file not found or missing size"}

        file_size = size_to_bytes(str(file.l_folder_size))
        from utils.upload_planning import split_bytes_for_folder
        file_size = max(1, file_size - split_bytes_for_folder(file))   # split parts get their own accounts
        if file_size <= 0:
            return {"status": 500, "message": "Invalid file size"}

        has_big = folder_has_big_file(file, megacmd_cutoff_bytes())
        committed = pending_commitments(session, exclude_ids={file_id})

        eligible_accounts = []
        for account in session.query(MegaAccount).all():
            if account.total_quota is None or account.used_quota is None:
                continue
            try:
                total, used = size_to_bytes(str(account.total_quota)), size_to_bytes(str(account.used_quota))
            except Exception:
                continue

            # Space already promised to queued / part-uploaded folders is not free any more.
            pending = committed.get(account.id, {"bytes": 0, "count": 0})
            available = total - used - pending["bytes"] - MARGIN_BYTES
            if available > file_size:
                eligible_accounts.append({
                    "id": account.id,
                    "email": account.email,
                    "available": available,
                    "pending_bytes": pending["bytes"],
                    "pending_count": pending["count"],
                    "busy": pending["count"] > 0,
                })

        # Idle accounts first (nothing queued or uploading there, so this starts straight away),
        # then tightest fit first so big free accounts stay free for big folders.
        eligible_accounts.sort(key=lambda a: (a["busy"], a["available"]))

    return {
        "status": 200,
        "accounts": eligible_accounts,
        "file_has_large_files": bool(has_big),
        "lane": "MEGAcmd (large files) and rclone" if has_big else "rclone",
    }
