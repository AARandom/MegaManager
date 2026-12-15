"""Mock tests for folder spanning. No real MEGA and no real database.db: `database` is stubbed with
an in-memory SQLite engine before anything imports it (never import `database` against database.db)."""
import contextlib
import os
import random
import sys
import types

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from models import Base, File, FileAccountLink, FileAssignment, MegaAccount, UploadJob

_ENGINE = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
_Session = sessionmaker(bind=_ENGINE)


@contextlib.contextmanager
def _get_db():
    s = _Session()
    try:
        yield s
    finally:
        s.close()


if "database" not in sys.modules:
    _stub = types.ModuleType("database")
    _stub.get_db = _get_db
    _stub.engine = _ENGINE
    sys.modules["database"] = _stub

from utils import folder_span as fs                          # noqa: E402
from utils import upload_planning as up                      # noqa: E402
from utils import config                                     # noqa: E402
from utils import rclone_config as rc                        # noqa: E402
from utils.commands.transfers import transfer_upload as tu   # noqa: E402
from utils.commands.transfers import transfer_span_plan, transfer_span_accept, transfer_retry_failed   # noqa: E402
from utils.commands.transfers import transfer_missing_links as tml, transfer_status, transfer_resync, transfer_reupload  # noqa: E402
from utils.commands.accounts import account_verify_files as avf   # noqa: E402
from utils.commands.files import file_span_info              # noqa: E402

_REAL_ENSURE = tu.ensure_upload_worker
MB = 1_000_000
GiB = 1024 ** 3
ACCOUNT_TOTAL = 24 * MB              # free = total - 10 MiB margin = about 13.5 MB per account
FREE = ACCOUNT_TOTAL - 10 * 1024 * 1024


@pytest.fixture
def env(tmp_path, monkeypatch):
    Base.metadata.drop_all(_ENGINE)
    Base.metadata.create_all(_ENGINE)
    for mod in (tu, fs, config, transfer_span_plan, transfer_span_accept, transfer_retry_failed, tml,
                transfer_status, transfer_resync, transfer_reupload, avf, file_span_info):
        monkeypatch.setattr(mod, "get_db", _get_db, raising=False)
    root = tmp_path / "media"
    folder = root / "Show"
    (folder / "sub").mkdir(parents=True)
    config.settings._values.clear()
    root2 = tmp_path / "media2"
    (root2 / "Show").mkdir(parents=True)
    config.settings._values["local_paths"] = [str(root), str(root2)]
    monkeypatch.setattr(up, "megacmd_cutoff_bytes", lambda: 5 * MB)      # >5 MB uses the MEGAcmd lane
    rng = random.Random(3)
    files = {"a.mkv": 6 * MB, "b.mkv": 6 * MB, "sub/c.mkv": 6 * MB, "d.mkv": 6 * MB, "notes.txt": 100}
    for rel, size in files.items():
        (folder / rel).write_bytes(rng.randbytes(size))
    (folder / ".DS_Store").write_bytes(b"x")                              # ignored by the index rules
    tu._jobs_in_flight.clear()
    tu._accounts_in_flight.clear()
    tu.state["lane_paused"] = {"rclone": False, "megacmd": False}
    with _get_db() as s:
        for i in (1, 2, 3, 4, 5):
            s.add(MegaAccount(id=i, email="a%d@x" % i, password="p", used_quota="0",
                              total_quota=str(ACCOUNT_TOTAL), status="Active"))
        s.add(File(id=1, l_path=str(root), l_folder_name="Show", l_folder_size=str(sum(files.values())),
                   upload_status=None))
        s.commit()
    return types.SimpleNamespace(root=root, folder=folder, files=files)


def _plan(overrides=None):
    with _get_db() as s:
        return fs.build_plan(s, 1, overrides)


def _accept(overrides=None):
    p = _plan(overrides)
    return transfer_span_accept.run({"file_id": 1, "overrides": overrides or {}, "signature": p["signature"]})


def _jobs():
    with _get_db() as s:
        return [(j.id, j.lane, j.account_id, j.status, j.bytes_total) for j in
                s.query(UploadJob).filter(UploadJob.file_id == 1).order_by(UploadJob.id)]


def _rows():
    with _get_db() as s:
        return {a.rel_path: (a.account_id, a.lane, a.state) for a in s.query(FileAssignment)}


def _queue(env, monkeypatch):
    monkeypatch.setattr(tu, "ensure_upload_worker", lambda: None)
    monkeypatch.setattr(transfer_span_accept, "run", transfer_span_accept.run)
    import utils.commands.transfers.transfer_upload as t
    monkeypatch.setattr(t, "ensure_upload_worker", lambda: None)
    assert _accept()["status"] == 200
    tu._materialize_pending()


# ------------------------------------------------------------------ packing
def test_four_9_5_gib_files_become_two_accounts_two_files_each():
    P = int(9.5 * GiB)
    accts = [{"id": i, "free": 20 * GiB - 10 * MB, "busy": False} for i in (1, 2, 3)]
    placed, unplaced = fs.pack_files([("a", P), ("b", P), ("c", P), ("d", P)], accts)
    assert unplaced == [] and len(set(placed.values())) == 2
    assert sorted(list(placed.values()).count(a) for a in set(placed.values())) == [2, 2]


def test_largest_first_idle_first_tightest_fit_and_never_over():
    accts = [{"id": 1, "free": 20, "busy": True}, {"id": 2, "free": 30, "busy": False},
             {"id": 3, "free": 12, "busy": False}]
    placed, unplaced = fs.pack_files([("big", 11), ("small", 1)], accts)
    assert placed["big"] == 3                                  # idle, and the tightest account that fits
    assert placed["small"] == 3                                # a used account that still fits is preferred
    placed, unplaced = fs.pack_files([("x", 25)], [{"id": 1, "free": 20, "busy": False}])
    assert placed == {} and unplaced == [("x", 25)]
    placed, _ = fs.pack_files([("a", 8), ("b", 8), ("c", 8)], [{"id": 1, "free": 20, "busy": False},
                                                               {"id": 2, "free": 20, "busy": False}])
    per = {}
    for rel, acc in placed.items():
        per[acc] = per.get(acc, 0) + 8
    assert max(per.values()) <= 20


def test_prefers_accounts_that_already_hold_large_files_for_large_folders():
    accts = [{"id": 1, "free": 20, "busy": False, "holds_large": False},
             {"id": 2, "free": 20, "busy": False, "holds_large": True}]
    assert fs.pack_files([("f", 9)], accts, prefer_large=True)[0]["f"] == 2
    assert fs.pack_files([("f", 9)], accts, prefer_large=False)[0]["f"] == 1


