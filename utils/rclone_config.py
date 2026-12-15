"""
rclone Config Manager for MegaManager
Manages a project-local rclone.conf with one entry per MEGA account.
"""

import os
import re
import shlex
import subprocess
import configparser
import threading
from io import StringIO

# Path to the project-local rclone config file
RCLONE_CONF_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "rclone.conf")

# Guards the read-modify-write functions below. Without this, two concurrent
# writers (e.g. a bulk CSV import looping over add_or_update_account while a
# user deletes an unrelated account) can both read the file, each apply only
# their own change, and whichever writes last silently clobbers the other's.
_CONFIG_FILE_LOCK = threading.Lock()


def rclone_cmd():
    """Return the path to the rclone binary from settings, falling back to 'rclone'."""
    try:
        from database import get_db
        from models import Setting
        with get_db() as session:
            setting = session.query(Setting).filter_by(key="rclone_path").first()
            if setting and setting.value and setting.value.strip():
                return setting.value.strip()
    except Exception:
        pass
    return "rclone"


# --- Upload tuning (Settings > rclone) ---------------------------------------
# Defaults are what the app uses when a setting has never been saved.
RCLONE_DEFAULTS = {
    "max_concurrent_uploads": 5,        # folders uploading at once (one per account)
    "rclone_transfers": 16,             # --transfers: files in parallel inside one upload
    "rclone_checkers": 8,               # --checkers
    "rclone_buffer_size": "16M",        # --buffer-size
    "rclone_retries": 5,                # --retries
    "rclone_low_level_retries": 10,     # --low-level-retries
    "rclone_retries_sleep": "10s",      # --retries-sleep
    "rclone_timeout": "5m",             # --timeout
    "rclone_contimeout": "1m",          # --contimeout
    "rclone_tpslimit": 0,               # --tpslimit (0 = off)
    "rclone_bwlimit": "",               # --bwlimit (blank = off)
    "rclone_use_https": "false",        # --mega-use-https
    "rclone_order_by": "size,desc",     # --order-by (biggest files first)
    "rclone_extra_flags": "",           # raw extra flags
}
RCLONE_SETTING_KEYS = set(RCLONE_DEFAULTS)

_INT_RANGES = {
    "max_concurrent_uploads": (1, 20),
    "rclone_transfers": (1, 64),
    "rclone_checkers": (1, 64),
    "rclone_retries": (1, 20),
    "rclone_low_level_retries": (1, 50),
}
_SIZE_RE = re.compile(r"^\d+(\.\d+)?[KMG]$")
_DURATION_RE = re.compile(r"^(\d+(\.\d+)?(ms|s|m|h))+$")
_BWLIMIT_RE = re.compile(r"^\d+(\.\d+)?[KMG]?$")
_ORDER_BY_ALLOWED = {"", "size,desc", "size,asc"}
_BLOCKED_EXTRA_FLAGS = ("--config", "--password-command", "--rc", "--ask-password")


def validate_rclone_setting(key, value):
    """Return (clean_value, was_changed) for a tuning setting; invalid input falls back to the default."""
    default = RCLONE_DEFAULTS[key]
    raw = value
    try:
        if key in _INT_RANGES:
            lo, hi = _INT_RANGES[key]
            clean = max(lo, min(hi, int(float(str(value).strip()))))
        elif key == "rclone_buffer_size":
            text = str(value).strip().upper().replace("IB", "").replace("B", "")
            clean = text if _SIZE_RE.match(text) else default
        elif key in ("rclone_retries_sleep", "rclone_timeout", "rclone_contimeout"):
            text = str(value).strip().lower()
            clean = text if (_DURATION_RE.match(text) or text == "0") else default
        elif key == "rclone_tpslimit":
            number = float(str(value).strip() or 0)
            clean = 0 if number <= 0 else min(number, 1000)
            if clean == int(clean):
                clean = int(clean)
        elif key == "rclone_bwlimit":
            text = str(value).strip().upper()
            clean = text if (text == "" or _BWLIMIT_RE.match(text)) else default
        elif key == "rclone_use_https":
            clean = "true" if str(value).strip().lower() in ("true", "1", "yes", "on") else "false"
        elif key == "rclone_order_by":
            text = str(value).strip().lower()
            clean = text if text in _ORDER_BY_ALLOWED else default
        elif key == "rclone_extra_flags":
            text = str(value or "").strip()
            clean = text if _parse_extra_flags(text) is not None else ""
        else:
            clean = value
    except Exception:
        clean = default
    return clean, str(clean).lower() != str(raw).strip().lower()


def _parse_extra_flags(text):
    """Split free-text flags into a list, or return None when they look unsafe/invalid."""
    if not text:
        return []
    try:
        parts = shlex.split(text, posix=(os.name != "nt"))
    except ValueError:
        return None
    if len(text) > 500 or not parts or not parts[0].startswith("-"):
        return None
    for part in parts:
        if len(part) > 200:
            return None
        if part.startswith("-") and part.split("=", 1)[0].lower().startswith(_BLOCKED_EXTRA_FLAGS):
            return None
    return parts


def get_rclone_setting(key):
    """Current value of a tuning setting, validated, with the default as fallback."""
    try:
        from utils.config import settings
        stored = settings.get(key, None)
    except Exception:
        stored = None
    blank_ok = key in ("rclone_bwlimit", "rclone_extra_flags", "rclone_order_by")
    if stored is None or (isinstance(stored, str) and stored.strip() == "" and not blank_ok):
        return RCLONE_DEFAULTS[key]
    return validate_rclone_setting(key, stored)[0]


