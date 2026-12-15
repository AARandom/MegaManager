"""Details of folders that span several accounts, for the Files page (one call for all of them)."""
from database import get_db
from utils import folder_span


def run(args=None):
    try:
        with get_db() as session:
            return {"status": 200, "folders": folder_span.span_info(session)}
    except Exception as e:
        return {"status": 500, "message": f"Could not load spanning-folder details: {e}"}