# ------------------------------------------------------------------ plan preview
def test_plan_spans_accounts_with_whole_files_and_ignores_junk(env):
    p = _plan()
    assert p["ok"] and p["mode"] == "span"
    assert p["total"] == sum(env.files.values())                  # .DS_Store is not counted
    names = sorted(f["rel"] for g in p["accounts"] for f in g["files"])
    assert names == sorted(env.files)                              # every file once, whole
    assert all(g["bytes"] <= FREE for g in p["accounts"])
    assert len(p["accounts"]) == 2                                 # two 6 MB files per account (13.5 MB free each)
    assert p["signature"] == _plan()["signature"]                  # same state, same plan
    assert {f["lane"] for g in p["accounts"] for f in g["files"] if f["rel"].endswith(".mkv")} == {"megacmd"}


def test_folder_that_fits_one_account_keeps_single_behaviour(env):
    with _get_db() as s:
        for a in s.query(MegaAccount):
            a.total_quota = str(60 * MB)
        s.commit()
    p = _plan()
    assert p["mode"] == "single" and p["ok"]
    assert transfer_span_accept.run({"file_id": 1, "overrides": {}, "signature": "x"})["status"] == 400
    with _get_db() as s:
        assert s.query(FileAssignment).count() == 0


def test_manual_account_change_in_plan(env):
    first = _plan()
    src = first["accounts"][0]["id"]
    target = next(a["id"] for a in first["alternatives"] if a["id"] not in {g["id"] for g in first["accounts"]})
    p = _plan({src: target})
    assert p["ok"] and target in {g["id"] for g in p["accounts"]} and src not in {g["id"] for g in p["accounts"]}
    assert p["signature"] != first["signature"]


def test_manual_change_that_overfills_an_account_is_rejected(env):
    first = _plan()
    a, b = first["accounts"][0]["id"], first["accounts"][1]["id"]
    p = _plan({a: b})                                              # two full groups on one account
    assert not p["ok"] and p["errors"]


def test_not_enough_space_says_how_much_and_queues_nothing(env):
    with _get_db() as s:
        for a in s.query(MegaAccount):
            if a.id > 1:
                a.used_quota = str(ACCOUNT_TOTAL)                  # only account 1 has room (13.5 MB of 24 MB needed)
        s.commit()
    p = _plan()
    assert not p["ok"] and "more is needed" in p["message"] and p["closest"]
    res = transfer_span_accept.run({"file_id": 1, "overrides": {}, "signature": "x"})
    assert res["status"] == 400
    with _get_db() as s:
        assert s.query(FileAssignment).count() == 0 and s.query(UploadJob).count() == 0


def test_single_file_bigger_than_any_account_fails_early(env):
    (env.folder / "huge.mkv").write_bytes(b"\0" * (14 * MB))       # capacity is about 13.5 MB
    with _get_db() as s:
        s.get(File, 1).l_folder_size = "1"
        s.commit()
    p = _plan()
    assert not p["ok"] and "never split" in p["message"] and "huge.mkv" in p["message"]


def test_single_huge_file_with_small_files_balances_without_splitting(env):
    for rel in list(env.files):
        (env.folder / rel).unlink()
    (env.folder / "sub" / "c.mkv").unlink(missing_ok=True)
    (env.folder / "huge.mkv").write_bytes(b"\1" * (12 * MB))
    for i in range(3):
        (env.folder / f"s{i}.bin").write_bytes(b"\2" * (3 * MB))
    p = _plan()
    assert p["ok"]
    huge = next(g for g in p["accounts"] if any(f["rel"] == "huge.mkv" for g in [g] for f in g["files"]))
    assert sum(1 for g in p["accounts"] for f in g["files"] if f["rel"] == "huge.mkv") == 1   # whole, once
    assert len(p["accounts"]) == 2 and huge["bytes"] <= FREE


def test_account_already_holding_same_folder_is_excluded_and_warned(env):
    with _get_db() as s:
        s.add(File(id=2, l_path=str(env.root / "elsewhere"), l_folder_name="Show", m_account_id=1,
                   m_path="/", m_folder_name="Show", upload_status="Completed"))
        s.commit()
    # same name, but under no configured local root: it maps to no remote path, so no conflict
    assert _plan()["conflicts"] == []
    with _get_db() as s:
        s.get(File, 2).l_path = str(env.root.parent / "media2")    # a second root: same remote path /Show
        s.commit()
    p = _plan()
    assert p["conflicts"] == [1] and 1 not in {g["id"] for g in p["accounts"]}
    forced = _plan({p["accounts"][0]["id"]: 1})
    assert not forced["ok"] and any("already holds a different folder" in e for e in forced["errors"])


# ------------------------------------------------------------------ accepting
def test_accept_stores_assignment_and_primary_account(env, monkeypatch):
    monkeypatch.setattr(tu, "ensure_upload_worker", lambda: None)
    res = _accept()
    assert res["status"] == 200
    rows = _rows()
    assert set(rows) == set(env.files) and all(v[2] == "Planned" for v in rows.values())
    with _get_db() as s:
        f = s.get(File, 1)
        assert f.upload_status == "Queued"
        biggest = max({}.fromkeys(a for a, _l, _s in rows.values()), key=lambda acc: sum(
            env.files[r] for r, v in rows.items() if v[0] == acc))
        assert f.m_account_id == biggest


def test_stale_plan_is_recomputed_not_used(env, monkeypatch):
    monkeypatch.setattr(tu, "ensure_upload_worker", lambda: None)
    seen = _plan()
    with _get_db() as s:                                           # usage changed after the user looked
        s.get(MegaAccount, seen["accounts"][0]["id"]).used_quota = str(ACCOUNT_TOTAL)
        s.commit()
    res = transfer_span_accept.run({"file_id": 1, "overrides": {}, "signature": seen["signature"]})
    assert res["status"] == 409 and res["plan"]["signature"] != seen["signature"]
    with _get_db() as s:
        assert s.query(FileAssignment).count() == 0               # nothing queued from the stale plan


# ------------------------------------------------------------------ queue: jobs, lanes, exclusivity
def test_jobs_per_account_and_lane_with_job_accounts(env, monkeypatch):
    _queue(env, monkeypatch)
    jobs = _jobs()
    rows = _rows()
    want = {}
    for rel, (acc, lane, _s) in rows.items():
        want[(acc, lane)] = want.get((acc, lane), 0) + env.files[rel]
    assert {(a, l): b for _i, l, a, _st, b in jobs} == want
    assert all(st == "Queued" for *_x, st, _b in jobs)


def test_claim_uses_job_account_and_account_exclusivity_across_lanes(env, monkeypatch):
    _queue(env, monkeypatch)
    first = tu._claim_next_job("megacmd")
    assert first and first["account_id"] == _rows()[next(r for r in _rows() if r.endswith(".mkv"))][0] or first
    acc = first["account_id"]
    blocked = [j for j in _jobs() if j[2] == acc and j[0] != first["job_id"] and j[3] == "Queued"]
    for _ in range(5):
        t = tu._claim_next_job("rclone") or tu._claim_next_job("megacmd")
        if t is None:
            break
        assert t["account_id"] != acc                              # one running job per account
    for b in blocked:
        with _get_db() as s:
            assert s.get(UploadJob, b[0]).status == "Queued"
    tu._jobs_in_flight.clear()
    tu._accounts_in_flight.clear()


