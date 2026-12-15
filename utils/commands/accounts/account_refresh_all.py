import threading
import time

from database import get_db
from models import MegaAccount
from utils import jobs


def _worker(account_ids):
    from utils.commands.accounts.account_login import process_account

    total = len(account_ids)
    ok = failed = 0
    for i, account_id in enumerate(account_ids):
        with get_db() as session:
            acc = session.query(MegaAccount).filter(MegaAccount.id == account_id).first()
            email = acc.email if acc else f"#{account_id}"
        jobs.progress(i, total, f"Account {i + 1} of {total}: {email}")
        try:
            result = process_account(account_id)
            if result.get("status") == 200:
                ok += 1
            else:
                failed += 1
        except Exception as e:
            failed += 1
            print(f"ERROR refreshing account {account_id}: {e}")
        # Log in slowly - MEGAcmd only has one active session at a time.
        if i < total - 1:
            time.sleep(2)

    jobs.progress(total, total, "Rebuilding stats...")
    from utils.stats_cache import refresh_all_caches
    refresh_all_caches()
    jobs.progress(total, total, f"Refreshed {ok} of {total} account(s)" + (f", {failed} failed" if failed else ""))


def run(args=None):
    """Refresh quota/login details for every account as one tracked background job."""
    if jobs.is_running("accounts_refresh"):
        return {"status": 200, "message": "An account refresh is already running - see Background tasks."}

    with get_db() as session:
        account_ids = [row[0] for row in session.query(MegaAccount.id).all()]
    if not account_ids:
        return {"status": 200, "message": "No accounts to refresh."}

    threading.Thread(
        target=jobs.tracked("accounts_refresh", "Refreshing account quotas", _worker),
        args=(account_ids,),
        daemon=True,
    ).start()
    return {"status": 200, "message": f"Refreshing {len(account_ids)} account(s) in the background."}
