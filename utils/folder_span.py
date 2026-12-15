"""Folder spanning: upload a folder that is bigger than one free account over several accounts.

Whole files are assigned to accounts (FileAssignment rows); nothing is split, joined or renamed
and nothing in the local library is touched. Every account used gets the same remote folder
name and relative layout. This module holds the planning (packing, preview, stale detection),
the stored assignment and its bookkeeping. The queue itself lives in
utils/commands/transfers/transfer_upload.py.

It does not import `database` at load time (tests give it their own get_db).
"""
import hashlib
import json
import os
import posixpath

from models import File, FileAccountLink, FileAssignment, FolderPart, MegaAccount, UploadJob
from utils import span_marker as sm
from utils import upload_planning as up
from utils.config import add_transfer_log

MAX_TRIES = 3                 # accounts tried for one file before giving up
GiB = 1024 ** 3
_FULL_WORDS = ("quota", "storage", "over limit", "not enough space", "out of space", "pre-flight")

get_db = None


def _db():
    global get_db
    if get_db is None:
        from database import get_db as real
        get_db = real
    return get_db()


def looks_full(err):
    t = str(err).lower()
    return any(w in t for w in _FULL_WORDS)


# --------------------------------------------------------------------------- listing
def list_folder_files(local_full):
    """[(relative path with "/", size)] with the same ignore rules the local index uses, so the
    sizes add up to File.l_folder_size."""
    from utils.commands.files.file_local_index import _is_ignored_dir, _is_ignored_file
    out = []
    for dirpath, dirs, names in os.walk(local_full):
        dirs[:] = [d for d in dirs if not _is_ignored_dir(d)]
        for name in names:
            if _is_ignored_file(name):
                continue
            full = os.path.join(dirpath, name)
            try:
                size = os.path.getsize(full)
            except OSError:
                continue
            out.append((os.path.relpath(full, local_full).replace(os.sep, "/"), size))
    out.sort()
    return out


def lane_for(size):
    cutoff = up.megacmd_cutoff_bytes()
    return "megacmd" if cutoff and size > cutoff else "rclone"


# --------------------------------------------------------------------------- packing
def pack_files(files, accounts, prefer_large=False, parent=None):
    """Assign whole files to accounts. Returns ({rel: account_id}, [(rel, size) that fit nowhere]).

    Largest file first. A file goes to an account already chosen for this folder when it still
    fits (tightest fit first, so the folder uses few accounts); otherwise to a new account that
    has room: idle accounts first, then (when the folder has large files) accounts that already
    hold large files, then the tightest fit. Never exceeds an account's free space.

    parent (optional): {item: its parent folder}. Among accounts that still fit, one that already
    holds an item with the same parent folder is preferred (siblings stay together)."""
    left = {a["id"]: int(a["free"]) for a in accounts}
    used, placed, unplaced = [], {}, []
    holds = {}                    # account -> parent folders it already has
    for rel, size in sorted(files, key=lambda f: (-f[1], f[0])):
        fits = [i for i in used if left[i] >= size]
        if fits:
            par = parent.get(rel) if parent else None
            pick = min(fits, key=lambda i: (0 if par is not None and par in holds.get(i, ()) else 1,
                                            left[i] - size, i))
        else:
            fresh = [a for a in accounts if a["id"] not in used and left[a["id"]] >= size]
            if fresh:
                def key(a):
                    large = bool(a.get("holds_large"))
                    return (bool(a.get("busy")), (not large) if prefer_large else large, left[a["id"]], a["id"])
                pick = min(fresh, key=key)["id"]
                used.append(pick)
            else:
                pick = None
        if pick is None:
            unplaced.append((rel, size))
        else:
            left[pick] -= size
            placed[rel] = pick
            if parent and parent.get(rel) is not None:
                holds.setdefault(pick, set()).add(parent[rel])
    return placed, unplaced


class _Unit:
    """A subfolder (kept whole when possible) or a single file, with everything under it."""
    __slots__ = ("path", "files", "is_dir", "size")

    def __init__(self, path, files, is_dir):
        self.path, self.files, self.is_dir = path, files, is_dir
        self.size = sum(s for _r, s in files)

    @property
    def key(self):
        return ("d:" if self.is_dir else "f:") + self.path


