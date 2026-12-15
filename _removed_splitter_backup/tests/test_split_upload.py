"""Mock tests for Stage 2 (split uploads). No real MEGA, no real database.db: `database` is stubbed
with an in-memory SQLite engine before anything imports it."""
import contextlib
import os
import random
import sys
import types

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import models
from models import Base, File, FilePart, MegaAccount, UploadJob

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

from utils import split_upload as su            # noqa: E402
from utils import file_splitter as fsp          # noqa: E402
from utils import upload_planning as up         # noqa: E402
from utils.commands.transfers import transfer_upload as tu   # noqa: E402
from utils import config                        # noqa: E402

PS = 1_000_000
GiB = 1024 ** 3


class FakeIO:
    def __init__(self, free=100 * GiB):
        self.remote = {}                 # (account, path) -> size
        self.free = {}                   # account -> free bytes
        self.default_free = free
        self.puts, self.copies = [], []
        self.login_ok = True
        self.put_error = None
        self.land = True

    def remote_size(self, account_id, path):
        return self.remote.get((account_id, path))

    def quota_free(self, account_id):
        return self.free.get(account_id, self.default_free)

    def megacmd_put(self, file_id, email, pw, staged, rel, size, root, account_id, prog, stop):
        if self.put_error:
            raise Exception(self.put_error)
        if not self.login_ok:
            return False
        assert os.path.getsize(staged) == size
        self.puts.append((account_id, rel))
        if self.land:
            self.remote[(account_id, "/" + root.strip("/") + "/" + rel)] = size
        return True

    def rclone_copyto(self, account_id, local, remote):
        self.copies.append((account_id, os.path.basename(local), remote))
        self.remote[(account_id, remote)] = os.path.getsize(local)


@pytest.fixture
def env(tmp_path, monkeypatch):
    Base.metadata.drop_all(_ENGINE)
    Base.metadata.create_all(_ENGINE)
    for mod in (tu, su, config):
        monkeypatch.setattr(mod, "get_db", _get_db, raising=False)
    root = tmp_path / "media"
    folder = root / "Show"
    folder.mkdir(parents=True)
    stage = tmp_path / "stage"
    config.settings._values.clear()
    config.settings._values.update({
        "local_paths": [str(root)], "split_staging_dir": str(stage),
        "split_threshold_bytes": 2_000_000, "split_part_bytes": PS})
    monkeypatch.setattr(su, "_SLEEP", lambda s: None)
    monkeypatch.setattr(su, "_planning", set())
    tu._jobs_in_flight.clear()
    tu._accounts_in_flight.clear()
    tu.state["lane_paused"] = {"rclone": False, "megacmd": False}
    big = folder / "Movie.mkv"
    big.write_bytes(random.Random(7).randbytes(2_500_123))     # 3 parts
    (folder / "notes.txt").write_text("hi")
    with _get_db() as s:
        for i in (1, 2, 3, 4):
            s.add(MegaAccount(id=i, email="a%d@x" % i, password="p", used_quota="0",
                              total_quota=str(20 * GiB), status="Active"))
        s.add(File(id=1, l_path=str(root), l_folder_name="Show", l_folder_size="2500125",
                   l_largest_file_size="2500123", m_account_id=1, upload_status="Queued"))
        s.commit()
    return types.SimpleNamespace(folder=folder, stage=stage, tmp=tmp_path, big=big)


def _plan(env):
    with _get_db() as s:
        s.add(UploadJob(id=50, file_id=1, lane="megacmd", status="In Progress", kind="plan", bytes_total=2500123))
        s.commit()
    su.plan_and_create_jobs(1, 50)


def _tasks():
    with _get_db() as s:
        out = []
        f = s.get(File, 1)
        for j in s.query(UploadJob).filter(UploadJob.kind == "part").order_by(UploadJob.id).all():
            out.append({"job_id": j.id, "file_id": 1, "account_id": j.account_id or f.m_account_id,
                        "l_path": f.l_path, "l_folder_name": f.l_folder_name, "kind": "part",
                        "part_id": j.part_id, "rel_path": j.rel_path})
        return out


def _status(job_id):
    with _get_db() as s:
        return s.get(UploadJob, job_id).status


