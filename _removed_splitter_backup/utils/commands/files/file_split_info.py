"""Split-file details for the Files page: one call returns every folder that has split files."""
import os
import posixpath

from database import get_db
from models import File, FilePart, FileAccountLink, MegaAccount, UploadJob


def _folder_rollup(parts, jobs):
    """One word for the folder's split files: Uploaded / Uploading / Failed / Planned."""
    if any(str(j.status).startswith("Failed") for j in jobs):
        return "Failed"
    if parts and all(p.state in ("Uploaded", "Verified") for p in parts):
        joins = [j for j in jobs if j.kind == "join"]
        if joins and any(j.status != "Completed" for j in joins):
            return "Uploading"
        return "Uploaded"
    if any(p.state in ("Staged", "Uploaded", "Verified") for p in parts) or any(
            j.status == "In Progress" for j in jobs):
        return "Uploading"
    return "Planned"


def build_info(session):
    from utils import split_upload
    parts_by_file = {}
    for p in session.query(FilePart).order_by(FilePart.file_id, FilePart.rel_path, FilePart.part_no).all():
        parts_by_file.setdefault(p.file_id, []).append(p)
    if not parts_by_file:
        return {}
    ids = list(parts_by_file)
    emails = {a.id: a.email for a in session.query(MegaAccount).all()}
    jobs_by_file = {}
    for j in session.query(UploadJob).filter(UploadJob.file_id.in_(ids)).all():
        jobs_by_file.setdefault(j.file_id, []).append(j)
    links = {}
    for row in session.query(FileAccountLink).filter(FileAccountLink.file_id.in_(ids)).all():
        links[(row.file_id, row.account_id)] = row.link
    out = {}
    for f in session.query(File).filter(File.id.in_(ids)).all():
        parts = parts_by_file[f.id]
        jobs = jobs_by_file.get(f.id, [])
        failed_by_part = {j.part_id: j.status for j in jobs
                          if j.kind == "part" and str(j.status).startswith("Failed")}
        plan_failed = next((j.status for j in jobs if j.kind == "plan" and str(j.status).startswith("Failed")), None)
        accounts = {}
        for p in parts:
            if p.account_id is None:
                continue
            a = accounts.setdefault(p.account_id, {"id": p.account_id, "email": emails.get(p.account_id, "?"),
                                                    "parts": [], "link": None})
            a["parts"].append(p.part_name)
            link = f.m_sharing_link if p.account_id == f.m_account_id else links.get((f.id, p.account_id))
            a["link"] = (link or "").strip() or None
        for a in accounts.values():
            a["link_missing"] = a["link"] is None
        rel_paths = sorted({p.rel_path for p in parts})
        out[str(f.id)] = {
            "file_id": f.id, "folder": f.l_folder_name,
            "split_files": len(rel_paths), "part_count": len(parts),
            "rollup": _folder_rollup(parts, jobs),
            "failed_parts": len(failed_by_part), "plan_error": plan_failed,
            "join_dir": os.path.join(split_upload.join_files_root(), str(f.id)),
            "accounts": list(accounts.values()),
            "parts": [{"id": p.id, "rel_path": p.rel_path, "name": p.part_name, "no": p.part_no,
                       "count": p.part_count, "size": p.part_size, "state": p.state,
                       "account_id": p.account_id, "email": emails.get(p.account_id),
                       "remote_path": p.remote_path, "error": failed_by_part.get(p.id)} for p in parts],
        }
    return out


def run(args=None):
    try:
        with get_db() as session:
            return {"status": 200, "folders": build_info(session)}
    except Exception as e:
        return {"status": 500, "message": f"Could not load split-file details: {e}"}