def _children(files, prefix=""):
    """The units directly under a folder: each subfolder, and each loose file."""
    dirs, units = {}, []
    for rel, size in files:
        rest = rel[len(prefix):]
        if "/" in rest:
            dirs.setdefault(rest.split("/", 1)[0], []).append((rel, size))
        else:
            units.append(_Unit(rel, [(rel, size)], False))
    for name, fl in dirs.items():
        units.append(_Unit(prefix + name, fl, True))
    return units


def pack_tree(files, accounts, prefer_large=False):
    """Assign files to accounts, keeping folders together.

    Starts with the top-level subfolders (and loose files) as units and packs them; a subfolder
    that does not fit anywhere is opened up into its own subfolders and files and tried again,
    level by level, so a subfolder is only ever split when it has to be. Several subfolders may
    share an account. Returns ({rel: account_id}, [(rel, size) that fit nowhere], [units placed])
    where each placed unit is (path, is_dir, account_id, file_count, bytes)."""
    units = _children(files)
    for _round in range(200):
        parent = {u.key: (u.path.rsplit("/", 1)[0] if "/" in u.path else "") for u in units}
        placed_u, unplaced_u = pack_files([(u.key, u.size) for u in units], accounts, prefer_large, parent)
        if not unplaced_u:
            break
        bad = {k for k, _s in unplaced_u}
        opened = [u for u in units if u.is_dir and u.key in bad]
        if not opened:      # only single files are left over: finer pieces elsewhere may pack tighter
            opened = [max((u for u in units if u.is_dir), key=lambda u: u.size, default=None)]
            if opened == [None]:
                break
        for u in opened:
            units.remove(u)
            units.extend(_children(u.files, u.path + "/"))
    placed, unplaced, shown = {}, [], []
    for u in sorted(units, key=lambda u: (-u.size, u.path)):
        acc = placed_u.get(u.key)
        if acc is None:
            unplaced.extend(u.files)
            continue
        for rel, _s in u.files:
            placed[rel] = acc
        shown.append((u.path, u.is_dir, acc, len(u.files), u.size))
    return placed, unplaced, shown


# --------------------------------------------------------------------------- planning
def remote_target(f):
    """The folder's path on MEGA (same for every account used)."""
    from utils.commands.shared import get_local_paths, strip_local_base
    return strip_local_base(os.path.join(f.l_path or "", f.l_folder_name or ""), get_local_paths())


def conflicting_accounts(session, f):
    """Accounts that already hold a different folder at the same remote path (mixing contents)."""
    target = remote_target(f)
    out = set()
    if not target:
        return out
    assigned = {}
    for a in session.query(FileAssignment).all():
        assigned.setdefault(a.file_id, set()).add(a.account_id)
    for o in session.query(File).filter(File.id != f.id, File.l_folder_name == f.l_folder_name).all():
        if remote_target(o) != target:
            continue
        if o.m_account_id is not None:
            out.add(o.m_account_id)
        out |= assigned.get(o.id, set())
    return out


def signature(assignment):
    return hashlib.sha1(json.dumps(sorted(assignment.items())).encode()).hexdigest()[:16]


