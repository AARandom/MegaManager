"""Open the local folder holding a folder's join files (this app runs on the user's own machine)."""
import os
import subprocess
import sys

from utils import split_upload


def run(args=None):
    try:
        file_id = int(str(args).strip())
    except (TypeError, ValueError):
        return {"status": 400, "message": "Usage: file_open_join_dir:<file_id>"}
    path = os.path.join(split_upload.join_files_root(), str(file_id))
    if not os.path.isdir(path):
        return {"status": 404, "message": "No join files have been written for this folder yet.", "path": path}
    try:
        if os.name == "nt":
            os.startfile(path)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])
    except Exception as e:
        return {"status": 500, "message": f"Could not open {path}: {e}", "path": path}
    return {"status": 200, "message": "Opened the join files folder.", "path": path}