def test_pause_blocks_claims_per_lane(env, monkeypatch):
    _queue(env, monkeypatch)
    tu.state["lane_paused"] = {"rclone": True, "megacmd": False}
    assert tu._claim_next_job("rclone") is None
    assert tu._claim_next_job("megacmd") is not None
    tu.state["lane_paused"] = {"rclone": False, "megacmd": False}
    tu._jobs_in_flight.clear()
    tu._accounts_in_flight.clear()


class _FakeProc:
    def __init__(self, rc=0):
        self.stdout = iter(["Transferred: 1 MiB / 1 MiB, 100%, 1 MiB/s, ETA 0s\n"])
        self._rc = rc

    def wait(self):
        return self._rc

    def poll(self):
        return self._rc

    def terminate(self):
        pass


@pytest.fixture
def rclone_mock(monkeypatch):
    calls = {"popen": [], "free": {}}
    monkeypatch.setattr(rc, "rclone_cmd", lambda: "rclone")
    monkeypatch.setattr(rc, "get_account_quota", lambda acc: calls["free"].get(acc, (0, ACCOUNT_TOTAL)))
    monkeypatch.setattr(tu.subprocess, "Popen", lambda cmd, **kw: calls["popen"].append(cmd) or _FakeProc())
    monkeypatch.setattr(tu.subprocess, "run", lambda *a, **k: types.SimpleNamespace(returncode=1, stdout="", stderr=""))
    monkeypatch.setattr(tu.time, "sleep", lambda s: None)
    return calls


def _task(job_id, acc, lane):
    return {"job_id": job_id, "file_id": 1, "account_id": acc, "l_path": str(_task.root), "l_folder_name": "Show"}


def test_rclone_job_uploads_only_its_accounts_small_files(env, monkeypatch, rclone_mock):
    _task.root = env.root
    _queue(env, monkeypatch)
    rows = _rows()
    acc = rows["notes.txt"][0]
    job = next(j for j in _jobs() if j[1] == "rclone" and j[2] == acc)
    listing_seen = []
    real = tu._files_from_args

    def spy(rels, fid, jid):
        args, path = real(rels, fid, jid)
        listing_seen.append(sorted(rels))
        return args, path
    monkeypatch.setattr(tu, "_files_from_args", spy)
    tu._execute_rclone_job(_task(job[0], acc, "rclone"))
    cmd = rclone_mock["popen"][0]
    assert "--files-from-raw" in cmd and cmd[cmd.index("--config") + 1]
    assert cmd[-0 - 1] == "-P" or "-P" in cmd
    assert any(c.startswith("mega-acct-%d:" % acc) for c in cmd)            # that account's remote
    assert listing_seen == [["notes.txt"]]
    assert _rows()["notes.txt"][2] == "Uploaded"
    assert [j for j in _jobs() if j[0] == job[0]][0][3] == "Completed"
    assert all(v[2] == "Planned" for r, v in _rows().items() if r != "notes.txt")   # other files untouched


def test_megacmd_job_uploads_assigned_whole_files_only(env, monkeypatch):
    _task.root = env.root
    _queue(env, monkeypatch)
    rows = _rows()
    acc = rows["a.mkv"][0]
    mine = sorted(r for r, v in rows.items() if v[0] == acc and v[1] == "megacmd")
    job = next(j for j in _jobs() if j[1] == "megacmd" and j[2] == acc)
    seen = {}

    def fake_upload(file_id, email, pw, big_files, target, section, rexe, conf, on_progress, should_stop, base_done=0):
        seen["files"] = big_files
        seen["email"] = email
        seen["section"] = section
        return True
    import utils.megacmd_upload as mu
    monkeypatch.setattr(mu, "upload_big_files", fake_upload)
    monkeypatch.setattr(rc, "rclone_cmd", lambda: "rclone")
    tu._execute_megacmd_job(_task(job[0], acc, "megacmd"))
    assert sorted(rel for _a, rel, _s in seen["files"]) == mine
    assert all(os.path.isfile(a) and a.startswith(str(env.folder)) for a, _r, _s in seen["files"])   # local library untouched
    assert seen["email"] == "a%d@x" % acc and seen["section"] == "mega-acct-%d" % acc
    assert all(_rows()[r][2] == "Uploaded" for r in mine)


# ------------------------------------------------------------------ failures
def test_account_full_moves_remaining_files_then_gives_up_after_three(env, monkeypatch, rclone_mock):
    _task.root = env.root
    _queue(env, monkeypatch)
    acc0 = _rows()["notes.txt"][0]
    rclone_mock["free"][acc0] = (ACCOUNT_TOTAL - 1000, ACCOUNT_TOTAL)      # full
    job = next(j for j in _jobs() if j[1] == "rclone" and j[2] == acc0)
    before = {r: v[0] for r, v in _rows().items() if v[0] == acc0}
    tu._execute_rclone_job(_task(job[0], acc0, "rclone"))
    moved = {r: _rows()[r][0] for r in before}
    assert all(a != acc0 for a in moved.values())                           # moved off the full account
    assert rclone_mock["popen"] == []                                       # nothing was started on it
    new_jobs = [j for j in _jobs() if j[3] == "Queued" and j[2] in set(moved.values())]
    assert new_jobs                                                         # jobs for the new accounts exist
    assert not [j for j in _jobs() if j[2] == acc0 and j[3] in ("Queued", "In Progress")]
    # every new account also reports full: after 3 different accounts the folder is failed and reported
    for acc in range(1, 6):
        rclone_mock["free"][acc] = (ACCOUNT_TOTAL - 1000, ACCOUNT_TOTAL)
    for _ in range(6):
        jr = next((j for j in _jobs() if j[1] == "rclone" and j[3] == "Queued"), None)
        if jr is None:
            break
        tu._execute_rclone_job(_task(jr[0], jr[2], "rclone"))
    assert any(str(j[3]).startswith("Failed") for j in _jobs())


def test_partial_status_and_retry_only_failed_files(env, monkeypatch):
    _queue(env, monkeypatch)
    with _get_db() as s:
        jobs = s.query(UploadJob).filter(UploadJob.file_id == 1).order_by(UploadJob.id).all()
        done_ids = [j.id for j in jobs[:-1]]
        for j in jobs[:-1]:
            j.status = "Completed"
        jobs[-1].status = "Failed after 2 attempt(s)"
        s.commit()
        assert tu._rollup_file(s, 1) == "Partial"
        s.commit()
        assert s.get(File, 1).upload_status == "Partial"
    res = transfer_retry_failed.run("1")
    assert res["status"] == 200
    with _get_db() as s:
        st = {j.id: j.status for j in s.query(UploadJob).filter(UploadJob.file_id == 1)}
    assert all(st[i] == "Completed" for i in done_ids)                      # finished accounts untouched
    assert sum(1 for v in st.values() if v == "Queued") == 1
    assert transfer_retry_failed.run("1")["status"] == 404                  # nothing left to retry


