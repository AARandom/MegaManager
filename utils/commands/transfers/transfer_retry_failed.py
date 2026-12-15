"""Redo only the failed jobs (files) of a folder that spans accounts; finished accounts are left alone."""
from database import get_db
from models import File, UploadJob

STALE_MARK = "changed since it was planned"


def retry_failed(session, file_id):
    jobs = session.query(UploadJob).filter(
        UploadJob.file_id == file_id, UploadJob.status.like("Failed%")).all()
    jobs = [j for j in jobs if STALE_MARK not in str(j.status)]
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
        return {"status": 400, "message": "Usage: transfer_retry_failed:<file_id>"}
    with get_db() as session:
        n = retry_failed(session, file_id)
    if n == 0:
        return {"status": 404, "message": "No failed files to retry. If the folder changed, plan it again with Upload to Cloud."}
    from utils.config import state, add_transfer_log
    from utils.commands.transfers.transfer_upload import ensure_upload_worker
    state["uploads_active"] = True
    add_transfer_log(f"#{file_id}: {n} failed job(s) requeued", "QUEUE")
    ensure_upload_worker()
    return {"status": 200, "message": f"Retrying {n} failed job(s)."}
