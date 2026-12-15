from database import get_db
from models import Setting
from utils.config import settings
from utils.rclone_config import RCLONE_SETTING_KEYS, validate_rclone_setting
from utils.megacmd_upload import MEGACMD_SETTING_KEYS, validate_megacmd_setting
from utils.split_upload import SPLIT_SETTING_KEYS, check_staging_dir, StagingError
from sqlalchemy.exc import SQLAlchemyError
import json

import os

def run(args=None):
    print(f"args = {args!r} (type = {type(args).__name__})")

    if not isinstance(args, dict):
        return {"status": 400, "message": "Invalid data format"}, 400

    valid_keys = {"app_password", "megacmd_path", "rclone_path", "mega_email", "mega_passwords", "local_paths", "ignored_filenames", "date_format_full", "date_format_month", "date_format_year", "login_max_attempts"} | RCLONE_SETTING_KEYS | MEGACMD_SETTING_KEYS | SPLIT_SETTING_KEYS
    updates = []
    adjusted = []
    # Anything sent that this running copy doesn't know about is reported rather than dropped
    # silently (typically: the code was updated but the app hasn't been restarted yet).
    ignored = sorted(k for k in args if k not in valid_keys)

    if args.get("split_staging_dir"):
        try:
            check_staging_dir(str(args["split_staging_dir"]).strip())
        except StagingError as e:
            return {"status": 400, "message": str(e)}, 400

    with get_db() as session:
        try:
            for key in valid_keys:
                if key in args:
                    value = args[key]
                    if key in ("local_paths", "ignored_filenames"):
                        value = json.dumps(value) if isinstance(value, list) else value
                    elif key in RCLONE_SETTING_KEYS:
                        value, changed = validate_rclone_setting(key, value)
                        if changed:
                            adjusted.append(f"{key} -> {value if value != '' else 'off'}")
                    elif key in MEGACMD_SETTING_KEYS:
                        value, changed = validate_megacmd_setting(key, value)
                        if changed:
                            adjusted.append(f"{key} -> {value}")
                    elif key == "megacmd_path" and value:
                        clean_val = os.path.expandvars(os.path.expanduser(str(value).strip()))
                        if os.path.isfile(clean_val) or os.path.basename(clean_val).startswith("mega-cmd"):
                            clean_val = os.path.dirname(clean_val)
                        value = clean_val

                    setting = session.query(Setting).filter_by(key=key).first()
                    if setting:
                        setting.value = value
                    else:
                        setting = Setting(key=key, value=value)
                        session.add(setting)

                    updates.append(key)

            session.commit()

        except SQLAlchemyError as e:
            session.rollback()
            return {"status": 500, "message": f"Database error: {str(e)}"}, 500

    settings.load()
    if "max_concurrent_uploads" in updates:
        # Raising the cap should take effect immediately for queued uploads.
        try:
            from utils.commands.transfers.transfer_upload import ensure_upload_worker
            ensure_upload_worker()
        except Exception as e:
            print(f"Could not top up upload workers: {e}")
    if "local_paths" in updates:
        try:
            from utils.commands.files.file_local_index import run as run_local_index
            run_local_index()
        except Exception as e:
            print(f"Auto-index trigger failed: {e}")

    return {
        "status": 200,
        "message": "Settings saved."
        + (f" Adjusted invalid value(s): {', '.join(adjusted)}." if adjusted else "")
        + (f" Ignored unknown setting(s): {', '.join(ignored)}. Restart the app if you just updated it." if ignored else "")
    }, 200