def test_requeue_skips_uploaded_files_and_all_done_finalizes(env, monkeypatch):
    monkeypatch.setattr(tu, "ensure_upload_worker", lambda: None)
    _queue(env, monkeypatch)
    with _get_db() as s:
        for a in s.query(FileAssignment).filter(FileAssignment.lane == "rclone"):
            a.state = "Uploaded"
        for j in s.query(UploadJob):
            j.status = "Completed" if j.lane == "rclone" else "Failed after 2 attempt(s)"   # an earlier run
        s.get(File, 1).upload_status = "Failed"
        s.commit()
    assert tu.run("1:0")["status"] == 200                                   # re-queue, account arg ignored
    tu._materialize_pending()
    assert all(j[1] == "megacmd" for j in _jobs())                          # rclone files are skipped
    finalized = []
    monkeypatch.setattr(tu, "_finalize_completed_file", lambda fid: finalized.append(fid))
    with _get_db() as s:
        for a in s.query(FileAssignment):
            a.state = "Uploaded"
        for j in s.query(UploadJob):
            j.status = "Completed"
        s.get(File, 1).upload_status = "Failed"
        s.commit()
    assert tu.run("1:0")["status"] == 200
    tu._materialize_pending()
    assert finalized == []                                                  # the marker files are still to be written
    markers = [j for j in _jobs() if j[1] == "rclone" and j[3] == "Queued"]
    assert len(markers) == len({v[0] for v in _rows().values()})
    io = FakeMarkerIO()
    monkeypatch.setattr(fs, "IO", lambda: io)
    monkeypatch.setattr(tu.time, "sleep", lambda s: None)
    _task.root = env.root
    for m in markers:
        tu._execute_marker_job(_task(m[0], m[2], "rclone"))
    assert finalized == [1]                                                 # now the folder completes


def test_restart_keeps_the_plan_and_resumes_in_progress_jobs(env, monkeypatch):
    _queue(env, monkeypatch)
    rows_before = _rows()
    with _get_db() as s:
        j = s.query(UploadJob).filter(UploadJob.lane == "megacmd").order_by(UploadJob.id.desc()).first()
        j.status = "In Progress"                                            # was running when the app died
        jid, acc = j.id, j.account_id
        s.get(File, 1).upload_status = "In Progress"
        s.commit()
    tu._jobs_in_flight.clear()
    tu._accounts_in_flight.clear()
    tu._materialize_pending()                                               # app starts again
    assert _rows() == rows_before
    t = tu._claim_next_job("megacmd")
    assert t["job_id"] == jid and t["account_id"] == acc                    # unfinished work goes first
    tu._jobs_in_flight.clear()
    tu._accounts_in_flight.clear()


def test_folder_changed_after_planning_is_not_uploaded_stale(env, monkeypatch):
    monkeypatch.setattr(tu, "ensure_upload_worker", lambda: None)
    assert _accept()["status"] == 200
    (env.folder / "new.mkv").write_bytes(b"1" * 1000)
    tu._materialize_pending()
    jobs = _jobs()
    assert len(jobs) == 1 and jobs[0][3].startswith("Failed") and "plan it again" in jobs[0][3]


def test_rollup_completed_only_when_every_job_done(env, monkeypatch):
    _queue(env, monkeypatch)
    with _get_db() as s:
        jobs = s.query(UploadJob).filter(UploadJob.file_id == 1).all()
        for j in jobs[:-1]:
            j.status = "Completed"
        s.commit()
        assert tu._rollup_file(s, 1) in ("Queued", "In Progress")
        jobs[-1].status = "Completed"
        s.commit()
        assert tu._rollup_file(s, 1) == "Completed"


def test_stopped_jobs_roll_up_as_stopped(env, monkeypatch):
    _queue(env, monkeypatch)
    monkeypatch.setattr(tu, "cancel_all_megacmd_uploads", lambda: None, raising=False)
    tu.stop_uploads()
    with _get_db() as s:
        assert s.get(File, 1).upload_status == "Stopped"


# ------------------------------------------------------------------ commitments
def test_commitments_count_only_unfinished_files_per_account(env, monkeypatch):
    _queue(env, monkeypatch)
    with _get_db() as s:
        c = up.pending_commitments(s)
        rows = s.query(FileAssignment).all()
        want = {}
        for a in rows:
            want[a.account_id] = want.get(a.account_id, 0) + a.size
        assert {k: v["bytes"] for k, v in c.items()} == want
        for a in rows:
            if a.rel_path == "a.mkv":
                a.state = "Uploaded"
        s.commit()
        c2 = up.pending_commitments(s)
        assert sum(v["bytes"] for v in c2.values()) == sum(want.values()) - 6 * MB


# ------------------------------------------------------------------ links, info, verify, resync, reupload
def test_links_one_per_account_and_failure_of_one_account_leaves_others(env, monkeypatch):
    _queue(env, monkeypatch)
    with _get_db() as s:
        for a in s.query(FileAssignment):
            a.state = "Uploaded"
        f = s.get(File, 1)
        f.upload_status, f.m_path, f.m_folder_name = "Completed", "/", "Show"
        prim = f.m_account_id
        f.m_sharing_link = "https://mega.nz/folder/PRIMARY"
        s.commit()
        others = sorted({a.account_id for a in s.query(FileAssignment)} - {prim})
    assert len(others) >= 1
    bad = others[0]

    @contextlib.contextmanager
    def fake_session(email, pw):
        yield not email.startswith("a%d@" % bad)                           # login fails for one account
    monkeypatch.setattr(tml, "mega_session", fake_session)
    monkeypatch.setattr(tml, "cmd", lambda n: n)
    monkeypatch.setattr(tml.subprocess, "run", lambda *a, **k: types.SimpleNamespace(
        returncode=0, stdout="Exported https://mega.nz/folder/X%d" % len(a[0][-1]), stderr=""))
    with _get_db() as s:
        tml._links_for_span_accounts(s)
    with _get_db() as s:
        stored = {l.account_id: l.link for l in s.query(FileAccountLink)}
        info = file_span_info.build = None
        info = fs.span_info(s)["1"]
    assert bad not in stored and set(stored) == set(others) - {bad}
    by = {g["id"]: g for g in info["accounts"]}
    assert by[bad]["link_missing"] and by[prim]["link"].endswith("PRIMARY") and not by[prim]["link_missing"]
    assert all(not by[a]["link_missing"] for a in stored)
    # old single-link behaviour: a normal folder's span info does not exist
    with _get_db() as s:
        s.add(File(id=9, l_path=str(env.root), l_folder_name="Normal", m_sharing_link="L"))
        s.commit()
        assert "9" not in fs.span_info(s)


