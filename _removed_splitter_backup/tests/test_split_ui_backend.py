"""Backend half of Stage 3: split-info for the Files page, retry command, status fields. Mock DB only."""
import test_split_upload as base          # installs the in-memory database stub first
from test_split_upload import env, _plan, _tasks, _get_db, FakeIO, su, tu, config   # noqa: F401
from models import File, FilePart, FileAccountLink, UploadJob
from utils.commands.files import file_split_info
from utils.commands.transfers import transfer_retry_parts, transfer_status


import pytest


@pytest.fixture(autouse=True)
def _own_db(monkeypatch):
    for mod in (file_split_info, transfer_retry_parts, transfer_status):
        monkeypatch.setattr(mod, "get_db", _get_db)


def _finish_all(env):
    io = FakeIO()
    for t in _tasks():
        su.run_part_job(t, io)
    return io


def test_no_split_rows_means_no_data(env):
    with _get_db() as s:
        assert file_split_info.build_info(s) == {}


def test_info_rollup_accounts_and_missing_links(env):
    _plan(env)
    with _get_db() as s:
        info = file_split_info.build_info(s)["1"]
        assert info["split_files"] == 1 and info["part_count"] == 3 and info["rollup"] == "Planned"
    _finish_all(env)
    with _get_db() as s:
        info = file_split_info.build_info(s)["1"]
        assert info["rollup"] == "Uploading"                      # join files still to upload
        assert len(info["accounts"]) == 1 and info["accounts"][0]["link_missing"]
        acc = info["accounts"][0]["id"]
        s.add(FileAccountLink(file_id=1, account_id=acc, link="https://mega.nz/folder/Z"))
        for j in s.query(UploadJob).filter(UploadJob.kind == "join"):
            j.status = "Completed"
        s.commit()
        info = file_split_info.build_info(s)["1"]
        assert info["rollup"] == "Uploaded" and info["accounts"][0]["link"].endswith("/Z")
        assert [p["name"] for p in info["parts"]][0] == "Movie.mkv.part001"


def test_failed_part_is_reported_and_retried(env):
    _plan(env)
    t = _tasks()[0]
    with _get_db() as s:
        s.get(UploadJob, t["job_id"]).status = "Failed: source file changed (x)"
        s.commit()
        info = file_split_info.build_info(s)["1"]
        assert info["rollup"] == "Failed" and info["failed_parts"] == 1
        assert next(p for p in info["parts"] if p["id"] == t["part_id"])["error"].startswith("Failed")
        assert transfer_retry_parts.retry_failed_parts(s, 1) == 1
        assert s.get(UploadJob, t["job_id"]).status == "Queued"
        assert transfer_retry_parts.retry_failed_parts(s, 1) == 0


def test_transfer_status_lists_parts_with_label_and_stage(env, monkeypatch):
    monkeypatch.setattr(transfer_status, "ensure_upload_worker", lambda: None)
    _plan(env)
    t1, t2, _ = _tasks()
    with _get_db() as s:
        s.get(File, 1).upload_status = "In Progress"
        j = s.get(UploadJob, t1["job_id"])
        j.status, j.speed, j.progress = "In Progress", "staging", 0
        s.get(UploadJob, t2["job_id"]).status = "Queued"
        s.commit()
    res = transfer_status.run()
    parts = [u for u in res["uploads"] if u["kind"] == "part"]
    assert len(parts) == 3 and len({u["job_id"] for u in parts}) == 3
    first = next(u for u in parts if u["job_id"] == t1["job_id"])
    assert first["file_name"] == "Movie.mkv part 1 of 3" and first["stage"] == "Staging" and first["speed"] is None
    assert first["account_email"].startswith("a") and first["lane"] == "megacmd"
