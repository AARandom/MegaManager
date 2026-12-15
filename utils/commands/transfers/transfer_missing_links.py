import re
import subprocess
from collections import defaultdict
import threading
from database import get_db
from models import File, MegaAccount, FileAssignment, FileAccountLink
from utils.config import cmd
from utils.mega_session import mega_session
from utils import jobs

def run(args=None):
    """Generate missing MEGA sharing links in a background thread."""
    try:
        only = int(args) if args not in (None, "", []) else None
    except (TypeError, ValueError):
        only = None
    indexing_thread = threading.Thread(target=jobs.tracked("missing_links", "Generating missing sharing links", generate_missing_links_in_background), args=(only,))
    indexing_thread.start()

    return {
        "status": 200,
        "message": "Missing sharing links generation started in background."
    }

def generate_missing_links_in_background(only_file_id=None):
    """Wait for threads and perform the link generation."""
    print("Starting background generation of missing links...")

    try:
        with get_db() as session:
            # Get all files with no sharing link, but that have MEGA data
            files_to_export = session.query(File, MegaAccount).join(MegaAccount, File.m_account_id == MegaAccount.id).filter(
                File.m_path != None,
                (File.m_sharing_link == None) | (File.m_sharing_link == '')
            ).all()

            files_by_account = defaultdict(list)
            for f, acc in files_to_export:
                files_by_account[acc].append(f)
            jobs.progress(0, len(files_to_export), "Starting...")
            _done = [0]

            for account, files in files_by_account.items():
                try:
                    # Holds the process-wide MEGAcmd session lock for this
                    # account's whole batch of exports, so a concurrent
                    # upload/sync job can't log in as a different account
                    # mid-loop and redirect these exports to the wrong place.
                    with mega_session(account.email, account.password) as logged_in:
                        if not logged_in:
                            print(f"Login failed for {account.email}")
                            continue

                        for file in files:
                            _done[0] += 1
                            jobs.progress(_done[0], len(files_to_export), f"{account.email}: {file.m_folder_name}")
                            folder_name = file.m_folder_name or ""
                            path = (file.m_path or "").rstrip('/')
                            full_path = f"{path}/{folder_name}" if folder_name else path
                            export_cmd = [cmd("mega-export"), "-af", full_path]
                            export = subprocess.run(export_cmd, capture_output=True, text=True)

                            if export.returncode == 0:
                                match = re.search(r'https://mega\.nz/\S+', export.stdout)
                                if match:
                                    sharing_link = match.group(0)
                                    file.m_sharing_link = sharing_link
                                    print(f"Generated link for: {folder_name or full_path}")

                        session.commit()
                        print(f"Committed links for account: {account.email}")

                except Exception as e:
                    print(f"Error generating links for account {account.id}: {e}")

            _links_for_span_accounts(session, only_file_id)

        print("Background link generation done.")
    except Exception as e:
        print(f"Unhandled error in background link generation: {e}")


def _links_for_span_accounts(session, only_file_id=None):
    """One link per extra account that holds files of a finished spanning folder. A failure on one
    account leaves the others alone; that account stays "link missing" and can be retried."""
    wanted = defaultdict(list)      # account_id -> [File]
    q = session.query(File).filter(File.upload_status == "Completed", File.m_path != None)
    if only_file_id is not None:
        q = q.filter(File.id == only_file_id)
    for f in q.all():
        accs = {a.account_id for a in session.query(FileAssignment).filter(FileAssignment.file_id == f.id).all()} - {f.m_account_id}
        for acc in accs:
            if not session.query(FileAccountLink).filter(
                    FileAccountLink.file_id == f.id, FileAccountLink.account_id == acc,
                    FileAccountLink.link != None).first():
                wanted[acc].append(f)
    for acc_id, files in wanted.items():
        account = session.query(MegaAccount).filter(MegaAccount.id == acc_id).first()
        if not account:
            continue
        try:
            with mega_session(account.email, account.password) as logged_in:
                if not logged_in:
                    print(f"Login failed for {account.email}")
                    continue
                for f in files:
                    full_path = f"{(f.m_path or '').rstrip('/')}/{f.m_folder_name or ''}"
                    export = subprocess.run([cmd("mega-export"), "-af", full_path], capture_output=True, text=True)
                    m = re.search(r'https://mega\.nz/\S+', export.stdout or "") if export.returncode == 0 else None
                    if m:
                        row = session.query(FileAccountLink).filter(
                            FileAccountLink.file_id == f.id, FileAccountLink.account_id == acc_id).first()
                        if row:
                            row.link = m.group(0)
                        else:
                            session.add(FileAccountLink(file_id=f.id, account_id=acc_id, link=m.group(0)))
                session.commit()
        except Exception as e:
            print(f"Error generating links for account {acc_id}: {e}")