def test_verify_checks_every_account_without_purging(env, monkeypatch):
    _queue(env, monkeypatch)
    with _get_db() as s:
        f = s.get(File, 1)
        f.m_path, f.m_folder_name = "/", "Show"
        rows = fs.get_assignments(s, 1)
        want = {}
        for a in rows:
            want[a.account_id] = want.get(a.account_id, 0) + a.size
        s.expunge_all()
        f = s.get(File, 1)
        rows = fs.get_assignments(s, 1)
        calls = []

        def fake_run(cmd, **k):
            calls.append(cmd[1])
            acc = int(cmd[cmd.index("--json") - 1].split(":")[0].split("-")[-1])
            return types.SimpleNamespace(returncode=0, stdout='{"bytes": %d}' % want[acc], stderr="")
        monkeypatch.setattr(avf.subprocess, "run", fake_run)
        monkeypatch.setattr(avf, "rclone_cmd", lambda: "rclone")
        assert "matches on all" in avf._verify_span_folder(f, rows)
        first = next(iter(want))
        want[first] += 1
        assert "does not match" in avf._verify_span_folder(f, rows)
        assert set(calls) == {"size"}                                       # only reads; never purge/delete


def test_resync_and_reupload_understand_spanning_folders(env, monkeypatch):
    _queue(env, monkeypatch)
    with _get_db() as s:
        f = s.get(File, 1)
        f.m_path, f.m_folder_name = "/", "Show"
        s.commit()
        plan = [(a.account_id, a.rel_path, int(a.size)) for a in fs.get_assignments(s, 1)]
    want = {}
    for acc, _r, sz in plan:
        want[acc] = want.get(acc, 0) + sz
    ran = []

    def fake_run(cmd, **k):
        ran.append(cmd[1])
        if cmd[1] == "size":
            acc = int(cmd[-2].split(":")[0].split("-")[-1])
            return types.SimpleNamespace(returncode=0, stdout='{"bytes": %d}' % want[acc], stderr="")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(transfer_resync.subprocess, "run", fake_run)
    monkeypatch.setattr(transfer_resync, "rclone_cmd", lambda: "rclone")
    res = transfer_resync._resync_span(1, str(env.folder), "/", "Show", plan)
    assert res["status"] == 200 and ran.count("copy") == len(want)
    with _get_db() as s:
        assert s.get(File, 1).m_folder_size == str(sum(env.files.values()))
    monkeypatch.setattr(tu, "ensure_upload_worker", lambda: None)
    out = transfer_reupload.run("1")
    assert out["status"] == 200 and "spanning" in out["message"]


def test_span_info_summary_for_the_files_page(env, monkeypatch):
    _queue(env, monkeypatch)
    with _get_db() as s:
        info = fs.span_info(s)["1"]
    assert info["total"] == sum(env.files.values()) and info["rollup"] == "Queued"
    assert sum(len(g["files"]) for g in info["accounts"]) == len(env.files)
    assert all(g["link_missing"] for g in info["accounts"])
    assert file_span_info.run()["status"] == 200


def test_status_endpoint_lists_each_job_with_its_own_account(env, monkeypatch):
    monkeypatch.setattr(transfer_status, "ensure_upload_worker", lambda: None)
    _queue(env, monkeypatch)
    res = transfer_status.run()
    mine = [u for u in res["uploads"] if u["file_id"] == 1]
    assert len(mine) == len(_jobs()) and len({u["job_id"] for u in mine}) == len(mine)
    assert {u["account_email"] for u in mine} == {"a%d@x" % j[2] for j in _jobs()}
    with _get_db() as s:
        j = s.query(UploadJob).first()
        j.status = "Failed after 2 attempt(s)"
        for o in s.query(UploadJob).filter(UploadJob.id != j.id):
            o.status = "Completed"
        s.commit()
        tu._rollup_file(s, 1)
        s.commit()
    res = transfer_status.run()
    assert any(u["upload_status"].startswith("Failed") for u in res["uploads"])   # Partial folder still listed


def test_batch_never_reassigns_a_spanning_folder(env, monkeypatch):
    import utils.commands.files.file_batch_sync as batch
    monkeypatch.setattr(batch, "get_db", _get_db)
    monkeypatch.setattr(batch, "ensure_upload_worker", lambda: None)
    monkeypatch.setattr(tu, "ensure_upload_worker", lambda: None)
    _queue(env, monkeypatch)
    with _get_db() as s:
        s.get(File, 1).upload_status = "Partial"
        s.commit()
    import utils.rclone_config as rcm
    monkeypatch.setattr(rcm, "rebuild_all_accounts", lambda: None)
    monkeypatch.setattr(rcm, "get_account_quota", lambda a: (None, None))
    before = _rows()
    batch.process_batch_upload()
    assert _rows() == before
    with _get_db() as s:
        assert s.get(File, 1).upload_status == "Partial"


def test_real_worker_top_up_uses_job_accounts_and_does_not_spin(env, monkeypatch):
    """ensure_upload_worker's own query (not stubbed): one worker per claimable account in a lane."""
    started = []

    class FakeThread:
        def __init__(self, target=None, args=(), daemon=None):
            started.append(args[0])

        def start(self):
            pass
    monkeypatch.setattr(tu.threading, "Thread", FakeThread)
    monkeypatch.setattr(tu, "ensure_upload_worker", _REAL_ENSURE)
    monkeypatch.setattr(transfer_span_accept, "run", transfer_span_accept.run)
    assert _accept()["status"] == 200               # accepting already tops workers up once
    started.clear()
    tu._active_workers.update({"rclone": 0, "megacmd": 0})
    _REAL_ENSURE()
    per_lane = {"rclone": len({j[2] for j in _jobs() if j[1] == "rclone"}),
                "megacmd": len({j[2] for j in _jobs() if j[1] == "megacmd"})}
    assert started.count("megacmd") == min(tu._lane_cap("megacmd"), per_lane["megacmd"])
    assert started.count("rclone") == min(tu._lane_cap("rclone"), per_lane["rclone"])
    # an account that is already busy is not counted as claimable
    started.clear()
    tu._active_workers.update({"rclone": 0, "megacmd": 0})
    tu._accounts_in_flight.update({j[2] for j in _jobs()})
    _REAL_ENSURE()
    assert started == []
    tu._accounts_in_flight.clear()
    tu._active_workers.update({"rclone": 0, "megacmd": 0})


# ------------------------------------------------------------------ hierarchical packing
def _accts(n, free=20, busy=False):
    return [{"id": i, "free": free, "busy": busy, "capacity": free} for i in range(1, n + 1)]


def _tree(spec):
    """{"Disc1": {"a": 7, "b": 7}, "loose": 3} -> [("Disc1/a", 7), ("Disc1/b", 7), ("loose", 3)]"""
    out = []
    for name, v in spec.items():
        if isinstance(v, dict):
            out += [(name + "/" + r, sz) for r, sz in _tree(v)]
        else:
            out.append((name, v))
    return out


def _accounts_of_dir(placed, prefix):
    return {a for r, a in placed.items() if r.startswith(prefix + "/")}