def get_rclone_transfers():
    return get_rclone_setting("rclone_transfers")


def get_max_concurrent_uploads():
    return get_rclone_setting("max_concurrent_uploads")


def build_rclone_upload_flags():
    """The tuning flags (from Settings > rclone) shared by every rclone upload."""
    g = get_rclone_setting
    flags = [
        "--transfers", str(g("rclone_transfers")),
        "--checkers", str(g("rclone_checkers")),
        "--buffer-size", str(g("rclone_buffer_size")),
        "--retries", str(g("rclone_retries")),
        "--retries-sleep", str(g("rclone_retries_sleep")),
        "--low-level-retries", str(g("rclone_low_level_retries")),
        "--timeout", str(g("rclone_timeout")),
        "--contimeout", str(g("rclone_contimeout")),
    ]
    if float(g("rclone_tpslimit") or 0) > 0:
        flags += ["--tpslimit", str(g("rclone_tpslimit"))]
    if g("rclone_bwlimit"):
        flags += ["--bwlimit", str(g("rclone_bwlimit"))]
    if g("rclone_use_https") == "true":
        flags += ["--mega-use-https"]
    if g("rclone_order_by"):
        flags += ["--order-by", str(g("rclone_order_by"))]
    flags += _parse_extra_flags(str(g("rclone_extra_flags") or "")) or []
    return flags


def _section_name(account_id):
    """Return the rclone config section name for a given account ID."""
    return f"mega-acct-{account_id}"


def obscure_password(password):
    """
    Use rclone obscure to encrypt a password for the config file.
    Falls back to plain text if rclone isn't available yet.
    """
    try:
        result = subprocess.run(
            [rclone_cmd(), "obscure", password],
            capture_output=True, text=True, timeout=10
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except Exception:
        pass
    # Fallback: store plain text (rclone can handle both in some contexts,
    # but this is just a safety net for initial setup before rclone is verified)
    return password


def _read_config():
    """Read the current rclone.conf into a ConfigParser."""
    config = configparser.RawConfigParser()
    config.optionxform = str  # preserve case
    if os.path.exists(RCLONE_CONF_PATH):
        with open(RCLONE_CONF_PATH, "r") as f:
            config.read_file(f)
    return config


def _write_config(config):
    """Write the ConfigParser back to rclone.conf."""
    with open(RCLONE_CONF_PATH, "w") as f:
        config.write(f)


def add_or_update_account(account_id, email, password):
    """Add or update a single account entry in rclone.conf."""
    obscured = obscure_password(password)
    section = _section_name(account_id)

    with _CONFIG_FILE_LOCK:
        config = _read_config()

        if not config.has_section(section):
            config.add_section(section)

        config.set(section, "type", "mega")
        config.set(section, "user", email)
        config.set(section, "pass", obscured)

        _write_config(config)
    print(f"INFO rclone config: updated entry [{section}] for {email}")


def remove_account(account_id):
    """Remove an account entry from rclone.conf."""
    section = _section_name(account_id)
    with _CONFIG_FILE_LOCK:
        config = _read_config()
        if config.has_section(section):
            config.remove_section(section)
            _write_config(config)
        else:
            return
    print(f"INFO rclone config: removed entry [{section}]")


def rebuild_all_accounts():
    """
    Rebuild the entire rclone.conf from all accounts in the database.
    Safe to call at startup or after bulk import.
    """
    try:
        from database import get_db
        from models import MegaAccount
        with get_db() as session:
            accounts = session.query(MegaAccount).all()
            # Start with a fresh config
            config = configparser.RawConfigParser()
            config.optionxform = str
            for acc in accounts:
                if acc.email and acc.password:
                    section = _section_name(acc.id)
                    config.add_section(section)
                    config.set(section, "type", "mega")
                    config.set(section, "user", acc.email)
                    config.set(section, "pass", obscure_password(acc.password))

            with _CONFIG_FILE_LOCK:
                _write_config(config)
            print(f"INFO rclone config: rebuilt with {len(accounts)} account(s) -> {RCLONE_CONF_PATH}")
    except Exception as e:
        print(f"ERROR rclone config rebuild failed: {e}")


def get_account_quota(account_id):
    """
    Run 'rclone about' for a specific account and return (used_bytes, total_bytes).
    Returns (None, None) on failure.
    """
    section = _section_name(account_id)
    try:
        result = subprocess.run(
            [rclone_cmd(), "about", "--config", RCLONE_CONF_PATH,
             f"{section}:", "--json"],
            capture_output=True, text=True, timeout=30
        )
        if result.returncode == 0:
            import json
            data = json.loads(result.stdout)
            used = data.get("used", 0)
            total = data.get("total", 0)
            return int(used or 0), int(total or 0)
    except Exception as e:
        print(f"WARNING rclone about failed for {section}: {e}")
    return None, None


def rclone_copy(account_id, local_path, remote_path, on_log=None):
    """
    Run an rclone copy for a given account. Returns (returncode, stderr_text).
    on_log: optional callable(line) for streaming log output.
    """
    section = _section_name(account_id)
    remote_target = f"{section}:{remote_path}"

    cmd = [
        rclone_cmd(),
        "copy",
        "--config", RCLONE_CONF_PATH,
        local_path,
        remote_target,
        *build_rclone_upload_flags(),
        "--log-level", "INFO",
        "--stats", "5s",
        "--stats-log-level", "INFO",
    ]

    process = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True
    )

    output_lines = []
    for line in process.stdout:
        line = line.rstrip()
        output_lines.append(line)
        if on_log:
            on_log(line)

    process.wait()
    return process.returncode, "\n".join(output_lines)
