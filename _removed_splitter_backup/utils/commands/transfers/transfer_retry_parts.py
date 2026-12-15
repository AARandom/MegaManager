"""Requeue the failed parts of a split folder (the rest of its parts are left alone)."""
from database import get_db
from models import File, UploadJob


def retry_failed_parts(session, file_id):
    jobs = session.query(UploadJob).filter(
        UploadJob.file_id == file_id, UploadJob.kind.in_(["part", "join"]),
        UploadJob.status.like("Failed%")).all()
    for j in jobs:
        j.status = "Queued"
        j.progress = 0
        j.speed = None
        j.eta = None
    if jobs:
        f = session.query(File).filter(File.id == file_id).first()
        if f:
            f.upload_status = "Queued"
            f.upload_speed = None
            f.upload_eta = None
    session.commit()
    return len(jobs)


def run(args=None):
    try:
        file_id = int(str(args).strip())
    except (TypeError, ValueError):
        return {"status": 400, "message": "Usage: transfer_retry_parts:<file_id>"}
    with get_db() as session:
        n = retry_failed_parts(session, file_id)
    if n == 0:
        return {"status": 404, "message": "No failed parts to retry. If planning failed, use Re-upload for the folder."}
    from utils.config import state, add_transfer_log
    from utils.commands.transfers.transfer_upload import ensure_upload_worker
    state["uploads_active"] = True
    add_transfer_log(f"#{file_id}: {n} failed part job(s) requeued", "QUEUE")
    ensure_upload_worker()
    return {"status": 200, "message": f"Retrying {n} failed part(s)."}