def build_plan(session, file_id, overrides=None, busy_ids=(), listing=None):
    """A plan for the folder (nothing is stored). The same inputs give the same signature, so
    accepting a plan the user saw can detect that account usage changed in between."""
    f = session.query(File).filter(File.id == file_id).first()
    plan = {"ok": False, "mode": "none", "file_id": file_id, "folder": None, "total": 0, "accounts": [],
            "alternatives": [], "conflicts": [], "errors": [], "message": "", "signature": None,
            "overrides": dict(overrides or {})}
    if not f or not f.l_path or not f.l_folder_name:
        plan["message"] = "Folder not found or has no local path."
        return plan
    plan["folder"] = f.l_folder_name
    local_full = os.path.join(f.l_path, f.l_folder_name)
    files = listing if listing is not None else (list_folder_files(local_full) if os.path.isdir(local_full) else [])
    if not files:
        plan["message"] = "The folder has no files to upload."
        return plan
    total = sum(s for _r, s in files)
    plan["total"] = total
    cands = up.account_free_map(session, busy_ids=busy_ids, exclude_file_ids={file_id})
    bad = conflicting_accounts(session, f)
    plan["conflicts"] = sorted(bad)
    usable = [a for a in cands if a["id"] not in bad]
    info = {a["id"]: a for a in cands}
    plan["alternatives"] = [{"id": a["id"], "email": a["email"], "free": a["free"], "busy": a["busy"],
                             "conflict": a["id"] in bad}
                            for a in sorted(cands, key=lambda a: (a["id"] in bad, -a["free"]))[:60]]

    max_cap = max([a["capacity"] for a in cands] or [up.FREE_ACCOUNT_CAP - up.SAFETY_MARGIN])
    too_big = [(r, s) for r, s in files if s > max_cap]
    if too_big:
        r, s = max(too_big, key=lambda t: t[1])
        plan["errors"].append("%s is %.2f GiB, bigger than any account can hold (%.2f GiB). Files are never "
                              "split, so this folder cannot be uploaded." % (r, s / GiB, max_cap / GiB))
        plan["message"] = plan["errors"][0]
        return plan

    if not overrides and any(a["free"] >= total for a in usable):
        plan.update(mode="single", ok=True, message="This folder fits one account; use the normal upload.")
        return plan

    prefer_large = any(lane_for(s) == "megacmd" for _r, s in files)
    placed, unplaced, shown = pack_tree(files, usable, prefer_large)
    if unplaced:
        short = sum(s for _r, s in unplaced)
        closest = sorted(usable, key=lambda a: -a["free"])[:5]
        plan["short_bytes"] = short
        plan["closest"] = [{"id": a["id"], "email": a["email"], "free": a["free"]} for a in closest]
        plan["message"] = ("Not enough free space across all accounts: about %.2f GiB more is needed "
                           "(%d file(s) do not fit). Closest accounts: %s." % (
                               short / GiB, len(unplaced),
                               ", ".join("%s (%.2f GiB free)" % (a["email"], a["free"] / GiB) for a in closest)))
        plan["errors"].append(plan["message"])
        return plan

    for src, dst in (overrides or {}).items():
        src, dst = int(src), int(dst)
        for rel in [r for r, a in placed.items() if a == src]:
            placed[rel] = dst
        shown = [(p, d, dst if a == src else a, n, b) for p, d, a, n, b in shown]
    sizes = dict(files)
    per = {}
    for rel, acc in placed.items():
        per[acc] = per.get(acc, 0) + sizes[rel]
    for acc, nbytes in per.items():
        if acc not in info:
            plan["errors"].append("Account #%d is not available." % acc)
        elif nbytes > info[acc]["free"]:
            plan["errors"].append("%s has %.2f GiB free but would get %.2f GiB." % (
                info[acc]["email"], info[acc]["free"] / GiB, nbytes / GiB))
        if acc in bad:
            plan["errors"].append("Account #%d already holds a different folder at this remote path; "
                                  "choose another account." % acc)
    groups = []
    for acc in sorted(per, key=lambda a: (-per[a], a)):
        mine = sorted([(r, sizes[r]) for r, a in placed.items() if a == acc], key=lambda t: (-t[1], t[0]))
        groups.append({"id": acc, "email": info.get(acc, {}).get("email", "?"), "bytes": per[acc],
                       "free": info.get(acc, {}).get("free"), "busy": info.get(acc, {}).get("busy", False),
                       "conflict": acc in bad,
                       "units": [{"path": p, "kind": "folder" if d else "file", "files": n, "bytes": b}
                                 for p, d, a, n, b in sorted(shown, key=lambda t: (-t[4], t[0])) if a == acc],
                       "files": [{"rel": r, "size": s, "lane": lane_for(s)} for r, s in mine]})
    plan.update(mode="span", accounts=groups, signature=signature(placed))
    plan["ok"] = not plan["errors"]
    plan["message"] = ("%.2f GiB over %d account(s)" % (total / GiB, len(groups))) if plan["ok"] else plan["errors"][0]
    return plan


