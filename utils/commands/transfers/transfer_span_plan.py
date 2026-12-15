"""Preview how a folder that does not fit one account would be spread over several accounts.

Nothing is stored or queued here. args: {"file_id": N, "overrides": {"<planned account id>": <account id>}}
"""
from database import get_db
from utils import folder_span


def parse_args(args):
    a = args if isinstance(args, dict) else {}
    try:
        file_id = int(a.get("file_id"))
    except (TypeError, ValueError):
        return None, {}, "Usage: {file_id, overrides}"
    overrides = {}
    for k, v in (a.get("overrides") or {}).items():
        try:
            overrides[int(k)] = int(v)
        except (TypeError, ValueError):
            return None, {}, "Invalid account override"
    return file_id, overrides, None


def busy_accounts():
    try:
        from utils.commands.transfers import transfer_upload
        return set(transfer_upload._accounts_in_flight)
    except Exception:
        return set()


def run(args=None):
    file_id, overrides, err = parse_args(args)
    if err:
        return {"status": 400, "message": err}
    try:
        with get_db() as session:
            plan = folder_span.build_plan(session, file_id, overrides, busy_ids=busy_accounts())
        return {"status": 200, "plan": plan}
    except Exception as e:
        return {"status": 500, "message": f"Could not build a plan: {e}"}