# ---------------------------------------------------------------- pure helpers
def test_allocate_two_parts_per_account_and_idle_first():
    P = int(9.5 * GiB)
    accts = [{"id": 1, "free": 20 * GiB, "busy": False}, {"id": 2, "free": 20 * GiB, "busy": True},
             {"id": 3, "free": 20 * GiB, "busy": False}]
    assert up.allocate_parts([P, P, P], accts) == [1, 1, 3]
    assert up.allocate_parts([P, P], [{"id": 1, "free": 5 * GiB, "busy": False}]) == [None, None]
    # never over an account's free space
    assert up.allocate_parts([P, P], [{"id": 1, "free": P + 1, "busy": False}]) == [1, None]
    # the folder's own account is the last choice
    assert up.allocate_parts([P], [{"id": 1, "free": 20 * GiB, "busy": False, "avoid": True},
                                   {"id": 2, "free": 20 * GiB, "busy": False}]) == [2]


def test_boundaries(tmp_path):
    t = 1000
    (tmp_path / "at").write_bytes(b"x" * t)
    (tmp_path / "over").write_bytes(b"x" * (t + 1))
    assert fsp.find_split_candidates(str(tmp_path), t) == [("over", t + 1)]
    assert [p["size"] for p in fsp.plan_parts(19 * GiB + 1, int(9.5 * GiB))] == [int(9.5 * GiB)] * 2 + [1]
    assert len(fsp.plan_parts(19 * GiB, int(9.5 * GiB))) == 2


def test_exclude_args_escape_globs(tmp_path):
    args, tmp = su.rclone_split_args(str(tmp_path), {"a/[x]*?{y}.mkv"}, str(tmp_path / "t"))
    assert args[0] == "--exclude-from"
    assert open(tmp).read() == "/a/\\[x\\]\\*\\?\\{y\\}.mkv\n"
    (tmp_path / "keep.txt").write_text("k")
    args, tmp = su.rclone_split_args(str(tmp_path), {" odd.mkv"}, str(tmp_path / "t"))
    assert args[0] == "--files-from-raw" and "keep.txt" in open(tmp).read()


def test_staging_dir_refused_inside_monitored(env):
    config.settings._values["split_staging_dir"] = str(env.folder / "stage")
    with pytest.raises(su.StagingError):
        su.staging_dir()


# ---------------------------------------------------------------- planning
def test_planning_creates_part_jobs_with_accounts(env):
    _plan(env)
    with _get_db() as s:
        rows = s.query(FilePart).order_by(FilePart.part_no).all()
        assert [r.part_name for r in rows] == ["Movie.mkv.part001", "Movie.mkv.part002", "Movie.mkv.part003"]
        assert len({r.account_id for r in rows}) == 1             # all three fit one account: fewest accounts
        assert 1 not in {r.account_id for r in rows}                  # folder account avoided
        jobs = s.query(UploadJob).filter(UploadJob.kind == "part").all()
        assert len(jobs) == 3 and all(j.account_id for j in jobs)
        assert s.get(UploadJob, 50).status == "Completed"
        assert rows[0].remote_path.endswith("/Show/Movie.mkv.part001")


def test_changed_source_after_assignment_is_refused(env):
    _plan(env)
    os.utime(env.big, ns=(10 ** 9, 10 ** 9))
    with _get_db() as s:
        s.query(UploadJob).delete()
        s.add(UploadJob(id=60, file_id=1, lane="megacmd", status="In Progress", kind="plan"))
        s.commit()
    su.plan_and_create_jobs(1, 60)
    assert _status(60).startswith("Failed:")


def test_bad_name_fails_early(env, monkeypatch):
    # a '|' cannot exist as a file name on Windows, so hand the planner such a candidate directly
    monkeypatch.setattr(su, "folder_split_candidates", lambda f: [("a|b.mkv", 2_100_000)])
    with _get_db() as s:
        s.add(UploadJob(id=61, file_id=1, lane="megacmd", status="In Progress", kind="plan"))
        s.commit()
    su.plan_and_create_jobs(1, 61)
    assert _status(61).startswith("Failed:")
    with _get_db() as s:
        assert s.query(UploadJob).filter(UploadJob.kind == "part").count() == 0


def test_not_enough_accounts(env):
    with _get_db() as s:
        for a in s.query(MegaAccount):
            a.used_quota = str(20 * GiB - 1_500_000)
        s.commit()
    _plan(env)
    assert _status(50).startswith("Failed:")