# --------------------------------------------------------------------------- storing
def get_assignments(session, file_id):
    return session.query(FileAssignment).filter(FileAssignment.file_id == file_id).order_by(
        FileAssignment.account_id, FileAssignment.rel_path).all()


def has_assignments(session, file_id):
    return session.query(FileAssignment.id).filter(FileAssignment.file_id == file_id).first() is not None


def accept_plan(session, file_id, plan):
    """Store an accepted plan and queue the folder. Returns (ok, message)."""
    f = session.query(File).filter(File.id == file_id).first()
    if not f:
        return False, "Folder not found."
    if plan.get("mode") != "span" or not plan.get("ok"):
        return False, plan.get("message") or "This plan cannot be queued."
    if plan.get("conflicts") and any(g.get("conflict") for g in plan["accounts"]):
        return False, "A chosen account already holds a different folder at this path."
    if f.upload_status == "In Progress":
        return False, "This folder is uploading right now; stop it first."
    previous = {(a.rel_path, a.account_id, a.size): a.state for a in get_assignments(session, file_id)}
    session.query(FileAssignment).filter(FileAssignment.file_id == file_id).delete(synchronize_session=False)
    session.query(FolderPart).filter(FolderPart.file_id == file_id).delete(synchronize_session=False)
    session.query(UploadJob).filter(UploadJob.file_id == file_id).delete(synchronize_session=False)
    for g in plan["accounts"]:
        for fl in g["files"]:
            old = previous.get((fl["rel"], g["id"], fl["size"]))
            session.add(FileAssignment(file_id=file_id, rel_path=fl["rel"], size=fl["size"], account_id=g["id"],
                                       lane=fl["lane"], state="Uploaded" if old == "Uploaded" else "Planned"))
    f.m_account_id = max(plan["accounts"], key=lambda g: g["bytes"])["id"]
    f.upload_status = "Queued"
    f.upload_progress = 0
    f.upload_speed = None
    f.upload_eta = None
    session.commit()
    add_transfer_log("Queued #%d (%s) over %d accounts" % (file_id, f.l_folder_name, len(plan["accounts"])), "QUEUE")
    return True, "Queued over %d accounts." % len(plan["accounts"])


def plan_is_stale(rows, listing):
    """The folder's files changed since the plan was made."""
    return {(r.rel_path, int(r.size)) for r in rows} != {(rel, int(s)) for rel, s in listing}


def job_files(session, file_id, account_id, lane):
    """[(rel, size)] still to upload for one account and lane."""
    return [(a.rel_path, int(a.size)) for a in session.query(FileAssignment).filter(
        FileAssignment.file_id == file_id, FileAssignment.account_id == account_id,
        FileAssignment.lane == lane, FileAssignment.state != "Uploaded").order_by(FileAssignment.rel_path)]


def mark_uploaded(session, file_id, account_id, lane):
    for a in session.query(FileAssignment).filter(
            FileAssignment.file_id == file_id, FileAssignment.account_id == account_id,
            FileAssignment.lane == lane).all():
        a.state = "Uploaded"
    session.commit()


def _tried(a):
    return [int(x) for x in (a.tried or "").split(",") if x]


