import os
import random
import shutil
import subprocess

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from models import Base, FilePart
from utils import file_splitter as fs
from utils import file_parts as fp_db

PS = 1_000_000  # tiny part size so the tests run in a blink


@pytest.fixture
def big(tmp_path):
    src = tmp_path / "Mövie (2024) & friends.mkv"
    data = random.Random(1).randbytes(2_500_123)
    src.write_bytes(data)
    return src, data


def _stage_all(src, scan, m, stage, dl):
    os.makedirs(dl, exist_ok=True)
    fp = (scan["size"], scan["mtime_ns"])
    for p in scan["parts"]:
        path = fs.write_part(str(src), p, str(stage), m["parts"][p["no"] - 1]["name"], expected_fp=fp)
        shutil.copy(path, dl)
        fs.remove_staged(path)


def test_plan_parts():
    assert [p["size"] for p in fs.plan_parts(2000, 1000)] == [1000, 1000]
    assert [p["size"] for p in fs.plan_parts(2001, 1000)] == [1000, 1000, 1]
    assert fs.part_name("a.mkv", 3) == "a.mkv.part003"
    assert not fs.needs_split(fs.SPLIT_THRESHOLD) and fs.needs_split(fs.SPLIT_THRESHOLD + 1)
    with pytest.raises(fs.SplitError):
        fs.plan_parts(0)


def test_bad_names_rejected():
    for bad in ('a|b.mkv', 'a"b.mkv', 'a\nb.mkv', ''):
        with pytest.raises(fs.SplitError):
            fs.validate_name(bad)


def test_parts_concatenate_to_original(tmp_path, big):
    src, data = big
    scan = fs.scan_file(str(src), PS)
    m = fs.build_manifest(src.name, scan)
    _stage_all(src, scan, m, tmp_path / "stage", tmp_path / "dl")
    joined = b"".join((tmp_path / "dl" / p["name"]).read_bytes() for p in m["parts"])
    assert joined == data
    assert list((tmp_path / "stage").iterdir()) == []


def test_changed_source_is_detected(tmp_path, big):
    src, _ = big
    scan = fs.scan_file(str(src), PS)
    with open(src, "r+b") as f:
        f.write(b"X")
    with pytest.raises(fs.SourceChangedError):
        fs.write_part(str(src), scan["parts"][0], str(tmp_path / "stage"), "x",
                      expected_fp=(scan["size"], scan["mtime_ns"]))
    assert not (tmp_path / "stage" / "x.tmp").exists()


def test_staged_part_is_reused_only_if_valid(tmp_path, big):
    src, _ = big
    scan = fs.scan_file(str(src), PS)
    p = scan["parts"][0]
    path = fs.write_part(str(src), p, str(tmp_path / "stage"), "p1")
    assert fs.verify_part_file(path, p)
    with open(path, "r+b") as f:
        f.write(b"\x00\x01")
    assert not fs.verify_part_file(path, p)
    path = fs.write_part(str(src), p, str(tmp_path / "stage"), "p1")   # rewrites the bad leftover
    assert fs.verify_part_file(path, p)