# ---------------------------------------------------------------- part jobs
def test_all_parts_upload_then_join_files_per_account(env):
    _plan(env)
    io = FakeIO()
    for t in _tasks():
        su.run_part_job(t, io)
    with _get_db() as s:
        rows = s.query(FilePart).all()
        assert {r.state for r in rows} == {"Uploaded"}
        joins = s.query(UploadJob).filter(UploadJob.kind == "join").all()
        accs = {r.account_id for r in rows}
        assert {j.account_id for j in joins} == accs
    assert not os.listdir(env.stage) or all(not os.listdir(env.stage / d) for d in os.listdir(env.stage))
    for j in joins:
        su.run_join_job({"job_id": j.id, "file_id": 1, "account_id": j.account_id, "rel_path": j.rel_path,
                         "l_path": str(env.folder.parent), "l_folder_name": "Show"}, io)
    names = {c[1] for c in io.copies}
    assert names == set(fsp.join_file_names("Movie.mkv").values())
    assert all(c[2].startswith("/Show/") for c in io.copies)


def test_parts_of_one_file_share_an_account(env):
    _plan(env)
    with _get_db() as s:
        accs = [r.account_id for r in s.query(FilePart).order_by(FilePart.part_no)]
    assert len(set(accs)) == 1                           # small test parts all fit one account


def test_resume_skips_part_already_on_mega_and_reuses_staged(env):
    _plan(env)
    io = FakeIO()
    t1, t2, _t3 = _tasks()
    with _get_db() as s:
        r1 = s.get(FilePart, t1["part_id"])
        io.remote[(r1.account_id, r1.remote_path)] = r1.part_size
    su.run_part_job(t1, io)
    assert io.puts == []                                   # nothing uploaded, already there
    with _get_db() as s:
        assert s.get(FilePart, t1["part_id"]).state == "Uploaded"
        r2 = s.get(FilePart, t2["part_id"])
        # leftover staged copy from before a restart: a verified one is reused, a broken one rewritten
        staged = su.stage_for_job(s, r2, str(env.folder), None)
    with open(staged, "r+b") as fh:                       # corrupt it (a guaranteed change)
        b = fh.read(1)
        fh.seek(0)
        fh.write(bytes([b[0] ^ 0xFF]))
    su.run_part_job(t2, io)
    assert len(io.puts) == 1 and _status(t2["job_id"]) == "Completed"


def test_account_full_reassigns_then_gives_up_after_three(env):
    _plan(env)
    io = FakeIO()
    t = _tasks()[0]
    with _get_db() as s:
        first = s.get(FilePart, t["part_id"]).account_id
    io.free[first] = 0
    su.run_part_job(t, io)
    with _get_db() as s:
        row = s.get(FilePart, t["part_id"])
        assert row.account_id != first and str(first) in row.tried
        assert s.get(UploadJob, t["job_id"]).status == "Queued"
        assert s.get(UploadJob, t["job_id"]).account_id == row.account_id
    # keep failing on every account
    io.default_free = 0
    for _ in range(4):
        with _get_db() as s:
            row = s.get(FilePart, t["part_id"])
            j = s.get(UploadJob, t["job_id"])
            if j.status != "Queued":
                break
            t["account_id"] = j.account_id
        su.run_part_job(t, io)
    assert _status(t["job_id"]).startswith("Failed")
    assert io.puts == []                                    # nothing was ever uploaded


def test_full_error_from_megacmd_triggers_reassign(env):
    _plan(env)
    io = FakeIO()
    io.put_error = "mega-put failed: Storage quota exceeded"
    t = _tasks()[0]
    su.run_part_job(t, io)
    assert _status(t["job_id"]) == "Queued"


def test_source_changed_fails_file_and_keeps_uploaded_parts(env):
    _plan(env)
    io = FakeIO()
    t1, t2, t3 = _tasks()
    su.run_part_job(t1, io)
    env.big.write_bytes(os.urandom(2_500_123))
    su.run_part_job(t2, io)
    assert _status(t2["job_id"]).startswith("Failed")
    assert _status(t3["job_id"]).startswith("Failed")
    assert _status(t1["job_id"]) == "Completed"
    with _get_db() as s:
        assert s.get(FilePart, t1["part_id"]).state == "Uploaded"
    assert [k for k in io.remote if k[1].endswith("part001")]  # nothing deleted on MEGA


def test_megacmd_login_failure_falls_back_to_rclone(env):
    _plan(env)
    io = FakeIO()
    io.login_ok = False
    t = _tasks()[0]
    su.run_part_job(t, io)
    assert len(io.copies) == 1 and io.copies[0][1].endswith("part001")
    assert _status(t["job_id"]) == "Completed"


