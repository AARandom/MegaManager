import json
import posixpath
import time
import re
from database import get_db
from models import File, FilePart, MegaAccount, UploadJob
from utils.config import state, get_transfer_logs, clear_transfer_logs
from utils.commands.transfers.transfer_upload import ensure_upload_worker, _paused_map

def _parse_size_bytes(val_str, unit_str):
    try:
        val = float(val_str)
        unit = unit_str.strip().upper()
        multiplier = {
            'B': 1,
            'KB': 1024,
            'MB': 1024**2,
            'GB': 1024**3,
            'TB': 1024**4
        }.get(unit, 1)
        return val * multiplier
    except (ValueError, TypeError):
        return 0

def _parse_speed_string(speed_str):
    """Parse a per-file speed string like '12.3 MB/s' (as reported by rclone
    and stored on File.upload_speed) into bytes/sec."""
    if not speed_str:
        return 0.0
    m = re.match(r'([\d.]+)\s*([KMGT]?B)/s', str(speed_str).strip(), re.IGNORECASE)
    if not m:
        return 0.0
    return _parse_size_bytes(m.group(1), m.group(2))

def _fmt_bytes(size):
    try:
        s = float(size or 0)
        for u in ['B', 'KB', 'MB', 'GB', 'TB', 'PB']:
            if s < 1024.0 or u == 'PB':
                return f"{s:.2f} {u}" if u not in ('B', 'KB') else f"{int(s)} {u}"
            s /= 1024.0
    except Exception:
        return "0 B"


def _speed_fields(bps):
    mb_s = bps / (1024 * 1024)
    mbps = (bps * 8) / 1_000_000
    return {
        "speed_bps": bps,
        "speed_mb_s": round(mb_s, 2),
        "speed_mbps": round(mbps, 1),
        "formatted_speed": f"{mb_s:.2f} MB/s",
        "formatted_mbps": f"({mbps:.1f} Mbps)",
        "speed_display": f"{mb_s:.2f} MB/s ({mbps:.1f} Mbps)" if bps > 1000 else "0.00 MB/s (0.0 Mbps)",
    }


