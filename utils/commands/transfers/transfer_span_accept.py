"""Accept a spanning plan the user has seen and queue the folder.

args: {"file_id": N, "overrides": {...}, "signature": "<signature of the plan the user saw>"}
The plan is rebuilt now; if it differs from what the user saw (account usage changed) nothing is
queued and the new plan is returned with status 409 so it can be shown again.
"""
from database import get_db
from utils import folder_span
from utils.commands.transfers.transfer_span_plan import parse_args, busy_accounts


def run(args=None):
    file_id, overrides, err = parse_args(args)
    if err:
        return {"status": 400, "message": err}
    seen = (args or {}).get("signature")
    try:
        with get_db() as session:
            plan = folder_span.build_plan(session, file_id, overrides, busy_ids=busy_accounts())
            if plan.get("mode") == "single":
                return {"status": 400, "plan": plan, "message": plan["message"]}
            if not plan.get("ok"):
                return {"status": 400, "plan": plan, "message": plan.get("message") or "The plan is not valid."}
            if not seen or plan["signature"] != seen:
                return {"status": 409, "plan": plan,
                        "message": "Account usage changed since you saw the plan; here is the new plan. Review it and accept again."}
            ok, message = folder_span.accept_plan(session, file_id, plan)
        if not ok:
            return {"status": 400, "plan": plan, "message": message}
        from utils.config import state
        from utils.commands.transfers.transfer_upload import ensure_upload_worker
        state["uploads_active"] = True
        ensure_upload_worker()
        return {"status": 200, "message": message}
    except Exception as e:
        return {"status": 500, "message": f"Could not queue the folder: {e}"}
