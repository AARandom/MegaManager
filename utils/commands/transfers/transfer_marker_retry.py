"""Retry the marker files ("_READ ME - part N of M.txt") that could not be written on some accounts."""
from utils.commands.transfers.transfer_upload import requeue_markers, ensure_upload_worker


def run(args=None):
    try:
        file_id = int(str(args).strip())
    except (TypeError, ValueError):
        return {"status": 400, "message": "Usage: transfer_marker_retry:<file_id>"}
    n = requeue_markers(file_id)
    if n == 0:
        return {"status": 404, "message": "No marker files are missing for this folder."}
    from utils.config import state
    state["uploads_active"] = True
    ensure_upload_worker()
    return {"status": 200, "message": f"Retrying the marker file on {n} account(s)."}