def reassign_rows(session, file_id, from_account, busy_ids=()):
    """The account is full: move its not-yet-uploaded files to other accounts with room.

    Returns the moved FileAssignment rows (already updated), or None when it must be given up
    (a file was already tried on 3 accounts, or nothing has room)."""
    rows = [a for a in session.query(FileAssignment).filter(
        FileAssignment.file_id == file_id, FileAssignment.account_id == from_account,
        FileAssignment.state != "Uploaded").all()]
    if not rows:
        return None
    for a in rows:
        t = _tried(a)
        if from_account not in t:
            t.append(from_account)
        a.tried = ",".join(str(x) for x in t)
    if any(len(_tried(a)) >= MAX_TRIES for a in rows):
        session.commit()
        return None
    f = session.query(File).filter(File.id == file_id).first()
    bad = conflicting_accounts(session, f) | {from_account}
    for a in rows:
        bad |= set(_tried(a))
    cands = [c for c in up.account_free_map(session, busy_ids=busy_ids, exclude_file_ids={file_id})
             if c["id"] not in bad]
    placed, unplaced, _shown = pack_tree([(a.rel_path, int(a.size)) for a in rows], cands,
                                         any(a.lane == "megacmd" for a in rows))
    if unplaced:
        session.commit()
        return None
    for a in rows:
        a.account_id = placed[a.rel_path]
    held = {a.account_id for a in get_assignments(session, file_id) if a.state == "Uploaded"}
    if from_account not in held:
        session.query(FileAccountLink).filter(FileAccountLink.file_id == file_id,
                                              FileAccountLink.account_id == from_account).delete()
        if f.m_account_id == from_account:
            totals = {}
            for a in get_assignments(session, file_id):
                totals[a.account_id] = totals.get(a.account_id, 0) + int(a.size)
            f.m_account_id = max(totals, key=lambda k: totals[k])
            f.m_sharing_link = None
    session.commit()
    add_transfer_log("#%d: account #%d is full; moved %d file(s) to %s" % (
        file_id, from_account, len(rows), ", ".join("#%d" % x for x in sorted(set(placed.values())))), "WARNING")
    return rows


def requeue(session, file_id):
    """Queue a spanning folder again: uploaded files are skipped, the rest is redone."""
    f = session.query(File).filter(File.id == file_id).first()
    if f is None or f.upload_status == "In Progress":
        return False
    session.query(UploadJob).filter(UploadJob.file_id == file_id,
                                    UploadJob.status.notin_(("Queued", "In Progress"))).delete(
        synchronize_session=False)
    f.upload_status = "Queued"
    f.upload_progress = 0
    f.upload_speed = None
    f.upload_eta = None
    session.commit()
    return True


# --------------------------------------------------------------------------- info for the UI
def folder_rollup(rows, jobs):
    if not rows:
        return None
    if all(r.state == "Uploaded" for r in rows):
        return "Uploaded"
    failed = [j for j in jobs if str(j.status).startswith("Failed")]
    if failed and any(r.state == "Uploaded" for r in rows):
        return "Partial"
    if failed:
        return "Failed"
    if any(j.status == "In Progress" for j in jobs):
        return "Uploading"
    return "Queued"


# --------------------------------------------------------------------------- parts and markers
def part_numbers(rows):
    """({account_id: part number}, part count): the account holding the most bytes is part 1."""
    totals = {}
    for a in rows:
        totals[a.account_id] = totals.get(a.account_id, 0) + int(a.size)
    order = sorted(totals, key=lambda k: (-totals[k], k))
    return {acc: i + 1 for i, acc in enumerate(order)}, len(order)


def ensure_parts(session, file_id):
    """Bring the FolderPart rows in line with the current assignment (part numbers can change when
    files move between accounts). Returns the account ids whose marker file still has to be written."""
    rows = get_assignments(session, file_id)
    numbers, count = part_numbers(rows)
    existing = {p.account_id: p for p in session.query(FolderPart).filter(FolderPart.file_id == file_id).all()}
    for acc, p in existing.items():
        if acc not in numbers:
            session.delete(p)
    for acc, n in numbers.items():
        p = existing.get(acc)
        if p is None:
            session.add(FolderPart(file_id=file_id, account_id=acc, part_no=n, part_count=count, marker_state="Pending"))
        elif (p.part_no, p.part_count) != (n, count):
            p.part_no, p.part_count, p.marker_state = n, count, "Pending"
    session.flush()
    return sorted(p.account_id for p in session.query(FolderPart).filter(
        FolderPart.file_id == file_id, FolderPart.marker_state == "Pending").all())


