import enum
import uuid
from datetime import datetime

from pydantic import UUID4, BaseModel, Field, computed_field

from mealie.db.models._model_utils.datetime import get_utc_now
from mealie.schema._mealie import MealieModel


class BackupFile(BaseModel):
    name: str
    date: datetime
    size: str


class AllBackups(BaseModel):
    imports: list[BackupFile]
    templates: list[str]


class RestoreFileStatus(enum.StrEnum):
    pending = "pending"
    restored = "restored"
    success = "restored"
    overwritten = "overwritten"
    unchanged = "unchanged"
    identical = "unchanged"
    conflict = "conflict"
    skipped = "conflict"
    failed = "failed"
    rolled_back = "rolled_back"


class RestoreTaskStatus(enum.StrEnum):
    pending = "pending"
    queued = "pending"
    in_progress = "in-progress"
    running = "in-progress"
    success = "success"
    completed = "success"
    partial = "partial"
    failure = "failure"
    failed = "failure"
    interrupted = "interrupted"


class RestoreErrorKind(enum.StrEnum):
    invalid_backup = "invalid_backup"
    corrupt_backup = "corrupt_backup"
    corrupt = "corrupt_backup"
    missing_data_directory = "missing_data_directory"
    missing_directory = "missing_data_directory"
    missing_database = "missing_database"
    corrupt_database = "corrupt_database"
    permission_denied = "permission_denied"
    permission = "permission_denied"
    database_error = "database_error"
    filesystem_error = "filesystem_error"
    already_running = "already_running"
    interrupted = "interrupted"
    unknown = "unknown"


class RestoreFileResult(MealieModel):
    """The outcome of restoring a single file from the backup."""

    path: str
    status: RestoreFileStatus = RestoreFileStatus.pending
    retryable: bool = False
    message: str = ""
    exception: str = ""
    success: bool = False
    size: int | None = None
    target_existed: bool = False

    @computed_field
    @property
    def skipped(self) -> bool:
        return self.status == RestoreFileStatus.conflict

    @computed_field
    @property
    def overwritten(self) -> bool:
        return self.status == RestoreFileStatus.overwritten

    @computed_field
    @property
    def changed(self) -> bool:
        return self.status not in {
            RestoreFileStatus.pending,
            RestoreFileStatus.unchanged,
            RestoreFileStatus.conflict,
            RestoreFileStatus.failed,
            RestoreFileStatus.rolled_back,
        }


class RestoreTaskOut(MealieModel):
    """A persistent restore job that every admin sees the same way."""

    id: UUID4 = Field(default_factory=uuid.uuid4)
    backup_name: str = ""
    status: RestoreTaskStatus = RestoreTaskStatus.pending
    error_kind: RestoreErrorKind | None = None
    message: str = ""
    exception: str = ""

    # Mirrors SuccessResponse/ErrorResponse so existing clients can still branch on `error`.
    error: bool = False
    success: bool = False

    created_at: datetime = Field(default_factory=get_utc_now)
    started_at: datetime | None = None
    completed_at: datetime | None = None
    updated_at: datetime = Field(default_factory=get_utc_now)
    heartbeat_at: datetime | None = None

    attempts: int = 0
    total_files: int = 0
    completed_files: int = 0
    failed_files: int = 0
    skipped_files: int = 0
    progress: float = 0.0
    finished: bool = False

    files: list[RestoreFileResult] = Field(default_factory=list)
    retryable_files: list[str] = Field(default_factory=list)
    directories_created: list[str] = Field(default_factory=list)

    overwrite_existing: bool = False
    rollback_performed: bool = False
    database_restored: bool = False

    @computed_field
    @property
    def task_id(self) -> UUID4:
        return self.id

    @computed_field
    @property
    def restore_id(self) -> UUID4:
        return self.id

    @computed_field
    @property
    def job_id(self) -> UUID4:
        return self.id

    @computed_field
    @property
    def retryable(self) -> list[str]:
        return self.retryable_files

    @computed_field
    @property
    def file_statuses(self) -> dict[str, RestoreFileStatus]:
        return {file.path: file.status for file in self.files}

    @property
    def progress_percent(self) -> float:
        return self.progress

    @property
    def percent_complete(self) -> float:
        return self.progress


class BackupRestoreRequest(MealieModel):
    """Options for starting or retrying a restore."""

    overwrite_existing: bool = False
    retry_files: list[str] | None = None
    retry_paths: list[str] | None = None


# Backwards-friendly name for callers that refer to the persisted object as a task
# rather than an API output model.
RestoreTask = RestoreTaskOut
RestoreStatus = RestoreTaskStatus
RestoreResult = RestoreTaskOut
