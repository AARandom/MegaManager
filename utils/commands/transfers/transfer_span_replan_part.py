"""An account that held one part of a spanning folder was removed or replaced: re-plan only that part's
files onto other accounts. Usage: transfer_span_replan_part:<file_id>:<account_id>"""
from database import get_db
from utils import folder_span


def run(args=None):
    try:
        file_id, account_id = [int(x) for x in str(args).split(":")]
    except (TypeError, ValueError):
        return {"status": 400, "message": "Usage: transfer_span_replan_part:<file_id>:<account_id>"}
    try:
        from utils.commands.transfers import transfer_upload
        with get_db() as session:
            from models import File
            f = session.query(File).filter(File.id == file_id).first()
            if f is None:
                return {"status": 404, "message": "Folder not found."}
            if f.upload_status == "In Progress":
                return {"status": 400, "message": "This folder is uploading right now; stop it first."}
            moved = folder_span.replan_account(session, file_id, account_id,
                                               busy_ids=set(transfer_upload._accounts_in_flight))
            if not moved:
                return {"status": 400, "message": "No other account has room for that part's files (or the part was not found)."}
            folder_span.requeue(session, file_id)
            count = len(moved)
        from utils.config import state
        state["uploads_active"] = True
        transfer_upload.ensure_upload_worker()
        return {"status": 200, "message": f"Re-planning {count} file(s) of that part onto other accounts."}
    except Exception as e:
        return {"status": 500, "message": f"Could not re-plan the part: {e}"}