def test_staging_full_pauses_lane_and_requeues(env, monkeypatch):
    _plan(env)
    monkeypatch.setattr(su.shutil, "disk_usage", lambda p: types.SimpleNamespace(free=10))
    io = FakeIO()
    t = _tasks()[0]
    su.run_part_job(t, io)
    assert _status(t["job_id"]) == "Queued" and tu.is_paused("megacmd")
    assert "free disk space" in tu.state["lane_pause_reason"]["megacmd"]
    assert tu._claim_next_job("megacmd") is None            # paused: nothing starts
    tu.resume_uploads("megacmd", restart_workers=False)


def test_stop_cancels_staging_and_removes_only_tmp(env):
    _plan(env)
    io = FakeIO()
    t = _tasks()[0]
    with _get_db() as s:
        s.get(UploadJob, t["job_id"]).status = "Stopped"
        s.commit()
    su.run_part_job(t, io)
    assert io.puts == []
    for root, _d, files in os.walk(env.stage):
        assert not [f for f in files if f.endswith(".tmp")]


def test_reupload_reuses_verified_parts(env):
    _plan(env)
    with _get_db() as s:
        rows = s.query(FilePart).order_by(FilePart.part_no).all()
        rows[0].state = "Verified"
        s.query(UploadJob).delete()
        s.add(UploadJob(id=70, file_id=1, lane="megacmd", status="In Progress", kind="plan"))
        s.commit()
    su.plan_and_create_jobs(1, 70)
    with _get_db() as s:
        assert s.query(UploadJob).filter(UploadJob.kind == "part").count() == 2


# ---------------------------------------------------------------- queue integration
def test_claim_uses_job_account_and_keeps_exclusivity(env, monkeypatch):
    su._planning.add(1)                                     # the plan placeholder is being worked on
    monkeypatch.setattr(tu, "ensure_upload_worker", lambda: None)   # never start real workers
    with _get_db() as s:
        s.add_all([
            UploadJob(id=1, file_id=1, lane="megacmd", status="Queued", kind="part", account_id=3, part_id=1),
            UploadJob(id=2, file_id=1, lane="megacmd", status="Queued", kind="part", account_id=3, part_id=2),
            UploadJob(id=3, file_id=1, lane="megacmd", status="Queued", kind="part", account_id=4, part_id=3),
            UploadJob(id=4, file_id=1, lane="megacmd", status="In Progress", kind="plan"),
            UploadJob(id=5, file_id=1, lane="rclone", status="Queued"),          # the folder's own account 1
        ])
        s.commit()
    a = tu._claim_next_job("megacmd")
    assert a["account_id"] == 3 and a["kind"] == "part"
    b = tu._claim_next_job("megacmd")
    assert b["job_id"] == 3 and b["account_id"] == 4         # job 2 waits: account 3 is in use
    assert tu._claim_next_job("megacmd") is None             # plan placeholder is never claimed
    c = tu._claim_next_job("rclone")
    assert c["account_id"] == 1
    tu._jobs_in_flight.clear()
    tu._accounts_in_flight.clear()


def test_stale_plan_placeholder_restarts_folder(env, monkeypatch):
    started = []
    monkeypatch.setattr(su, "start_planning", lambda fid, jid: started.append(fid))
    with _get_db() as s:
        s.add(UploadJob(id=9, file_id=1, lane="megacmd", status="In Progress", kind="plan"))
        s.commit()
    tu._materialize_pending()                               # nobody is planning folder 1: start over
    with _get_db() as s:
        assert s.get(UploadJob, 9) is None
        assert s.query(UploadJob).filter(UploadJob.kind == "plan").count() == 1
    assert started == [1]


def test_folder_not_completed_until_parts_and_join_done(env):
    with _get_db() as s:
        s.add_all([UploadJob(id=1, file_id=1, lane="rclone", status="Completed"),
                   UploadJob(id=2, file_id=1, lane="megacmd", status="Queued", kind="part", account_id=3)])
        s.commit()
        assert tu._rollup_file(s, 1) in ("Queued", "In Progress")


def test_verify_guard_expected_bytes_and_part_check(env):
    _plan(env)
    io = FakeIO()
    for t in _tasks():
        su.run_part_job(t, io)
    with _get_db() as s:
        f = s.get(File, 1)
        # folder account holds only the small files (2 bytes); each part account holds its parts
        assert su.expected_account_bytes(s, f, 1) == 2
        acc = s.query(FilePart).first().account_id
        assert su.expected_account_bytes(s, f, acc) == 2_500_123
        assert su.verify_parts(s, 1, io) == []
        assert {r.state for r in s.query(FilePart)} == {"Verified"}
        key = next(k for k in io.remote if k[1].endswith("part002"))
        io.remote[key] = 5
        assert su.verify_parts(s, 1, io) == ["Movie.mkv.part002"]
