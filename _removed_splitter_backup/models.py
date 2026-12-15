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
    # Split files: a job may target its own account (a part of a big file goes to the account
    # chosen for that part, not the folder's account). kind: None = normal lane job,
    # "part" = one part of a split file (part_id), "join" = upload the join files of rel_path
    # to account_id, "plan" = placeholder while a big file is being scanned and split.
    account_id = Column(Integer, nullable=True)
    part_id = Column(Integer, nullable=True)
    kind = Column(String, nullable=True)
    rel_path = Column(String, nullable=True)


class FileAccountLink(Base):
    """Share link of a folder on an extra account: a split file's parts live on several accounts,
    so one folder can have one link per account (the folder's own link stays File.m_sharing_link)."""
    __tablename__ = "file_account_links"

    id = Column(Integer, primary_key=True)
    file_id = Column(Integer, index=True, nullable=False)
    account_id = Column(Integer, ForeignKey("mega_accounts.id"), nullable=False)
    link = Column(String, nullable=True)

    __table_args__ = (
        UniqueConstraint('file_id', 'account_id', name='unique_file_account_link'),
    )


class FilePart(Base):
    """One part of a file that is too big for a single account (split in fixed-size byte ranges).

    Part n of a file covers bytes [part_offset, part_offset + part_size) of the original, so any
    part can be regenerated; orig_* describe the whole original so a changed source is noticed.
    Each part is uploaded as its own unit to its own account (Stage 2 fills account_id and
    remote_path). state: Planned -> Staged -> Uploaded -> Verified."""
    __tablename__ = "file_parts"

    id = Column(Integer, primary_key=True)
    file_id = Column(Integer, index=True, nullable=False)       # the folder (File row)
    rel_path = Column(String, nullable=False)                    # big file, relative to the folder, "/" separated
    orig_size = Column(Integer, nullable=False)
    orig_sha256 = Column(String, nullable=False)
    orig_mtime_ns = Column(Integer, nullable=False)
    part_no = Column(Integer, nullable=False)                    # 1-based
    part_count = Column(Integer, nullable=False)
    part_name = Column(String, nullable=False)                   # e.g. Movie.mkv.part001
    part_offset = Column(Integer, nullable=False)
    part_size = Column(Integer, nullable=False)
    part_sha256 = Column(String, nullable=False)
    account_id = Column(Integer, ForeignKey("mega_accounts.id"), nullable=True)
    remote_path = Column(String, nullable=True)
    state = Column(String, nullable=False, default="Planned")
    tried = Column(String, nullable=True)                        # account ids already tried, "3,7"

    __table_args__ = (
        UniqueConstraint('file_id', 'rel_path', 'part_no', name='unique_file_part'),
    )