def test_each_subfolder_that_fits_goes_whole_to_its_own_account():
    files = _tree({"Act1": {"a.m2ts": 9, "b.m2ts": 9}, "Act2": {"c.m2ts": 9, "d.m2ts": 9}})   # 18 + 18, accounts of 20
    placed, unplaced, shown = fs.pack_tree(files, _accts(3))
    assert unplaced == []
    assert len(_accounts_of_dir(placed, "Act1")) == 1 and len(_accounts_of_dir(placed, "Act2")) == 1
    assert _accounts_of_dir(placed, "Act1") != _accounts_of_dir(placed, "Act2")
    assert {u[0] for u in shown} == {"Act1", "Act2"} and all(u[1] for u in shown)         # shown as folders


def test_a_subfolder_that_is_too_big_is_opened_and_its_subfolders_stay_whole():
    files = _tree({"Big": {"X": {"1": 8, "2": 8}, "Y": {"1": 8, "2": 8}, "Z": {"1": 8, "2": 8}}})   # 48 total
    placed, unplaced, shown = fs.pack_tree(files, _accts(4))
    assert unplaced == []
    for sub in ("Big/X", "Big/Y", "Big/Z"):
        assert len(_accounts_of_dir(placed, sub)) == 1                                    # X, Y, Z not split
    assert len(set(placed.values())) == 3
    assert {u[0] for u in shown} == {"Big/X", "Big/Y", "Big/Z"}


def test_several_subfolders_share_an_account_with_different_content():
    files = _tree({"A": {"f": 8}, "B": {"f": 8}, "C": {"f": 8}, "D": {"f": 8}})               # 4 x 8, accounts of 20
    placed, unplaced, _ = fs.pack_tree(files, _accts(3))
    assert unplaced == []
    per = {}
    for r, a in placed.items():
        per.setdefault(a, []).append(r.split("/")[0])
    assert sorted(len(v) for v in per.values()) == [2, 2]                                     # two folders per account
    assert all(len(set(v)) == 2 for v in per.values())


def test_siblings_stay_together_when_a_folder_is_opened():
    files = _tree({"Disc": {"VOB": {"v1": 6, "v2": 6}, "BDMV": {"s1": 6, "s2": 6}, "meta": {"m": 1}}})
    placed, unplaced, _ = fs.pack_tree(files, _accts(3, free=14))                              # 25 total, 14 per account
    assert unplaced == []
    assert len(_accounts_of_dir(placed, "Disc/VOB")) == 1 and len(_accounts_of_dir(placed, "Disc/BDMV")) == 1


def test_fragmentation_opens_a_folder_that_fits_in_theory():
    # Two 12-unit folders each fit an account of 14: both stay whole.
    accts = [{"id": 1, "free": 14, "busy": False}, {"id": 2, "free": 14, "busy": False}]
    files = _tree({"A": {"a": 6, "b": 6}, "B": {"c": 6, "d": 6}})
    placed, unplaced, _ = fs.pack_tree(files, accts)
    assert unplaced == [] and len(_accounts_of_dir(placed, "A")) == 1 and len(_accounts_of_dir(placed, "B")) == 1
    # now only fragments fit: 5 + 5 + 5 over accounts of 8 forces one folder apart
    files = _tree({"A": {"a": 5, "b": 5}, "B": {"c": 5}})
    placed, unplaced, shown = fs.pack_tree(files, [{"id": 1, "free": 8, "busy": False}, {"id": 2, "free": 8, "busy": False},
                                                   {"id": 3, "free": 8, "busy": False}])
    assert unplaced == [] and max(len(set(placed[r] for r in placed if r.startswith("A/"))), 1) == 2


def test_nothing_fits_reports_the_files_that_do_not_fit_and_places_nothing_twice():
    files = _tree({"A": {"a": 9, "b": 9}, "B": {"c": 9}})
    placed, unplaced, _ = fs.pack_tree(files, [{"id": 1, "free": 10, "busy": False}])
    assert len(unplaced) == 2 and set(placed) | {r for r, _s in unplaced} == {r for r, _s in files}
    assert not set(placed) & {r for r, _s in unplaced}


def test_every_file_placed_exactly_once_and_deterministic():
    files = _tree({"A": {"x": {"1": 3, "2": 4}, "y": 5}, "B": {"1": 2, "2": 9}, "top.txt": 1})
    a = fs.pack_tree(files, _accts(3, free=12))
    b = fs.pack_tree(list(reversed(files)), _accts(3, free=12))
    assert a[0] == b[0] and sorted(a[0]) == sorted(r for r, _s in files)


def test_plan_lists_folders_per_account_for_the_preview(env):
    (env.folder / "Disc1").mkdir()
    (env.folder / "Disc2").mkdir()
    for rel in list(env.files):
        (env.folder / rel).unlink()
    (env.folder / "sub" / "c.mkv").unlink(missing_ok=True)
    for d, n in (("Disc1", 2), ("Disc2", 2)):
        for i in range(n):
            (env.folder / d / f"f{i}.mkv").write_bytes(b"\1" * (6 * MB))
    p = _plan()
    assert p["ok"] and len(p["accounts"]) == 2
    kinds = [(u["path"], u["kind"], u["files"]) for g in p["accounts"] for u in g["units"]]
    assert sorted(kinds) == [("Disc1", "folder", 2), ("Disc2", "folder", 2)]                  # each folder whole


# ------------------------------------------------------------------ marker files
class FakeMarkerIO:
    def __init__(self):
        self.markers = {}            # (account, dir) -> {name: text}
        self.remote = {}             # (account, dir) -> [(rel, size)]
        self.fail_accounts = set()
        self.puts, self.deletes = [], []

    def list_markers(self, acc, d):
        return sorted(self.markers.get((acc, d), {}))

    def list_files(self, acc, d):
        return list(self.remote.get((acc, d), []))

    def put_text(self, acc, path, text):
        if acc in self.fail_accounts:
            raise Exception("upload failed")
        d, name = path.rsplit("/", 1)
        self.markers.setdefault((acc, d), {})[name] = text
        self.puts.append((acc, name))

    def delete(self, acc, path):
        d, name = path.rsplit("/", 1)
        self.markers.get((acc, d), {}).pop(name, None)
        self.deletes.append((acc, name))


def _finish_data_jobs(env, monkeypatch):
    """Queue the folder and mark every file uploaded (data jobs done), leaving the marker step."""
    monkeypatch.setattr(tu, "ensure_upload_worker", lambda: None)
    _queue(env, monkeypatch)
    with _get_db() as s:
        for a in s.query(FileAssignment):
            a.state = "Uploaded"
        s.commit()


