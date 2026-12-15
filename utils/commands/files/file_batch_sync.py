import os
import threading
import time
import subprocess
from datetime import datetime
from database import get_db
from models import File, MegaAccount
from utils.commands.transfers.transfer_upload import ensure_upload_worker
from utils.commands.shared import size_to_bytes
from utils.config import state, cmd, add_transfer_log
from utils import jobs
from utils.upload_planning import pending_commitments, megacmd_cutoff_bytes, folder_has_big_file

def run(args=None):
    """
    Triggers a batch upload process in the background.
    """
    state["batch_calculating"] = True
    state["batch_status"] = "Calculating file allocation and analyzing free storage..."

    thread = threading.Thread(target=jobs.tracked("batch_sync", "Preparing upload batch", process_batch_upload))
    thread.daemon = True
    thread.start()
    return {"status": 200, "message": "Batch upload initiated in the background."}

def process_batch_upload():
    """
    Streaming Batch Upload Engine:
    1. Scan candidate files once (largest first).
    2. For each account: login, get live quota, assign as many files as fit.
    3. Immediately enqueue & start the upload worker - don't wait for other accounts.
    This means uploading begins as soon as the FIRST account is checked.
    """
    print("INFO Batch Upload: Starting streaming background processor...")
    state["batch_calculating"] = True
    state["batch_status"] = "Scanning local files for upload candidates..."

    SAFETY_BUFFER_BYTES = 10 * 1024 * 1024  # 10 MB overhead margin
    MAX_ACCOUNT_QUOTA_BYTES = 20 * 1024 * 1024 * 1024  # 20 GB free account cap

    # Ensure rclone config is up to date before starting
    try:
        from utils.rclone_config import rebuild_all_accounts
        rebuild_all_accounts()
    except Exception as e:
        print(f"WARNING Could not rebuild rclone config: {e}")

    try:
        with get_db() as db:
            # --- PHASE 1: Build candidate file list once ---
            print("INFO Phase 1: Scanning local files for candidates...")
            from sqlalchemy import or_
            candidates = db.query(File).filter(
                File.l_path != None,
                or_(File.m_path == None, File.m_path == ""),
                or_(File.m_sharing_link == None, File.m_sharing_link == ""),
                or_(
                    File.upload_status == None,
                    File.upload_status.notin_(["In Progress", "Completed", "Partial"]),
                )
            ).all()
            # A folder spread over several accounts was planned and accepted by hand: never re-assign it here.
            from models import FileAssignment
            span_ids = {r[0] for r in db.query(FileAssignment.file_id).distinct().all()}
            candidates = [f for f in candidates if f.id not in span_ids]

            if not candidates:
                print("DONE Batch Upload: No more files to upload.")
                return

            def get_size(f):
                if f.l_folder_size:
                    try:
                        return size_to_bytes(f.l_folder_size)
                    except: pass
                local_path = os.path.join(f.l_path, f.l_folder_name)
                total = 0
                if os.path.exists(local_path):
                    try:
                        for r, d, files in os.walk(local_path):
                            for file_item in files:
                                total += os.path.getsize(os.path.join(r, file_item))
                    except: pass
                return total

            # Build and sort the file list once (Largest First for best-fit)
            file_list = []
            for f in candidates:
                sz = get_size(f)
                if sz > 0:
                    file_list.append({"model": f, "size_bytes": sz, "assigned": False})
            file_list.sort(key=lambda x: x["size_bytes"], reverse=True)

            # Two upload lanes: folders holding a file above the MEGAcmd cutoff use the (serial,
            # link-saturating) MEGAcmd lane; the rest use rclone. Keep the two kinds on separate
            # accounts where possible: an account is only used by one job at a time, so a small
            # folder sharing an account with a 10 GB file would just wait for it.
            cutoff = megacmd_cutoff_bytes()
            for item in file_list:
                item["big"] = folder_has_big_file(item["model"], cutoff)
            print(f"INFO Found {len(file_list)} candidate files ({sum(1 for i in file_list if i['big'])} with large files). Streaming allocation starting...")

            # What is already promised to each account (queued / part-uploaded folders that
            # are not being re-planned by this batch) is not free space any more.
            committed = pending_commitments(db, exclude_ids={x["model"].id for x in file_list})
            deferred_free = []      # (account, free bytes left) on accounts given large folders

            # --- PHASE 2: Per-account streaming allocation ---
            all_accounts = db.query(MegaAccount).filter(MegaAccount.status == "Active").all()
            if not all_accounts:
                all_accounts = db.query(MegaAccount).all()

            total_enqueued = 0
            worker_started = False

            for _ai, acc in enumerate(all_accounts, 1):
                remaining = [x for x in file_list if not x["assigned"]]
                if not remaining:
                    print("INFO All files assigned - stopping early.")
                    break

                state["batch_status"] = f"Checking quota for {acc.email}..."
                jobs.progress(_ai - 1, len(all_accounts), state["batch_status"])
                print(f"INFO Checking account: {acc.email}")

                # Get live quota via rclone about (no session switching needed!)
                used_raw, total_raw = acc.used_quota, acc.total_quota
                try:
                    from utils.rclone_config import get_account_quota
                    u, t = get_account_quota(acc.id)
                    if u is not None and t is not None:
                        acc.used_quota = str(u)
                        acc.total_quota = str(t)
                        acc.last_login = datetime.utcnow()
                        db.commit()
                        used_raw, total_raw = str(u), str(t)
                except Exception as e:
                    print(f"rclone quota check failed for {acc.email}: {e}")

                try:
                    used = size_to_bytes(used_raw)
                    total = size_to_bytes(total_raw)

                    if not acc.is_pro_account:
                        if total <= 0 or total > MAX_ACCOUNT_QUOTA_BYTES:
                            print(f"INFO Capping {acc.email} to 20 GB (reported: {total/(1024**3):.2f} GB)")
                            total = MAX_ACCOUNT_QUOTA_BYTES
                    else:
                        if total <= 0:
                            print(f"WARNING {acc.email} is pro but mega-df returned 0 - skipping.")
                            continue

                    free = total - used - SAFETY_BUFFER_BYTES - committed.get(acc.id, {}).get("bytes", 0)
                    if free <= 1024 * 1024:
                        print(f"INFO Skipping {acc.email}: insufficient free space ({max(0,free)/(1024**3):.2f} GB)")
                        continue
                except Exception:
                    continue

                acc_enqueued = 0

                def _assign(pool, free_bytes):
                    nonlocal acc_enqueued, total_enqueued
                    for item in pool:
                        if item["assigned"] or item["size_bytes"] > free_bytes:
                            continue
                        f_model = item["model"]
                        f_model.m_account_id = acc.id
                        f_model.upload_status = "Queued"
                        f_model.upload_progress = 0
                        f_model.upload_speed = None
                        f_model.upload_eta = None
                        db.commit()

                        free_bytes -= item["size_bytes"]
                        item["assigned"] = True
                        acc_enqueued += 1
                        total_enqueued += 1
                        lane = "MEGAcmd" if item["big"] else "rclone"
                        print(f"[Queued] {f_model.l_folder_name} ({item['size_bytes']/(1024**3):.2f} GB, {lane}) -> {acc.email}")
                    return free_bytes

                # While large-file folders remain, an account takes those first (largest first, so
                # a 20 GB account fills with two 10 GB folders). An account with no room for any
                # of them takes small-file folders instead.
                big_left = any(not x["assigned"] and x["big"] for x in file_list)
                if big_left:
                    free_after = _assign([x for x in file_list if x["big"]], free)
                    if acc_enqueued > 0:
                        deferred_free.append((acc, free_after))
                    else:
                        _assign([x for x in file_list if not x["big"]], free)
                else:
                    _assign(file_list, free)

                if acc_enqueued > 0:
                    print(f"INFO Enqueued {acc_enqueued} files for {acc.email}. Starting upload worker...")
                    ensure_upload_worker()
                    worker_started = True

            # Whatever is still unplaced goes into the spare room left on the large-file accounts.
            for acc, spare in deferred_free:
                leftovers = [x for x in file_list if not x["assigned"]]
                if not leftovers:
                    break
                acc_enqueued = 0

                for item in leftovers:
                    if item["size_bytes"] <= spare:
                        f_model = item["model"]
                        f_model.m_account_id = acc.id
                        f_model.upload_status = "Queued"
                        f_model.upload_progress = 0
                        f_model.upload_speed = None
                        f_model.upload_eta = None
                        db.commit()
                        spare -= item["size_bytes"]
                        item["assigned"] = True
                        acc_enqueued += 1
                        total_enqueued += 1
                        print(f"[Queued] {f_model.l_folder_name} ({item['size_bytes']/(1024**3):.2f} GB) -> {acc.email} (spare room)")
                if acc_enqueued > 0:
                    ensure_upload_worker()

            # Never spread a folder silently: say which ones need a hand-checked multi-account plan.
            too_big = [x for x in file_list if not x["assigned"] and x["size_bytes"] > MAX_ACCOUNT_QUOTA_BYTES - SAFETY_BUFFER_BYTES]
            for x in too_big[:10]:
                add_transfer_log(
                    f"Batch: {x['model'].l_folder_name} ({x['size_bytes'] / 1024**3:.1f} GiB) does not fit one account. "
                    f"Open it on the Files page and use Upload to Cloud to review a multi-account plan.", "WARNING")
            if too_big:
                print(f"INFO Batch Upload: {len(too_big)} folder(s) need a multi-account plan (not queued).")
            if total_enqueued == 0:
                print("ERROR Batch Upload: No files could be assigned to any account.")
            else:
                print(f"DONE Batch Upload: {total_enqueued} files enqueued across accounts.")

    except Exception as e:
        print(f"Batch upload calculation error: {e}")
    finally:
        state["batch_calculating"] = False
        state["batch_status"] = ""