def run(args=None):
    if args == "clear_logs":
        clear_transfer_logs()
        return {"status": 200, "message": "Transfer logs cleared."}

    try:
        with get_db() as session:
            from sqlalchemy import or_
            files = session.query(File).filter(
                or_(
                    File.upload_status.in_(["In Progress", "Queued", "Stopped"]),
                    File.upload_status.like("Failed%")
                )
            ).all()
            files = sorted(files, key=lambda x: x.id)

            jobs_by_file = {}
            ids = [f.id for f in files]
            for i in range(0, len(ids), 500):
                for j in session.query(UploadJob).filter(UploadJob.file_id.in_(ids[i:i + 500])).order_by(UploadJob.id).all():
                    jobs_by_file.setdefault(j.file_id, []).append(j)

            part_info = {p.id: p for p in session.query(FilePart).filter(
                FilePart.file_id.in_(ids)).all()} if ids else {}
            job_accounts = {}
            acc_ids = {j.account_id for js in jobs_by_file.values() for j in js if j.account_id}
            if acc_ids:
                job_accounts = {a.id: a.email for a in session.query(MegaAccount).filter(MegaAccount.id.in_(acc_ids)).all()}
            ongoing_uploads = []
            has_pending_or_active = False
            lane_stats = {
                lane: {"active": 0, "queued": 0, "speed_bps": 0.0, "queued_bytes": 0, "paused": bool(_paused_map().get(lane))}
                for lane in ("rclone", "megacmd")
            }
            account_future_usage = {}

            for upload in files:
                if upload.upload_status in ("In Progress", "Queued"):
                    has_pending_or_active = True

                acc_email = "Unknown"
                post_upload_pct = 0.0
                if upload.account:
                    acc = upload.account
                    acc_email = acc.email
                    if acc.id not in account_future_usage:
                        try:
                            account_future_usage[acc.id] = {
                                "used": float(acc.used_quota or 0),
                                "total": float(acc.total_quota or 0)
                            }
                        except (ValueError, TypeError):
                            account_future_usage[acc.id] = {"used": 0.0, "total": 0.0}

                    file_size = 0
                    try:
                        file_size = float(upload.l_folder_size or 0)
                    except (ValueError, TypeError):
                        pass

                    account_future_usage[acc.id]["used"] += file_size
                    tot = account_future_usage[acc.id]["total"]
                    us = account_future_usage[acc.id]["used"]
                    if tot > 0:
                        post_upload_pct = min(100.0, (us / tot) * 100.0)

                # A folder not yet split into jobs counts as an rclone-lane item.
                rows = jobs_by_file.get(upload.id) or [None]
                for j in rows:
                    if j is None:
                        lane, status, progress, speed, eta, job_id = "rclone", upload.upload_status, upload.upload_progress, upload.upload_speed, upload.upload_eta, None
                        size = upload.l_folder_size
                    else:
                        lane, status, progress, speed, eta, job_id = j.lane, j.status, j.progress, j.speed, j.eta, j.id
                        size = j.bytes_total
                    if not (status in ("In Progress", "Queued", "Stopped") or str(status).startswith("Failed")):
                        continue    # finished lanes are not listed
                    if status == "In Progress":
                        lane_stats[lane]["active"] += 1
                        lane_stats[lane]["speed_bps"] += _parse_speed_string(speed)
                    elif status == "Queued":
                        lane_stats[lane]["queued"] += 1
                        try:
                            lane_stats[lane]["queued_bytes"] += int(size or 0)
                        except (ValueError, TypeError):
                            pass

                    kind = getattr(j, "kind", None) if j is not None else None
                    name, stage, email_out, post_pct = upload.l_folder_name, None, acc_email, round(post_upload_pct, 1)
                    if kind == "part":
                        p = part_info.get(j.part_id)
                        if p:
                            name = f"{posixpath.basename(p.rel_path)} part {p.part_no} of {p.part_count}"
                        email_out = job_accounts.get(j.account_id, "Unknown")
                        post_pct = 0
                        if status == "In Progress":
                            stage = "Staging" if speed == "staging" else ("Verifying" if (progress or 0) >= 99 else "Uploading")
                    elif kind == "join":
                        name = f"{upload.l_folder_name}: join files for {posixpath.basename(j.rel_path or '')}"
                        email_out = job_accounts.get(j.account_id, "Unknown")
                        post_pct = 0
                        stage = "Join files" if status == "In Progress" else None
                    elif kind == "plan":
                        name = f"{upload.l_folder_name}: reading big file(s) to split"
                        post_pct = 0
                        stage = "Scanning" if status == "In Progress" else None
                    if speed in ("staging", "scanning"):
                        speed = None
                    ongoing_uploads.append({
                        "file_id": upload.id,
                        "job_id": job_id,
                        "lane": lane,
                        "kind": kind,
                        "stage": stage,
                        "folder_name": upload.l_folder_name,
                        "file_name": name,
                        "folder_size": size,
                        "progress": progress,
                        "upload_status": status,
                        "speed": speed,
                        "eta": eta,
                        "account_email": email_out,
                        "post_upload_pct": post_pct
                    })

            if has_pending_or_active:
                ensure_upload_worker()

            total_bps = sum(v["speed_bps"] for v in lane_stats.values())
            queued_total_bytes = sum(v["queued_bytes"] for v in lane_stats.values())
            for v in lane_stats.values():
                v["queued_total_size"] = _fmt_bytes(v["queued_bytes"])
                v.update(_speed_fields(v["speed_bps"]))

            return {
                "status": 200,
                "uploads": ongoing_uploads,
                "lanes": lane_stats,
                "is_calculating": bool(state.get("batch_calculating", False)),
                "uploads_paused": bool(state.get("uploads_paused", False)),
                "lanes_paused": dict(_paused_map()),
                "calculating_message": state.get("batch_status", "Calculating file distribution and free quota..."),
                "logs": get_transfer_logs(80),
                **_speed_fields(total_bps),
                "queued_total_bytes": queued_total_bytes,
                "queued_total_size": _fmt_bytes(queued_total_bytes)
            }

    except Exception as e:
        return {"status": 500, "message": f"Error fetching ongoing uploads: {str(e)}"}
