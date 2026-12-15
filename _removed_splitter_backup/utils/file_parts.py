"""Database side of file splitting: record the parts of a big file and build its join files.

The pure splitting logic lives in utils/file_splitter.py (no database); this module only stores
what the scan found, so any part can be regenerated and checked later and the join files can be
rebuilt at any time. Stage 2 wires this into the upload queue (accounts, remote paths, states).

Part states: Planned -> Staged -> Uploaded -> Verified.
"""
import os

from models import FilePart
from utils import file_splitter as fsp

STATES = ("Planned", "Staged", "Uploaded", "Verified")


def get_parts(session, file_id, rel_path=None):
    q = session.query(FilePart).filter(FilePart.file_id == file_id)
    if rel_path is not None:
        q = q.filter(FilePart.rel_path == rel_path)
    return q.order_by(FilePart.rel_path, FilePart.part_no).all()


def big_file_path(folder_path, rel_path):
    return os.path.join(folder_path, *rel_path.split("/"))


def _still_valid(rows, fp, part_size):
    if not rows:
        return False
    first = rows[0]
    return (first.orig_size == fp[0] and first.orig_mtime_ns == fp[1]
            and first.part_count == len(rows)
            and first.part_size == min(int(part_size), fp[0])
            and [r.part_no for r in rows] == list(range(1, len(rows) + 1)))


def plan_big_file(session, file_id, folder_path, rel_path, part_size=fsp.PART_SIZE,
                  progress=None, cancel=None):
    """Scan one big file (one read pass) and store its parts; returns the FilePart rows.

    Idempotent: if the file is unchanged since an earlier plan, the stored rows are returned
    without reading the file again. If it changed and nothing was uploaded yet the plan is redone;
    if parts were already staged or uploaded for the old version we refuse (SplitError), because
    mixing parts of two versions would produce a file that can never be joined correctly.
    """
    full = big_file_path(folder_path, rel_path)
    if not os.path.isfile(full):
        raise fsp.SplitError("file not found: %s" % full)
    name = os.path.basename(rel_path)
    fsp.validate_name(name)
    fp = fsp.fingerprint(full)
    if not fsp.needs_split(fp[0], 0):  # empty file
        raise fsp.SplitError("cannot split an empty file")
    rows = get_parts(session, file_id, rel_path)
    if _still_valid(rows, fp, part_size):
        return rows
    if rows:
        if any(r.state != "Planned" or r.account_id is not None for r in rows):
            raise fsp.SplitError(
                "%s changed after some of its parts were already assigned or uploaded. Remove the "
                "uploaded parts first, then plan it again." % rel_path)
        for r in rows:
            session.delete(r)
        session.flush()
    scan = fsp.scan_file(full, part_size, progress=progress, cancel=cancel)
    count = len(scan["parts"])
    rows = []
    for p in scan["parts"]:
        rows.append(FilePart(
            file_id=file_id, rel_path=rel_path, orig_size=scan["size"],
            orig_sha256=scan["sha256"], orig_mtime_ns=scan["mtime_ns"],
            part_no=p["no"], part_count=count, part_name=fsp.part_name(name, p["no"], count),
            part_offset=p["offset"], part_size=p["size"], part_sha256=p["sha256"],
            state="Planned"))
    session.add_all(rows)
    session.commit()
    return get_parts(session, file_id, rel_path)


def manifest_from_rows(rows):
    """Rebuild the manifest dict (what the join files embed) from stored rows of one big file."""
    if not rows:
        raise fsp.SplitError("no parts planned for this file")
    rows = sorted(rows, key=lambda r: r.part_no)
    first = rows[0]
    scan = {"size": first.orig_size, "sha256": first.orig_sha256,
            "part_size": max(r.part_size for r in rows),
            "parts": [{"no": r.part_no, "offset": r.part_offset, "size": r.part_size,
                       "sha256": r.part_sha256} for r in rows]}
    return fsp.build_manifest(os.path.basename(first.rel_path), scan)


def write_join_files_for(session, file_id, rel_path, out_dir):
    """Create the .cmd / .command / .sh join files for one planned big file in out_dir."""
    return fsp.write_join_files(manifest_from_rows(get_parts(session, file_id, rel_path)), out_dir)


def part_dict(row):
    """A FilePart row in the shape fsp.write_part / verify_part_file expect."""
    return {"no": row.part_no, "offset": row.part_offset, "size": row.part_size,
            "sha256": row.part_sha256}


def stage_part(session, row, folder_path, staging_dir, progress=None, cancel=None):
    """Write one planned part into staging_dir (hash-checked) and mark it Staged."""
    full = big_file_path(folder_path, row.rel_path)
    path = fsp.write_part(full, part_dict(row), staging_dir, row.part_name,
                          expected_fp=(row.orig_size, row.orig_mtime_ns),
                          progress=progress, cancel=cancel)
    row.state = "Staged"
    session.commit()
    return path