def marker_text(folder_name, part_no, part_count, files):
    """Plain text for one account's marker file. No share links: links change."""
    total = sum(sz for _r, sz in files)
    lines = ['This folder ("%s") is split over %d MEGA accounts.' % (folder_name, part_count),
             "This is part %d of %d." % (part_no, part_count), "",
             "Files in this part (%d, %.2f GB):" % (len(files), total / 1e9)]
    lines += ["  %s  (%.2f GB)" % (rel, sz / 1e9) for rel, sz in sorted(files)]
    lines += ["", "Download every part's link into the SAME folder on your computer;",
              "nothing needs joining."]
    return "\n".join(lines) + "\n"


def marker_for(session, file_id, account_id):
    """(file name, text) of the marker for one account of a spanning folder."""
    f = session.query(File).filter(File.id == file_id).first()
    part = session.query(FolderPart).filter(FolderPart.file_id == file_id, FolderPart.account_id == account_id).first()
    files = [(a.rel_path, int(a.size)) for a in get_assignments(session, file_id) if a.account_id == account_id]
    return sm.marker_name(part.part_no, part.part_count), marker_text(f.l_folder_name, part.part_no, part.part_count, files)


class _RcloneIO:
    """The real rclone calls used for markers and discovery; tests substitute a fake."""

    def _run(self, args, **kw):
        import subprocess
        from utils.rclone_config import rclone_cmd, RCLONE_CONF_PATH
        return subprocess.run([rclone_cmd(), args[0], "--config", RCLONE_CONF_PATH, *args[1:]],
                              capture_output=True, text=True, timeout=120, **kw)

    def _remote(self, account_id, path):
        from utils.rclone_config import _section_name
        return "%s:%s" % (_section_name(account_id), path)

    def list_markers(self, account_id, remote_dir):
        res = self._run(["lsf", "--files-only", self._remote(account_id, remote_dir)])
        if res.returncode != 0:
            return []
        return [n.strip() for n in res.stdout.splitlines() if sm.is_marker(n.strip())]

    def list_files(self, account_id, remote_dir):
        res = self._run(["lsjson", "-R", "--files-only", self._remote(account_id, remote_dir)])
        if res.returncode != 0:
            return []
        return [(i["Path"], int(i["Size"])) for i in json.loads(res.stdout or "[]")
                if not sm.is_marker(posixpath.basename(i["Path"]))]

    def put_text(self, account_id, remote_path, text):
        res = self._run(["rcat", self._remote(account_id, remote_path)], input=text)
        if res.returncode != 0:
            raise Exception("rclone rcat failed: %s" % (res.stderr or res.stdout).strip()[-200:])

    def delete(self, account_id, remote_path):
        self._run(["deletefile", self._remote(account_id, remote_path)])


IO = _RcloneIO


def write_marker(io, account_id, remote_dir, name, text):
    """Put the marker in the account's copy of the folder. 'exists' when one with this name is
    already there (nothing is written); markers with another name (older numbering) are removed."""
    names = io.list_markers(account_id, remote_dir)
    if name in names:
        return "exists"
    for other in names:
        io.delete(account_id, posixpath.join(remote_dir, other))
    io.put_text(account_id, posixpath.join(remote_dir, name), text)
    return "written"


def set_marker_state(session, file_id, account_id, state):
    p = session.query(FolderPart).filter(FolderPart.file_id == file_id, FolderPart.account_id == account_id).first()
    if p:
        p.marker_state = state
        session.commit()