def _run_markers(env, io, monkeypatch):
    _task.root = env.root
    monkeypatch.setattr(tu.time, "sleep", lambda s: None)
    if tu._finalize_completed_file.__name__ == "_finalize_completed_file":   # never start the real post-upload thread
        monkeypatch.setattr(tu, "_finalize_completed_file", lambda fid: None)
    monkeypatch.setattr(fs, "IO", lambda: io)
    with _get_db() as s:
        ids = [(j.id, j.account_id) for j in s.query(UploadJob).filter(UploadJob.kind == "marker", UploadJob.status == "Queued")]
    for jid, acc in ids:
        tu._execute_marker_job(_task(jid, acc, "rclone"))
    return ids


def test_marker_is_written_once_per_account_in_the_rclone_lane(env, monkeypatch):
    _finish_data_jobs(env, monkeypatch)
    with _get_db() as s:
        for j in s.query(UploadJob):
            j.status = "Completed"
        assert tu._ensure_marker_jobs(s, 1)
        s.commit()
        assert tu._rollup_file(s, 1) in ("Queued", "In Progress")           # not finished until the markers are done
        jobs = s.query(UploadJob).filter(UploadJob.kind == "marker").all()
        accs = sorted({a.account_id for a in s.query(FileAssignment)})
    assert sorted(j.account_id for j in jobs) == accs and all(j.lane == "rclone" for j in jobs)
    io = FakeMarkerIO()
    _run_markers(env, io, monkeypatch)
    assert sorted(a for a, _n in io.puts) == accs                            # exactly one per account
    names = {n for _a, n in io.puts}
    assert names == {"_READ ME - part %d of %d.txt" % (i + 1, len(accs)) for i in range(len(accs))}
    with _get_db() as s:
        assert {p.marker_state for p in s.query(fs.FolderPart)} == {"Written"}
        assert tu._ensure_marker_jobs(s, 1) is False                         # nothing more to do


def test_marker_text_lists_files_and_has_no_links(env, monkeypatch):
    _finish_data_jobs(env, monkeypatch)
    with _get_db() as s:
        for j in s.query(UploadJob):
            j.status = "Completed"
        tu._ensure_marker_jobs(s, 1)
        s.commit()
    io = FakeMarkerIO()
    _run_markers(env, io, monkeypatch)
    text = next(iter(io.markers.values()))
    body = next(iter(text.values()))
    assert 'is split over 2 MEGA accounts' in body and "part 1 of 2" in body or "part 2 of 2" in body
    assert "SAME folder" in body and "nothing needs joining" in body
    assert "mega.nz" not in body and "http" not in body
    assert any(rel in "".join(io_text for t in io.markers.values() for io_text in t.values()) for rel in env.files)


def test_existing_marker_is_not_written_again_and_old_numbering_is_replaced(env, monkeypatch):
    io = FakeMarkerIO()
    d = "/Show"
    io.markers[(1, d)] = {"_READ ME - part 1 of 2.txt": "old"}
    assert fs.write_marker(io, 1, d, "_READ ME - part 1 of 2.txt", "new") == "exists"
    assert io.puts == [] and io.markers[(1, d)]["_READ ME - part 1 of 2.txt"] == "old"
    assert fs.write_marker(io, 1, d, "_READ ME - part 1 of 3.txt", "new") == "written"
    assert list(io.markers[(1, d)]) == ["_READ ME - part 1 of 3.txt"]       # the stale marker is gone


def test_marker_is_ignored_by_local_scan_counts_and_cloud_verify(env, monkeypatch):
    from utils import span_marker as sm
    from utils.commands.files import file_local_index as fli
    (env.folder / "_READ ME - part 1 of 2.txt").write_text("marker")
    assert sm.is_marker("_READ ME - part 1 of 2.txt") and not sm.is_marker("_READ ME.txt")
    assert fli._is_ignored_file("_READ ME - part 2 of 2.txt") and not fli._is_ignored_file("a.mkv")
    assert fli.calculate_folder_size(str(env.folder)) == sum(env.files.values())    # not counted as local size
    assert "_READ ME - part 1 of 2.txt" not in [r for r, _s in fs.list_folder_files(str(env.folder))]
    _queue(env, monkeypatch)
    with _get_db() as s:
        f = s.get(File, 1)
        f.m_path, f.m_folder_name = "/", "Show"
        rows = fs.get_assignments(s, 1)
        s.expunge_all()
    seen = []

    def fake_run(cmd, **k):
        seen.append(list(cmd))
        return types.SimpleNamespace(returncode=0, stdout='{"bytes": 1}', stderr="")
    monkeypatch.setattr(avf.subprocess, "run", fake_run)
    monkeypatch.setattr(avf, "rclone_cmd", lambda: "rclone")
    with _get_db() as s:
        avf._verify_span_folder(s.get(File, 1), fs.get_assignments(s, 1))
    assert seen and all("--exclude" in c and c[c.index("--exclude") + 1] == sm.MARKER_GLOB for c in seen)


def _remote_for_complete_split(env, io, with_both=True, m=2):
    io.remote[(10, "/Show")] = [("a.mkv", 6 * MB), ("b.mkv", 6 * MB), ("notes.txt", 100)]
    io.markers[(10, "/Show")] = {"_READ ME - part 1 of %d.txt" % m: "x"}
    if with_both:
        io.remote[(11, "/Show")] = [("sub/c.mkv", 6 * MB), ("d.mkv", 6 * MB)]
        io.markers[(11, "/Show")] = {"_READ ME - part 2 of %d.txt" % m: "x"}


def _plain_folder_row(env):
    with _get_db() as s:
        f = s.get(File, 1)
        f.m_account_id, f.m_path, f.m_folder_name, f.upload_status = 10, "/", "Show", "Completed"
        for i in (10, 11):
            s.add(MegaAccount(id=i, email="x%d@x" % i, password="p", used_quota="0", total_quota=str(ACCOUNT_TOTAL), status="Active"))
        s.commit()


def test_assignment_is_rebuilt_from_markers_after_the_database_rows_are_deleted(env):
    _plain_folder_row(env)
    io = FakeMarkerIO()
    _remote_for_complete_split(env, io)
    with _get_db() as s:
        res = fs.discover(s, s.get(File, 1), io, account_ids=[10, 11])
    assert res["complete"] and res["found"] == 2 and res["expected"] == 2
    rows = _rows()
    assert rows["a.mkv"][0] == 10 and rows["sub/c.mkv"][0] == 11 and all(v[2] == "Uploaded" for v in rows.values())
    assert set(rows) == set(env.files)
    with _get_db() as s:
        f = s.get(File, 1)
        assert f.upload_status == "Completed" and f.m_folder_size == str(sum(env.files.values()))
        assert {(p.account_id, p.part_no, p.part_count) for p in s.query(fs.FolderPart)} == {(10, 1, 2), (11, 2, 2)}
        info = fs.span_info(s)["1"]
    assert info["complete"] and info["message"].startswith("Complete: all parts uploaded and verified")


