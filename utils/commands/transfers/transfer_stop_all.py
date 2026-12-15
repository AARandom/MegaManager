from utils.commands.transfers.transfer_upload import stop_uploads, LANES


def run(args=None):
    """
    Stops uploads: kills running rclone processes, cancels MEGAcmd uploads and marks
    queued/in-progress transfers as 'Stopped'.

    Usage: transfer_stop_all (both lanes) | transfer_stop_all:rclone | transfer_stop_all:megacmd
    """
    try:
        lane = args.strip().lower() if isinstance(args, str) and args.strip().lower() in LANES else None
        stopped_count = stop_uploads(lane)
        where = f" in the {lane} lane" if lane else ""
        return {"status": 200, "message": f"Stopped {stopped_count} upload(s){where}.", "stopped": stopped_count}
    except Exception as e:
        return {"status": 500, "message": f"Failed to stop uploads: {e}"}