# --------------------------------------------------------------------------- recognition from MEGA
def discover(session, f, io=None, account_ids=None):
    """Rebuild a spanning folder's assignment from the marker files on MEGA (no database needed).

    Looks, on every account, for this folder's remote path carrying a marker; reads N and M from
    it; matches the remote files to the local folder by relative path and size; stores the
    assignment again. Accounts that belong to a different local folder with the same remote path
    are never used (folders are not merged by name alone). Returns None when no marker is found,
    else {"complete", "found", "expected", "message"}."""
    io = io or IO()
    target = remote_target(f)
    local_full = os.path.join(f.l_path or "", f.l_folder_name or "")
    if not target or not os.path.isdir(local_full):
        return None
    local = dict(list_folder_files(local_full))
    claimed = conflicting_accounts(session, f)
    ids = account_ids if account_ids is not None else [a.id for a in session.query(MegaAccount).filter(
        MegaAccount.status == "Active").all()]
    found = {}                                    # account -> (n, m, [(rel, size)])
    for acc in ids:
        if acc in claimed:
            continue
        marks = [sm.parse_marker(n) for n in io.list_markers(acc, target)]
        marks = [m for m in marks if m]
        if marks:
            n, m = marks[0]
            found[acc] = (n, m, io.list_files(acc, target))
    if not found:
        return None
    expected = max({m for _n, m, _f in found.values()}, key=lambda m: sum(1 for x in found.values() if x[1] == m))
    problems = []
    if len({m for _n, m, _f in found.values()}) > 1:
        problems.append("the parts disagree about how many parts there are")
    nums = sorted(n for n, _m, _f in found.values())
    if len(set(nums)) != len(nums):
        problems.append("two accounts claim the same part number")
    rows, seen = [], {}
    for acc, (n, m, files) in sorted(found.items(), key=lambda kv: kv[1][0]):
        for rel, size in files:
            if local.get(rel) != size:
                problems.append("%s on account #%d does not match the local file" % (rel, acc))
            elif rel in seen:
                problems.append("%s is on two accounts" % rel)
            else:
                seen[rel] = acc
                rows.append((rel, acc, size))
    covered = {r for r, _a, _s in rows}
    if covered != set(local):
        problems.append("%d local file(s) were not found on MEGA" % len(set(local) - covered))
    complete = len(found) == expected and nums == list(range(1, expected + 1)) and not problems
    session.query(FileAssignment).filter(FileAssignment.file_id == f.id).delete(synchronize_session=False)
    session.query(FolderPart).filter(FolderPart.file_id == f.id).delete(synchronize_session=False)
    for rel, acc, size in rows:
        session.add(FileAssignment(file_id=f.id, rel_path=rel, size=size, account_id=acc,
                                   lane=lane_for(size), state="Uploaded"))
    for acc, (n, m, _files) in found.items():
        session.add(FolderPart(file_id=f.id, account_id=acc, part_no=n, part_count=expected, marker_state="Written"))
    per = {}
    for _r, acc, size in rows:
        per[acc] = per.get(acc, 0) + size
    if per:
        f.m_account_id = max(per, key=lambda k: (per[k], -k))
    f.m_path = posixpath.dirname(target) or "/"
    f.m_folder_name = posixpath.basename(target)
    if complete:
        f.upload_status = "Completed"
        f.m_folder_size = str(sum(per.values()))
        message = "Rebuilt from MEGA: all %d parts found." % expected
    else:
        f.upload_status = "Incomplete split"
        message = "incomplete split: %d of %d parts found" % (len(found), expected)
        if problems:
            message += " (" + "; ".join(problems[:3]) + ")"
    session.commit()
    add_transfer_log("#%d (%s): %s" % (f.id, f.l_folder_name, message), "INFO" if complete else "WARNING")
    return {"complete": complete, "found": len(found), "expected": expected, "message": message}


def has_markers_on(account_id, f, io=None):
    """Cheap check used before anything destructive: does this account's copy carry a marker?"""
    target = remote_target(f)
    if not target:
        return False
    try:
        return bool((io or IO()).list_markers(account_id, target))
    except Exception:
        return False


# --------------------------------------------------------------------------- account removed or replaced
def replan_account(session, file_id, account_id, busy_ids=()):
    """The account holding one part is gone: re-plan only that part's files onto other accounts.
    Returns the moved rows, or None if nothing could be placed."""
    rows = [a for a in get_assignments(session, file_id) if a.account_id == account_id]
    if not rows:
        return None
    for a in rows:
        a.state = "Planned"
    session.query(FolderPart).filter(FolderPart.file_id == file_id, FolderPart.account_id == account_id).delete()
    session.query(FileAccountLink).filter(FileAccountLink.file_id == file_id,
                                          FileAccountLink.account_id == account_id).delete()
    session.flush()
    moved = reassign_rows(session, file_id, account_id, busy_ids)
    if not moved:
        session.rollback()
        return None
    return moved