def test_join_file_line_endings(tmp_path, big):
    src, _ = big
    m = fs.build_manifest(src.name, fs.scan_file(str(src), PS))
    paths = fs.write_join_files(m, str(tmp_path))
    cmd = open(paths["cmd"], "rb").read()
    assert cmd.count(b"\n") == cmd.count(b"\r\n") > 10
    assert cmd[:cmd.index(b"#__PS__")].isascii()
    assert b"\r" not in open(paths["sh"], "rb").read()
    assert open(paths["sh"], "rb").read() == open(paths["command"], "rb").read()


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
@pytest.mark.parametrize("kind", ["sh", "command"])
@pytest.mark.parametrize("shell", ["bash", "sh"])
def test_shell_join_roundtrip(tmp_path, big, kind, shell):
    src, data = big
    scan = fs.scan_file(str(src), PS)
    m = fs.build_manifest(src.name, scan)
    dl = tmp_path / "dl"
    _stage_all(src, scan, m, tmp_path / "stage", dl)
    helper = fs.write_join_files(m, str(dl))[kind]
    run = lambda: subprocess.run([shell, helper], capture_output=True, text=True, stdin=subprocess.DEVNULL)
    r = run()
    assert r.returncode == 0, r.stdout
    assert (dl / src.name).read_bytes() == data
    assert not list(dl.glob("*.joining"))
    r = run()                                   # never overwrites: saves next to it
    assert r.returncode == 0
    assert (dl / "Mövie (2024) & friends (joined).mkv").read_bytes() == data
    assert (dl / src.name).read_bytes() == data


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_shell_join_refuses_bad_parts(tmp_path, big):
    src, _ = big
    scan = fs.scan_file(str(src), PS)
    m = fs.build_manifest(src.name, scan)
    dl = tmp_path / "dl"
    _stage_all(src, scan, m, tmp_path / "stage", dl)
    helper = fs.write_join_files(m, str(dl))["sh"]
    run = lambda: subprocess.run(["bash", helper], capture_output=True, text=True, stdin=subprocess.DEVNULL)
    part2 = dl / m["parts"][1]["name"]
    good = part2.read_bytes()
    bad = bytearray(good)
    bad[500] ^= 1
    part2.write_bytes(bytes(bad))                # same size, one flipped bit
    r = run()
    assert r.returncode == 1 and "DAMAGED" in r.stdout
    assert not (dl / src.name).exists() and not list(dl.glob("*.joining"))
    part2.write_bytes(good[:10])                 # short download
    (dl / m["parts"][0]["name"]).unlink()        # missing
    r = run()
    assert r.returncode == 1 and "MISSING" in r.stdout and "WRONG SIZE" in r.stdout
    assert not (dl / src.name).exists()


@pytest.fixture
def session():
    eng = create_engine("sqlite://")
    Base.metadata.create_all(eng)
    s = sessionmaker(bind=eng)()
    yield s
    s.close()


def test_plan_big_file_is_idempotent_and_replans(tmp_path, big, session):
    src, _ = big
    rows = fp_db.plan_big_file(session, 1, str(tmp_path), src.name, PS)
    assert [r.part_no for r in rows] == [1, 2, 3] and rows[0].part_count == 3
    assert {r.state for r in rows} == {"Planned"}
    ids = [r.id for r in rows]
    again = fp_db.plan_big_file(session, 1, str(tmp_path), src.name, PS)
    assert [r.id for r in again] == ids                   # unchanged file: no rescan, same rows
    os.utime(src, ns=(10**9, 10**9))                              # looks changed -> replanned
    replanned = fp_db.plan_big_file(session, 1, str(tmp_path), src.name, PS)
    assert replanned[0].orig_mtime_ns == 10**9 and session.query(FilePart).count() == 3   # redone, old rows gone
    replanned[0].account_id = None
    replanned[0].state = "Uploaded"
    session.commit()
    os.utime(src, ns=(2, 2))
    with pytest.raises(fs.SplitError):                    # parts already uploaded: refuse
        fp_db.plan_big_file(session, 1, str(tmp_path), src.name, PS)


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_db_to_join_files_and_stage(tmp_path, big, session):
    src, data = big
    rows = fp_db.plan_big_file(session, 7, str(tmp_path), src.name, PS)
    dl = tmp_path / "dl"
    dl.mkdir()
    for r in rows:
        shutil.copy(fp_db.stage_part(session, r, str(tmp_path), str(tmp_path / "stage"), ), dl)
        assert r.state == "Staged"
    helper = fp_db.write_join_files_for(session, 7, src.name, str(dl))["sh"]
    r = subprocess.run(["bash", helper], capture_output=True, text=True, stdin=subprocess.DEVNULL)
    assert r.returncode == 0, r.stdout
    assert (dl / src.name).read_bytes() == data


def test_find_split_candidates(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "big.bin").write_bytes(b"x" * 50)
    (tmp_path / "small.bin").write_bytes(b"x" * 5)
    assert fs.find_split_candidates(str(tmp_path), threshold=10) == [("a/big.bin", 50)]
