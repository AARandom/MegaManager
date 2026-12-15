from sqlalchemy import Column, Integer, String, Boolean, DateTime, ForeignKey, UniqueConstraint
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import relationship

Base = declarative_base()

class MegaAccount(Base):
    __tablename__ = "mega_accounts"

    id = Column(Integer, primary_key=True)
    email = Column(String, nullable=False, unique=True)
    password = Column(String, nullable=False)
    is_pro_account = Column(Boolean, nullable=True)
    used_quota = Column(String, nullable=True)
    total_quota = Column(String, nullable=True)
    storage_quota_updated = Column(DateTime, nullable=True)
    last_login = Column(DateTime, nullable=True)
    status = Column(String, default="Active")  # e.g. "Active", "Pending Verification"

    files = relationship("File", back_populates="account")

class File(Base):
    __tablename__ = "files"

    id = Column(Integer, primary_key=True)

    # Local info
    l_path = Column(String, nullable=True)
    l_folder_name = Column(String, nullable=True)
    l_folder_size = Column(String, nullable=True)
    l_largest_file_size = Column(String, nullable=True)

    # Cloud (MEGA) info
    m_path = Column(String, nullable=True)
    m_folder_name = Column(String, nullable=True)
    m_folder_size = Column(String, nullable=True)

    m_account_id = Column(Integer, ForeignKey("mega_accounts.id"), nullable=True)
    m_sharing_link = Column(String, nullable=True)
    m_sharing_link_expiry = Column(DateTime, nullable=True)

    # Upload info
    upload_progress = Column(Integer, default=0)
    upload_status = Column(String, nullable=True)
    upload_speed = Column(String, nullable=True)
    upload_eta = Column(String, nullable=True)

    # Relationships
    account = relationship("MegaAccount", back_populates="files")

    __table_args__ = (
        UniqueConstraint('l_path', 'l_folder_name', name='unique_local_folder'),
    )


class Setting(Base):
    __tablename__ = "app_settings"

    id = Column(Integer, primary_key=True)
    key = Column(String, unique=True, nullable=False)
    value = Column(String)


class UploadJob(Base):
    """One lane of an upload: a folder is split into an rclone job (files up to the
    MEGAcmd size cutoff) and, when it holds bigger files, a MEGAcmd job."""
    __tablename__ = "upload_jobs"

    id = Column(Integer, primary_key=True)
    file_id = Column(Integer, index=True, nullable=False)
    lane = Column(String, nullable=False)          # "rclone" | "megacmd"
    status = Column(String, nullable=False, default="Queued")
    progress = Column(Integer, default=0)
    speed = Column(String, nullable=True)
    eta = Column(String, nullable=True)
    bytes_total = Column(Integer, default=0)
    # Folder spanning: a job may target its own account (a folder too big for one account is
    # spread over several); None means the folder's own account (File.m_account_id).
    account_id = Column(Integer, nullable=True)
    kind = Column(String, nullable=True)           # None = normal lane job, "marker" = write the part's marker file


class FileAssignment(Base):
    """Which account a whole file of a spanning folder goes to (a folder too big for one account is
    spread over several accounts, file by file; files are never split or renamed).

    state: Planned -> Uploaded (Failed is shown through the job). tried = account ids already
    attempted for this file ("3,7"), used to stop after 3 accounts."""
    __tablename__ = "file_assignments"

    id = Column(Integer, primary_key=True)
    file_id = Column(Integer, index=True, nullable=False)        # the folder (File row)
    rel_path = Column(String, nullable=False)                    # relative to the folder, "/" separated
    size = Column(Integer, nullable=False)
    account_id = Column(Integer, ForeignKey("mega_accounts.id"), nullable=False)
    lane = Column(String, nullable=False, default="rclone")      # "rclone" | "megacmd"
    state = Column(String, nullable=False, default="Planned")
    tried = Column(String, nullable=True)

    __table_args__ = (
        UniqueConstraint('file_id', 'rel_path', name='unique_file_assignment'),
    )


class FolderPart(Base):
    """One account's share ("part N of M") of a spanning folder, and the state of its marker file.

    marker_state: Pending (to be written) -> Written | Failed. The same N and M are written into
    the marker file on MEGA, so the split can be recognised again without the database."""
    __tablename__ = "folder_parts"

    id = Column(Integer, primary_key=True)
    file_id = Column(Integer, index=True, nullable=False)
    account_id = Column(Integer, nullable=False)
    part_no = Column(Integer, nullable=False)
    part_count = Column(Integer, nullable=False)
    marker_state = Column(String, nullable=False, default="Pending")

    __table_args__ = (
        UniqueConstraint('file_id', 'account_id', name='unique_folder_part'),
    )


class FileAccountLink(Base):
    """Share link of a folder on an extra account: a spanning folder lives on several accounts,
    so one folder can have one link per account (the folder's own link stays File.m_sharing_link)."""
    __tablename__ = "file_account_links"

    id = Column(Integer, primary_key=True)
    file_id = Column(Integer, index=True, nullable=False)
    account_id = Column(Integer, ForeignKey("mega_accounts.id"), nullable=False)
    link = Column(String, nullable=True)

    __table_args__ = (
        UniqueConstraint('file_id', 'account_id', name='unique_file_account_link'),
    )


