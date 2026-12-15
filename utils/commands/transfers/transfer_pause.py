from utils.config import state
from utils.commands.transfers.transfer_upload import pause_uploads, resume_uploads, is_paused, LANES, _paused_map


def run(args=None):
    """Pause or resume uploads, for one lane or both.

    Usage: transfer_pause:pause | resume | toggle, optionally followed by :rclone or :megacmd
    (e.g. transfer_pause:toggle:megacmd). Pausing freezes running transfers in place (progress
    is kept) and stops new ones being started in that lane.
    """
    parts = [p.strip().lower() for p in str(args or "").split(":") if p.strip()]
    action = parts[0] if parts and parts[0] in ("pause", "resume", "toggle") else "toggle"
    lane = next((p for p in parts if p in LANES), None)
    if action == "toggle":
        action = "resume" if is_paused(lane) else "pause"

    try:
        if action == "pause":
            frozen = pause_uploads(lane)
            msg = f"Uploads paused{f' ({lane})' if lane else ''}: {frozen} running rclone transfer(s) frozen."
        else:
            thawed = resume_uploads(lane)
            msg = f"Uploads resumed{f' ({lane})' if lane else ''}."
        return {"status": 200, "paused": is_paused(lane), "lanes": dict(_paused_map()), "message": msg}
    except Exception as e:
        return {"status": 500, "message": f"Failed to {action} uploads: {e}", "paused": bool(state.get("uploads_paused"))}