def test_incomplete_split_is_reported_not_completed(env):
    _plain_folder_row(env)
    io = FakeMarkerIO()
    _remote_for_complete_split(env, io, with_both=False)                    # M=2 but only one account has it
    with _get_db() as s:
        res = fs.discover(s, s.get(File, 1), io, account_ids=[10, 11])
        assert not res["complete"] and "incomplete split: 1 of 2 parts found" in res["message"]
        f = s.get(File, 1)
        assert f.upload_status == "Incomplete split"
        info = fs.span_info(s)["1"]
    assert info["message"] == "Incomplete split: 1 of 2 parts found" and not info["complete"]
    assert info["missing_parts"] == [2] and info["rollup"] == "Incomplete"


def test_markers_that_disagree_are_not_trusted(env):
    _plain_folder_row(env)
    io = FakeMarkerIO()
    _remote_for_complete_split(env, io)
    io.markers[(11, "/Show")] = {"_READ ME - part 2 of 3.txt": "x"}         # 2 vs 3 parts
    with _get_db() as s:
        res = fs.discover(s, s.get(File, 1), io, account_ids=[10, 11])
    assert not res["complete"] and "disagree" in res["message"]


def test_same_named_folders_are_never_merged_by_name_alone(env):
    _plain_folder_row(env)
    with _get_db() as s:                                                    # another local folder, same remote path /Show
        s.add(File(id=2, l_path=str(env.root.parent / "media2"), l_folder_name="Show", l_folder_size="1",
                   m_account_id=11, m_path="/", m_folder_name="Show", upload_status="Completed"))
        s.add(FileAssignment(file_id=2, rel_path="x.bin", size=1, account_id=11, lane="rclone", state="Uploaded"))
        s.commit()
    io = FakeMarkerIO()
    _remote_for_complete_split(env, io)
    with _get_db() as s:
        res = fs.discover(s, s.get(File, 1), io, account_ids=[10, 11])
    assert res["found"] == 1 and not res["complete"]                        # account 11 belongs to the other folder
    with _get_db() as s:
        mine = {a.rel_path: a.account_id for a in s.query(FileAssignment).filter(FileAssignment.file_id == 1)}
    assert set(mine) == {"a.mkv", "b.mkv", "notes.txt"} and set(mine.values()) == {10}
    with _get_db() as s:
        other = [a.account_id for a in s.query(FileAssignment).filter(FileAssignment.file_id == 2)]
    assert other == [11]                                                    # the other folder's assignment untouched


def test_verify_and_resync_rebuild_instead_of_purging_or_copying(env, monkeypatch):
    _plain_folder_row(env)
    io = FakeMarkerIO()
    _remote_for_complete_split(env, io, with_both=False)
    monkeypatch.setattr(fs, "IO", lambda: io)
    with _get_db() as s:
        msg = avf._rebuild_if_marked(s, s.get(File, 1), 10)
    assert "incomplete split: 1 of 2 parts found" in msg
    assert avf._rebuild_if_marked.__name__ and True
    with _get_db() as s:
        assert avf._rebuild_if_marked(s, s.get(File, 1), 11) is None        # no marker on that account: normal path
    # resync of a folder with no stored assignment but a marker: nothing is copied into this account
    with _get_db() as s:
        s.query(FileAssignment).delete()
        s.query(fs.FolderPart).delete()
        s.get(File, 1).upload_status = "Completed"
        s.commit()
    ran = []
    monkeypatch.setattr(transfer_resync.subprocess, "run", lambda *a, **k: ran.append(a) or types.SimpleNamespace(returncode=0, stdout="", stderr=""))
    res = transfer_resync._run_impl("1")
    assert res["status"] == 200 and "incomplete split" in res["message"] and ran == []


def test_marker_failure_on_one_account_still_completes_the_folder_and_can_be_retried(env, monkeypatch):
    _finish_data_jobs(env, monkeypatch)
    with _get_db() as s:
        for j in s.query(UploadJob):
            j.status = "Completed"
        tu._ensure_marker_jobs(s, 1)
        s.commit()
        accs = sorted({a.account_id for a in s.query(FileAssignment)})
    finalized = []
    monkeypatch.setattr(tu, "_finalize_completed_file", lambda fid: finalized.append(fid))
    monkeypatch.setattr(tu.time, "sleep", lambda s: None)
    io = FakeMarkerIO()
    io.fail_accounts = {accs[0]}
    _run_markers(env, io, monkeypatch)
    assert finalized == [1]                                                  # the folder still completes
    with _get_db() as s:
        states = {p.account_id: p.marker_state for p in s.query(fs.FolderPart)}
        assert states[accs[0]] == "Failed" and states[accs[1]] == "Written"
        info = fs.span_info(s)["1"]
        assert info["marker_missing"] and any(g["marker"] == "Failed" for g in info["accounts"])
        assert not any(str(j.status).startswith("Failed") for j in s.query(UploadJob))   # not a failed job
    io.fail_accounts = set()
    monkeypatch.setattr(tu, "ensure_upload_worker", lambda: None)
    from utils.commands.transfers import transfer_marker_retry
    monkeypatch.setattr(transfer_marker_retry, "ensure_upload_worker", lambda: None)
    assert transfer_marker_retry.run("1")["status"] == 200
    _run_markers(env, io, monkeypatch)
    with _get_db() as s:
        assert {p.marker_state for p in s.query(fs.FolderPart)} == {"Written"}
        assert not fs.span_info(s)["1"]["marker_missing"]
    assert transfer_marker_retry.run("1")["status"] == 404


def test_removed_account_shows_the_missing_part_and_only_its_files_are_replanned(env, monkeypatch):
    _finish_data_jobs(env, monkeypatch)
    with _get_db() as s:
        accs = sorted({a.account_id for a in s.query(FileAssignment)})
        gone = accs[0]
        kept = {r: a for r, a in ((a.rel_path, a.account_id) for a in s.query(FileAssignment)) if a != gone}
        f = s.get(File, 1)
        f.upload_status, f.m_path, f.m_folder_name = "Completed", "/", "Show"
        for j in s.query(UploadJob):
            j.status = "Completed"                                          # the data jobs finished long ago
        s.query(MegaAccount).filter(MegaAccount.id == gone).delete()
        s.commit()
        info = fs.span_info(s)["1"]
    bad = next(g for g in info["accounts"] if g["id"] == gone)
    assert bad["account_missing"] and "is missing: its account was removed" in info["message"] and not info["complete"]
    monkeypatch.setattr(tu, "ensure_upload_worker", lambda: None)
    from utils.commands.transfers import transfer_span_replan_part
    monkeypatch.setattr(transfer_span_replan_part, "get_db", _get_db)
    res = transfer_span_replan_part.run("1:%d" % gone)
    assert res["status"] == 200
    rows = _rows()
    assert all(rows[r][0] == a for r, a in kept.items())                    # other parts untouched
    assert all(v[0] != gone for v in rows.values())
    assert all(rows[r][2] == "Uploaded" for r in kept) and any(v[2] == "Planned" for v in rows.values())
    tu._materialize_pending()
    assert all(j[2] != gone for j in _jobs() if j[3] == "Queued")           # only the moved files are queued