# --------------------------------------------------------------------------- info for the UI
def span_info(session):
    """{file_id: details} for every folder that spans accounts (empty when there are none)."""
    by_file = {}
    for a in session.query(FileAssignment).order_by(FileAssignment.file_id, FileAssignment.account_id,
                                                    FileAssignment.rel_path).all():
        by_file.setdefault(a.file_id, []).append(a)
    if not by_file:
        return {}
    ids = list(by_file)
    emails = {a.id: a.email for a in session.query(MegaAccount).all()}
    jobs_by = {}
    for j in session.query(UploadJob).filter(UploadJob.file_id.in_(ids)).all():
        jobs_by.setdefault(j.file_id, []).append(j)
    links = {(l.file_id, l.account_id): l.link for l in session.query(FileAccountLink).filter(
        FileAccountLink.file_id.in_(ids)).all()}
    parts = {}
    for p in session.query(FolderPart).filter(FolderPart.file_id.in_(ids)).all():
        parts[(p.file_id, p.account_id)] = p
    out = {}
    for f in session.query(File).filter(File.id.in_(ids)).all():
        rows, jobs = by_file[f.id], jobs_by.get(f.id, [])
        numbers, count = part_numbers(rows)
        accounts = {}
        failed_files = 0
        for a in rows:
            g = accounts.setdefault(a.account_id, {"id": a.account_id, "email": emails.get(a.account_id, "?"),
                                                    "bytes": 0, "files": [], "state": "Queued"})
            failed_job = any(str(j.status).startswith("Failed") and j.account_id == a.account_id
                             and j.lane == a.lane for j in jobs)
            state = "Uploaded" if a.state == "Uploaded" else ("Failed" if failed_job else "Queued")
            if state == "Failed":
                failed_files += 1
            g["bytes"] += int(a.size)
            g["files"].append({"rel": a.rel_path, "size": int(a.size), "state": state, "lane": a.lane})
        expected = count
        for acc_id, g in accounts.items():
            states = {x["state"] for x in g["files"]}
            g["state"] = "Uploaded" if states == {"Uploaded"} else ("Failed" if "Failed" in states else "Queued")
            link = f.m_sharing_link if acc_id == f.m_account_id else links.get((f.id, acc_id))
            g["link"] = (link or "").strip() or None
            g["link_missing"] = g["link"] is None
            g["primary"] = acc_id == f.m_account_id
            p = parts.get((f.id, acc_id))
            g["part_no"] = p.part_no if p else numbers[acc_id]
            if p:
                expected = max(expected, p.part_count)
            g["marker"] = p.marker_state if p else None
            g["account_missing"] = acc_id not in emails
        total = sum(g["bytes"] for g in accounts.values())
        rollup = folder_rollup(rows, jobs)
        missing_parts = sorted(set(range(1, expected + 1)) - {g["part_no"] for g in accounts.values()})
        incomplete = f.upload_status == "Incomplete split" or bool(missing_parts)
        lost = [g for g in accounts.values() if g["account_missing"]]
        verified = (f.upload_status == "Completed" and str(f.m_folder_size or "") == str(total))
        if incomplete:
            message = "Incomplete split: %d of %d parts found" % (len(accounts), expected)
        elif lost:
            message = "Part %s is missing: its account was removed" % ", ".join(str(g["part_no"]) for g in lost)
        elif rollup == "Uploaded" and verified:
            message = "Complete: all parts uploaded and verified"
        elif rollup == "Uploaded":
            message = "All parts uploaded; waiting for cloud verification"
        else:
            message = rollup
        out[str(f.id)] = {
            "file_id": f.id, "folder": f.l_folder_name, "total": total,
            "rollup": "Incomplete" if incomplete else rollup, "failed_files": failed_files,
            "complete": bool(rollup == "Uploaded" and verified and not incomplete and not lost),
            "message": message, "expected_parts": expected, "found_parts": len(accounts),
            "missing_parts": missing_parts,
            "marker_missing": any(g["marker"] in ("Failed",) for g in accounts.values()),
            "accounts": sorted(accounts.values(), key=lambda g: (g["part_no"], g["id"])),
        }
    return out
